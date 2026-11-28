"""兼容薄壳：实现已拆到 :mod:`app.services.quiz` 包内。

拆分理由（S-1，2026-11-26）：本文件原是 **1381 行 / 50 个函数**的单体，组卷校验、
判分纯函数、CRUD、统计、序列化混在一起（最长函数 ``grade_attempt`` 129 行），
典型的「杂物抽屉」。现按职责拆为：

- :mod:`app.services.quiz.common`  常量 / 归一化 / 权限 / 取数 / 序列化
- :mod:`app.services.quiz.crud`    教师侧组卷与生命周期
- :mod:`app.services.quiz.grading` 判分（纯函数 ``judge`` 可单测）
- :mod:`app.services.quiz.attempt` 学生作答 + 教师看答卷
- :mod:`app.services.quiz.stats`   统计

保留本文件的原因：``app/routers/quizzes.py`` 用 ``from app.services import quiz_service``
调用，改导入路径没有收益，反而让历史 traceback / 审计记录对不上。三条业务红线
（答案不下发 / 判分只看服务端 / 得分不超满分）与限时口径已写在
:mod:`app.services.quiz` 的包 docstring 里。

🔴 新增或改名函数时**必须**同时更新 ``app/services/quiz/__init__.py`` 的导入与
``__all__``，否则路由会在调用期拿到 ``AttributeError``（import 期不报错，
因为 ``import *`` 只展开当时 ``__all__`` 里的名字）。
"""
from app.services.quiz import *  # noqa: F401,F403
from app.services.quiz import __all__ as __all__  # noqa: F401
