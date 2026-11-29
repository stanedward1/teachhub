"""题目批量导入：模板下载 + Excel 导入（追加到**草稿**测验）。

设计要点
--------
- **模板先例**：``imports_service.download_student_template`` 同款做法——
  ``safe_append`` 是 Excel 写入的唯一出口（SEC2-01，勿回退），模板自带 5 行
  示例（每种题型一行），教师照着改比看文档快。
- **原子性**：与 ``crud.update_quiz`` 的「先全部校验构造好，再动数据库」同一铁律——
  只要有一行非法，整份导入 400 拒收、**零写入**。题目追加是半途而废不可接受的场景
  （教师会以为导入成功了一半）。
- **追加而非覆盖**：``order_no`` 从现有最大题号续编，分值累进 ``total_score``；
  不碰已有题目（教师可能已手工录了一半）。
- **仅草稿可导**：与 ``update_quiz`` 同一口径——发布后改题会让历史
  ``quiz_answers`` 指向另一道题，409 拒收。
- 行级校验完全复用 ``crud.build_question``（题型/选项/答案/分值的全部口径只有一份），
  这里只做「Excel 行 → payload dict」的翻译 + 题型中文别名归一。
"""
from io import BytesIO

from fastapi import HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from openpyxl import Workbook, load_workbook
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.quiz import QuizQuestion
from app.utils import safe_append
from app.config import settings

from app.services.quiz.common import (
    JUDGE_ANSWER_ALIASES,
    _ensure_teacher_access,
    _get_quiz,
)
from app.services.quiz.crud import _MAX_QUESTIONS, build_question

_EXCEL_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# 模板列（固定顺序，导入按表头名定位，列序变更不至于错位）
_TEMPLATE_HEADERS = ["题型", "题干", "选项A", "选项B", "选项C", "选项D", "选项E", "选项F", "答案", "解析", "分值"]
_OPTION_HEADERS = ["选项A", "选项B", "选项C", "选项D", "选项E", "选项F"]

# 题型中文别名 → 规范值（canonical 值本身也接受）
_TYPE_ALIASES = {
    "single": "single",
    "multiple": "multiple",
    "judge": "judge",
    "fill": "fill",
    "short": "short",
    "单选": "single",
    "单选题": "single",
    "多选": "multiple",
    "多选题": "multiple",
    "判断": "judge",
    "判断题": "judge",
    "填空": "fill",
    "填空题": "fill",
    "简答": "short",
    "简答题": "short",
    "问答": "short",
    "问答题": "short",
}

_TYPE_EXAMPLES = [
    # (题型, 题干, 选项A, 选项B, 选项C, 选项D, 答案, 分值) —— 判断/填空/简答的选项列留空
    ("单选题", "计算机的主存储器是（  ）", "中央处理器", "内存", "硬盘", "显卡", "B", 2),
    ("多选题", "下列属于输入设备的有（  ）", "键盘", "鼠标", "显示器", "扫描仪", "ABD", 3),
    ("判断题", "CPU 主频越高，计算机运行速度一定越快。", "", "", "", "", "正确", 2),
    ("填空题", "计算机网络按覆盖范围分为局域网、城域网和＿＿＿。", "", "", "", "", "广域网||广域网络", 3),
    ("简答题", "简述计算机病毒的主要传播途径。", "", "", "", "", "网络下载、移动存储介质、电子邮件附件等（供人工判分参考）", 5),
]


def download_question_template() -> StreamingResponse:
    """下载题目导入模板（含每种题型一行示例）。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "题目导入模板"
    # 🔴 safe_append 是 Excel 写入唯一出口（SEC2-01），别改回 ws.append
    safe_append(ws, _TEMPLATE_HEADERS)
    for qtype, content, a, b, c, d, answer, score in _TYPE_EXAMPLES:
        safe_append(ws, [qtype, content, a, b, c, d, "", "", answer, "", score])
    # 示例说明行（教师下载后看得懂判断/填空/简答的答案写法）
    safe_append(
        ws,
        [
            "",
            "示例说明：判断题答案填「正确/错误」；填空题多个可接受答案用 || 分隔；"
            "简答题答案供人工判分参考；多选题答案按字母升序，如 ABD；"
            "分值留空默认 5 分，不能为 0 或负数；"
            "选项请按 A→B→C… 顺序填写，漏填请留空后续选项（如只填 C 留空 B 会报错）",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
        ],
    )
    for col, w in enumerate([8, 46, 16, 16, 16, 16, 12, 12, 24, 20, 8], 1):
        ws.column_dimensions[ws.cell(1, col).column_letter].width = w
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type=_EXCEL_MIME,
        headers={"Content-Disposition": "attachment; filename=quiz_questions_template.xlsx"},
    )


def _cell_str(value) -> str:
    """单元格 → 去空白字符串（None→空串；数字避免落成 '2.0' 的浮点尾巴）。"""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _normalize_qtype(raw: str) -> str | None:
    return _TYPE_ALIASES.get(raw.strip().lower() if raw.isascii() else raw.strip())


def _normalize_answer(qtype: str, raw: str) -> str:
    """按题型归一答案：字母统一大写（多选排序交给 build_question）、判断题别名映射。"""
    text = raw.strip()
    if qtype == "judge":
        # 别名表键口径：ascii 小写、中文原样（单一来源见 common.JUDGE_ANSWER_ALIASES）
        return JUDGE_ANSWER_ALIASES.get(text.lower() if text.isascii() else text, text)
    if qtype in ("single", "multiple"):
        return "".join(sorted(set(text.upper()))) if qtype == "multiple" else text.upper()
    return text


def _read_rows(file: UploadFile) -> list[dict]:
    """读取上传的 xlsx，返回按表头名归位的行字典列表。空行跳过。"""
    raw = file.file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if len(raw) > settings.MAX_UPLOAD_SIZE:
        raise HTTPException(
            status_code=413,
            detail=f"文件超过上传上限（{settings.MAX_UPLOAD_SIZE // (1024 * 1024)}MB）",
        )
    filename = (file.filename or "").lower()
    if not filename.endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="仅支持 .xlsx 模板文件（请先下载模板填写）")

    try:
        wb = load_workbook(BytesIO(raw), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 —— openpyxl 对损坏文件抛多种异常
        raise HTTPException(status_code=400, detail=f"无法解析 Excel 文件：{exc}") from exc
    try:
        ws = wb.active
        rows_iter = ws.iter_rows(values_only=True)
        try:
            header = [_cell_str(c) for c in next(rows_iter)]
        except StopIteration:
            raise HTTPException(status_code=400, detail="模板为空：缺少表头行") from None
        col = {name: idx for idx, name in enumerate(header)}
        for required in ("题型", "题干", "答案"):
            if required not in col:
                raise HTTPException(status_code=400, detail=f"模板缺少「{required}」列，请重新下载模板")

        out: list[dict] = []
        for cells in rows_iter:
            get = lambda name: _cell_str(cells[col[name]]) if col.get(name) is not None and col[name] < len(cells) else ""
            if not get("题干") and not get("题型") and not get("答案"):
                continue  # 整行空：跳过（模板尾部常见）
            # 保留全部选项列原始值：空档检查（🟡-2）需要知道「后面的列填了没有」，
            # 只看过滤后的 options 无法区分「未填」与「漏填中间列」
            options_raw = [get(h) for h in _OPTION_HEADERS]
            options = [text for text in options_raw if text]
            out.append(
                {
                    "qtype_raw": get("题型"),
                    "content": get("题干"),
                    "options_raw": options_raw,
                    "options": [{"key": chr(65 + i), "text": text} for i, text in enumerate(options)],
                    "answer_raw": get("答案"),
                    "analysis": get("解析"),
                    "score_raw": get("分值"),
                }
            )
        return out
    finally:
        wb.close()


def import_questions(db: Session, quiz_id: int, user, file: UploadFile) -> dict:
    """把模板 Excel 的题目**追加**进草稿测验。任一行非法 ⇒ 整体 400、零写入。"""
    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)
    if quiz.status != "draft":
        raise HTTPException(status_code=409, detail="测验已发布，不能再修改题目（含导入）")

    rows = _read_rows(file)
    if not rows:
        raise HTTPException(status_code=400, detail="模板中没有可导入的题目行")

    errors: list[str] = []
    parsed: list[dict] = []
    for idx, row in enumerate(rows, start=1):
        qtype = _normalize_qtype(row["qtype_raw"])
        if not qtype:
            errors.append(f"第 {idx} 行：题型「{row['qtype_raw'] or '（空）'}」不支持（单选/多选/判断/填空/简答）")
            continue
        if not row["content"]:
            errors.append(f"第 {idx} 行：题干不能为空")
            continue
        if not row["answer_raw"]:
            errors.append(f"第 {idx} 行：答案不能为空")
            continue
        # 选项空档检查（仅选择题）：某列空但其后有非空列 = 教师漏填中间选项。
        # 按原样重编 key 会把 C 的内容静默变成 B（违背「绝不悄悄改教师数据」），
        # 因此报行级错误；前缀连续填写（如只填 A/B）不在此列，重编 key 逻辑不变。
        if qtype in ("single", "multiple"):
            first_gap = next(
                (i for i, text in enumerate(row["options_raw"]) if not text and any(row["options_raw"][i + 1 :])),
                None,
            )
            if first_gap is not None:
                letter = chr(65 + first_gap)
                errors.append(
                    f"第 {idx} 行：选项 {letter} 为空但选项 {chr(65 + first_gap + 1)} 已填写，"
                    "请按顺序填写（漏填请留空后续选项）"
                )
                continue
        # 分值：空 → 默认 5（模板缺省口径）；显式 0 或负数 → 行级错误，绝不静默改写
        score_raw = row["score_raw"]
        if not score_raw:
            score_raw = 5
        try:
            score = float(score_raw)
        except (TypeError, ValueError):
            score = None
        if score is None:
            errors.append(f"第 {idx} 行：分值「{row['score_raw']}」不是数字")
            continue
        if score == 0:
            errors.append(f"第 {idx} 行：分值不能为 0")
            continue
        if score < 0:
            errors.append(f"第 {idx} 行：分值不能为负数")
            continue
        parsed.append(
            {
                "qtype": qtype,
                "content": row["content"],
                "options": row["options"] if qtype in ("single", "multiple") else [],
                "answer": _normalize_answer(qtype, row["answer_raw"]),
                "analysis": row["analysis"],
                "score": score,
                "_row": idx,
            }
        )

    if errors:
        head = "；".join(errors[:8])
        more = f"（共 {len(errors)} 处错误，仅显示前 8 条）" if len(errors) > 8 else ""
        raise HTTPException(status_code=400, detail=f"导入失败，未写入任何题目：{head}{more}")

    existing_count = int(
        db.execute(
            select(func.count(QuizQuestion.id)).where(QuizQuestion.quiz_id == quiz.id)
        ).scalar_one()
    )
    if existing_count + len(parsed) > _MAX_QUESTIONS:
        raise HTTPException(
            status_code=400,
            detail=f"追加后题量将超过上限 {_MAX_QUESTIONS} 道（现有 {existing_count} 道，导入 {len(parsed)} 道）",
        )

    # 🔴 与 update_quiz 同口径：先全部校验构造好，再动数据库（任一行非法则零写入）
    built = []
    running_total = float(quiz.total_score or 0)
    for offset, item in enumerate(parsed, start=1):
        order_no = existing_count + offset
        payload = {k: item[k] for k in ("qtype", "content", "options", "answer", "analysis", "score")}
        try:
            question = build_question(payload, order_no, quiz.school_id, quiz.id)
        except HTTPException as exc:
            # build_question 的文案以「第 N 题」开头（N=卷内题号），教师对不上 Excel 行；
            # 统一换成「第 X 行」口径并与解析段错误同前缀（零写入语义不变）。
            raw = str(exc.detail)
            body = raw.split(" 题", 1)[1] if raw.startswith("第 ") and " 题" in raw else raw
            raise HTTPException(
                status_code=400,
                detail=f"导入失败，未写入任何题目：第 {item['_row']} 行：{body.strip()}",
            ) from None
        db.add(question)
        built.append(question)
        running_total += float(item["score"])

    quiz.total_score = round(running_total, 2)
    # 🔴 序列化必须在 commit **前**完成：commit 后 ORM 属性过期，再访问 `q.options`
    # 会触发逐题补查（N+1），且库里的 options 是 JSON 字符串，前端要的是数组。
    questions_out = [
        {
            "qtype": q.qtype,
            "content": q.content,
            "options": item["options"],
            "answer": q.answer,
            "analysis": q.analysis,
            "score": q.score,
        }
        for q, item in zip(built, parsed)
    ]
    db.commit()

    return {
        "added": len(built),
        "total_score": quiz.total_score,
        # 题目序列化给前端就地追加（编辑器保存时会整卷重建，id 无需回传）
        "questions": questions_out,
    }
