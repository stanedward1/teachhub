"""班级日志域业务服务层。

承载「工作日志 / 班级计划 / 教师计划 / 课程表 / 班级活动 / 师生谈心 / 返校记录 /
学生表现 / 学生评语」的业务逻辑与数据访问。router 仅做路由声明、依赖注入、参数解析
与结果返回。

分层与性能约定：
- 每个服务函数首参为 ``db: Session``，可抛 ``HTTPException`` 以保持与原实现完全一致的
  错误语义（状态码 + 中文文案）；本模块不 import router，避免循环依赖。
- 列表分页统一走 ``app.pagination.paginate``（窗口函数单查询），消除原 ``q.count()``
  二次往返；租户隔离由 ORM 事件自动叠加。
"""
import json

from fastapi import HTTPException
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.audit import (
    attach_student,
    serialize_list_with_students,
    audit,
    student_name,
    active_student_id_query,
    active_classroom_id_query,
)
from app.constants import EXCELLENT_LINE, GOOD_LINE
from app.models import (
    Activity,
    Leave,
    Performance,
    ReturnRecord,
    Schedule,
    Score,
    Student,
    StudentComment,
    Talk,
    User,
    WorkLog,
)
from app.pagination import paginate
from app.permissions import (
    is_any_admin,
    get_teacher_class_ids,
    is_student_in_teacher_classes,
    apply_student_class_filter,
    apply_teacher_student_filter,
    ensure_student_visible,
    ensure_class_operable,
    ensure_class_owner_or_admin,
    resolve_school_id_or_400,
)
from app.utils import (
    clamp_points,
    normalize_page,
    order_direction,
    parse_date_or_400,
    to_dict,
)


# ---------------- 内部辅助 ----------------
def _filter_student_stmt(db: Session, model, user: User):
    """教师只能查询自己班级学生的记录；管理员查询全部。均排除退学学生。

    🔴 返回 **``select()`` 而不是 ``Query``**（SMP-53②，2026-11-04）：本函数的 4 个列表
    调用点都要把语句交给 ``paginate``，而它只接受 ``select()``。旧写法是
    ``q.order_by(...).statement`` —— 能跑，但把「Query→Select」的绕行留在业务层，
    后来者照抄就会在 ``homework_service`` 那样直接传 ``Query``（RBT-68）。
    """
    stmt = select(model).where(model.student_id.in_(active_student_id_query(db)))
    # 教师班级过滤（复用统一权限过滤逻辑；该函数对 Select / Query 都成立）
    stmt, _ = apply_teacher_student_filter(db, user, stmt, model)
    return stmt


def _check_student_permission(db: Session, user: User, student_id: int) -> Student:
    """教师只能操作自己班级学生的记录；退学/毕业学生不可操作（教师与管理员均受限）。

    返回对应的 ``Student`` 实例，供调用方复用其字段（如 ``school_id``）。
    薄委托：语义统一收口至 ``app.permissions.ensure_student_visible``，
    保留本函数以免改动 10 处既有调用点。
    """
    return ensure_student_visible(db, user, student_id)


def _check_class_permission(db: Session, user: User, class_id: int):
    """教师只能操作自己负责班级的数据。

    薄委托：判据 + 403 收口至 ``app.permissions.ensure_class_owner_or_admin``，
    保留本函数以免改动既有调用点；文案保持历史口径。
    """
    ensure_class_owner_or_admin(db, user, class_id, detail="无权操作该班级的数据")


def _serialize_activity(x) -> dict:
    """把 Activity 转为对外字典，filepath 统一输出为字符串列表（兼容旧单值字符串）。"""
    d = to_dict(x)
    d["filepath"] = _parse_filepath(d.get("filepath"))
    return d


def _parse_filepath(value) -> list[str]:
    """把存储的 filepath 解析为列表。兼容旧数据（普通字符串单图）与新的 JSON 数组。"""
    if not value:
        return []
    if isinstance(value, list):
        return [v for v in value if v]
    # 已是 JSON 数组字符串
    try:
        parsed = json.loads(value)
        if isinstance(parsed, list):
            return [v for v in parsed if isinstance(v, str) and v]
    except (json.JSONDecodeError, TypeError):
        pass
    # 旧数据：单个普通路径字符串
    return [value]


def _encode_filepath(value) -> str | None:
    """把前端传入的 filepath（字符串或列表）编码为存储格式（JSON 数组字符串）。"""
    if not value:
        return None
    paths = value if isinstance(value, list) else [value]
    paths = [p for p in paths if isinstance(p, str) and p]
    if not paths:
        return None
    return json.dumps(paths, ensure_ascii=False)


def _serialize_talk(d: dict) -> dict:
    """把谈心记录字典里的 images 字段统一解析为字符串列表。"""
    d["images"] = _parse_filepath(d.get("images"))
    return d


# ---------------- 工作日志 ----------------
def list_work_logs(db: Session, page: int, page_size: int, user: User, order: str = "") -> dict:
    page, page_size = normalize_page(page, page_size)
    stmt = select(WorkLog)
    # 教师只看自己的日志；管理员看全部
    if not is_any_admin(user):
        stmt = stmt.where(WorkLog.teacher_id == user.id)
    # order=asc 才是「最早在前」；不传/非法值仍按 id 降序（与改造前一致）
    stmt = stmt.order_by(order_direction(WorkLog.id, order))
    rows, total = paginate(db, stmt, page, page_size)
    return {"items": [to_dict(x) for x in rows], "total": total}


def create_work_log(db: Session, user: User, payload) -> dict:
    x = WorkLog(
        teacher_id=user.id,
        # 显式写归属学校：WorkLog 无父资源可继承。平台超管必须显式选校（否则 400），
        # 教师/校管取自身 school_id 并忽略入参（防跨校写入）。
        school_id=resolve_school_id_or_400(db, user, payload.school_id),
        date=parse_date_or_400(payload.date),
        content=payload.content,
    )
    db.add(x)
    audit(db, user, "create_work_log", target=f"新增工作日志")
    db.commit()
    db.refresh(x)
    return to_dict(x)


def update_work_log(db: Session, log_id: int, payload: dict, user: User) -> dict:
    x = db.get(WorkLog, log_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    if not is_any_admin(user) and x.teacher_id != user.id:
        raise HTTPException(status_code=403, detail="无权操作他人的日志")
    if payload.get("date") is not None:
        x.date = parse_date_or_400(payload["date"])
    if payload.get("content") is not None:
        x.content = payload["content"]
    audit(db, user, "update_work_log", target=f"日志#{log_id}")
    db.commit()
    db.refresh(x)
    return to_dict(x)


def delete_work_log(db: Session, log_id: int, user: User) -> dict:
    x = db.get(WorkLog, log_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    if not is_any_admin(user) and x.teacher_id != user.id:
        raise HTTPException(status_code=403, detail="无权操作他人的日志")
    db.delete(x)
    audit(db, user, "delete_work_log", target=f"日志#{log_id}")
    db.commit()
    return {"ok": True}


# ---------------- 班级计划 / 教师计划 ----------------
def list_plans(db: Session, model, page: int, page_size: int, plan_type: str, user: User) -> dict:
    page, page_size = normalize_page(page, page_size)
    stmt = select(model)
    # 教师只看自己的计划；管理员看全部
    if not is_any_admin(user):
        stmt = stmt.where(model.teacher_id == user.id)
    if plan_type:
        stmt = stmt.where(model.plan_type == plan_type)
    stmt = stmt.order_by(model.id.desc())
    rows, total = paginate(db, stmt, page, page_size)
    return {"items": [to_dict(x) for x in rows], "total": total}


def create_plan(db: Session, model, user: User, payload: dict) -> dict:
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="标题不能为空")
    x = model(
        teacher_id=user.id,
        # 同 create_work_log：计划无父资源，平台超管必须显式选校，其余取 user.school_id。
        school_id=resolve_school_id_or_400(db, user, payload.get("school_id")),
        title=title,
        plan_type=payload.get("plan_type", "计划"),
        content=payload.get("content", ""),
    )
    db.add(x)
    audit(db, user, "create_plan", target=f"新增计划-{title}")
    db.commit()
    db.refresh(x)
    return to_dict(x)


def update_plan(db: Session, model, item_id: int, payload: dict, user: User) -> dict:
    x = db.get(model, item_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    if not is_any_admin(user) and x.teacher_id != user.id:
        raise HTTPException(status_code=403, detail="无权操作他人的计划")
    for f in ("title", "plan_type", "content"):
        if f in payload and payload[f] is not None:
            setattr(x, f, payload[f])
    audit(db, user, "update_plan", target=f"计划#{item_id}")
    db.commit()
    db.refresh(x)
    return to_dict(x)


def delete_plan(db: Session, model, item_id: int, user: User) -> dict:
    x = db.get(model, item_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    if not is_any_admin(user) and x.teacher_id != user.id:
        raise HTTPException(status_code=403, detail="无权操作他人的计划")
    db.delete(x)
    audit(db, user, "delete_plan", target=f"计划#{item_id}")
    db.commit()
    return {"ok": True}


# ---------------- 课程表 ----------------
def list_schedules(db: Session, class_id: int | None, user: User) -> dict:
    q = db.query(Schedule)
    # 排除毕业班级的课程表
    q = q.filter(Schedule.class_id.in_(active_classroom_id_query(db)))
    # 教师只能查看自己负责班级的课程表
    if not is_any_admin(user):
        class_ids = get_teacher_class_ids(db, user.id)
        if class_ids:
            q = q.filter(Schedule.class_id.in_(class_ids))
        else:
            return {"items": [], "total": 0}
    if class_id:
        # 教师只能查看自己负责班级的课程表
        if not is_any_admin(user):
            _check_class_permission(db, user, class_id)
        q = q.filter(Schedule.class_id == class_id)
    rows = q.order_by(Schedule.day_of_week, Schedule.period).all()
    return {"items": [to_dict(x) for x in rows], "total": len(rows)}


def create_schedule(db: Session, payload: dict, user: User) -> dict:
    if not payload.get("class_id"):
        raise HTTPException(status_code=400, detail="请选择班级")
    # 毕业限制（复用返回的 Classroom 以继承其 school_id）
    classroom = ensure_class_operable(db, payload["class_id"])
    # 教师只能为自己负责的班级排课
    _check_class_permission(db, user, payload["class_id"])
    day_of_week = payload.get("day_of_week", 1)
    period = payload.get("period", 1)
    if not isinstance(day_of_week, int) or not (1 <= day_of_week <= 7):
        raise HTTPException(status_code=400, detail="星期应为 1-7")
    if not isinstance(period, int) or not (1 <= period <= 12):
        raise HTTPException(status_code=400, detail="节次应为 1-12")
    x = Schedule(
        class_id=payload["class_id"],
        # 显式继承父资源（班级）的租户归属：超管（school_id=None）上下文下
        # before_flush 不会回填，落 NULL 会导致该行对所有租户都不可见。
        school_id=classroom.school_id,
        day_of_week=day_of_week,
        period=period,
        subject=payload.get("subject"),
        teacher_name=payload.get("teacher_name"),
    )
    db.add(x)
    audit(db, user, "create_schedule", target=f"新增课表")
    db.commit()
    db.refresh(x)
    return to_dict(x)


def update_schedule(db: Session, schedule_id: int, payload: dict, user: User) -> dict:
    """修改课表（本人负责班级的教师或管理员；不存在 404）。

    设计要点：
    - 权限口径与 ``delete_schedule`` 完全一致（毕业限制 + 班级归属校验）；
    - ``class_id`` **不允许修改**（传了且与现值不同 → 400）：改班级等价于换行归属，
      前端「编辑」场景从不改班级，与其静默忽略，不如让契约显式报错；
    - ``school_id`` **刻意不更新**：``before_flush`` 只对新建行回填，更新已有行时
      乱写归属会把租户隔离写坏；
    - 字段语义为「缺省 = 保持现值」，仅更新请求体里出现的字段。
    """
    x = db.get(Schedule, schedule_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    # 毕业限制
    ensure_class_operable(db, x.class_id)
    # 教师只能修改自己负责班级的课程（与 delete_schedule 同口径）
    _check_class_permission(db, user, x.class_id)

    # class_id 不允许修改
    new_class_id = payload.get("class_id")
    if new_class_id is not None and new_class_id != x.class_id:
        raise HTTPException(status_code=400, detail="不允许修改班级")

    # 先整体校验再落字段，避免「半途失败留下部分修改」
    if payload.get("day_of_week") is not None:
        day_of_week = payload["day_of_week"]
        if not isinstance(day_of_week, int) or not (1 <= day_of_week <= 7):
            raise HTTPException(status_code=400, detail="星期应为 1-7")
    if payload.get("period") is not None:
        period = payload["period"]
        if not isinstance(period, int) or not (1 <= period <= 12):
            raise HTTPException(status_code=400, detail="节次应为 1-12")

    if payload.get("day_of_week") is not None:
        x.day_of_week = payload["day_of_week"]
    if payload.get("period") is not None:
        x.period = payload["period"]
    for f in ("subject", "teacher_name"):
        if f in payload:
            setattr(x, f, payload[f])

    audit(db, user, "update_schedule", target=f"课表#{schedule_id}")
    db.commit()
    db.refresh(x)
    return to_dict(x)


def delete_schedule(db: Session, schedule_id: int, user: User) -> dict:
    x = db.get(Schedule, schedule_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    # 毕业限制
    ensure_class_operable(db, x.class_id)
    # 教师只能删除自己负责班级的课程
    _check_class_permission(db, user, x.class_id)
    db.delete(x)
    audit(db, user, "delete_schedule", target=f"课表#{schedule_id}")
    db.commit()
    return {"ok": True}


# ---------------- 班级活动 ----------------
def list_activities(db: Session, page: int, page_size: int, user: User, order: str = "") -> dict:
    page, page_size = normalize_page(page, page_size)
    stmt = select(Activity)
    # 排除毕业班级的活动
    stmt = stmt.where(Activity.class_id.in_(active_classroom_id_query(db)))
    # 教师只能查看自己负责班级的活动
    if not is_any_admin(user):
        class_ids = get_teacher_class_ids(db, user.id)
        if class_ids:
            stmt = stmt.where(Activity.class_id.in_(class_ids))
        else:
            return {"items": [], "total": 0}
    stmt = stmt.order_by(order_direction(Activity.id, order))
    rows, total = paginate(db, stmt, page, page_size)
    return {"items": [_serialize_activity(x) for x in rows], "total": total}


def create_activity(db: Session, payload: dict, user: User) -> dict:
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="活动标题不能为空")
    # 班级必填：activities.class_id 为 NOT NULL，缺省时原会触发 IntegrityError
    # 被统一转成 409（语义错误），这里提前校验为 400。
    class_id = payload.get("class_id")
    if not class_id:
        raise HTTPException(status_code=400, detail="请选择班级")
    # 毕业限制（复用返回的 Classroom 以继承其 school_id）
    classroom = ensure_class_operable(db, class_id)
    # 教师只能为自己负责的班级创建活动
    _check_class_permission(db, user, class_id)
    x = Activity(
        class_id=class_id,
        # 显式继承父资源（班级）的租户归属，避免超管上下文下 school_id 落 NULL
        school_id=classroom.school_id,
        title=title,
        content=payload.get("content", ""),
        filepath=_encode_filepath(payload.get("filepath")),
    )
    db.add(x)
    audit(db, user, "create_activity", target=f"新增活动")
    db.commit()
    db.refresh(x)
    return _serialize_activity(x)


def delete_activity(db: Session, activity_id: int, user: User) -> dict:
    x = db.get(Activity, activity_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    # 毕业限制
    if x.class_id:
        ensure_class_operable(db, x.class_id)
    # 教师只能删除自己负责班级的活动
    if x.class_id:
        _check_class_permission(db, user, x.class_id)
    db.delete(x)
    audit(db, user, "delete_activity", target=f"活动#{activity_id}")
    db.commit()
    return {"ok": True}


# ---------------- 师生谈心 ----------------
def list_talks(
    db: Session,
    page: int,
    page_size: int,
    student_id: int | None,
    class_id: int | None,
    user: User,
    order: str = "",
) -> dict:
    page, page_size = normalize_page(page, page_size)
    stmt = _filter_student_stmt(db, Talk, user)
    if class_id:
        stmt, denied = apply_student_class_filter(db, user, stmt, class_id, Talk)
        if denied:
            return {"items": [], "total": 0}
    if student_id:
        # 教师只能查看自己班级学生的谈心
        if not is_any_admin(user) and not is_student_in_teacher_classes(db, user.id, student_id):
            return {"items": [], "total": 0}
        stmt = stmt.where(Talk.student_id == student_id)
    rows, total = paginate(db, stmt.order_by(order_direction(Talk.id, order)), page, page_size)
    return {
        "items": [_serialize_talk(x) for x in serialize_list_with_students(db, rows)],
        "total": total,
    }


def create_talk(db: Session, payload, user: User) -> dict:
    # 教师只能与自己班级学生谈心（复用返回的 Student 以继承其 school_id）
    student = _check_student_permission(db, user, payload.student_id)
    x = Talk(
        student_id=payload.student_id,
        # 显式继承父资源（学生档案）的租户归属，避免超管上下文下 school_id 落 NULL
        school_id=student.school_id,
        teacher_id=user.id,
        content=payload.content,
        images=_encode_filepath(payload.images),
    )
    db.add(x)
    audit(db, user, "create_talk", target=f"新增谈心-{student_name(db, x.student_id)}", student_id=x.student_id, detail=f"内容：{(x.content or '')[:50]}")
    db.commit()
    db.refresh(x)
    return _serialize_talk(attach_student(db, to_dict(x), x.student_id))


def delete_talk(db: Session, talk_id: int, user: User) -> dict:
    x = db.get(Talk, talk_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    # 教师只能删除自己班级学生的谈心记录
    _check_student_permission(db, user, x.student_id)
    db.delete(x)
    audit(db, user, "delete_talk", target=f"谈心#{talk_id}-{student_name(db, x.student_id)}", student_id=x.student_id)
    db.commit()
    return {"ok": True}


# ---------------- 返校记录 ----------------
def list_return_records(
    db: Session,
    page: int,
    page_size: int,
    student_id: int | None,
    class_id: int | None,
    user: User,
    order: str = "",
) -> dict:
    page, page_size = normalize_page(page, page_size)
    stmt = _filter_student_stmt(db, ReturnRecord, user)
    if class_id:
        stmt, denied = apply_student_class_filter(db, user, stmt, class_id, ReturnRecord)
        if denied:
            return {"items": [], "total": 0}
    if student_id:
        # 教师只能查看自己班级学生的返校记录
        if not is_any_admin(user) and not is_student_in_teacher_classes(db, user.id, student_id):
            return {"items": [], "total": 0}
        stmt = stmt.where(ReturnRecord.student_id == student_id)
    rows, total = paginate(
        db, stmt.order_by(order_direction(ReturnRecord.id, order)), page, page_size
    )
    return {"items": serialize_list_with_students(db, rows), "total": total}


def create_return_record(db: Session, payload, user: User) -> dict:
    # 教师只能为自己班级学生登记返校（复用返回的 Student 以继承其 school_id）
    student = _check_student_permission(db, user, payload.student_id)
    x = ReturnRecord(
        student_id=payload.student_id,
        # 显式继承父资源（学生档案）的租户归属，避免超管上下文下 school_id 落 NULL
        school_id=student.school_id,
        return_date=parse_date_or_400(payload.return_date),
        reason=payload.reason,
        note=payload.note,
    )
    db.add(x)
    audit(db, user, "create_return_record", target=f"新增返校-{student_name(db, x.student_id)}", student_id=x.student_id, detail=f"返校日期：{x.return_date or ''}；事由：{(x.reason or '')[:50]}")
    db.commit()
    db.refresh(x)
    # FA-13：ReturnRecordOut.return_date / created_at 已是原生 date / datetime，
    # 由 FastAPI jsonable_encoder 输出 ISO 串（与本端点列表接口同一条路径），
    # 不再需要 stringify_dates 中间层。
    return attach_student(db, to_dict(x), x.student_id)


def delete_return_record(db: Session, record_id: int, user: User) -> dict:
    x = db.get(ReturnRecord, record_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    # 教师只能删除自己班级学生的返校记录
    _check_student_permission(db, user, x.student_id)
    db.delete(x)
    audit(db, user, "delete_return_record", target=f"返校#{record_id}-{student_name(db, x.student_id)}", student_id=x.student_id)
    db.commit()
    return {"ok": True}


# ---------------- 学生表现 ----------------
def list_performances(
    db: Session,
    page: int,
    page_size: int,
    student_id: int | None,
    class_id: int | None,
    ptype: str,
    user: User,
    order: str = "",
) -> dict:
    page, page_size = normalize_page(page, page_size)
    stmt = _filter_student_stmt(db, Performance, user)
    if class_id:
        stmt, denied = apply_student_class_filter(db, user, stmt, class_id, Performance)
        if denied:
            return {"items": [], "total": 0}
    if student_id:
        # 教师只能查看自己班级学生的表现
        if not is_any_admin(user) and not is_student_in_teacher_classes(db, user.id, student_id):
            return {"items": [], "total": 0}
        stmt = stmt.where(Performance.student_id == student_id)
    if ptype:
        stmt = stmt.where(Performance.ptype == ptype)
    rows, total = paginate(
        db, stmt.order_by(order_direction(Performance.id, order)), page, page_size
    )
    return {"items": serialize_list_with_students(db, rows), "total": total}


# 空汇总（筛选越权 / 无可见班级时返回），键与 summarize_performances 保持一致
_EMPTY_POINT_SUMMARY = {
    "delta": 0,
    "positive": 0,
    "negative": 0,
    "count": 0,
    "student_count": 0,
}


def summarize_performances(
    db: Session,
    student_id: int | None,
    class_id: int | None,
    ptype: str,
    user: User,
) -> dict:
    """按当前筛选条件汇总积分（净变动 / 累计加分 / 累计扣分 / 记录数 / 涉及学生数）。

    这是「学生表现」页顶部积分汇总条的取数口，用于让教师一眼看到筛选范围内的积分状况，
    补上「积分看不到合计」的缺口。

    **权限与筛选口径完全复用 `list_performances` 的同一条链路**
    （`_filter_student_stmt` + `apply_student_class_filter` + 教师班级校验），
    保证「列表看到的记录」与「汇总统计的记录」永远是同一批 ——
    否则会出现列表 12 条、汇总按 20 条算的口径错位。

    ⚠️ **聚合查询仍显式叠加租户过滤（防御纵深）**：SQLAlchemy 2.0.35 实测
    `do_orm_execute` + `with_loader_criteria` 对**所有 SELECT 形态都会注入**——包括被
    `with_entities(func.sum(...))` 改写的纯聚合（生成的 SQL 里带 school_id）、
    `group_by` 与子查询。此处的显式 `school_id` 过滤并非「ORM 查不到才补」，
    而是：① 防御纵深（不依赖事件注入的隐式行为）；② 顺带拦住
    「越权传入他校 student_id / class_id」（ORM 注入只管行级 school_id，
    管不了跨班引用参数）。`admin_service.dashboard()` 的 `_tenant_count`
    手工过滤同理。

    口径说明：返回的是**变动口径**（`delta = Σpoints`），与画像页
    `point_summary.total = BASE_POINTS(100) + delta` 的**总分口径**不同 ——
    本接口跨多个学生聚合，叠加每人 100 的基数会产生无意义数值，
    因此字段刻意命名为 `delta` 而非 `total`，避免与画像口径混淆。
    """
    stmt = _filter_student_stmt(db, Performance, user)
    # 显式租户过滤（见 docstring 的 ⚠️）
    if user.school_id is not None:
        stmt = stmt.where(Performance.school_id == user.school_id)
    if class_id:
        stmt, denied = apply_student_class_filter(db, user, stmt, class_id, Performance)
        if denied:
            return dict(_EMPTY_POINT_SUMMARY)
    if student_id:
        # 教师只能查看自己班级学生的表现
        if not is_any_admin(user) and not is_student_in_teacher_classes(db, user.id, student_id):
            return dict(_EMPTY_POINT_SUMMARY)
        stmt = stmt.where(Performance.student_id == student_id)
    if ptype:
        stmt = stmt.where(Performance.ptype == ptype)

    # `with_only_columns` 保留原 FROM 与全部 where（等同 Query.with_entities），
    # 聚合结果仍是一次往返、一条 SQL
    row = db.execute(
        stmt.with_only_columns(
            func.coalesce(func.sum(Performance.points), 0),
            func.coalesce(func.sum(case((Performance.points > 0, Performance.points), else_=0)), 0),
            func.coalesce(func.sum(case((Performance.points < 0, Performance.points), else_=0)), 0),
            func.count(Performance.id),
            func.count(func.distinct(Performance.student_id)),
        )
    ).one()
    delta, positive, negative, count, student_count = row
    return {
        "delta": int(delta or 0),
        "positive": int(positive or 0),
        "negative": int(negative or 0),
        "count": int(count or 0),
        "student_count": int(student_count or 0),
    }


def create_performance(db: Session, payload: dict, user: User) -> dict:
    if not payload.get("student_id"):
        raise HTTPException(status_code=400, detail="请选择学生")
    # 教师只能为自己班级学生登记表现（复用返回的 Student 以继承其 school_id）
    student = _check_student_permission(db, user, payload["student_id"])
    ptype = payload.get("ptype", "积极")
    content = payload.get("content", "")
    # 分值：积极默认加分、消极默认减分，可手动指定
    points = payload.get("points")
    if points is None:
        points = 1 if ptype == "积极" else -1
    # 🔴 越界钳位（RBT-82）：schema 刻意不加 ge/le（要保住「留空按类型默认」的语义），
    # 于是值域收口放在写库前 —— 否则一条 ±21 亿的记录会把班级积分排名永久拉满。
    points = clamp_points(points)

    x = Performance(
        student_id=payload["student_id"],
        # 显式继承父资源（学生档案）的租户归属，避免超管上下文下 school_id 落 NULL
        school_id=student.school_id,
        ptype=ptype,
        points=points,
        content=content,
        image=payload.get("image"),
    )
    db.add(x)
    audit(db, user, "create_performance", target=f"新增表现-{student_name(db, x.student_id)}", student_id=x.student_id, detail=f"类型：{x.ptype}；积分：{x.points}；内容：{(x.content or '')[:50]}")
    db.commit()
    db.refresh(x)
    # FA-13：PerformanceOut.created_at 已是原生 datetime，不再需要 stringify_dates；
    # 这同时消除了「先 commit 成功、再在响应校验时抛错 → 客户端 500 但数据已落库」的路径。
    return attach_student(db, to_dict(x), x.student_id)


def delete_performance(db: Session, performance_id: int, user: User) -> dict:
    x = db.get(Performance, performance_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    # 教师只能删除自己班级学生的表现
    _check_student_permission(db, user, x.student_id)
    db.delete(x)
    audit(db, user, "delete_performance", target=f"表现#{performance_id}-{student_name(db, x.student_id)}", student_id=x.student_id)
    db.commit()
    return {"ok": True}


# ---------------- 学生评语 ----------------
def suggest_student_comment(db: Session, student_id: int, user: User) -> dict:
    """基于学生已有数据（成绩/表现/考勤/积分）生成评语草稿，供教师参考编辑。"""
    # 无封禁校验（与原实现一致）：仅校验存在性与带班可见性
    student = ensure_student_visible(
        db, user, student_id, detail_403="无权为该学生生成评语", check_operable=False
    )

    # 成绩
    scores = db.query(Score).filter(Score.student_id == student_id).all()
    score_avg = round(sum(s.score for s in scores) / len(scores), 1) if scores else None
    subjects = sorted({s.subject for s in scores})

    # 表现 + 积分
    performances = db.query(Performance).filter(Performance.student_id == student_id).all()
    positive = [p for p in performances if p.ptype == "积极"]
    negative = [p for p in performances if p.ptype == "消极"]
    point_delta = sum((p.points or 0) for p in performances)

    # 考勤
    leaves = db.query(Leave).filter(Leave.student_id == student_id).all()

    # 生成评语草稿（分段落，供教师删改）
    parts = []
    parts.append(f"{student.name}同学")

    # 学业段
    if scores:
        parts.append(
            f"本阶段共有 {len(scores)} 次成绩记录，平均分 {score_avg} 分"
            + (f"，涵盖科目：{'、'.join(subjects)}。" if subjects else "。")
        )
        if score_avg is not None:
            # 档位阈值取自 app.constants（与成绩分段同一真源），勿在此写裸数字
            if score_avg >= EXCELLENT_LINE:
                parts.append("学业表现优异，成绩名列前茅，望继续保持。")
            elif score_avg >= GOOD_LINE:
                parts.append("学业基础扎实，仍有提升空间，建议针对薄弱环节加强练习。")
            else:
                parts.append("学业上需加倍努力，建议制定学习计划，夯实基础。")

    # 表现段
    if positive or negative:
        seg = f"在校期间积极表现 {len(positive)} 次、消极表现 {len(negative)} 次"
        if positive:
            seg += f"，如「{positive[0].content}」等"
        parts.append(seg + "。")
        if len(positive) > len(negative):
            parts.append("整体表现积极向上，望继续发扬。")
        elif len(negative) > len(positive):
            parts.append("需注意行为规范，及时纠正不足，期待看到进步。")
        else:
            parts.append("表现总体平稳，望在自我管理上更进一步。")

    # 考勤段
    if leaves:
        parts.append(f"请假 {len(leaves)} 次，需关注作息与健康，保持良好出勤习惯。")
    elif not leaves and (scores or performances):
        parts.append("出勤情况良好，遵守校纪校规。")

    # 积分/总结段
    if point_delta != 0:
        parts.append(f"综合积分较基准 {'+' if point_delta > 0 else ''}{point_delta} 分，希望再接再厉。")

    content = "".join(parts)

    return {
        "student_id": student_id,
        "student_name": student.name,
        "content": content,
        "summary": {
            "score_avg": score_avg,
            "score_count": len(scores),
            "positive": len(positive),
            "negative": len(negative),
            "leave_count": len(leaves),
            "point_delta": point_delta,
        },
    }


def list_student_comments(
    db: Session,
    page: int,
    page_size: int,
    student_id: int | None,
    class_id: int | None,
    user: User,
    order: str = "",
) -> dict:
    page, page_size = normalize_page(page, page_size)
    stmt = _filter_student_stmt(db, StudentComment, user)
    if class_id:
        stmt, denied = apply_student_class_filter(db, user, stmt, class_id, StudentComment)
        if denied:
            return {"items": [], "total": 0}
    if student_id:
        # 教师只能查看自己班级学生的评语
        if not is_any_admin(user) and not is_student_in_teacher_classes(db, user.id, student_id):
            return {"items": [], "total": 0}
        stmt = stmt.where(StudentComment.student_id == student_id)
    rows, total = paginate(
        db, stmt.order_by(order_direction(StudentComment.id, order)), page, page_size
    )
    return {"items": serialize_list_with_students(db, rows), "total": total}


def create_student_comment(db: Session, payload: dict, user: User) -> dict:
    if not payload.get("student_id"):
        raise HTTPException(status_code=400, detail="请选择学生")
    # 教师只能为自己班级学生写评语（复用返回的 Student 以继承其 school_id）
    student = _check_student_permission(db, user, payload["student_id"])
    x = StudentComment(
        student_id=payload["student_id"],
        # 显式继承父资源（学生档案）的租户归属，避免超管上下文下 school_id 落 NULL
        school_id=student.school_id,
        content=payload.get("content", ""),
    )
    db.add(x)
    audit(db, user, "create_student_comment", target=f"新增评语-{student_name(db, x.student_id)}", student_id=x.student_id, detail=f"内容：{(x.content or '')[:80]}")
    db.commit()
    db.refresh(x)
    # FA-13：StudentCommentOut.created_at 已是原生 datetime，无需 stringify_dates 中间层。
    return attach_student(db, to_dict(x), x.student_id)


def update_student_comment(db: Session, comment_id: int, payload: dict, user: User) -> dict:
    x = db.get(StudentComment, comment_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    # 教师只能修改自己班级学生的评语
    _check_student_permission(db, user, x.student_id)
    if payload.get("content") is not None:
        x.content = payload["content"]
    audit(db, user, "update_student_comment", target=f"评语#{comment_id}-{student_name(db, x.student_id)}", student_id=x.student_id)
    db.commit()
    db.refresh(x)
    # FA-13：同上，StudentCommentOut 已改原生类型。
    return attach_student(db, to_dict(x), x.student_id)


def delete_student_comment(db: Session, comment_id: int, user: User) -> dict:
    x = db.get(StudentComment, comment_id)
    if not x:
        raise HTTPException(status_code=404, detail="记录不存在")
    # 教师只能删除自己班级学生的评语
    _check_student_permission(db, user, x.student_id)
    db.delete(x)
    audit(db, user, "delete_student_comment", target=f"评语#{comment_id}-{student_name(db, x.student_id)}", student_id=x.student_id)
    db.commit()
    return {"ok": True}
