"""AI 额度日表的**唯一**原子预留原语（成本护栏的地基）。

背景：项目里有 **5 张**结构同构的「每日调用计数」表，分别承载批改 / 学伴的
平台池、每生池、校级池：

======================  ==========================  ==============================
链路                    表模型                       定位键
======================  ==========================  ==============================
批改 · 平台池           ``AiUsageDaily``             ``(day)``
批改 · 校级池           ``AiUsageDailySchool``       ``(day, school_id)``
学伴 · 平台池           ``AiUsageDailyCompanion``    ``(day)``
学伴 · 每生池           ``AiCompanionUsageDailyStudent``  ``(day, student_id)``
学伴 · 校级池           ``AiUsageDailyCompanionSchool``   ``(day, school_id)``
======================  ==========================  ==============================

五者的「加锁 → 无行则建行 → 额度内自增」骨架**逐字同构**（改造前是 5 份复制粘贴）。
本模块把这套骨架收敛成**一个**原语 ``reserve_daily_row``，各调用方只保留自己的
「前置闸门」（开关 / 未配置 / 上限 <= 0 等语义各表不同，**必须留在调用方**）。

三条设计约束（写入本模块，改动前请先读完）：

🔴 **S19 原子性**：定位查询带 ``SELECT ... FOR UPDATE``，在锁内重读并只在额度内自增，
把「检查剩余额度 + 占用额度」合成为一个原子操作 —— 消除并发请求各自按同一份剩余额度
满额外呼导致的**超发**（额度是唯一成本刹车，超发即护栏失效）。
⚠️ **SQLite 不支持 ``FOR UPDATE`` 子句，SQLAlchemy 会静默忽略** —— 单线程测试环境下
语义仍然正确；**并发正确性依赖 MySQL 行锁**，SQLite 多线程场景下**不保证**。切勿因为
「测试都过了」就认为 SQLite 下也具备并发安全性。

🔴 **S20 首次建行兜底**：并发首次调用会撞 ``(day, …)`` 唯一键，故用 ``begin_nested()``
（SAVEPOINT）包住 ``INSERT + flush()``：撞键时 SQLAlchemy **只回滚到保存点**，外层事务里
已做的其他工作不受影响，随后重读即可；重读后仍无行才返回 0。
⚠️ 撞键后**绝不能再调 ``db.rollback()``**（RBT-139）：那是**整会话回滚**，会把调用方尚未
提交的工作一起抹掉，与本节承诺正好相反。保存点已自动回滚，会话可直接继续用。
⚠️ 只有**唯一键冲突**才算「并发建行」（RBT-142）：外键违反 / NOT NULL 等是数据本身有问题，
必须记日志并抛出（见 ``_is_duplicate_key``），不能 ``return 0`` —— 否则调用方会把
「数据错误」显示成「今日额度已用完」，用户被误导去等明天，且日志里什么都没留下。

🔴 **S21 只增不减**：预留即代表**将要发生**一次外呼；随后失败 / 超时 / 任务被取消也
**不回退**。这是成本护栏应有的方向 —— 「宁可少答，不可超支」。任何「顺手退还」的改动
都会破坏 S21，请勿添加。

🔴 **本模块绝不外呼**：只碰数据库。这里的 import 里**不许**出现任何 AI 外呼客户端模块，
也不许出现 HTTP 客户端；函数签名里**不许**出现外呼参数（凭证对象、消息列表、token 预算
等一律不准）；更**不许**把它包装成 ``guarded_call()`` 之类的通用外呼包装（连钩子 / 回调
参数都不要留）。理由：本项目的外呼出口恰好 3 处受控（批改的 ``_call_model``、学伴的
``ask``、连接测试的 ``test_connection``）—— 一旦这里长出第 4 个入口，成本护栏与超时 /
重试口径就全散了。
"""
import logging

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


def _is_duplicate_key(exc: IntegrityError) -> bool:
    """``IntegrityError`` 是否为「唯一键冲突」（可安全重读），而非其他完整性错误。

    🔴 判定必须精确（RBT-142）：``except IntegrityError`` 会把**外键违反**（MySQL 1452 /
    SQLite "FOREIGN KEY constraint failed"）与 **NOT NULL** 一起吃进来。那不是「并发
    首次建行」，而是**数据本身有问题**；若一并 ``return 0``，调用方会把它翻译成
    「今日额度已用完 / 太忙」，用户被误导去等明天，真正的数据缺陷连日志都没有。

    判据：pymysql 的 errno ``1062``（Duplicate entry），或 message 含
    ``duplicate entry`` / ``unique constraint``。
    """
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", ()) or ()
    if args and args[0] == 1062:
        return True
    text = str(orig or exc).lower()
    return "duplicate entry" in text or "unique constraint" in text


def reserve_daily_row(
    db: Session,
    model,
    *,
    key_filters: dict,
    limit: int,
    n: int,
    create_extra: dict | None = None,
) -> int:
    """**原子**预留某张日表的 ``n`` 次额度，返回实际预留成功的次数（<= n）。

    调用方负责算好当日上限并完成自己的前置闸门（开关、未配置 = 不限、上限 <= 0 等），
    本函数只做「加锁 + 建行兜底 + 额度内自增」这三件与表无关的事。

    Args:
        db: SQLAlchemy 会话。函数内部会 ``commit()``（与改造前 5 份实现一致）。
        model: 日表模型类（如 ``AiUsageDaily``）。需具备 ``day`` / ``call_count`` 列。
        key_filters: 定位当行的等值条件，**必须含 ``day``**，例如
            ``{"day": day, "student_id": student_id}``。字典的键即模型列名；
            建行时这些键值同时作为新行的列值。
        limit: 调用方已算好的**当日上限**（约定 > 0；<= 0 视为今日停发，直接返回 0）。
        n: 本次想预留的次数（约定 > 0；<= 0 直接返回 0）。
        create_extra: 仅**建行**时需要的额外列（如 ``{"school_id": school_id}``）。
            已存在的行**不会**被这些值更新 —— 它们只用于首次 INSERT。

    Returns:
        实际预留成功的次数：``max(0, min(n, limit - used))``。当日已用满、或建行后仍
        读不到行（极端并发 + 唯一键抖动）时返回 0。

    Note:
        ``SELECT ... FOR UPDATE`` 在 SQLite 下被静默忽略，并发正确性依赖 MySQL 行锁
        （详见模块 docstring 的 S19 说明）。
    """
    if n <= 0:
        return 0
    if limit <= 0:
        # 上限 <= 0 = 今日停发（合法配置）。调用方通常已拦，这里再兜一层，
        # 保证原语自身「绝不在上限为 0 时写入」。
        return 0

    if "day" not in key_filters:
        # RDB-100：漏传 day 会让条件退化成「匹配任意当行」，静默改错一整天/整张表的计数
        raise ValueError(
            f"key_filters 必须包含 'day'（日表的定位键），实际为 {key_filters!r}"
        )
    if create_extra:
        overlap = set(key_filters) & set(create_extra)
        if overlap:
            # RDB-100：重叠时 `{**key_filters, ..., **create_extra}` 会用 create_extra 静默覆盖定位值
            raise ValueError(
                f"create_extra 与 key_filters 键重叠 {sorted(overlap)}：同一列不要两处都传"
            )

    conditions = [getattr(model, column) == value for column, value in key_filters.items()]

    # 🔴 先做**非锁定**探测，命中再升级为锁定读（RBT-141）：
    # 行不存在时直接 `SELECT ... FOR UPDATE`，InnoDB 在 REPEATABLE READ 下取的是 **gap lock**；
    # 两个请求同时对同一 gap 加锁、或与唯一键插入互锁，更容易先报 1213 死锁
    # （`OperationalError`，不会被下面的 `except IntegrityError` 接住 ⇒ 直接冒泡 500）。
    # 日表行**只增不删**（S21），所以「先查后锁」不引入更新丢失：命中的行会立刻被锁住重读。
    row = db.query(model).filter(*conditions).first()
    if row is not None:
        # 锁定读：保证「检查剩余额度 + 占用额度」仍是原子的（S19）
        row = db.query(model).filter(*conditions).with_for_update().first()
        if row is None:
            return 0  # 防御：日表不删行，仅并发回滚等极端情况下可能消失
    else:
        # 首次创建当天行：并发下可能撞 `(day, …)` 唯一键，用 SAVEPOINT 包住以便安全重读。
        # SAVEPOINT 的意义：撞键时只回滚这一小段，外层事务里已做的其他工作不受影响。
        values = {**key_filters, "call_count": 0, **(create_extra or {})}
        try:
            with db.begin_nested():
                db.add(model(**values))
                # 显式 flush：约束冲突必须在这里抛，才能只回滚这一个 SAVEPOINT
                db.flush()
            db.commit()
        except IntegrityError as exc:
            if not _is_duplicate_key(exc):
                # 外键违反 / NOT NULL 等：数据本身有问题，按错误抛出，绝不译成「额度用完」
                logger.warning(
                    "AI 日表建行遇到非唯一键完整性错误，按数据错误抛出：%r", exc
                )
                db.rollback()
                raise
            # 唯一键撞车＝并发首次建行。SAVEPOINT 已在 with 退出时回滚到保存点，
            # 外层事务完好 ⇒ 这里**不要** db.rollback()（RBT-139）。仅当 commit 阶段
            # 才抛（极少见）时会话已失效，兜底回滚一次。
            logger.info("并发首次建行撞唯一键，回落为重读：%r", key_filters)
            if not db.is_active:
                db.rollback()
        row = db.query(model).filter(*conditions).with_for_update().first()
        if row is None:
            return 0

    used = int(row.call_count or 0)
    take = max(0, min(n, limit - used))
    if take:
        row.call_count = used + take
        db.commit()
    return take
