"""在线测验 service 包（拆分自 1361 行 / 50 个函数的 ``quiz_service.py``，S-1）。

模块划分
--------
| 模块 | 职责 |
|---|---|
| ``common``  | 常量、归一化纯函数、权限判据、取数、响应序列化（**无写操作**） |
| ``crud``    | 教师侧组卷与生命周期：列表、详情、建 / 改 / 发布 / 截止 / 删 |
| ``grading`` | 客观题判分纯函数 ``judge`` + 主观题人工判分 + 答卷详情 |
| ``attempt`` | 学生侧作答三连（取卷 / 交卷 / 看结果）+ 教师侧交卷列表 |
| ``stats``   | 统计（百分制换算 + 五段分布 + 逐题正确率） |
| ``bulk``    | 题目批量导入：模板下载 + Excel 追加导入（原子，仅草稿） |
| ``ai_gen``  | AI 出题：上传材料 → 生成题目草稿（含答案，**不写库**） |

依赖方向是单向的：``common`` ← 其余四个，``grading`` ← ``attempt``。没有循环导入，
也没有任何模块反向 import router。

🔴 三条「一旦写错就白送分」的红线
1. **答案不下发**：学生取卷走 ``attempt.student_paper``，题目按白名单字段输出，
   ``answer`` / ``analysis`` 根本不进 dict。**不要**返回 ORM 对象再让前端隐藏。
2. **判分只看服务端**：``attempt.submit_quiz`` 用库里的标准答案重算，请求体里的
   任何 ``score`` / ``is_correct`` 都不采纳。
3. **得分不能超满分**：``grading.grade_attempt`` 按 ``min(提交分, 题目分值)`` 钳位，
   负数归 0 —— 钳位在服务层而非 schema，是为了让「留空 = 该题 0 分」保持 200（RBT-82）。

🔴 限时口径（刻意「不惩罚超时」）
``duration_minutes`` **不是**后端硬闸：真正的硬闸是 ``end_at``。前端按
``started_at + duration_minutes`` 显示倒计时并自动交卷；后端照收超时提交，只把
**服务端算出的** ``duration_seconds`` 落库，并给出 ``overtime`` 布尔供教师判断。
改之前请先读 ``attempt.submit_quiz`` 里 R-1 的注释。

对外 API
--------
``app/routers/quizzes.py`` 通过 ``app/services/quiz_service.py``（兼容薄壳）调用本包，
因此**函数名与签名必须保持不变**；新增函数时同步更新本文件与薄壳的 re-export。

``__all__`` 只列**对外**（路由或其他模块会直接调用）的名字。内部辅助函数
（如 ``crud.build_question`` 只被 ``create_quiz`` / ``update_quiz`` 调用）刻意不导出 ——
把内部函数写进 ``__all__`` 会让它们变成「事实上的公共 API」，以后改名就要兼容。
"""
from app.services.quiz.attempt import (
    list_attempts,
    my_result,
    student_paper,
    submit_quiz,
)
from app.services.quiz.bulk import (
    download_question_template,
    import_questions,
)
from app.services.quiz.crud import (
    close_quiz,
    create_quiz,
    delete_quiz,
    get_quiz,
    list_quizzes,
    publish_quiz,
    update_quiz,
)
from app.services.quiz.ai_gen import ai_status, generate_draft
from app.services.quiz.grading import attempt_detail, grade_attempt, judge
from app.services.quiz.stats import quiz_stats

__all__ = [
    # 教师侧
    "list_quizzes",
    "get_quiz",
    "create_quiz",
    "update_quiz",
    "publish_quiz",
    "close_quiz",
    "delete_quiz",
    "list_attempts",
    "attempt_detail",
    "grade_attempt",
    "quiz_stats",
    # 题目导入 / AI 出题
    "download_question_template",
    "import_questions",
    "ai_status",
    "generate_draft",
    # 学生侧
    "student_paper",
    "submit_quiz",
    "my_result",
    # 纯函数（无副作用，供单测直接构造题目调用）
    "judge",
]
