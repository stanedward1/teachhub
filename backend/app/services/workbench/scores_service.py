"""成绩业务逻辑：查询、分析、增删改、导入导出。"""
from io import BytesIO

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.constants import DEFAULT_PAGE_SIZE
from app.audit import (
    active_student_id_query,
    attach_student,
    audit,
    batch_student_map,
    serialize_list_with_students,
    student_name,
)
from app.models import (
    Classroom,
    Score,
    Student,
)
from app.pagination import paginate
from app.permissions import (
    apply_student_class_filter,
    apply_teacher_student_filter,
    ensure_student_operable,
    ensure_student_visible,
    get_teacher_class_ids,
    is_any_admin,
    is_student_in_teacher_classes,
)
from app.schemas import (
    ScoreCreate,
    ScoreUpdate,
)
from app.services.workbench.importer import (
    ROW_FAIL,
    ROW_OK,
    run_import,
)
from app.utils import (
    normalize_page,
    order_direction,
    safe_append,
    to_dict,
)


def list_scores(
    db: Session,
    user,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    student_id: int | None = None,
    class_id: int | None = None,
    subject: str = "",
    order: str = "",
) -> dict:
    """成绩列表（分页）。单次 SQL 取回当前页 + 总数（见 app.pagination.paginate）。"""
    page, page_size = normalize_page(page, page_size)
    stmt = select(Score)
    # 排除退学学生
    stmt = stmt.where(Score.student_id.in_(active_student_id_query(db)))
    # 教师只能查看自己负责班级的学生成绩
    stmt, denied = apply_teacher_student_filter(db, user, stmt, Score)
    if denied:
        return {"items": [], "total": 0}
    if class_id:
        stmt, denied = apply_student_class_filter(db, user, stmt, class_id, Score)
        if denied:
            return {"items": [], "total": 0}
    if student_id:
        if not is_any_admin(user) and not is_student_in_teacher_classes(db, user.id, student_id):
            return {"items": [], "total": 0}
        stmt = stmt.where(Score.student_id == student_id)
    if subject:
        stmt = stmt.where(Score.subject == subject)
    rows, total = paginate(db, stmt.order_by(order_direction(Score.id, order)), page, page_size)
    items = serialize_list_with_students(db, rows)
    return {"items": items, "total": total}


def _latest_exam_name(db: Session, class_student_ids, subject: str) -> str | None:
    """班级内**最近一次**出现过的考试名（可按科目限定）；没有则返回 None。

    用于给「未指定考试」的班级排名选一把统一的尺子（见 `score_analysis`）。
    """
    q = db.query(Score.exam_name).filter(
        Score.student_id.in_(active_student_id_query(db)),
        Score.student_id.in_(class_student_ids),
        Score.exam_name.isnot(None),
    )
    if subject:
        q = q.filter(Score.subject == subject)
    return q.order_by(Score.created_at.desc()).limit(1).scalar()


def score_analysis(
    db: Session,
    user,
    class_id: int | None = None,
    student_id: int | None = None,
    subject: str = "",
    exam_name: str = "",
) -> dict:
    """成绩分析：班级排名 + 学生成绩趋势 + 可选科目/考试维度。"""
    resp: dict = {"subjects": [], "exams": []}

    base_q = db.query(Score).filter(Score.student_id.in_(active_student_id_query(db)))
    base_q, denied = apply_teacher_student_filter(db, user, base_q, Score)
    if denied:
        return resp

    if class_id:
        base_q, denied = apply_student_class_filter(db, user, base_q, class_id, Score)
        if denied:
            return resp

    subjects = sorted({s for (s,) in base_q.with_entities(Score.subject).all()})
    exams = sorted({e for (e,) in base_q.with_entities(Score.exam_name).filter(Score.exam_name.isnot(None)).all()})
    resp["subjects"] = subjects
    resp["exams"] = exams

    if class_id:
        rank_q = db.query(Score).filter(
            Score.student_id.in_(active_student_id_query(db)),
            Score.student_id.in_(
                db.query(Student.id).filter(Student.class_id == class_id)
            ),
        )
        if subject:
            rank_q = rank_q.filter(Score.subject == subject)
        # ⚠️ 排名必须用**同一把尺子**：若未指定考试就把学生近 90 天所有科目、所有考试的
        # 分数混在一起取平均，各生的科目数与考试次数不同 ⇒ 排名不可比（还会被「最近考得
        # 多的科目」系统性拉偏）。因此缺省收敛到该班级**最近一次考试**；连考试名都没有时
        # 退化为不产出排名，而不是给出一份误导性榜单。真实口径经 `ranking_basis` 回传前端。
        class_student_ids = db.query(Student.id).filter(Student.class_id == class_id)
        used_exam = exam_name or _latest_exam_name(db, class_student_ids, subject)
        rows = rank_q.filter(Score.exam_name == used_exam).all() if used_exam else []
        rank_map: dict = {}
        for r in rows:
            rank_map.setdefault(r.student_id, []).append(r)
        students = db.query(Student).filter(Student.id.in_(list(rank_map.keys()))).all()
        student_map = {s.id: s for s in students}
        ranking = []
        for sid, scores in rank_map.items():
            s = student_map.get(sid)
            if not s:
                continue
            vals = [x.score for x in scores]
            avg = round(sum(vals) / len(vals), 1)
            ranking.append({
                "student_id": sid,
                "name": s.name,
                "student_no": s.student_no,
                "score": avg,
                "count": len(vals),
            })
        ranking.sort(key=lambda x: x["score"], reverse=True)
        for i, item in enumerate(ranking):
            item["rank"] = i + 1
        resp["ranking"] = ranking
        resp["ranking_total"] = len(ranking)
        # 排名口径回传（前端可提示「基于 2026 春季期末考试」），避免「跨科混排」的误读
        resp["ranking_basis"] = {"subject": subject or None, "exam": used_exam or None}

    if student_id:
        if not is_any_admin(user) and not is_student_in_teacher_classes(db, user.id, student_id):
            raise HTTPException(status_code=403, detail="无权查看该学生成绩")
        sc_rows = (
            db.query(Score)
            .filter(Score.student_id == student_id)
            .order_by(Score.created_at)
            .all()
        )
        stu = db.get(Student, student_id)
        class_ids = [stu.class_id] if (stu and stu.class_id) else []
        class_avg_by_exam: dict = {}
        if class_ids:
            class_scores = (
                db.query(Score)
                .filter(Score.student_id.in_(active_student_id_query(db)))
                .filter(
                    Score.student_id.in_(
                        db.query(Student.id).filter(Student.class_id.in_(class_ids))
                    )
                )
                .all()
            )
            exam_group: dict = {}
            for r in class_scores:
                key = (r.subject, r.exam_name or "")
                exam_group.setdefault(key, []).append(r.score)
            for key, vals in exam_group.items():
                class_avg_by_exam[key] = round(sum(vals) / len(vals), 1)

        trend = []
        for r in sc_rows:
            key = (r.subject, r.exam_name or "")
            trend.append({
                "subject": r.subject,
                "score": r.score,
                "exam": r.exam_name or "",
                "date": str(r.created_at)[:10],
                "class_avg": class_avg_by_exam.get(key),
            })
        resp["trend"] = trend

        by_subject: dict = {}
        for r in sc_rows:
            by_subject.setdefault(r.subject, []).append({
                "score": r.score,
                "exam": r.exam_name or "",
                "date": str(r.created_at)[:10],
                "class_avg": class_avg_by_exam.get((r.subject, r.exam_name or "")),
            })
        resp["by_subject"] = by_subject

    return resp


def create_score(db: Session, user, payload: ScoreCreate) -> dict:
    """新增成绩。"""
    # 复用返回的 Student 以继承其 school_id（父资源租户归属）
    student = ensure_student_visible(db, user, payload.student_id, detail_403="无权为该学生创建成绩")
    s = Score(
        student_id=payload.student_id,
        # 显式继承学生档案的租户归属：超管（school_id=None）上下文下 before_flush 不回填，
        # 落 NULL 会导致该行对所有租户都不可见。
        school_id=student.school_id,
        subject=payload.subject,
        score=payload.score,
        exam_name=payload.exam_name,
    )
    db.add(s)
    audit(db, user, "create_score", target=f"新增成绩-{student_name(db, s.student_id)}", student_id=s.student_id, detail=f"科目：{s.subject}；分数：{s.score}；考试：{s.exam_name or '日常测验'}")
    db.commit()
    db.refresh(s)
    # FA-13：ScoreOut.created_at 已是原生 datetime，交给 jsonable_encoder 输出 ISO 串。
    return attach_student(db, to_dict(s), s.student_id)


def update_score(db: Session, user, score_id: int, payload: ScoreUpdate) -> dict:
    """更新成绩。"""
    s = db.get(Score, score_id)
    if not s:
        raise HTTPException(status_code=404, detail="记录不存在")
    ensure_student_visible(db, user, s.student_id, detail_403="无权修改该成绩")
    data = payload.model_dump(exclude_unset=True)
    for f in ("student_id", "subject", "score", "exam_name"):
        if f in data and data[f] is not None:
            new_student = None
            if f == "student_id" and not is_any_admin(user):
                if not is_student_in_teacher_classes(db, user.id, data[f]):
                    raise HTTPException(status_code=403, detail="无权将成绩转移到该学生")
            if f == "student_id" and data[f] != s.student_id:
                new_student = ensure_student_operable(db, data[f])
            setattr(s, f, data[f])
            # 成绩转移到另一学生时，租户归属必须随新学生走，否则跨校转移后
            # 该成绩仍挂在原校（或落 NULL）下，目标校看不到、原校看到脏数据。
            if new_student is not None:
                s.school_id = new_student.school_id
    audit(db, user, "update_score", target=f"成绩#{score_id}-{student_name(db, s.student_id)}", student_id=s.student_id)
    db.commit()
    db.refresh(s)
    # FA-13：同上，ScoreOut 已改原生类型。
    return attach_student(db, to_dict(s), s.student_id)


def delete_score(db: Session, user, score_id: int) -> dict:
    """删除成绩。"""
    s = db.get(Score, score_id)
    if not s:
        raise HTTPException(status_code=404, detail="记录不存在")
    ensure_student_visible(db, user, s.student_id, detail_403="无权删除该成绩")
    db.delete(s)
    audit(db, user, "delete_score", target=f"成绩#{score_id}-{student_name(db, s.student_id)}", student_id=s.student_id)
    db.commit()
    return {"ok": True}


def _empty_score_export() -> StreamingResponse:
    """无权限/无数据时返回空的成绩导出文件（与正常导出同构）。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "成绩单"
    safe_append(ws, ["学号", "姓名", "科目", "成绩", "考试名称"])
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=scores.xlsx"},
    )


def export_scores(db: Session, user, student_id: int | None = None, class_id: int | None = None) -> StreamingResponse:
    """导出成绩为 Excel。"""
    q = db.query(Score)
    q = q.filter(Score.student_id.in_(active_student_id_query(db)))
    q, denied = apply_teacher_student_filter(db, user, q, Score)
    if denied:
        return _empty_score_export()
    if class_id:
        q, denied = apply_student_class_filter(db, user, q, class_id, Score)
        if denied:
            return _empty_score_export()
    if student_id:
        if not is_any_admin(user) and not is_student_in_teacher_classes(db, user.id, student_id):
            return _empty_score_export()
        q = q.filter(Score.student_id == student_id)
    rows = q.order_by(Score.student_id).all()
    stu_map = batch_student_map(db, [s.student_id for s in rows])
    wb = Workbook()
    ws = wb.active
    ws.title = "成绩单"
    # safe_append 而非 ws.append：学号/姓名来自学生自助注册，首字符 `=` 会被 openpyxl
    # 当成公式写出（SEC2-01 / CWE-1236）。成绩列是数字，保持数值类型不动。
    safe_append(ws, ["学号", "姓名", "科目", "成绩", "考试名称"])
    for s in rows:
        stu = stu_map.get(s.student_id)
        safe_append(
            ws,
            [
                stu["no"] if stu else "",
                stu["name"] if stu else "",
                s.subject,
                s.score,
                s.exam_name or "",
            ],
        )
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=scores.xlsx"},
    )


def _validate_score_row(row_data: dict, row_num: int) -> list[str]:
    """校验成绩导入行数据，返回错误列表。"""
    errors = []
    if not row_data.get("student_no", "").strip():
        errors.append(f"第{row_num}行：学号不能为空")
    if not row_data.get("subject", "").strip():
        errors.append(f"第{row_num}行：科目不能为空")
    try:
        float(row_data.get("score", 0))
    except (ValueError, TypeError):
        errors.append(f"第{row_num}行：成绩必须是数字")
    return errors


def download_score_template() -> StreamingResponse:
    """下载成绩导入模板。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "成绩导入模板"
    # 走 safe_append（SEC2-01 约定对齐：模板行虽是纯字面量，统一走唯一出口）
    safe_append(ws, ["学号", "姓名", "科目", "成绩", "考试名称"])
    safe_append(ws, ["2024001", "张三", "语文", "85", "期中考试"])
    for col, w in enumerate([12, 10, 10, 8, 14], 1):
        ws.column_dimensions[ws.cell(1, col).column_letter].width = w
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": "attachment; filename=score_template.xlsx"})


def import_scores(db: Session, user, file) -> dict:
    """批量导入成绩数据。

    文件解析、行级事务、审计与导入历史由 :func:`run_import` 统一处理；
    这里只提供「解析 + 业务校验 + 写入」的单行逻辑。
    """
    if not is_any_admin(user):
        teacher_class_ids = get_teacher_class_ids(db, user.id)
        teacher_student_nos = set()
        if teacher_class_ids:
            for s in db.query(Student).filter(Student.class_id.in_(teacher_class_ids)).all():
                teacher_student_nos.add(s.student_no)
    else:
        teacher_student_nos = None

    student_map = {s.student_no: s for s in db.query(Student).all()}

    # 从首个成功导入的行捕获租户锚（学生档案 school_id），供导入历史继承
    first_school: list[int | None] = [None]

    def handle_row(session: Session, row: tuple, row_num: int) -> tuple[int, list[str]]:
        data = {
            "student_no": str(row[0] or "").strip(),
            "name": str(row[1] or "").strip(),
            "subject": str(row[2] or "").strip(),
            "score": row[3],
            "exam_name": str(row[4] or "").strip(),
        }

        errors = _validate_score_row(data, row_num)
        if errors:
            return ROW_FAIL, errors

        student = student_map.get(data["student_no"])
        if not student:
            return ROW_FAIL, [f"第{row_num}行：学号 {data['student_no']} 不存在"]

        if student.is_dropped_out:
            return ROW_FAIL, [f"第{row_num}行：学生「{data['name']}」已退学，无法导入成绩"]

        if student.class_id:
            cls = session.get(Classroom, student.class_id)
            if cls and cls.is_graduated:
                return ROW_FAIL, [f"第{row_num}行：学生「{data['name']}」所在班级已毕业，无法导入成绩"]

        if teacher_student_nos is not None and data["student_no"] not in teacher_student_nos:
            return ROW_FAIL, [f"第{row_num}行：教师只能导入自己班级学生「{data['name']}」的成绩"]

        session.add(Score(
            student_id=student.id,
            # 同上：显式继承学生档案租户，避免超管上下文下 school_id 落 NULL
            school_id=student.school_id,
            subject=data["subject"],
            score=float(data["score"]),
            exam_name=data["exam_name"],
        ))
        if first_school[0] is None:
            first_school[0] = student.school_id
        return ROW_OK, []

    return run_import(
        db,
        user,
        file,
        import_type="score",
        audit_action="import_scores",
        handle_row=handle_row,
        resolve_school_id=lambda: first_school[0],
    )
