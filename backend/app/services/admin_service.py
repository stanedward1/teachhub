"""系统管理业务逻辑（B1 分层：自 routers/admin.py 下沉，仅结构调整，行为完全不变）。

- 函数首参统一为 ``db: Session``，可抛 ``HTTPException`` 以保持与重构前一致的状态码与中文文案。
- 不 import 任何 router 模块。
"""
from datetime import date, datetime, time, timedelta
import logging

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.constants import DEFAULT_PAGE_SIZE
from app.audit import audit, batch_class_map, batch_student_rows
from app.cleanup import delete_avatar_file, purge_student_data, purge_user_data
from app.constants import SCORE_BANDS, segment_index
from app.permissions import (
    ensure_same_school,
    get_head_class_ids,
    get_teacher_class_ids,
    is_any_admin,
    is_platform_admin,
)
from app.platform_settings import (
    ALLOW_REGISTRATION_KEY,
    STUDENT_SINGLE_DEVICE_KEY,
    is_registration_allowed,
    is_student_single_device_enabled,
    set_global_setting,
)
from app.schemas import RegistrationSetting, StudentDeviceSetting
from app.services.auth_service import invalidate_user_sessions
from app.services.attendance_service import ATTENDANCE_STATUS
from app.models import (
    Assignment,
    Attendance,
    ClassTeacher,
    Classroom,
    Communication,
    Exam,
    Leave,
    OperationLog,
    Resource,
    School,
    Score,
    Setting,
    Student,
    Submission,
    User,
    WorkLog,
)
from app.models.user import compute_username_scope
from app.security import hash_password, validate_password_strength
from app.utils import gen_student_no, to_dict, normalize_page
from app.pagination import paginate

logger = logging.getLogger("teachhub.admin")

def _score_distribution(values) -> dict:
    """按全站统一分段统计成绩分布，返回 ``{展示标签: {count, percent}}``。

    分段口径唯一真源见 ``app.constants.SCORE_BANDS``（五段、良好线 80），与作业
    「分数段分布」、学情评语档位共用——**不要在此另设阈值**（历史三套口径冲突见
    `docs/REVIEW-2026-10-17-simplicity.md` S-01）。

    🔴 归段一律调用 ``segment_index()``，**不得自己写区间判断**（2026-10-25 修 RBT-37）：
    此前这里按 ``band["min"] <= x <= band["max"]`` 统计，而 `SCORE_BANDS` 只覆盖
    0-100 的闭区间，于是 `105` / `120`（`Score.score` 允许到 150）与 `89.5`（整数缝）
    三条分数**同时从看板消失**，五段计数之和小于样本数、百分比之和小于 100%。
    现在只有一份判定实现，作业侧与看板侧对同一分数必然同档。

    展示标签形如 ``优秀(90 分及以上)``：前端看板 `Dashboard.vue` 以 `Object.entries`
    遍历本字典直接作图表项名，故标签由后端决定、前端零硬编码。
    """
    total = len(values) or 1
    counts = [0] * len(SCORE_BANDS)
    for x in values:
        counts[segment_index(x)] += 1
    return {
        f"{band['name']}({band['label']})": {
            "count": counts[i],
            "percent": round(counts[i] / total * 100, 1),
        }
        for i, band in enumerate(SCORE_BANDS)
    }


def _teachers_class_map(db: Session, teacher_ids):
    """批量查教师班主任班级名与科任班级名，避免 N+1。返回 (head_map, subject_map)。"""
    head_map: dict = {}
    subject_map: dict = {}
    if not teacher_ids:
        return head_map, subject_map
    head_rows = (
        db.query(Classroom.teacher_id, Classroom.name)
        .filter(Classroom.teacher_id.in_(teacher_ids))
        .all()
    )
    for tid, name in head_rows:
        head_map.setdefault(tid, []).append(name)
    ct_rows = (
        db.query(ClassTeacher.teacher_id, Classroom.name)
        .join(Classroom, Classroom.id == ClassTeacher.class_id)
        .filter(ClassTeacher.teacher_id.in_(teacher_ids))
        .all()
    )
    for tid, name in ct_rows:
        subject_map.setdefault(tid, []).append(name)
    return head_map, subject_map


def _users_out(db: Session, rows) -> list:
    """批量序列化用户：一次查班级名 + 一次查教师班级，避免 N+1。"""
    if not rows:
        return []
    class_ids = {u.class_id for u in rows if u.class_id}
    class_map = (
        {c.id: c.name for c in db.query(Classroom).filter(Classroom.id.in_(class_ids)).all()}
        if class_ids else {}
    )
    teacher_ids = [u.id for u in rows if u.role == "teacher"]
    head_map, subject_map = _teachers_class_map(db, teacher_ids)
    items = []
    for u in rows:
        d = to_dict(u)
        # 剥离敏感字段：密码哈希 + 安全状态，避免泄露
        d.pop("password_hash", None)
        d.pop("failed_attempts", None)
        d.pop("locked_until", None)
        d["class_name"] = class_map.get(u.class_id)
        if u.role == "teacher":
            d["head_classes"] = head_map.get(u.id, [])
            d["subject_classes"] = subject_map.get(u.id, [])
            # 教师账号的 users.class_id 只是冗余展示字段，班主任身份以 classrooms.teacher_id 为准。
            # 历史数据未联动时会出现「班级为空、班级身份却是某班班主任」的矛盾，此处回退到班主任班级。
            if not d["class_name"] and d["head_classes"]:
                d["class_name"] = d["head_classes"][0]
        items.append(d)
    return items


def _user_out(db: Session, u: User) -> dict:
    """单个用户序列化（含班主任/科任班级 + 剥离敏感字段）。"""
    return _users_out(db, [u])[0]


def _visible_audit_class_ids(db: Session, user: User):
    """返回可查看审计日志的班级范围。

    - admin：返回 None（查看全部）
    - 班主任：返回其班主任班级 id 列表
    - 科任老师（非任何班班主任）：返回空列表（无权查看）

    注意：本函数的「班主任」判定与 `public_user` 暴露给前端的 `head_classes` 同源
    （都走 `permissions.get_head_class_ids`），保证前端菜单可见性与后端可见范围一致。
    """
    if is_any_admin(user):
        return None
    return get_head_class_ids(db, user.id)


def _visible_audit_class_ids_or_403(db: Session, user: User):
    """取可查看审计日志的班级范围；科任老师（无任何班主任班级）直接 403。"""
    class_ids = _visible_audit_class_ids(db, user)
    if class_ids == []:
        raise HTTPException(status_code=403, detail="仅班主任或管理员可查看审计日志")
    return class_ids


def _build_alerts(db: Session, user: User, class_ids: list, student_ids: list) -> dict:
    """聚合异常预警，返回可行动的洞察列表。

    - 连续缺勤：近 7 天缺勤次数 >= 3 的学生
    - 成绩骤降：最近一次考试较上一次下降 >= 20 分的学生
    - 待处理请假：状态为「登记」（未销假）的请假记录
    仅统计在籍学生，教师仅看自己负责班级、管理员看全校。
    """
    alerts = {"absenteeism": [], "score_drop": [], "pending_leave": []}
    if not student_ids:
        return alerts

    # 班级名映射（学生 -> 班级名）
    stu_rows = db.query(Student).filter(Student.id.in_(student_ids)).all()
    cls_map = {c.id: c.name for c in db.query(Classroom).filter(Classroom.id.in_(class_ids)).all()} if class_ids else {}
    stu_name = {s.id: s.name for s in stu_rows}
    stu_cls = {s.id: cls_map.get(s.class_id, "") for s in stu_rows}

    # 1) 连续缺勤：近 7 天缺勤 >= 3 次
    att_start = (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d")
    att_rows = (
        db.query(Attendance)
        .filter(
            Attendance.student_id.in_(student_ids),
            Attendance.status == "缺勤",
            Attendance.date >= att_start,
        )
        .all()
    )
    absent_count: dict = {}
    for r in att_rows:
        absent_count[r.student_id] = absent_count.get(r.student_id, 0) + 1
    for sid, cnt in absent_count.items():
        if cnt >= 3:
            alerts["absenteeism"].append({
                "student_id": sid,
                "name": stu_name.get(sid, "未知"),
                "class_name": stu_cls.get(sid, ""),
                "count": cnt,
            })
    alerts["absenteeism"].sort(key=lambda x: -x["count"])

    # 2) 成绩骤降：最近一次考试较上一次下降 >= 20 分
    score_rows = (
        db.query(Score)
        .filter(Score.student_id.in_(student_ids))
        .order_by(Score.student_id, Score.created_at)
        .all()
    )
    last_by_student: dict = {}
    for s in score_rows:
        key = s.student_id
        if key not in last_by_student:
            last_by_student[key] = []
        last_by_student[key].append(s)
    for sid, scs in last_by_student.items():
        if len(scs) < 2:
            continue
        prev, latest = scs[-2], scs[-1]
        drop = round(prev.score - latest.score, 1)
        if drop >= 20:
            alerts["score_drop"].append({
                "student_id": sid,
                "name": stu_name.get(sid, "未知"),
                "class_name": stu_cls.get(sid, ""),
                "subject": latest.subject,
                "prev": prev.score,
                "latest": latest.score,
                "drop": drop,
            })
    alerts["score_drop"].sort(key=lambda x: -x["drop"])

    # 3) 待处理请假（状态=登记，未销假）
    pending_leaves = (
        db.query(Leave)
        .filter(Leave.student_id.in_(student_ids), Leave.status == "登记")
        .order_by(Leave.created_at.desc())
        .limit(20)
        .all()
    )
    alerts["pending_leave"] = [
        {
            "leave_id": l.id,
            "name": stu_name.get(l.student_id, "未知"),
            "class_name": stu_cls.get(l.student_id, ""),
            "reason": l.reason or "未填写",
            "start": str(l.start_date) if l.start_date else "",
            "end": str(l.end_date) if l.end_date else "",
        }
        for l in pending_leaves
    ]

    return alerts


def list_users(db: Session, role: str = "", keyword: str = "") -> dict:
    q = db.query(User)
    if role:
        q = q.filter(User.role == role)
    if keyword:
        q = q.filter(User.name.contains(keyword) | User.username.contains(keyword))
    rows = q.order_by(User.id).all()
    return {"items": _users_out(db, rows), "total": len(rows)}


def create_user(db: Session, payload: dict, user: User) -> dict:
    # 🔴 入参类型归一化：本路由签名为 `payload: dict`（无 Pydantic 校验），若调用方传入
    # 非字符串（如 {"username": 123}），`(x or "").strip()` 会抛 AttributeError；非整数的
    # `class_id` / `school_id` 会让后续 `db.get`/SQL 抛 StatementError ⇒ 落到 main.py 的 500 兜底。
    # 这里只拦「类型非法」并给明确中文报错；字段缺省/空值仍保持原有语义（下同）。
    raw_username = payload.get("username")
    raw_password = payload.get("password")
    raw_name = payload.get("name")
    raw_school_id = payload.get("school_id")
    raw_class_id = payload.get("class_id")
    if raw_username is not None and not isinstance(raw_username, str):
        raise HTTPException(status_code=400, detail="用户名格式不正确")
    if raw_password is not None and not isinstance(raw_password, str):
        raise HTTPException(status_code=400, detail="密码格式不正确")
    if raw_name is not None and not isinstance(raw_name, str):
        raise HTTPException(status_code=400, detail="姓名格式不正确")
    if raw_school_id is not None and (
        isinstance(raw_school_id, bool) or not isinstance(raw_school_id, int)
    ):
        raise HTTPException(status_code=400, detail="学校编号格式不正确")
    if raw_class_id is not None and (
        isinstance(raw_class_id, bool) or not isinstance(raw_class_id, int)
    ):
        raise HTTPException(status_code=400, detail="班级编号格式不正确")
    username = (raw_username or "").strip()
    password = raw_password or "123456"
    name = (raw_name or "").strip()
    role = payload.get("role", "teacher")
    if not username or not name:
        raise HTTPException(status_code=400, detail="用户名和姓名不能为空")
    # 角色白名单：学校管理员可创建教师/学生；仅平台超管可创建学校管理员
    if role not in ("teacher", "school_admin", "student"):
        raise HTTPException(status_code=400, detail="角色不合法")
    if role == "school_admin" and not is_platform_admin(user):
        raise HTTPException(status_code=403, detail="只有平台超管可以创建学校管理员")
    # 🔴 归属校验：请求体里给出的 `school_id` / `class_id` 必须属于操作者本校。
    # 少了这一步，学校管理员只要在 body 里塞一个他校 school_id 就能把账号建到他校
    # —— 因为 `tenant.before_flush` 只在**未赋值时**回填，不会纠正显式传入的值。
    # 平台超管不受限（`ensure_same_school` 对其直接放行）。
    ensure_same_school(user, raw_school_id)
    if role == "student" and raw_class_id:
        # 跨校班级会被租户过滤挡成 None ⇒ 400，避免学生建到他校班级下
        if db.get(Classroom, raw_class_id) is None:
            raise HTTPException(status_code=400, detail="所选班级不存在")
    # 多租户：用户名唯一性按角色分叉，与数据库约束 uq_user_scope_username
    # （users.username_scope + username）保持同一口径。这里只是「先查后插」的友好提示，
    # 真正的唯一性保证在**数据库层** —— 并发提交时本校验可能双双通过，届时由约束兜底
    # （main.py 的 IntegrityError handler 会转成 409 中文提示）。
    # - 学生账号 username=姓名，允许跨班重名，仅约束「同校同班不重复」；
    # - 教师/学校管理员 username=登录名，约束「同校不重复」。
    target_school_id = raw_school_id or user.school_id
    # 🔴 归属兜底（跨租户漏洞修复）：平台超管的 `school_id` 为 None，本接口又允许其通过
    # 「账号管理」创建 teacher/school_admin/student —— 若请求体也未指定学校，新建账号会落
    # `school_id=NULL` 的作用域（teacher/school_admin 甚至与超管争同一个 `platform` 作用域）。
    # 而租户中间件对 `school_id=None` 的上下文**既不注入查询过滤、也不回填 school_id**，
    # 该账号登录后 JWT 的 school_id 即为 None ⇒ 可跨校读写全平台数据。
    # 因此当目标角色是租户内角色（本接口的角色白名单恒为这三者）而解析出的学校为空时，
    # 直接拒绝，要求显式指定学校。
    if target_school_id is None:
        raise HTTPException(status_code=400, detail="请指定账号所属学校")
    if role == "student":
        target_class_id = raw_class_id
        if db.query(User).filter(
            User.school_id == target_school_id,
            User.class_id == target_class_id,
            User.username == username,
        ).first():
            # 409 而非 400（RDB-71）：与 `students_service` / `auth_service` 的「同名账号
            # 冲突」同码。同一次「建号」不该因为走超管还是教师路径返回不同状态码 ——
            # 调用方靠 409 判断「换个名字可重试」，400 会被当成「参数写错了」。
            raise HTTPException(status_code=409, detail="该班级内已存在同名用户名")
    else:
        if db.query(User).filter(
            User.school_id == target_school_id, User.username == username
        ).first():
            raise HTTPException(status_code=409, detail="该校已存在同名用户名")
    # 新用户默认密码 123456 不满足强度要求时，标记首次登录强制改密
    must_change = validate_password_strength(password) is not None
    u = User(
        username=username,
        password_hash=hash_password(password),
        name=name,
        role=role,
        phone=payload.get("phone"),
        class_id=raw_class_id if role == "student" else None,
        school_id=target_school_id,
        must_change_password=must_change,
    )
    db.add(u)
    db.flush()
    # 学生账号必须同步建立学生档案，否则教师后台花名册查不到
    if role == "student" and u.class_id:
        cls = db.get(Classroom, u.class_id)
        if cls:
            stu = db.query(Student).filter(
                Student.class_id == u.class_id, Student.name == name
            ).first()
            if stu is None:
                stu = Student(
                    school_id=cls.school_id,
                    class_id=u.class_id,
                    name=name,
                    student_no=gen_student_no(db, Student),
                    gender=payload.get("gender", "男"),
                    student_type="day",
                    status="active",
                )
                db.add(stu)
                db.flush()
            # 🔴 账号 → 档案的硬外键必须在此回填（RBT-35）：此前的「建号 + 建档案」只写了两行
            # 数据、没有连线，此后删学生/重置密码只能靠「班级 + 姓名」软匹配，
            # 改名或转班就会删错账号、改错密码。
            u.student_id = stu.id
    audit(db, user, "create_user", target=f"{u.username} ({u.name})", detail=f"role={role}")
    db.commit()
    db.refresh(u)
    return _user_out(db, u)


def update_user(db: Session, user_id: int, payload: dict, user: User) -> dict:
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(status_code=404, detail="用户不存在")
    # 教师改其他教师/管理员的「姓名 / 角色 / 班级归属」的约束由**路由层**统一执行：
    # `routers/admin.py` 的 `admin_dep = require_school_admin`（仅 school_admin /
    # super_admin 可进入），教师根本到不了本函数。原先这里还有一段
    # `user.role == "teacher"` 的分支，条件恒为 False（死代码，见 docs/CHANGELOG.md），
    # 已于 2026-09-21 移除，避免后来人误以为防护落在这一层。
    # 角色 / 班级归属变更后，按 create_user 的同口径重新校验用户名唯一性，
    # 避免把学生改成教师后冒出两个「同校同名教师」账号。
    if ("role" in payload and payload["role"] is not None) or (
        "class_id" in payload and payload["class_id"] is not None
    ):
        eff_role = payload["role"] if payload.get("role") is not None else u.role
        eff_class_id = payload["class_id"] if payload.get("class_id") is not None else u.class_id
        # 🔴 预检口径必须与数据库唯一索引 uq_user_scope_username **完全一致**：
        # 直接比较目标 `username_scope`（`compute_username_scope` 按角色分叉 —— 学生
        # `stu:<school>:<class>`、教师/校管 `staff:<school>`、超管 `platform`）。
        # 旧写法对非学生分支只过滤 `(school_id, username)` 而未排除学生，于是「把学生改成
        # 教师」时，若同校他班恰好有同名学生就会被误报 400；而学生与教师的作用域天然不同，
        # 用 scope 比较即可精确区分，且与唯一索引同源、无需再手工拼 role/class 条件。
        target_scope = compute_username_scope(eff_role, u.school_id, eff_class_id)
        if db.query(User).filter(
            User.username_scope == target_scope,
            User.username == u.username,
            User.id != u.id,
        ).first():
            # 409：与 `students_service.update_student` 的「转班撞同名」完全同口径（RDB-71）
            raise HTTPException(
                status_code=409,
                detail=(
                    "该班级内已存在同名用户名"
                    if eff_role == "student"
                    else "该校已存在同名用户名"
                ),
            )

    # 🔴 角色白名单：与 `create_user` 保持同一口径。
    # 少了这一步，学校管理员只要 `PUT /api/admin/users/{自己的id}` 传
    # `{"role": "super_admin"}` 就能**自提权为平台超管** —— 而超管的 school_id 为 NULL，
    # 会直接绕过 `tenant.py` 的全部租户过滤（读写全平台数据），是最高危的越权。
    # 口径：学校管理员只能设教师/学生，只有平台超管能设学校管理员；
    # 任何角色都**不能**经本接口产生 super_admin（创建超管只能走种子/运维脚本）。
    new_role = payload.get("role")
    # 🔴 判据必须是「目标值 vs 当前值」而非「请求体里有没有该键」：
    # 前端编辑弹窗对**整行原样提交**（`Users.vue` 的 `adminApi.updateUser(id, form)`，
    # `v-model="form.role"` 恒带 `role`），若只看「键是否存在」，学校管理员哪怕只改同事
    # （或自己）的电话，也会被误判为「试图设置 school_admin」而**恒 403**。
    # 改为仅在**角色真的发生变化**时才做白名单与提权校验；`u` 是库中当前行。
    if new_role is not None and new_role != u.role:
        if new_role not in ("teacher", "school_admin", "student"):
            raise HTTPException(status_code=400, detail="角色不合法")
        # 🔴 禁止把平台超管**降级**（目标行是超管 + 角色要变）。
        # 超管的 `school_id` 恒为 NULL，而本接口的字段白名单是 `name/phone/role/class_id`
        # —— **不含 `school_id`** ⇒ 降级后会造出「role=school_admin/teacher + school_id=NULL」
        # 的账号：租户中间件对 `school_id is None` 既不注入过滤也不回填，
        # 该账号随即变成**跨校读写全平台**，还会因 `compute_username_scope` 落
        # `PLATFORM_SCOPE` 而与超管抢用户名命名空间（与 create_user 的归属兜底同源）。
        # 超管账号的增删改一律只走种子 / 运维脚本；`delete_user` 另有「至少留一个超管」守卫。
        if u.role == "super_admin":
            raise HTTPException(status_code=403, detail="平台超管账号的角色不可修改")
        if new_role == "school_admin" and not is_platform_admin(user):
            raise HTTPException(status_code=403, detail="只有平台超管可以设置学校管理员")
    # 班级归属校验：跨校班级被租户过滤挡成 None ⇒ 400（与 create_user 同口径）
    # 类型非法（如 "abc"）会让 db.get 抛 StatementError → 500，先做整数判定再查库。
    new_class_id = payload.get("class_id")
    if new_class_id is not None:
        if isinstance(new_class_id, bool) or not isinstance(new_class_id, int):
            raise HTTPException(status_code=400, detail="班级编号格式不正确")
        if db.get(Classroom, new_class_id) is None:
            raise HTTPException(status_code=400, detail="所选班级不存在")

    for f in ("name", "phone", "role", "class_id"):
        if f in payload and payload[f] is not None:
            setattr(u, f, payload[f])
    audit(db, user, "update_user", target=f"{u.username} ({u.name})", detail=f"fields={[f for f in ('name','phone','role','class_id') if f in payload and payload[f] is not None]}")
    db.commit()
    db.refresh(u)
    return _user_out(db, u)


def reset_password(db: Session, user_id: int, payload: dict, user: User) -> dict:
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(status_code=404, detail="用户不存在")
    # 注：原有一段「教师不能重置其他教师/管理员密码」的判断，但本函数只被
    # `routers/admin.py` 的 `admin_dep = require_school_admin`（仅 school_admin /
    # super_admin 可进入）调用，`user.role == "teacher"` 恒为 False（死代码，见
    # docs/CHANGELOG.md），已于 2026-09-21 移除。教师拦截点统一在路由依赖层。
    # 入参类型归一化：非字符串密码（如 {"password": 123456}）会让 validate_password_strength
    # 的 `len()` 抛 TypeError ⇒ 500。缺省/空值仍回落默认密码 "123456"（原语义不变）。
    raw_pwd = payload.get("password")
    if raw_pwd is not None and not isinstance(raw_pwd, str):
        raise HTTPException(status_code=400, detail="密码格式不正确")
    new_pwd = raw_pwd or "123456"
    # 重置密码后标记首次登录需改密（除非新密码本身满足强度要求）
    u.must_change_password = validate_password_strength(new_pwd) is not None
    u.password_hash = hash_password(new_pwd)
    u.failed_attempts = 0
    u.locked_until = None
    # 🔴 重置密码必须同时失效该账号的**全部既有会话**：否则管理员「改了密码」
    # 只挡住新登录，攻击者手里的旧 access / refresh 令牌照常可用，改密形同虚设。
    invalidate_user_sessions(db, u)
    audit(db, user, "reset_password", target=f"{u.username} ({u.name})")
    db.commit()
    return {"ok": True}


def delete_user(db: Session, user_id: int, user: User) -> dict:
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(status_code=404, detail="用户不存在")
    # 不能删除自己
    if u.id == user.id:
        raise HTTPException(status_code=400, detail="不能删除当前登录账号")
    # 同 reset_password 注：教师拦截点在路由依赖层。
    # 平台超管可跨校删除；学校管理员仅能删除本校账号
    if not is_platform_admin(user):
        ensure_same_school(user, u.school_id)
    if is_platform_admin(u) and db.query(User).filter(User.role == "super_admin").count() <= 1:
        raise HTTPException(status_code=400, detail="至少保留一个平台超管账号")

    # 删除学生账号时，级联清理对应的学生档案及其业务数据，避免孤儿数据导致后续接口异常。
    #
    # 🔴 定位档案的优先级（审计 RBT-57）：**硬外键优先，软匹配仅在唯一命中时才敢动**。
    # `users.student_id` 是「账号 → 档案」唯一锚点，不受学生改名 / 同班同名影响；
    # 旧实现只用 `class_id + name` 软匹配并 `.first()`，同班同名时会「删 A 的账号、
    # 顺手把 B 的档案（及作业/成绩/考勤）不可逆 purge 掉」。
    if u.role == "student":
        stu = None
        if u.student_id is not None:
            stu = db.get(Student, u.student_id)
        if stu is None:
            # 硬外键为空（历史账号）或指向的档案已不存在 ⇒ 才回落软匹配，且必须唯一命中。
            candidates = (
                db.query(Student)
                .filter(Student.class_id == u.class_id, Student.name == u.name)
                .limit(2)
                .all()
            )
            if len(candidates) == 1:
                stu = candidates[0]
                logger.warning(
                    "delete_user: 账号#%s 缺少有效 users.student_id，按班级+姓名兜底定位到档案#%s，"
                    "本次将一并清理该档案",
                    u.id,
                    stu.id,
                )
            elif len(candidates) >= 2:
                # ⚠️ 同班同名是真实冲突：宁可留一个孤儿档案（后续可手工清理），
                # 也绝不能 purge 错人——`purge_student_data` 会不可逆删除该生的
                # 作业/成绩/考勤数据。
                stu = None
                logger.warning(
                    "delete_user: 账号#%s 缺少有效 users.student_id，且班级#%s 内存在 %s 名同名"
                    "（%s）学生档案，无法唯一确定归属，已跳过档案清理以免误删",
                    u.id,
                    u.class_id,
                    len(candidates),
                    u.name,
                )
        # 🔴 跨校护栏（defense-in-depth）：硬外键优先意味着**不再按 `class_id` 过滤**，
        # 若 `users.student_id` 被脏数据指向**外校**档案，本校管理员删账号就会 purge 到
        # 外校学生的作业/成绩/考勤。当前不可被利用 —— `student_id` 没有任何写入入口
        # （`update_user` 的字段白名单只有 name / phone / role / class_id），但这道校验
        # 让「将来某个新接口写了 student_id」不会静默升级成跨租户数据删除。
        # ⚠️ 刻意**不抛 4xx**：账号该删还是要删，只是不动档案（跳过即可，别把删除变成 500/403）。
        if stu is not None and u.school_id is not None and stu.school_id != u.school_id:
            logger.warning(
                "delete_user: 账号#%s 归属学校#%s，但其 users.student_id 指向的档案#%s 归属"
                "学校#%s，已跳过档案清理以免跨校误删（请人工核对这条脏数据）",
                u.id,
                u.school_id,
                stu.id,
                stu.school_id,
            )
            stu = None
        if stu is not None:
            purge_student_data(db, stu.id)
            db.delete(stu)
        # ⚠️ 反方向（档案 → 账号）已由 `permissions.get_account_of_student` 走硬外键
        # （RBT-35）；这里补的是「账号 → 档案」这一半。

    # 删除账号前，级联清理所有引用该 users.id 的业务数据，
    # 否则 MySQL 外键约束会拒绝删除（返回 500）
    purge_user_data(db, u.id)

    audit(db, user, "delete_user", target=f"{u.username} ({u.name})", detail=f"role={u.role}")
    db.delete(u)
    db.commit()

    # 删除头像文件（账号删除成功后清理磁盘文件，失败不影响结果）
    delete_avatar_file(u.avatar)
    return {"ok": True}


def get_settings(db: Session, user: User) -> dict:
    """返回当前用户作用域内的系统设置（**不再混返其他学校的行**）。

    - 平台超管（`school_id is None`）：只返回**平台级默认行**（`school_id IS NULL`）。
      原实现是 `db.query(Setting).all()`，超管上下文下租户事件不会注入过滤 ⇒ 会把
      所有学校的同名配置行一起返回，页面上无法区分归属。
    - 校内管理员：本校覆盖行 **+ 平台级默认行兜底**（同 key 时本校行胜出，每键只出一行）。
      兜底是为了兼容历史数据：早期 `seed.py` 写入的 `school_name` / `semester` 是不带
      `school_id` 的全局行，校内管理员的过滤条件（`school_id = 自己`）看不到它们 ⇒
      该校「学校名称」会显示为空。加上兜底后无需数据迁移即可显示默认值，校内管理员
      保存一次即生成本校自己的覆盖行。
    """
    global_rows = (
        db.query(Setting)
        .execution_options(skip_tenant_filter=True)
        .filter(Setting.school_id.is_(None))
        .all()
    )
    if user.school_id is None:
        rows = global_rows
    else:
        # 先铺全局默认，再用本校覆盖行覆盖同 key（Python 侧去重，保证「每键一行」）
        merged: dict[str, Setting] = {r.key: r for r in global_rows}
        for r in db.query(Setting).filter(Setting.school_id == user.school_id).all():
            merged[r.key] = r
        rows = list(merged.values())
    # 稳定排序，便于前端展示与测试断言
    rows.sort(key=lambda s: s.key)
    return {"items": [to_dict(s) for s in rows]}


def set_setting(db: Session, key: str, payload: dict, user: User) -> dict:
    """写入校内设置（按 `(school_id, key)` 定位，避免跨校同名配置冲突）。

    🔴 平台超管在此页**没有**校内作用域：其 `school_id` 为 None，原实现会把行写到
    `school_id=NULL` 的**全局默认行**上 —— 而全局行对任何校内管理员都不可见
    （他们的过滤条件是 `school_id = 自己`），等于「超管改了、所有学校都没变」。
    平台级配置有专用通道（`/admin/platform-settings` + `app/platform_settings.py`
    的 `set_global_setting`，显式 `school_id IS NULL`），本接口不再兼职写全局行。
    """
    if user.school_id is None:
        raise HTTPException(
            status_code=400,
            detail="本页维护各校的校内设置，平台级配置请前往「平台设置」修改",
        )
    # 🔴 D1 防线（docs/DESIGN-AI校级能力.md §3 D1）：`school_` 前缀 key（校级 AI
    # 能力等平台管理员维护的配置）禁止经校内设置通道写入 —— 否则校内管理员持有效
    # JWT 即可直改本校 AI 开关与额度，绕过「超管专用端点」的需求约束（权限旁路）。
    # 豁免既有 legacy key `school_name`（早于本防线存在、校内设置页的核心字段，
    # seed.py:596；全库其余 school 级 key 均不带 school_ 前缀），其余 school 级
    # key（grade/semester/max_upload_size）本就不以 school_ 开头，读写不受影响。
    # 🔴 key 规范化（QA 加固）：先 strip 前后空白 —— 前导/尾随空格变体（如
    # " school_ai_x"）是读者按规范 key 永远查不到的垃圾行；黑名单前缀判定改用
    # 小写化比对，堵 `SCHOOL_AI_*` 大写变体。豁免仅限 strip 后**精确等于**
    # `school_name`（"School_Name" 等变体同样 400 —— 那是读侧精确匹配不到的垃圾行）。
    key = key.strip()
    lowered = key.lower()
    if lowered.startswith("school_") and key != "school_name":
        raise HTTPException(
            status_code=400,
            detail="该校级配置由平台管理员在学校管理页维护，无法在校内设置中修改",
        )
    s = db.query(Setting).filter(
        Setting.school_id == user.school_id, Setting.key == key
    ).first()
    if not s:
        s = Setting(school_id=user.school_id, key=key, value=payload.get("value", ""))
        db.add(s)
    else:
        s.value = payload.get("value", s.value)
    db.commit()
    return {"ok": True}


def upgrade_grade(db: Session, user: User) -> dict:
    """年级升级（兼容旧接口 ``POST /api/settings/upgrade-grade``）。

    🔴 2026-11-23 重做：旧实现直接 ``db.query(Classroom).all()`` 再逐个 ``grade+1``，
    实测有三处硬伤（详见 ``app/services/promotion_service.py`` 模块 docstring）：

    1. **跨校**：平台超管调用时租户上下文为 NULL，``.all()`` 不过滤 ⇒ 一次点击
       升级了全平台所有学校的班级；
    2. **越界**：年级序列写死到「六年级」，三年级会变成「四年级」——中职三年制下
       三年级的正确动作是**毕业**；
    3. **不可控**：NULL 年级静默跳过、无预览、审计只有一句数量。

    现在一律走 ``promotion_service``：按学校解析范围、按可配置的年级序列计算动作、
    最后一档置 ``is_graduated``、审计里写清「哪个班从哪档升到哪档」。
    """
    from app.services import promotion_service

    return promotion_service.auto_execute(db, user)


def list_audit_log_actions(db: Session, user: User) -> dict:
    """返回所有出现过的操作类型（去重，供前端下拉框动态展示）。

    过滤口径与 `list_audit_logs` / `audit_log_stats` 保持一致：非平台超管仅本校，
    班主任额外限定在本班。否则班主任能借下拉框枚举出全校（乃至全平台）的    操作类型。
    """
    class_ids = _visible_audit_class_ids_or_403(db, user)
    q = db.query(OperationLog.action)
    if not is_platform_admin(user):
        q = q.filter(OperationLog.school_id == user.school_id)
    if class_ids is not None:
        q = q.filter(OperationLog.class_id.in_(class_ids))
    rows = q.distinct().order_by(OperationLog.action).all()
    return {"items": [r[0] for r in rows]}


def audit_log_stats(db: Session, days: int = 30, user: "User | None" = None) -> dict:
    """审计日志统计（产品化：教师行为洞察）。

    返回：
    - by_teacher：按操作人聚合的操作次数（活跃度）
    - by_action：按操作类型聚合的次数（操作分布）
    - by_day：按日期聚合的次数（近 N 天趋势）
    - total：统计区间内日志总数
    权限与 list_audit_logs 一致：管理员看全校，班主任看自己班级。
    """
    days = max(1, min(days, 90))
    class_ids = _visible_audit_class_ids_or_403(db, user)

    since = datetime.now() - timedelta(days=days)
    # 聚合下推 SQL：改前把区间内日志全量拉回内存再计数，现按三个维度分别
    # GROUP BY，命中 ix_operation_logs_created_at 只做索引范围扫描，不回表取整行。
    # 过滤条件与改前逐条一致（学校/班级可见性口径不变）。
    filters = [OperationLog.created_at >= since]
    if not is_platform_admin(user):
        filters.append(OperationLog.school_id == user.school_id)
    if class_ids is not None:
        filters.append(OperationLog.class_id.in_(class_ids))

    # `username` 为 NULL 或空串时计入「未知」——与改前 `r.username or "未知"` 口径一致
    teacher_expr = func.coalesce(func.nullif(OperationLog.username, ""), "未知")
    teacher_rows = (
        db.query(teacher_expr, func.count(OperationLog.id))
        .filter(*filters)
        .group_by(teacher_expr)
        .order_by(func.count(OperationLog.id).desc())
        .limit(20)  # 教师活跃度 Top 20（改前为内存排序后切片）
        .all()
    )
    action_rows = (
        db.query(OperationLog.action, func.count(OperationLog.id))
        .filter(*filters)
        .group_by(OperationLog.action)
        .order_by(func.count(OperationLog.id).desc())
        .all()
    )
    # by_day：`created_at IS NULL` 的行在改前不计入 by_day（day 为空串被跳过），
    # 这里由 `created_at >= since` 天然排除（NULL 比较为假）。
    day_expr = func.date(OperationLog.created_at)
    day_rows = (
        db.query(day_expr, func.count(OperationLog.id))
        .filter(*filters)
        .group_by(day_expr)
        .order_by(day_expr)  # 日趋势按日期升序（与改前 sorted 一致）
        .all()
    )
    total = db.query(func.count(OperationLog.id)).filter(*filters).scalar() or 0

    # by_day 改前为 strftime("%Y-%m-%d") 字符串；MySQL DATE() 返回 date 对象、
    # SQLite date() 返回字符串，统一 str() 成 "YYYY-MM-DD" 保持返回结构不变。
    return {
        "total": total,
        "days": days,
        "by_teacher": [{"username": r[0], "count": r[1]} for r in teacher_rows],
        "by_action": [{"action": r[0], "count": r[1]} for r in action_rows],
        "by_day": [{"date": str(r[0]), "count": r[1]} for r in day_rows],
    }


def list_audit_logs(db: Session, action: str = "", keyword: str = "", date: str = "", page: int = 1, page_size: int = DEFAULT_PAGE_SIZE, user: "User | None" = None) -> dict:
    page, page_size = normalize_page(page, page_size)
    """查询操作审计日志。管理员看全部；班主任看自己班级；科任老师不可见。"""
    class_ids = _visible_audit_class_ids_or_403(db, user)
    stmt = select(OperationLog)
    # 租户隔离：平台超管全局审计，其余角色仅本校
    if not is_platform_admin(user):
        stmt = stmt.where(OperationLog.school_id == user.school_id)
    if class_ids is not None:
        stmt = stmt.where(OperationLog.class_id.in_(class_ids))
    if action:
        stmt = stmt.where(OperationLog.action == action)
    if keyword:
        stmt = stmt.where(
            OperationLog.username.contains(keyword)
            | OperationLog.target.contains(keyword)
        )
    if date:
        # 查询该日 00:00:00 - 23:59:59 的日志
        try:
            d = datetime.strptime(date, "%Y-%m-%d").date()
            start = datetime.combine(d, time.min)
            end = datetime.combine(d, time.max)
        except ValueError:
            raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
        stmt = stmt.where(OperationLog.created_at >= start, OperationLog.created_at <= end)
    # B2：单次 SQL 同时取回当前页与总数（COUNT(*) OVER ()），消除 count() 双查询
    stmt = stmt.order_by(OperationLog.id.desc())
    rows, total = paginate(db, stmt, page, page_size)
    return {"items": [to_dict(x) for x in rows], "total": total}


def dashboard(db: Session, user: User) -> dict:
    """教师/管理员工作台看板。

    分段实现见 ``_dashboard_*`` 系列函数；本函数只按**原有执行顺序**组装返回值，
    返回结构与拆分前完全一致（前端 Dashboard.vue 逐键消费，勿改键名）。
    """
    class_ids, student_ids = _dashboard_scope(db, user)
    counts = _dashboard_counts(db, user, class_ids, student_ids)
    leave_trend, leave_details = _dashboard_leave_section(db, student_ids)
    score_dist, score_dist_by_exam = _dashboard_score_section(db, student_ids)
    recent = _dashboard_recent_section(db, user, student_ids)
    attendance = _dashboard_attendance(db, class_ids)
    identity = _dashboard_identity(db, user)
    alerts = _build_alerts(db, user, class_ids, student_ids)
    return {
        "identity": identity,
        "attendance": attendance,
        "alerts": alerts,
        "counts": counts,
        "leave_trend": leave_trend,
        "leave_details": leave_details,
        "score_dist": score_dist,
        "score_dist_by_exam": score_dist_by_exam,
        "recent": recent,
    }


def _dashboard_scope(db: Session, user: User) -> tuple[list, list]:
    """看板数据范围，返回 ``(class_ids, student_ids)``。

    教师只能查看自己负责班级的数据；管理员查看全校。
    均排除毕业班级与退学学生（看板不展示）。
    """
    if not is_any_admin(user):
        teacher_class_ids = get_teacher_class_ids(db, user.id)
        class_ids = [c.id for c in db.query(Classroom).filter(
            Classroom.id.in_(teacher_class_ids), Classroom.is_graduated.is_(False)
        ).all()]
        student_ids = []
        if class_ids:
            student_ids = [s.id for s in db.query(Student).filter(
                Student.class_id.in_(class_ids), Student.is_dropped_out.is_(False)
            ).all()]
    else:
        cq = db.query(Classroom).filter(Classroom.is_graduated.is_(False))
        sq = db.query(Student).filter(Student.is_dropped_out.is_(False))
        # 学校管理员仅统计本校；平台超管 school_id 为空，统计全部
        if user.school_id is not None:
            cq = cq.filter(Classroom.school_id == user.school_id)
            sq = sq.filter(Student.school_id == user.school_id)
        class_ids = [c.id for c in cq.all()]
        student_ids = [s.id for s in sq.all()]
    return class_ids, student_ids


def _dashboard_count(db: Session, model, id_col=None, ids=None) -> int:
    q = db.query(model)
    if id_col is not None and ids is not None:
        q = q.filter(id_col.in_(ids))
    return q.count()


def _dashboard_tenant_count(db: Session, user: User, model) -> int:
    # 租户隔离（原实现为全表 count，学校管理员会看到全平台数量，属跨校串数）：
    # - 资源 / 试卷**没有班级归属维度**（模型上只有 school_id），是校级/平台级资产库，
    #   因此按 school_id 过滤；平台超管 school_id 为空 → 统计全平台。
    # - 其余计数一律按 `class_ids` / `student_ids` 收敛，口径统一。
    q = db.query(model)
    if user.school_id is not None:
        q = q.filter(model.school_id == user.school_id)
    return q.count()


def _dashboard_counts(db: Session, user: User, class_ids: list, student_ids: list) -> dict:
    """顶部数字卡片（学生/班级/作业/提交/资源/试卷/请假/沟通/今日请假）。"""
    # 🔴 「作业任务」原先也走 `_tenant_count(Assignment)`，于是教师看到的是**全校**作业数
    # 而他同屏的「学生总数 / 提交总数 / 请假记录」都是**本班**口径 —— 一张看板两套口径，
    # 既误导教师（把全校数当成自己的工作量），又让教师间接得知全校规模。
    # `Assignment` 有 `class_id`（非空），因此改为按班级收敛，与同屏其余卡片一致：
    # 教师只看自己带的班，管理员看本校（超管看全部）的**在籍**班级 —— 与看板
    # 「排除毕业班级」的既有原则统一（副作用：毕业班级的作业不再计入，属修正）。
    assignment_count = _dashboard_count(db, Assignment, Assignment.class_id, class_ids)
    resource_count = _dashboard_tenant_count(db, user, Resource)
    exam_count = _dashboard_tenant_count(db, user, Exam)
    submission_count = _dashboard_count(db, Submission, Submission.student_id, student_ids)
    leave_count = _dashboard_count(db, Leave, Leave.student_id, student_ids)
    comm_count = _dashboard_count(db, Communication, Communication.student_id, student_ids)

    # ⚠️ 「今天」的边界必须交给**数据库**计算：`Leave.created_at` 由 `server_default=func.now()`
    # 生成（SQLite 为 UTC、MySQL 为库本地时区），而 Python 的 `datetime.now()` 取的是
    # **进程本地日期**。两者时区基准不一致时（如 SQLite 下凌晨 CST），
    # `created_at >= 本地今日零点` 会把当天记录全部漏掉 —— 与 ai_grading.today_call_count
    # 修过的是同一个坑（docs/DEVELOPMENT.md §3.4：与 created_at 比时间必须用数据库时钟）。
    today_leaves = (
        db.query(Leave)
        .filter(
            func.date(Leave.created_at) == func.current_date(),
            Leave.student_id.in_(student_ids),
        )
        .count()
        if student_ids is not None
        else db.query(Leave).filter(func.date(Leave.created_at) == func.current_date()).count()
    )
    return {
        "student": len(student_ids),
        "class": len(class_ids),
        "assignment": assignment_count,
        "submission": submission_count,
        "resource": resource_count,
        "exam": exam_count,
        "leave": leave_count,
        "communication": comm_count,
        "today_leave": today_leaves,
    }


def _dashboard_leave_section(db: Session, student_ids: list) -> tuple[list, list]:
    """近 7 天请假趋势与详情（含人员姓名、班级、时长），返回 ``(trend, leave_details)``。"""
    week_end = date.today()
    week_start = week_end - timedelta(days=6)
    week_leave_q = db.query(Leave).filter(Leave.start_date >= week_start, Leave.start_date <= week_end)
    if student_ids is not None:
        week_leave_q = week_leave_q.filter(Leave.student_id.in_(student_ids))
    week_leaves = week_leave_q.all()
    stu_map = batch_student_rows(db, {l.student_id for l in week_leaves})
    cls_map = batch_class_map(db, {s.class_id for s in stu_map.values() if s.class_id})
    leaves_by_day: dict = {}
    for l in week_leaves:
        leaves_by_day.setdefault(l.start_date, []).append(l)
    trend = []
    leave_details = []
    for i in range(6, -1, -1):
        day = week_end - timedelta(days=i)
        day_leaves = leaves_by_day.get(day, [])
        items = []
        for l in day_leaves:
            stu = stu_map.get(l.student_id)
            class_name = cls_map.get(stu.class_id) if stu and stu.class_id else ""
            duration = 1
            if l.start_date and l.end_date:
                duration = (l.end_date - l.start_date).days + 1
            items.append({
                "name": stu.name if stu else "未知",
                "class_name": class_name,
                "reason": l.reason or "未填写",
                "duration": duration,
                "start": l.start_date or "",
                "end": l.end_date or "",
            })
        trend.append({"date": day.strftime("%m-%d"), "count": len(day_leaves)})
        leave_details.append({"date": day.strftime("%m-%d"), "count": len(day_leaves), "items": items})
    return trend, leave_details


def _dashboard_score_section(db: Session, student_ids: list) -> tuple[dict, dict]:
    """成绩分布（按考试名称分组，含百分比），返回 ``(总体 dist, 按考试分组)``。"""
    score_q = db.query(Score)
    if student_ids is not None:
        score_q = score_q.filter(Score.student_id.in_(student_ids))
    score_rows = score_q.all()
    # 按考试名称分组：未命名考试归入 "日常测验"
    exam_groups = {}
    for s in score_rows:
        en = (s.exam_name or "").strip() or "日常测验"
        exam_groups.setdefault(en, []).append(s.score)
    score_dist_by_exam = {}
    for en, scs in sorted(exam_groups.items()):
        # 不要把 total 塞进分布字典：前端 `Dashboard.vue` 用 `Object.entries(dist)`
        # 直接生成饼图项，多出的 total 键会渲染成一个 0 值无名扇区（既有缺陷，本轮移除）。
        score_dist_by_exam[en] = _score_distribution(scs)
    # 兼容旧前端：总体分布
    scores = [s.score for s in score_rows]
    dist = _score_distribution(scores)
    return dist, score_dist_by_exam


def _dashboard_recent_section(db: Session, user: User, student_ids: list) -> list:
    """最近动态（请假 + 工作日志）。"""
    recent = []
    leave_q = db.query(Leave)
    if student_ids is not None:
        leave_q = leave_q.filter(Leave.student_id.in_(student_ids))
    recent_leaves = leave_q.order_by(Leave.id.desc()).limit(5).all()
    rstu_map = batch_student_rows(db, {l.student_id for l in recent_leaves})
    rcls_map = batch_class_map(db, {s.class_id for s in rstu_map.values() if s.class_id})
    for l in recent_leaves:
        stu = rstu_map.get(l.student_id)
        class_name = rcls_map.get(stu.class_id) if stu and stu.class_id else ""
        recent.append(
            {
                "type": "请假",
                "text": f"{class_name} {stu.name if stu else '未知'} 请假：{l.reason or '未填写'}",
                "time": l.created_at.strftime("%Y-%m-%d %H:%M") if l.created_at else "",
            }
        )
    # 最近动态的工作日志：教师只看自己的；学校管理员只看本校教师的
    # （原实现为「管理员看全部」，会让学校管理员看到其它学校的工作日志）
    wq = db.query(WorkLog)
    if user.role == "teacher":
        wq = wq.filter(WorkLog.teacher_id == user.id)
    elif user.school_id is not None:
        wq = wq.filter(
            WorkLog.teacher_id.in_(
                db.query(User.id).filter(User.school_id == user.school_id)
            )
        )
    for w in wq.order_by(WorkLog.id.desc()).limit(5).all():
        recent.append(
            {
                "type": "日志",
                "text": (w.content or "")[:30],
                "time": w.date or "",
            }
        )
    return recent


def _dashboard_attendance(db: Session, class_ids: list) -> dict:
    """近 7 天出勤统计（总出勤率、趋势、分班）。"""
    # 注：`attendance.date` 是**业务日期**（记录出勤发生在哪一天），不是时间戳，
    # 因此按**本地日历日**比较是正确的 —— 与 created_at 类时间戳必须用数据库时钟
    # 的规则不冲突（见 docs/DEVELOPMENT.md §3.4）。
    att_start = (date.today() - timedelta(days=6)).isoformat()
    att_end = date.today().isoformat()
    att_records = []
    if class_ids:
        att_records = db.query(Attendance).filter(
            Attendance.class_id.in_(class_ids),
            Attendance.date >= att_start,
            Attendance.date <= att_end,
        ).all()
    att_status = dict.fromkeys(ATTENDANCE_STATUS, 0)
    att_trend_map = {}
    att_by_class_map = {}
    for r in att_records:
        if r.status in att_status:
            att_status[r.status] += 1
        day = att_trend_map.setdefault(r.date, dict.fromkeys(ATTENDANCE_STATUS, 0))
        if r.status in day:
            day[r.status] += 1
        c = att_by_class_map.setdefault(r.class_id, dict.fromkeys(ATTENDANCE_STATUS, 0))
        if r.status in c:
            c[r.status] += 1
    att_total = sum(att_status.values())
    # 遍历所有班级（含无考勤记录的班），确保管理员能看到每个班
    # 一次查询建 id->Classroom 映射，避免逐班 db.get 的 N+1
    att_class_map = (
        {c.id: c for c in db.query(Classroom).filter(Classroom.id.in_(class_ids)).all()}
        if class_ids else {}
    )
    att_by_class = []
    for cid in class_ids:
        cls = att_class_map.get(cid)
        st = att_by_class_map.get(cid, dict.fromkeys(ATTENDANCE_STATUS, 0))
        total_n = sum(st.values())
        att_by_class.append(
            {
                "class_id": cid,
                "class_name": cls.name if cls else "",
                "rate": round(st["出勤"] / total_n * 100, 1) if total_n else 0,
                "total": total_n,
                "status": st,
            }
        )
    att_by_class.sort(key=lambda x: x["class_id"])
    return {
        "rate": round(att_status["出勤"] / att_total * 100, 1) if att_total else 0,
        "status": att_status,
        "total": att_total,
        "trend": [
            {
                "date": d.strftime("%m-%d"),
                "rate": round(day["出勤"] / sum(day.values()) * 100, 1) if sum(day.values()) else 0,
            }
            for d, day in sorted(att_trend_map.items())
        ],
        "by_class": att_by_class,
    }


def _dashboard_identity(db: Session, user: User) -> dict:
    """当前教师身份（班主任/科任班级），用于看板专属标识。"""
    if user.role == "teacher":
        head_classes = [c.name for c in db.query(Classroom).filter(Classroom.teacher_id == user.id).all()]
        subject_ids = [ct.class_id for ct in db.query(ClassTeacher).filter(ClassTeacher.teacher_id == user.id).all()]
        subject_classes = (
            [c.name for c in db.query(Classroom).filter(Classroom.id.in_(subject_ids)).all()]
            if subject_ids else []
        )
    else:
        head_classes = []
        subject_classes = []
    return {"head_classes": head_classes, "subject_classes": subject_classes}


def platform_overview(db: Session, user: User) -> dict:
    """平台超管视角的全局统计：学校数、班级数、教师数、学生数及分校明细。"""
    schools = db.query(School).order_by(School.id).all()
    school_ids = [sc.id for sc in schools]
    # 一次聚合查询分校的班级数/学生数/教师数，避免逐校 count 的 N+1
    class_counts = (
        dict(db.query(Classroom.school_id, func.count()).filter(Classroom.school_id.in_(school_ids)).group_by(Classroom.school_id).all())
        if school_ids else {}
    )
    student_counts = (
        dict(db.query(Student.school_id, func.count()).filter(Student.school_id.in_(school_ids)).group_by(Student.school_id).all())
        if school_ids else {}
    )
    teacher_counts = (
        dict(
            db.query(User.school_id, func.count())
            .filter(User.school_id.in_(school_ids), User.role.in_(("teacher", "school_admin")))
            .group_by(User.school_id)
            .all()
        )
        if school_ids else {}
    )
    items = []
    for sc in schools:
        items.append({
            "id": sc.id,
            "name": sc.name,
            "code": sc.code,
            "status": sc.status,
            "class_count": class_counts.get(sc.id, 0),
            "student_count": student_counts.get(sc.id, 0),
            "teacher_count": teacher_counts.get(sc.id, 0),
        })
    return {
        "school_count": len(schools),
        "active_school_count": sum(1 for x in schools if x.status == "active"),
        "student_count": sum(x["student_count"] for x in items),
        "teacher_count": sum(x["teacher_count"] for x in items),
        "items": items,
    }


def platform_registration(db: Session, user: User) -> dict:
    """平台超管：查询「学生自助注册」总开关（全局作用域 school_id=None）。"""
    return {"allow_registration": is_registration_allowed(db)}


def set_platform_registration(db: Session, payload: RegistrationSetting, user: User) -> dict:
    """平台超管：开启/关闭「学生自助注册」总开关。

    全局作用域（school_id=None），跨校生效：关闭后后端注册接口拒绝注册，
    学生端登录页隐藏注册入口。写配置与审计日志在同一事务内提交。
    """
    value = "1" if payload.allow_registration else "0"
    set_global_setting(db, ALLOW_REGISTRATION_KEY, value)
    state_text = "开启" if payload.allow_registration else "关闭"
    audit(db, user, "toggle_registration", target=ALLOW_REGISTRATION_KEY, detail=f"{state_text}学生自助注册")
    db.commit()
    return {"allow_registration": payload.allow_registration}


def platform_student_device(db: Session, user: User) -> dict:
    """平台超管：查询「学生单设备在线」开关（全局作用域 school_id=None）。

    缺省开启（产品要求「后登录挤掉先登录」），因此新库 / 未初始化时也返回 True。
    """
    return {"student_single_device": is_student_single_device_enabled(db)}


def set_platform_student_device(db: Session, payload: StudentDeviceSetting, user: User) -> dict:
    """平台超管：开启/关闭「学生单设备在线」总开关。

    全局作用域（school_id=None），跨校生效：开启后学生每次登录都会作废该账号此前的
    全部会话；关闭后退回历史的多设备并存行为（运维联调退路）。写配置与审计日志在
    同一事务内提交。
    """
    value = "1" if payload.student_single_device else "0"
    set_global_setting(db, STUDENT_SINGLE_DEVICE_KEY, value)
    state_text = "开启" if payload.student_single_device else "关闭"
    audit(
        db,
        user,
        "toggle_student_single_device",
        target=STUDENT_SINGLE_DEVICE_KEY,
        detail=f"{state_text}学生单设备在线",
    )
    db.commit()
    return {"student_single_device": payload.student_single_device}
