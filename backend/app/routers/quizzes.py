"""在线测验路由（薄壳）。

仅声明路由、注入依赖、解析参数、调用 ``quiz_service``、返回。
全部业务逻辑（组卷校验、判分、统计口径）见 ``app/services/quiz_service.py``。

分组
----
- ``/api/quizzes``                 教师：组卷、发布、截止、删除、列表、详情
- ``/api/quizzes/{id}/attempts``   教师：交卷列表、人工判主观题
- ``/api/quizzes/{id}/stats``      教师：统计
- ``/api/quizzes/{id}/start|submit|result``  学生：作答三连
"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import get_current_user, require_student, require_teacher
from app.schemas import GradeIn, QuizCreateIn, QuizSubmitIn, QuizUpdateIn
from app.services import quiz_service

router = APIRouter(prefix="/api/quizzes", tags=["在线测验"])


def _payload_dict(payload) -> dict:
    """schema → service 需要的 dict。

    ``exclude_unset=True`` 是**语义要求**而不是省事：``update_quiz`` 靠
    ``"title" in payload`` 判断「这次要不要改标题」，全量 dump 会把没传的字段
    一并带上 None，把「不改」变成「改成空」。
    """
    return payload.model_dump(exclude_unset=True)


# ---------------- 教师侧 ----------------
@router.get("")
def list_quizzes(
    class_id: int | None = None,
    status: str | None = None,
    keyword: str = "",
    page: int | None = Query(None, ge=1),
    page_size: int | None = Query(None, ge=1),
    # 用 get_current_user 而不是 require_teacher：学生也要看「老师发布了哪些测验」，
    # 由 service 按角色收窄（学生只能看到本班已发布/已截止的）。
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return quiz_service.list_quizzes(
        db, user, class_id=class_id, status=status, keyword=keyword, page=page, page_size=page_size
    )


@router.post("")
def create_quiz(
    payload: QuizCreateIn, user=Depends(require_teacher), db: Session = Depends(get_db)
):
    return quiz_service.create_quiz(db, _payload_dict(payload), user)


@router.get("/{quiz_id}")
def get_quiz(quiz_id: int, user=Depends(get_current_user), db: Session = Depends(get_db)):
    return quiz_service.get_quiz(db, quiz_id, user)


@router.put("/{quiz_id}")
def update_quiz(
    quiz_id: int, payload: QuizUpdateIn, user=Depends(require_teacher), db: Session = Depends(get_db)
):
    return quiz_service.update_quiz(db, quiz_id, _payload_dict(payload), user)


@router.delete("/{quiz_id}")
def delete_quiz(quiz_id: int, user=Depends(require_teacher), db: Session = Depends(get_db)):
    return quiz_service.delete_quiz(db, quiz_id, user)


@router.post("/{quiz_id}/publish")
def publish_quiz(quiz_id: int, user=Depends(require_teacher), db: Session = Depends(get_db)):
    return quiz_service.publish_quiz(db, quiz_id, user)


@router.post("/{quiz_id}/close")
def close_quiz(quiz_id: int, user=Depends(require_teacher), db: Session = Depends(get_db)):
    return quiz_service.close_quiz(db, quiz_id, user)


@router.get("/{quiz_id}/attempts")
def list_attempts(
    quiz_id: int,
    page: int | None = Query(None, ge=1),
    page_size: int | None = Query(None, ge=1),
    user=Depends(require_teacher),
    db: Session = Depends(get_db),
):
    return quiz_service.list_attempts(db, quiz_id, user, page=page, page_size=page_size)


@router.get("/{quiz_id}/attempts/{attempt_id}")
def attempt_detail(
    quiz_id: int,
    attempt_id: int,
    user=Depends(require_teacher),
    db: Session = Depends(get_db),
):
    """单份答卷详情（判分弹窗用）：题干 + 标准答案 + 学生作答 + 当前得分。"""
    return quiz_service.attempt_detail(db, quiz_id, attempt_id, user)


@router.post("/{quiz_id}/attempts/{attempt_id}/grade")
def grade_attempt(
    quiz_id: int,
    attempt_id: int,
    payload: GradeIn,
    user=Depends(require_teacher),
    db: Session = Depends(get_db),
):
    return quiz_service.grade_attempt(db, quiz_id, attempt_id, _payload_dict(payload), user)


@router.get("/{quiz_id}/stats")
def quiz_stats(quiz_id: int, user=Depends(require_teacher), db: Session = Depends(get_db)):
    return quiz_service.quiz_stats(db, quiz_id, user)


# ---------------- 学生侧 ----------------
@router.post("/{quiz_id}/start")
def start_quiz(quiz_id: int, user=Depends(require_student), db: Session = Depends(get_db)):
    """开始作答（幂等：重复调用返回同一份作答记录，刷新页面不会重置计时）。"""
    return quiz_service.student_paper(db, quiz_id, user)


@router.post("/{quiz_id}/submit")
def submit_quiz(
    quiz_id: int, payload: QuizSubmitIn, user=Depends(require_student), db: Session = Depends(get_db)
):
    return quiz_service.submit_quiz(db, quiz_id, _payload_dict(payload), user)


@router.get("/{quiz_id}/result")
def my_result(quiz_id: int, user=Depends(require_student), db: Session = Depends(get_db)):
    return quiz_service.my_result(db, quiz_id, user)
