"""AI 出题：教师上传材料（文档/图片）→ 模型生成题目草稿（**含答案**）→ 教师预览后自选入库。

与既有同步 AI 链路（``ai_analysis``）完全同构的三件套与铁律
------------------------------------------------------------
1. 🔴 **外呼出口共 3 处受控**（``ai_grading._call_model`` / ``ai_companion.ask`` /
   ``ai_client.test_connection``）：项目铁律「新增第 4 处外呼入口 = 违规」。
   本模块与 ``ai_analysis`` 一样，只组装 messages，外呼一律经 ``_call_model``
   （截断重试、``thinking`` 关闭、账号级错误人话提示都在那里统一收口）。
   ⚠️ 别再写成「唯一入口是 ``_call_model``」—— 这句假声明曾掩盖 RBT-138：学伴那处
   直连外呼因此长期没人检查「外呼前归还连接」，事务横跨 25s 打满连接池。
2. 🔴 **额度双闸预留**：``can_grade`` 只是前置检查；真正的护栏是
   ``reserve_school_quota`` → ``reserve_quota`` 两个原子预留（学校池先扣、平台池后扣，
   顺序照抄 ``request_grading`` / ``ai_analysis``）。被 ``can_grade`` / 在途去重
   挡下的请求**绝不扣额度**。
3. 🔴 **在途去重在预留之前**（``_acquire_inflight``）：预留即 commit、失败不退还（S21）；
   它挡的正是「客户端先超时、服务端还在算」窗口里的教师重试。锁是**进程内**的
   （单 worker 部署），按教师 user.id 维度——同一教师同时只允许一次生成。
4. 🔴 **外呼前 ``db.rollback()``**（RBT-67）：预留内部 commit 过，之后若再访问 ORM
   属性会重新开一段隐式事务并攥住连接；``_call_model`` 最长 2×AI_ANALYSIS_TIMEOUT，
   必须先把连接还回池。因此 **max_tokens 在 rollback 前取出**，rollback 后到外呼
   返回之间不访问任何 ORM 对象。
5. 🔴 **只生成草稿、不写库**：返回的题目数组由前端预览、教师勾选后并入编辑器，
   走既有 ``POST /api/quizzes`` / ``PUT /api/quizzes/{id}`` 落库（校验复用
   ``crud.build_question``，口径只有一份）。生成失败/教师不要，系统不残留任何垃圾题。
"""
import json
import logging
import os
import tempfile
import threading

from fastapi import HTTPException, UploadFile
from sqlalchemy.orm import Session

from app.config import settings
from app.platform_settings import get_ai_daily_limit, get_ai_max_tokens
from app.services.ai_client import AiClientError
from app.services.ai_grading import (
    _call_model,
    _school_pool_exhausted_reason,
    active_credential,
    can_grade,
    reserve_quota,
    reserve_school_quota,
    today_call_count,
)
from app.services.ai_image import sniff_format
from app.services.ai_attachments import (
    TEXT_EXTS,
    _extract_docx,
    _extract_pdf,
    _image_data_url,
)
from app.services.quiz.common import (
    JUDGE_ANSWER_ALIASES,
    _ensure_teacher_access,
    _get_quiz,
)
from app.services.quiz.crud import build_question

logger = logging.getLogger("teachhub.ai")

# ---------------- 在途去重（按教师维度；ai_analysis 按任务维度，此处无固定任务 id） ----------------
_inflight: set[int] = set()
_inflight_lock = threading.Lock()


def _acquire_inflight(user_id: int) -> None:
    """占住该教师的生成名额；已在跑则 409。必须在 ``reserve_*`` 之前调用。"""
    with _inflight_lock:
        if user_id in _inflight:
            raise HTTPException(
                status_code=409,
                detail="上一次 AI 出题仍在生成中（可能已在你这边超时），本次不消耗额度，请稍候重试",
            )
        _inflight.add(user_id)


def _release_inflight(user_id: int) -> None:
    """释放名额。必须放在 ``finally`` 里：任何异常路径漏释放都会把该教师永久锁死。"""
    with _inflight_lock:
        _inflight.discard(user_id)


def ai_status(db: Session, user) -> dict:
    """教师端「AI 出题」按钮的可见性依据。

    ``enabled`` 口径 = 平台总开关 ∧ 本校开关 ∧ 凭证已配置 —— 与 ``can_grade`` 的
    前三道闸一致；**额度余量不参与**（额度是运行时状态，耗尽应由调用报错提示，
    不能让按钮时隐时现）。
    """
    from app.platform_settings import is_ai_grading_enabled
    from app.school_settings import is_school_ai_grading_enabled

    school_id = getattr(user, "school_id", None)
    if not is_ai_grading_enabled(db):
        return {"enabled": False, "reason": "AI 功能未开启"}
    if school_id is not None and not is_school_ai_grading_enabled(db, school_id):
        # 与 can_grade 同文案口径：教师是内部用户，可直说「本校」
        return {"enabled": False, "reason": "本校已停用 AI 功能"}
    if active_credential(db) is None:
        return {"enabled": False, "reason": "AI 凭证未配置，请联系平台管理员"}
    return {"enabled": True, "reason": ""}


# ---------------- 提示词 ----------------
_SYSTEM_PROMPT = """你是中等职业学校的测验出题助手。教师会给你一份教学材料（或材料图片），
请据此出题。必须遵守：
- 只依据材料内容出题，材料没有覆盖的知识点不要凭空编造；材料过短时宁少勿滥。
- **每道题必须给出标准答案**（简答题给参考答案），禁止留空。
- 选项有区分度，干扰项要合理；判断题表述不能有歧义。
- 输出**严格 JSON**：一个数组，不要输出数组以外的任何文字、解释或 Markdown 代码块之外的标注。"""

_OUTPUT_SPEC = """请根据材料出 {count} 道题，{hint}。

严格输出 JSON 数组，每个元素的字段：
- "qtype": "single"（单选）| "multiple"（多选）| "judge"（判断）| "fill"（填空）| "short"（简答）
- "content": 题干字符串
- "options": 仅单选/多选题需要，如 [{{"key":"A","text":"…"}},…]
- "answer": 标准答案。单选如 "A"；多选按字母升序如 "ACD"；判断用 "正确" 或 "错误"；
  填空多个可接受答案用 || 分隔；简答给参考答案文本。
- "analysis": 解析字符串（可简短）
- "score": 分值数字（1~10）"""


def _type_hint(count: int) -> str:
    """按题量给一个温和的题型分配建议（模型可按材料内容自行调整）。"""
    single = max(1, round(count * 0.5))
    judge = max(1, round(count * 0.2))
    rest = max(0, count - single - judge)
    return (
        f"单选 {single} 道、判断 {judge} 道"
        + (f"、其余 {rest} 道从多选/填空/简答中按材料特点选择" if rest else "")
    )


# ---------------- 难度分布与题型强制（均为可选参数，缺省=现状零变化） ----------------
#: 难度分布 → 注入 user prompt 的明确指令。balanced 不注入任何文字（保持现状）。
_DIFFICULTY_HINTS: dict[str, str] = {
    "balanced": "",
    "basic": "题目难度要求：基础题约占 70%，用于课前诊断，以记忆与直接应用类题目为主。",
    "intermediate": "题目难度要求：以中等难度为主（概念理解与简单综合应用），可用于随堂检测。",
    "advanced": "题目难度要求：以较难/综合题为主（综合分析、跨知识点整合），可用于阶段测验拔高。",
}

#: 允许的题型及其在强制分配文案里的中文标签
_QTYPE_LABELS: dict[str, str] = {
    "single": "单选",
    "multiple": "多选",
    "judge": "判断",
    "fill": "填空",
    "short": "简答",
}


def _parse_type_mix(type_mix: str | None, count: int) -> dict[str, int]:
    """解析题型强制分配串（如 ``"single:5,judge:3,fill:2"``）→ ``{qtype: count}``。

    仅在显式传参时调用（缺省路径完全不触发，保证默认行为零变化）。违规一律 400、
    detail 用中文说清原因：未知题型、数量非正整数（含 0）、题型重复、
    各题型数量总和 ≠ 出题数量。router 保持薄壳，解析收口在 service 层。
    """
    if type_mix is None or not type_mix.strip():
        return {}
    pairs: dict[str, int] = {}
    for raw in type_mix.split(","):
        part = raw.strip()
        if not part:
            raise HTTPException(
                status_code=400,
                detail='题型分配格式不正确，应为「题型:数量」对，如 "single:5,judge:3"',
            )
        qtype, sep, num = part.partition(":")
        qtype, num = qtype.strip(), num.strip()
        if qtype not in _QTYPE_LABELS:
            raise HTTPException(
                status_code=400,
                detail=f"题型分配含未知题型「{qtype}」，可用题型：single、multiple、judge、fill、short",
            )
        if not sep:
            raise HTTPException(
                status_code=400,
                detail=f'题型分配格式不正确：「{part}」应为「题型:数量」，如 "single:5"',
            )
        # isdigit 同时挡掉负数、小数与非数字；"0" 单独按「数量 ≥1」拦
        if not num.isdigit() or int(num) < 1:
            raise HTTPException(
                status_code=400,
                detail=f"题型「{qtype}」的数量必须是不小于 1 的整数",
            )
        if qtype in pairs:
            raise HTTPException(
                status_code=400, detail=f"题型「{qtype}」重复出现，每种题型只能出现一次"
            )
        pairs[qtype] = int(num)
    if not pairs:
        return {}
    total = sum(pairs.values())
    if total != count:
        raise HTTPException(
            status_code=400,
            detail=f"题型分配总和（{total}）须等于出题数量（{count}），请调整后重试",
        )
    return pairs


# ---------------- 材料解析 ----------------
#: 上传材料允许的扩展名（图片走魔数嗅探，不看扩展名）
_DOC_EXTS = {".docx", ".pdf"} | TEXT_EXTS


def _read_upload(file: UploadFile) -> bytes:
    raw = file.file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="请上传材料文件或图片（文件为空）")
    if len(raw) > settings.MAX_UPLOAD_SIZE:
        raise HTTPException(
            status_code=413,
            detail=f"文件超过上传上限（{settings.MAX_UPLOAD_SIZE // (1024 * 1024)}MB）",
        )
    return raw


def _extract_material(raw: bytes, filename: str, cred_vision: bool) -> tuple[str, list[str]]:
    """解析上传材料 → (文本, 图片 data URL 列表)。

    只做解析与护栏，不抛除 HTTPException 以外的异常；解析失败给**明确中文原因**的 400，
    绝不让教师拿到 500。所有解析都发生在**任何额度预留之前**（无效材料不花钱）。
    """
    ext = os.path.splitext(filename or "")[1].lower()
    # 图片优先按**内容魔数**判定（ai_image.sniff_format），扩展名只作参考
    fmt = sniff_format(raw)
    if fmt:
        if not cred_vision:
            raise HTTPException(
                status_code=400,
                detail="本校 AI 未开启图片识别能力，请改用文档类材料（txt/word/pdf），或联系平台管理员开启多模态",
            )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, f"material{ext or '.png'}")
            with open(path, "wb") as fh:
                fh.write(raw)
            # _image_data_url 永不抛异常：失败返回 (None, 中文原因)
            data_url, reason = _image_data_url(path)
        if not data_url:
            raise HTTPException(status_code=400, detail=f"图片无法参与生成：{reason}")
        return "", [data_url]

    if ext not in _DOC_EXTS:
        raise HTTPException(
            status_code=400,
            detail="仅支持文档材料（txt/md/csv/json/代码等文本、.docx、.pdf）或图片（jpg/png/webp/gif）",
        )

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, f"material{ext}")
        with open(path, "wb") as fh:
            fh.write(raw)
        if ext == ".docx":
            # 🔴 docx 解析前先过解压体积护栏（0.2MB 的 docx 可声明 200MB 解压体积）
            from app.uploads import zip_expansion_reason

            reason = zip_expansion_reason(path)
            if reason:
                raise HTTPException(status_code=400, detail=f"docx 文件存在解压风险，已拒绝：{reason}")
            try:
                text = _extract_docx(path)  # 段落 + 表格（表格是任务单的主要载体，不能只读段落）
            except ImportError:
                raise HTTPException(status_code=400, detail="服务器缺少 docx 解析组件，请改用 txt/pdf 材料") from None
        elif ext == ".pdf":
            try:
                text = _extract_pdf(path)
            except ImportError:
                raise HTTPException(status_code=400, detail="服务器缺少 pdf 解析组件，请改用 txt/docx 材料") from None
        else:
            text = raw.decode("utf-8", errors="replace")

    text = text.strip()
    if not text.strip():
        raise HTTPException(status_code=400, detail="未能从材料中提取到文字内容，请检查文件或改用图片")
    return text, []


def _clip_text(text: str) -> tuple[str, int]:
    limit = settings.AI_MAX_INPUT_CHARS
    if len(text) <= limit:
        return text, 0
    return text[:limit], len(text) - limit


# ---------------- 草稿解析 ----------------
def _strip_fences(content: str) -> str:
    text = content.strip()
    if text.startswith("```"):
        # 剥掉 ```json … ``` 围栏（模型不听话时兜底；正常提示词下不应出现）
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end > start:
        return text[start : end + 1]
    return text.strip()


def _parse_draft(content: str, school_id: int | None) -> tuple[list[dict], list[str]]:
    """把模型输出解析成题目草稿；逐题走 ``build_question`` 校验（口径与手工组卷一致）。

    返回 ``(可用的题目 dict 列表, 被丢弃题目的原因列表)``——部分可用即部分返回，
    全部不可用由调用方 502。
    """
    try:
        data = json.loads(_strip_fences(content))
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=502, detail=f"AI 返回的内容无法解析为题目（{exc}），请重试或改用模板导入"
        ) from exc
    if isinstance(data, dict):
        data = data.get("questions")
    if not isinstance(data, list) or not data:
        raise HTTPException(status_code=502, detail="AI 未返回任何题目，请重试或改用模板导入")

    questions: list[dict] = []
    invalid: list[str] = []
    for idx, item in enumerate(data, start=1):
        if isinstance(item, dict):
            item = dict(item)
            # 判断题的内部口径是 A/B（_norm_choice 只认字母）；模型按提示词输出
            # 「正确/错误」，这里归一后再交给 build_question
            if item.get("qtype") == "judge":
                raw = str(item.get("answer") or "").strip()
                # 判断题内部口径是 A/B（_norm_choice 只认字母）；模型按提示词输出
                # 「正确/错误」，经单一来源别名表归一后再交给 build_question
                key = raw.lower() if raw.isascii() else raw
                item["answer"] = JUDGE_ANSWER_ALIASES.get(key, raw)
        try:
            q = build_question(item, idx, school_id, None)  # 仅校验构造，不落库
        except HTTPException as exc:
            invalid.append(f"第 {idx} 题未被采用：{exc.detail}")
            continue
        questions.append(
            {
                "qtype": q.qtype,
                "content": q.content,
                "options": item.get("options") or [],
                "answer": q.answer,
                "analysis": q.analysis or "",
                "score": float(q.score or 5),
            }
        )
    return questions, invalid


# ---------------- 主流程 ----------------
def generate_draft(
    db: Session,
    quiz_id: int,
    user,
    file: UploadFile,
    count: int,
    difficulty: str = "balanced",
    type_mix: str | None = None,
) -> dict:
    """上传材料 → AI 生成题目草稿（**每次调用消耗 1 次 AI 额度**，与批改同池）。

    可选参数：``difficulty`` 难度分布（balanced=不注入难度要求，即现状）；
    ``type_mix`` 题型强制分配串（如 ``"single:5,judge:3,fill:2"``，总和必须等于 count）。
    """
    # 🔴 参数校验在最前：非法参数 400，发生在任何取数/材料解析/额度动作之前
    count = max(1, min(int(count or 5), 20))
    if difficulty not in _DIFFICULTY_HINTS:
        # 双保险：router 的 Literal 已 422，这里兜底 400（detail 中文口径一致）
        raise HTTPException(status_code=400, detail="难度参数不合法")
    mix = _parse_type_mix(type_mix, count)

    quiz = _get_quiz(db, quiz_id)
    _ensure_teacher_access(db, user, quiz)

    # 凭证先行：文案面向教师（谁该去找管理员），与 can_grade 的原因串互补；
    # vision 判定也需要 cred
    cred = active_credential(db)
    if cred is None:
        raise HTTPException(status_code=400, detail="AI 凭证未配置，请联系平台管理员")

    # 材料解析在一切额度动作之前：无效材料 400，一分钱都不花
    raw = _read_upload(file)
    material_text, images = _extract_material(raw, file.filename or "", cred.vision_enabled)
    if not material_text and not images:
        raise HTTPException(status_code=400, detail="未能从材料中提取到可出题的内容")
    cut = 0
    if material_text:
        material_text, cut = _clip_text(material_text)

    allowed, reason = can_grade(db, quiz.school_id)
    if not allowed:
        raise HTTPException(status_code=400, detail=reason)

    # 🔴 在途去重必须在预留之前（S21）：被 409 挡下的请求一旦先扣了额度就是白扣
    _acquire_inflight(user.id)
    try:
        if reserve_school_quota(db, quiz.school_id, 1) <= 0:
            raise HTTPException(status_code=400, detail=_school_pool_exhausted_reason(db, quiz.school_id))
        if reserve_quota(db, 1) <= 0:
            raise HTTPException(
                status_code=400,
                detail=f"今日调用已达上限（{today_call_count(db)}/{get_ai_daily_limit(db)}）",
            )

        if mix:
            # 强制口径：hint 换成明确指令，不再用 _type_hint 的温和建议（_type_hint 本体保留）
            forced = "、".join(f"{_QTYPE_LABELS[q]} {n} 道" for q, n in mix.items())
            spec = _OUTPUT_SPEC.format(
                count=count,
                hint=f"必须严格按以下题型分配出题，各题型数量不得增减：{forced}",
            )
        else:
            spec = _OUTPUT_SPEC.format(count=count, hint=f"题型分配建议：{_type_hint(count)}")
        user_parts = [spec, "【教学材料】"]
        if _DIFFICULTY_HINTS[difficulty]:
            # 难度要求注入在题型分配之前，作为明确指令（balanced 时不注入，保持现状）
            user_parts.insert(0, _DIFFICULTY_HINTS[difficulty])
        if material_text:
            user_parts.append(material_text)
            if cut:
                user_parts.append(f"（材料超出输入预算，已截断 {cut} 字符）")
        user_message = "\n".join(user_parts)
        messages = [{"role": "system", "content": _SYSTEM_PROMPT}]
        if images:
            # 多模态：文本+图片同一条 user 消息（与批改管线同款 data URL 形态）
            content_parts = [{"type": "text", "text": user_message}]
            content_parts += [{"type": "image_url", "image_url": {"url": url}} for url in images]
            messages.append({"role": "user", "content": content_parts})
        else:
            messages.append({"role": "user", "content": user_message})

        max_tokens = get_ai_max_tokens(db)
        # 🔴 外呼前结束只读事务，把连接还回池（RBT-67，详见模块 docstring 第 4 条）。school_id
        # 必须在 rollback **前**提取成普通 int：rollback 会过期 `quiz`，之后任何 ORM 属性访问
        # （含调用点传参求值）都触发补查、重开事务 —— 等于整个 2×AI_ANALYSIS_TIMEOUT 窗口攥着
        # 1 条池连接（与 ai_analysis 的预提取同口径）。
        school_id = quiz.school_id
        db.rollback()

        try:
            response = _call_model(
                cred,
                messages,
                max_tokens,
                db=db,
                school_id=school_id,
                # 同步链路必须传自己的上限：教师在弹窗里线性等待
                timeout=settings.AI_ANALYSIS_TIMEOUT,
            )
        except AiClientError as exc:
            raise HTTPException(status_code=502, detail=f"AI 出题失败：{exc}") from exc

        content = (response.get("content") or "").strip()
        if not content:
            raise HTTPException(status_code=502, detail="AI 出题失败：AI 未返回有效内容")

        questions, invalid = _parse_draft(content, school_id)
        if not questions:
            raise HTTPException(
                status_code=502,
                detail="AI 返回的题目均无法使用（题型或答案格式不合规），请重试或改用模板导入",
            )

        usage = response.get("usage") or {}
        logger.info(
            "AI 出题完成 quiz=%s teacher=%s 生成=%s 丢弃=%s prompt_tokens=%s",
            quiz_id,
            user.id,
            len(questions),
            len(invalid),
            usage.get("prompt_tokens"),
        )
        return {
            "quiz_id": quiz_id,
            "questions": questions,
            "invalid": invalid,
            "usage": {
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "elapsed_ms": response.get("elapsed_ms"),
            },
        }
    finally:
        _release_inflight(user.id)
