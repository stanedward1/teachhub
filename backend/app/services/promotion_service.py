"""学年升班：预览 + 执行。

为什么不是「删旧班建新班」
------------------------
本系统的班级是**一个年级班号**（``Classroom.code`` + ``Classroom.grade``，如
「2508 / 一年级」），学生通过 ``students.class_id`` 挂在班里；作业、考勤、成绩、
座位、课表全部按 ``class_id`` 长期留存。因此「升班」= 把这个班级的年级标签推进一档，
**不是**新建班级再搬学生 —— 后者会让所有历史数据指向一个「已不存在的班」，
且 ``Classroom`` 上的 ``(school_id, code)`` 唯一约束也不允许同码并存。

于是本模块只做三件事：

1. ``promote``：``grade`` 推进到序列中的下一档；
2. ``graduate``：序列最后一档 ⇒ ``is_graduated = True``（学生留在班里，历史不动；
   ``permissions.ensure_student_operable`` 会据此封禁后续业务操作）；
3. ``skip``：年级为空 / 不在序列中 / 已毕业 —— **跳过并说明原因，绝不猜**。

🔴 为什么必须「预览 → 确认 → 执行」，且执行只收 class_ids
--------------------------------------------------------
旧实现 ``admin_service.upgrade_grade`` 直接 ``db.query(Classroom).all()`` 然后逐个
``grade + 1``，问题有三：

* **跨校**：平台超管调用时租户上下文为 NULL，``.all()`` 不过滤 ⇒ 一次点击升级了
  **全平台所有学校**的班级；
* **越界**：序列写到「六年级」，三年级会变成「四年级」——中职三年制下这是错的，
  应该是毕业；
* **不可控**：NULL 年级静默跳过、无预览、无回滚、审计里只有一句「升级班级数=N」。

新实现让执行接口**只收 ``class_ids``**，服务端按**当前库状态重新计算**每个班该
promote 还是 graduate。这样「预览之后又有人改了班级」也不会执行出错误结果 ——
比「让前端把 new_grade 传回来再信任它」安全一个量级（TOCTOU）。

🔴 刻意不动 ``settings`` 里的 ``grade`` / ``semester``
----------------------------------------------------
``grade`` 是「当前年级」、``semester`` 是自由文本（如「2025-2026 学年第一学期」）。
升班后该填什么取决于学校口径（新学期是一年级入学还是全年级推进、学年第几学期），
自动推断必然有一半场景是错的，而写错的是**全校生效的配置**。因此预览里给出
``settings_hint`` 把这两项现值亮出来，由管理员到「系统设置」自己改。
"""
from __future__ import annotations

import json
import logging
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import audit
from app.models import Classroom, School, Setting, Student
from app.permissions import is_platform_admin, resolve_school_id_or_400

logger = logging.getLogger("teachhub.promotion")

# 默认年级序列（中职三年制）。学校可在 ``settings`` 里用 key=``grade_sequence``
# 覆盖，值为 JSON 数组，如 ``["一年级","二年级","三年级","四年级"]``。
DEFAULT_GRADE_SEQUENCE: tuple[str, ...] = ("一年级", "二年级", "三年级")

# 允许的动作
_ACTIONS = ("promote", "graduate", "skip")


# ---------------- 年级序列 ----------------

def grade_sequence(db: Session, school_id: int) -> list[str]:
    """取本校的年级序列；缺失或格式非法时回落默认值。

    非法配置**不报错**而是回落 + 记 warning：这条配置是「可选覆盖」，
    配错了不该让升班功能整体不可用（但也不能静默用错序列，所以记日志）。
    """
    row = (
        db.query(Setting)
        .filter(Setting.school_id == school_id, Setting.key == "grade_sequence")
        .first()
    )
    raw = (row.value or "").strip() if row else ""
    if not raw:
        return list(DEFAULT_GRADE_SEQUENCE)
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("学校#%s 的 grade_sequence 不是合法 JSON，已回落默认序列：%r", school_id, raw)
        return list(DEFAULT_GRADE_SEQUENCE)
    if not isinstance(parsed, list):
        logger.warning("学校#%s 的 grade_sequence 不是数组，已回落默认序列", school_id)
        return list(DEFAULT_GRADE_SEQUENCE)
    cleaned = [str(x).strip() for x in parsed if str(x).strip()]
    # 去重保序（重复的年级会让「下一档」产生歧义）
    seen, ordered = set(), []
    for g in cleaned:
        if g not in seen:
            seen.add(g)
            ordered.append(g)
    if len(ordered) < 2:
        logger.warning("学校#%s 的 grade_sequence 少于 2 档，已回落默认序列", school_id)
        return list(DEFAULT_GRADE_SEQUENCE)
    return ordered


# ---------------- 计划计算（纯函数） ----------------

def plan_for_class(cls: Classroom, sequence: list[str]) -> dict:
    """算出单个班级的升班动作。**不读库、不写库**，便于单测与预览复用。

    返回 ``{"action": ..., "new_grade": ..., "reason": ...}``。
    """
    if cls.is_graduated:
        return {"action": "skip", "new_grade": None, "reason": "该班级已毕业"}

    grade = (cls.grade or "").strip()
    if not grade:
        return {
            "action": "skip",
            "new_grade": None,
            "reason": "班级未设置年级（在「班级管理」补全年级后即可升班）",
        }
    if grade not in sequence:
        return {
            "action": "skip",
            "new_grade": None,
            "reason": f"年级「{grade}」不在升班序列（{'→'.join(sequence)}）中",
        }

    idx = sequence.index(grade)
    if idx == len(sequence) - 1:
        return {"action": "graduate", "new_grade": None, "reason": None}
    return {"action": "promote", "new_grade": sequence[idx + 1], "reason": None}


def _student_counts(db: Session, class_ids: list[int]) -> dict[int, int]:
    """一次 GROUP BY 取各班在读人数（排除退学），避免逐班 count。"""
    if not class_ids:
        return {}
    rows = db.execute(
        select(Student.class_id, func.count())
        .where(Student.class_id.in_(class_ids), Student.is_dropped_out.is_(False))
        .group_by(Student.class_id)
    )
    return {cid: int(n or 0) for cid, n in rows}


def _school_or_404(db: Session, school_id: int) -> School:
    school = db.get(School, school_id)
    if school is None:
        raise HTTPException(status_code=404, detail="学校不存在")
    return school


def _resolve_school(db: Session, user, requested_school_id: int | None) -> int | None:
    """解析本次操作的学校范围。

    在 ``permissions.resolve_school_id_or_400`` 之上加一条：**非超管显式传了别校
    ``school_id`` 时直接 403**。原函数对这种情况是「取自己的 school_id、忽略入参」，
    用在写接口上没问题，但用在**预览**这种读接口上会变成
    「明明勾的是乙校，看到的却是甲校的计划」—— 教师会照着错误的预览点确认。
    这与前端 ``useClassOptions`` 的「换班失败→下拉 B 班、数字还是 A 班」是同一类缺陷。
    """
    if requested_school_id is not None and not is_platform_admin(user):
        if requested_school_id != user.school_id:
            raise HTTPException(status_code=403, detail="无权查看其他学校的数据")
    return resolve_school_id_or_400(db, user, requested_school_id)


def _settings_hint(db: Session, school_id: int) -> dict:
    """把「升班不会自动改、但通常要跟着改」的配置现值带出来，避免管理员忘掉。"""
    rows = db.query(Setting).filter(
        Setting.school_id == school_id, Setting.key.in_(("grade", "semester"))
    ).all()
    current = {r.key: r.value for r in rows}
    return {
        "grade": current.get("grade"),
        "semester": current.get("semester"),
        "note": "升班不会自动修改「当前年级」与「学期名称」，请到系统设置按需调整",
    }


# ---------------- 预览 ----------------

def preview_promotion(db: Session, user, school_id: int | None = None) -> dict:
    """预览升班计划（只读）。

    平台超管必须显式指定 ``school_id``（``resolve_school_id_or_400``）——
    这正是旧实现最危险的地方：超管一键升级全平台。
    """
    sid = _resolve_school(db, user, school_id)
    if sid is None:
        # resolve_school_id_or_400 对超管未传值时已抛 400；走到这里只可能是
        # 校内管理员本身没有 school_id（脏数据），按不存在处理而不是全校放行。
        raise HTTPException(status_code=400, detail="无法确定学校范围")
    school = _school_or_404(db, sid)
    sequence = grade_sequence(db, sid)

    classes = list(
        db.execute(select(Classroom).where(Classroom.school_id == sid).order_by(Classroom.code, Classroom.id)).scalars()
    )
    counts = _student_counts(db, [c.id for c in classes])

    items = []
    for cls in classes:
        plan = plan_for_class(cls, sequence)
        items.append(
            {
                "class_id": cls.id,
                "class_name": cls.name,
                "class_code": cls.code,
                "grade": cls.grade,
                "is_graduated": bool(cls.is_graduated),
                "student_count": counts.get(cls.id, 0),
                **plan,
            }
        )

    summary = {
        "promote": len([i for i in items if i["action"] == "promote"]),
        "graduate": len([i for i in items if i["action"] == "graduate"]),
        "skip": len([i for i in items if i["action"] == "skip"]),
        "total": len(items),
        "students_promoted": sum(
            i["student_count"] for i in items if i["action"] == "promote"
        ),
        "students_graduated": sum(
            i["student_count"] for i in items if i["action"] == "graduate"
        ),
    }
    return {
        "school_id": sid,
        "school_name": school.name,
        "grade_sequence": sequence,
        "items": items,
        "summary": summary,
        "settings_hint": _settings_hint(db, sid),
    }


# ---------------- 执行 ----------------

def _parse_target(payload: dict) -> tuple[list[int] | None, dict[int, str | None]]:
    """解析「做哪些班」与「预览时看到的年级」。

    返回 ``(class_ids, expected)``；``class_ids`` 为 ``None`` 表示本校全部班级。
    ``expected`` 只包含调用方显式给了 ``grade`` 的班级（没给就不做乐观并发校验）。
    """
    raw_classes = payload.get("classes")
    if raw_classes is not None:
        if not isinstance(raw_classes, list):
            raise HTTPException(status_code=400, detail="classes 应为数组")
        ids: list[int] = []
        expected: dict[int, str | None] = {}
        for item in raw_classes:
            if not isinstance(item, dict):
                raise HTTPException(status_code=400, detail="classes 每项应为对象")
            cid = item.get("class_id")
            if isinstance(cid, bool) or not isinstance(cid, int):
                raise HTTPException(status_code=400, detail="classes 缺少合法的 class_id")
            ids.append(cid)
            if "grade" in item:
                grade = item.get("grade")
                expected[cid] = grade.strip() if isinstance(grade, str) else None
        return (ids or None), expected

    raw_ids = payload.get("class_ids")
    if raw_ids in (None, []):
        return None, {}
    if not isinstance(raw_ids, list):
        raise HTTPException(status_code=400, detail="class_ids 应为数组")
    ids = []
    for cid in raw_ids:
        if isinstance(cid, bool) or not isinstance(cid, int):
            raise HTTPException(status_code=400, detail="class_ids 只能包含整数班级 ID")
        ids.append(cid)
    return (ids or None), {}


def execute_promotion(
    db: Session, payload: dict, user, school_id: int | None = None
) -> dict:
    """执行升班。

    请求体（二选一，``classes`` 优先）::

        {"classes": [{"class_id": 1, "grade": "一年级"}, ...],   # 推荐：带预览时的年级
         "class_ids": [1, 2, 3],                                 # 旧式：只给 id
         "school_id": 1}                                         # 仅平台超管需要

    🔴 ``class_ids`` 只决定「做哪些班」，**动作由服务端按当前库状态重算**
    （见模块 docstring）。前端传什么 ``new_grade`` 都不采纳。
    整个操作在**一个事务**里完成：任一班级状态非法 ⇒ 全不生效。

    🔴 为什么还要 ``grade``（乐观并发）
    ----------------------------------
    升班是「每年做一次」的动作，「库里已经升过一档」和「今年还没升」在数据库里
    长得一模一样，服务端无法自行分辨。于是**连点两次确认就是连升两档** ——
    探针实测复现：一年级 → 二年级 → 三年级，一届学生被连推两级。
    因此带上下发预览里看到的 ``grade``：与当前库值不符即 409「请重新预览」。
    这同时覆盖了两种真实竞态：按钮双击、以及预览后别人又改了班级。
    只给 ``class_ids`` 时不做该校验（``auto_execute`` 走这条，用于旧接口）。
    """
    sid = _resolve_school(db, user, payload.get("school_id") or school_id)
    if sid is None:
        raise HTTPException(status_code=400, detail="无法确定学校范围")
    school = _school_or_404(db, sid)
    sequence = grade_sequence(db, sid)

    class_ids, expected = _parse_target(payload)

    stmt = select(Classroom).where(Classroom.school_id == sid).order_by(Classroom.code, Classroom.id)
    if class_ids is not None:
        stmt = stmt.where(Classroom.id.in_(class_ids))
    classes = list(db.execute(stmt).scalars())

    if class_ids is not None:
        found = {c.id for c in classes}
        missing = [cid for cid in class_ids if cid not in found]
        if missing:
            # 不属于本校的 id 与「不存在」用同一句话：不泄露其他学校班级是否存在
            raise HTTPException(
                status_code=400,
                detail=f"以下班级不属于本校或不存在：{', '.join(str(m) for m in missing)}",
            )
    if not classes:
        raise HTTPException(status_code=400, detail="该校还没有班级，无需升班")

    stale = [
        c for c in classes
        if c.id in expected and (c.grade or "").strip() != (expected[c.id] or "").strip()
    ]
    if stale:
        names = "、".join(f"{c.name}（现为「{c.grade or '未设置'}」）" for c in stale[:5])
        raise HTTPException(
            status_code=409,
            detail=f"班级年级已变化，请重新预览后再确认：{names}",
        )

    counts = _student_counts(db, [c.id for c in classes])
    promoted, graduated, skipped = [], [], []
    for cls in classes:
        plan = plan_for_class(cls, sequence)
        if plan["action"] == "promote":
            promoted.append(
                {
                    "class_id": cls.id,
                    "class_name": cls.name,
                    "from_grade": cls.grade,
                    "to_grade": plan["new_grade"],
                    "student_count": counts.get(cls.id, 0),
                }
            )
            cls.grade = plan["new_grade"]
        elif plan["action"] == "graduate":
            graduated.append(
                {
                    "class_id": cls.id,
                    "class_name": cls.name,
                    "grade": cls.grade,
                    "student_count": counts.get(cls.id, 0),
                }
            )
            cls.is_graduated = True
        else:
            skipped.append(
                {
                    "class_id": cls.id,
                    "class_name": cls.name,
                    "grade": cls.grade,
                    "reason": plan["reason"],
                }
            )

    if not promoted and not graduated:
        # 没有任何可执行动作时**不 commit**：避免「点了确认但什么也没发生」
        # 还留下一条成功审计。明确告知原因，比返回 200 {} 诚实。
        reason = skipped[0]["reason"] if skipped else "没有需要升班的班级"
        raise HTTPException(status_code=409, detail=f"没有可执行的升班动作：{reason}")

    detail = "；".join(
        [f"{p['class_name']} {p['from_grade']}→{p['to_grade']}" for p in promoted]
        + [f"{g['class_name']} 毕业" for g in graduated]
    )
    audit(
        db,
        user,
        "promote_grades",
        target=f"学年升班-{school.name}",
        detail=detail[:500],
    )
    db.commit()

    return {
        "promoted": promoted,
        "graduated": graduated,
        "skipped": skipped,
        "summary": {
            "promote": len(promoted),
            "graduate": len(graduated),
            "skip": len(skipped),
            "students_promoted": sum(p["student_count"] for p in promoted),
            "students_graduated": sum(g["student_count"] for g in graduated),
        },
        "settings_hint": _settings_hint(db, sid),
    }


def auto_execute(db: Session, user, school_id: int | None = None) -> dict:
    """执行本校全部班级的升班（无选择）。

    保留这条路径是给旧接口 ``POST /api/settings/upgrade-grade`` 用的 —— 前端
    「系统设置」页的按钮还在调它。语义已从「无条件 +1」改为「按预览计划执行」，
    因此**不会再跨校、也不会把三年级升成四年级**。
    """
    return execute_promotion(db, {}, user, school_id)
