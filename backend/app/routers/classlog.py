"""班级日志路由层（B1 分层）。

仅保留：路由声明、依赖注入、参数解析、调用 ``classlog_service``、返回。
业务逻辑与数据访问见 ``app/services/classlog_service.py``。
"""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.constants import DEFAULT_PAGE_SIZE
from app.database import get_db
from app.deps import require_teacher, get_current_user
from app.models import ClassPlan, TeacherPlan, User
from app.schemas import (
    ActivityCreateIn,
    OkOut,
    PerformanceIn,
    PerformanceListOut,
    PerformanceOut,
    PlanCreateIn,
    PlanUpdateIn,
    ReturnRecordIn,
    ReturnRecordListOut,
    ReturnRecordOut,
    ScheduleCreateIn,
    ScheduleUpdateIn,
    StudentCommentCreateIn,
    StudentCommentListOut,
    StudentCommentOut,
    StudentCommentUpdateIn,
    TalkIn,
    TalkListOut,
    TalkOut,
    WorkLogIn,
    WorkLogUpdateIn,
)
from app.services import classlog_service

router = APIRouter(prefix="/api", tags=["班级日志"])

dep = require_teacher


# ---------------- 工作日志 ----------------
@router.get("/work-logs")
def list_work_logs(page: int = 1, page_size: int = DEFAULT_PAGE_SIZE, order: str = "", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.list_work_logs(db, page, page_size, user, order)


@router.post("/work-logs")
def create_work_log(payload: WorkLogIn, user=Depends(dep), db: Session = Depends(get_db)):
    return classlog_service.create_work_log(db, user, payload)


@router.put("/work-logs/{log_id}")
def update_work_log(log_id: int, payload: WorkLogUpdateIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.update_work_log(db, log_id, payload.model_dump(exclude_unset=True), user)


@router.delete("/work-logs/{log_id}", response_model=OkOut)
def delete_work_log(log_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.delete_work_log(db, log_id, user)


# ---------------- 班级计划 / 教师计划 ----------------
def _plan_routes(model, prefix):
    @router.get(f"/{prefix}")
    def list_plans(page: int = 1, page_size: int = DEFAULT_PAGE_SIZE, plan_type: str = "", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
        return classlog_service.list_plans(db, model, page, page_size, plan_type, user)

    @router.post(f"/{prefix}")
    def create_plan(payload: PlanCreateIn, user=Depends(dep), db: Session = Depends(get_db)):
        return classlog_service.create_plan(db, model, user, payload.model_dump(exclude_unset=True))

    @router.put(f"/{prefix}/{{item_id}}")
    def update_plan(item_id: int, payload: PlanUpdateIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
        return classlog_service.update_plan(db, model, item_id, payload.model_dump(exclude_unset=True), user)

    @router.delete(f"/{prefix}/{{item_id}}", response_model=OkOut)
    def delete_plan(item_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
        return classlog_service.delete_plan(db, model, item_id, user)


_plan_routes(ClassPlan, "class-plans")
_plan_routes(TeacherPlan, "teacher-plans")


# ---------------- 课程表 ----------------
@router.get("/schedules")
def list_schedules(class_id: int | None = None, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.list_schedules(db, class_id, user)


@router.post("/schedules")
def create_schedule(payload: ScheduleCreateIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.create_schedule(db, payload.model_dump(exclude_unset=True), user)


@router.put("/schedules/{schedule_id}")
def update_schedule(schedule_id: int, payload: ScheduleUpdateIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.update_schedule(db, schedule_id, payload.model_dump(exclude_unset=True), user)


@router.delete("/schedules/{schedule_id}", response_model=OkOut)
def delete_schedule(schedule_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.delete_schedule(db, schedule_id, user)


# ---------------- 班级活动 ----------------
@router.get("/activities")
def list_activities(page: int = 1, page_size: int = DEFAULT_PAGE_SIZE, order: str = "", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.list_activities(db, page, page_size, user, order)


@router.post("/activities")
def create_activity(payload: ActivityCreateIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.create_activity(db, payload.model_dump(exclude_unset=True), user)


@router.delete("/activities/{activity_id}", response_model=OkOut)
def delete_activity(activity_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.delete_activity(db, activity_id, user)


# ---------------- 师生谈心 ----------------
@router.get("/talks", response_model=TalkListOut)
def list_talks(page: int = 1, page_size: int = DEFAULT_PAGE_SIZE, student_id: int | None = None, class_id: int | None = None, order: str = "", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.list_talks(db, page, page_size, student_id, class_id, user, order)


@router.post("/talks", response_model=TalkOut)
def create_talk(payload: TalkIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.create_talk(db, payload, user)


@router.delete("/talks/{talk_id}", response_model=OkOut)
def delete_talk(talk_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.delete_talk(db, talk_id, user)


# ---------------- 返校记录 ----------------
@router.get("/return-records", response_model=ReturnRecordListOut)
def list_return_records(page: int = 1, page_size: int = DEFAULT_PAGE_SIZE, student_id: int | None = None, class_id: int | None = None, order: str = "", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.list_return_records(db, page, page_size, student_id, class_id, user, order)


@router.post("/return-records", response_model=ReturnRecordOut)
def create_return_record(payload: ReturnRecordIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.create_return_record(db, payload, user)


@router.delete("/return-records/{record_id}", response_model=OkOut)
def delete_return_record(record_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.delete_return_record(db, record_id, user)


# ---------------- 学生表现 ----------------
@router.get("/performances", response_model=PerformanceListOut)
def list_performances(page: int = 1, page_size: int = DEFAULT_PAGE_SIZE, student_id: int | None = None, class_id: int | None = None, ptype: str = "", order: str = "", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.list_performances(db, page, page_size, student_id, class_id, ptype, user, order)


# 必须声明在 `/performances/{performance_id}` 之前：否则 "summary" 会被当成路径参数匹配掉
@router.get("/performances/summary")
def summarize_performances(student_id: int | None = None, class_id: int | None = None, ptype: str = "", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """筛选范围内的积分汇总（净变动 / 加分 / 扣分 / 记录数 / 涉及学生数）。"""
    return classlog_service.summarize_performances(db, student_id, class_id, ptype, user)


@router.post("/performances", response_model=PerformanceOut)
def create_performance(payload: PerformanceIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # 用请求模型做类型校验（points 非数字 → 422），再转 dict 交服务层，
    # 保持服务层 `.get(...)` 的既有取值语义不变。
    return classlog_service.create_performance(db, payload.model_dump(), user)


@router.delete("/performances/{performance_id}", response_model=OkOut)
def delete_performance(performance_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.delete_performance(db, performance_id, user)


# ---------------- 学生评语 ----------------
@router.get("/student-comments/suggest")
def suggest_student_comment(student_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """基于学生已有数据（成绩/表现/考勤/积分）生成评语草稿，供教师参考编辑。"""
    return classlog_service.suggest_student_comment(db, student_id, user)


@router.get("/student-comments", response_model=StudentCommentListOut)
def list_student_comments(page: int = 1, page_size: int = DEFAULT_PAGE_SIZE, student_id: int | None = None, class_id: int | None = None, order: str = "", user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.list_student_comments(db, page, page_size, student_id, class_id, user, order)


@router.post("/student-comments", response_model=StudentCommentOut)
def create_student_comment(payload: StudentCommentCreateIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.create_student_comment(db, payload.model_dump(exclude_unset=True), user)


@router.put("/student-comments/{comment_id}", response_model=StudentCommentOut)
def update_student_comment(comment_id: int, payload: StudentCommentUpdateIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.update_student_comment(db, comment_id, payload.model_dump(exclude_unset=True), user)


@router.delete("/student-comments/{comment_id}", response_model=OkOut)
def delete_student_comment(comment_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return classlog_service.delete_student_comment(db, comment_id, user)
