"""数据库备份 / 恢复（纯 Python 实现）。

为什么不用 ``mysqldump``
------------------------
部署环境的实测结论：目标机器上**只有 ``mysqld.exe``，没有 ``mysqldump`` / ``mysql``
客户端**（PATH 与实际安装目录都查过）。因此「优先调用 mysqldump、失败再回落」
在本项目里等于「永远走回落分支」——写两套实现只是多一份没人跑过的代码。
本模块只保留一套：用 PyMySQL 逐表导出自包含的 SQL 文本。

导出的文件仍是**标准 MySQL SQL**，可以直接
``mysql -u root -p teachhub < backup.sql`` 恢复（换机器时有用）。

🔴 三条安全红线
--------------
1. **仅平台超管可用**。整个库是多租户的，校级管理员导出的是**全部学校**的数据 ——
   把备份权限下放给校级管理员就是一次跨租户数据泄露（`require_super_admin`）。
2. **备份目录与 uploads 分开**。``uploads`` 会被 ``/uploads`` 静态路由对外下发，
   备份放进去 = 数据库明文快照可被任意访问（``settings.BACKUP_DIR`` 独立目录）。
3. **文件名只认白名单形态**。所有对外接口收的都是「文件名」，落到磁盘前一律经
   ``uploads.ensure_upload_path(name, BACKUP_DIR)`` —— 复用全项目唯一的
   「相对路径 → 磁盘路径」判据，不在这里另写一份 ``os.path.join``。

恢复不可回滚
------------
MySQL 的 DDL 无法进事务，``DROP TABLE`` 一旦执行就没有退路。因此恢复流程是：
**先自动备份当前库 → 再执行恢复**，并提供 ``confirm`` 二次确认字段。
出问题时用那份自动备份再恢复一次即可回到原状。
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime

import pymysql
from fastapi import HTTPException
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.audit import audit
from app.config import settings
from app.database import DATABASE_URL
from app.uploads import ensure_upload_path

logger = logging.getLogger("teachhub.backup")

# 备份文件名白名单：teachhub_<库名>_<YYYYmmdd_HHMMSS>[_<n>].sql
# 只允许字母数字下划线点，杜绝 `..`、斜杠、通配符、NUL。
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,120}\.sql$")
# 恢复时必须原样传这个值（前端弹窗让用户手输「恢复」二字）。
# 之所以不用布尔 true：备份恢复是**不可回滚**操作，一个误触的 checkbox 挡不住事儿。
RESTORE_CONFIRM_TOKEN = "恢复"
# 导出时每条 INSERT 打包的行数：太大容易撞 max_allowed_packet，太小则语句数暴涨
_INSERT_BATCH = 500


# ---------------- 连接参数 ----------------

def connection_params() -> dict:
    """从 ``DATABASE_URL`` 解析 MySQL 连接参数。

    Raises:
        HTTPException 400: 非 MySQL/MariaDB（如 SQLite）—— 本模块的导出语句
            用的是 ``SHOW CREATE TABLE`` 等 MySQL 专有语法，不能假装支持。
    """
    url = make_url(DATABASE_URL)
    if not url.drivername.startswith(("mysql", "mariadb")):
        raise HTTPException(
            status_code=400,
            detail=f"当前数据库（{url.drivername}）不支持在线备份，仅支持 MySQL / MariaDB",
        )
    return {
        "host": url.host or "127.0.0.1",
        "port": int(url.port or 3306),
        "user": url.username or "root",
        "password": url.password or "",
        "database": url.database or "",
        "charset": "utf8mb4",
    }


def _connect(*, autocommit: bool = True):
    params = connection_params()
    return pymysql.connect(
        host=params["host"],
        port=params["port"],
        user=params["user"],
        password=params["password"],
        database=params["database"],
        charset=params["charset"],
        autocommit=autocommit,
        connect_timeout=10,
        read_timeout=600,
        write_timeout=600,
    )


def _ensure_dir() -> str:
    path = settings.BACKUP_DIR
    os.makedirs(path, exist_ok=True)
    return path


# ---------------- 导出 ----------------

def build_dump() -> tuple[str, dict]:
    """把整库导出成一段 SQL 文本，返回 ``(sql_text, stats)``。

    顺序：``SET NAMES`` → 逐表 ``DROP/ CREATE / INSERT`` → 恢复外键检查。
    表按名字排序，保证同一次备份的内容是**可复现**的（便于 diff 两次备份）。
    """
    if not connection_params()["database"]:
        raise HTTPException(status_code=400, detail="DATABASE_URL 未指定数据库名，无法备份")

    conn = _connect(autocommit=True)
    try:
        cur = conn.cursor()
        cur.execute("SHOW TABLES")
        tables = sorted(row[0] for row in cur.fetchall())

        lines: list[str] = [
            f"-- TeachHub 数据库备份",
            f"-- 生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"-- 数据库: {connection_params()['database']}",
            f"-- 表数量: {len(tables)}",
            "--",
            "-- 恢复方式（任选其一）：",
            "--   1) 管理后台「数据库备份」页 → 选本文件 → 恢复",
            "--   2) mysql -u <user> -p <dbname> < 本文件",
            "",
            "SET NAMES utf8mb4;",
            "SET FOREIGN_KEY_CHECKS = 0;",
            "",
        ]

        total_rows = 0
        for table in tables:
            cur.execute(f"SHOW CREATE TABLE `{table}`")
            ddl = cur.fetchone()[1]
            lines.append("")
            lines.append(f"-- ---------------------------- {table} ----------------------------")
            lines.append(f"DROP TABLE IF EXISTS `{table}`;")
            lines.append(ddl + ";")

            cur.execute(f"SELECT * FROM `{table}`")
            columns = [d[0] for d in cur.description]
            column_list = ",".join(f"`{c}`" for c in columns)
            while True:
                rows = cur.fetchmany(_INSERT_BATCH)
                if not rows:
                    break
                total_rows += len(rows)
                if total_rows > settings.BACKUP_MAX_ROWS:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"数据量超过备份上限（{settings.BACKUP_MAX_ROWS} 行），"
                            "请先在部署机上用 mysqldump 备份"
                        ),
                    )
                values = ",\n".join(
                    "(" + ",".join(conn.escape(v) for v in row) + ")" for row in rows
                )
                lines.append(f"INSERT INTO `{table}` ({column_list}) VALUES\n{values};")

        lines.append("")
        lines.append("SET FOREIGN_KEY_CHECKS = 1;")
        lines.append("")
        return "\n".join(lines), {"tables": len(tables), "rows": total_rows}
    finally:
        conn.close()


def split_sql(text: str) -> list[str]:
    """把 SQL 文本切成单条语句。

    为什么需要自己切：恢复要逐条 ``execute``，而 SQL 里的分号可能出现在字符串
    （``'a;b'``）、反引号标识符、注释里。按 ``;`` 裸切会在这些位置把语句截断，
    执行到一半报语法错 —— 而恢复是**不可回滚**的，报错时库已经被 DROP 掉一半。

    支持的边界：``'`` ``"`` ``` 三种引号（含 ``\\`` 转义与 ``''`` 双写）、
    ``-- `` 行注释、``/* */`` 块注释。本项目导出的文件只用到这些形态。
    """
    statements: list[str] = []
    buf: list[str] = []
    i, n = 0, len(text)
    quote: str | None = None

    while i < n:
        ch = text[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                # 反斜杠转义：连同下一个字符一起吞掉（PyMySQL 就是用它转义引号的）
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                # 双写引号（'' / ""）是另一种转义，不能当字符串结束
                if i + 1 < n and text[i + 1] == quote:
                    buf.append(text[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue

        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "-" and text.startswith("--", i):
            end = text.find("\n", i)
            if end < 0:
                break
            i = end + 1
            continue
        if ch == "/" and text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                break
            i = end + 2
            continue
        if ch == ";":
            statement = "".join(buf).strip()
            if statement:
                statements.append(statement)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


# ---------------- 文件管理 ----------------

def _safe_name(name: str) -> str:
    """校验备份文件名并返回磁盘绝对路径（越界即 400）。"""
    raw = "" if name is None else str(name).strip()
    if not raw:
        raise HTTPException(status_code=400, detail="缺少备份文件名")
    if not _NAME_RE.match(raw):
        raise HTTPException(status_code=400, detail="备份文件名不合法")
    try:
        return ensure_upload_path(raw, settings.BACKUP_DIR)
    except HTTPException:
        # 文件名过了正则仍可能指向目录外（符号链接等）：统一按非法处理
        raise HTTPException(status_code=400, detail="备份文件名不合法")


def backup_files() -> list[dict]:
    """列出备份目录下的文件（新→旧）。目录不存在时返回空列表。"""
    path = settings.BACKUP_DIR
    if not os.path.isdir(path):
        return []
    items = []
    for name in os.listdir(path):
        if not _NAME_RE.match(name):
            continue  # 忽略 .gitkeep / 临时文件等
        full = os.path.join(path, name)
        if not os.path.isfile(full):
            continue
        stat = os.stat(full)
        items.append(
            {
                "name": name,
                "size": stat.st_size,
                "size_text": _human_size(stat.st_size),
                "created_at": datetime.fromtimestamp(stat.st_mtime),
            }
        )
    items.sort(key=lambda x: x["created_at"], reverse=True)
    return items


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def _write_backup(note: str = "") -> dict:
    """导出并落盘一份备份，返回文件条目。**不 commit、不清理旧备份**。"""
    _ensure_dir()
    sql, stats = build_dump()
    db_name = connection_params()["database"]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"teachhub_{db_name}_{stamp}.sql"
    full = _safe_name(name)
    # 同一秒内两次备份：加序号，绝不覆盖已有文件（覆盖等于悄悄丢掉上一份）
    seq = 1
    while os.path.exists(full):
        name = f"teachhub_{db_name}_{stamp}_{seq}.sql"
        full = _safe_name(name)
        seq += 1
    # newline="" + utf-8：SQL 里可能有 \n 与中文，按字节忠实落盘
    with open(full, "w", encoding="utf-8", newline="") as fh:
        fh.write(sql)
    size = os.path.getsize(full)
    logger.info("已生成数据库备份 %s（%s，%s 表 %s 行）", name, _human_size(size),
                stats["tables"], stats["rows"])
    return {
        "name": name,
        "size": size,
        "size_text": _human_size(size),
        "created_at": datetime.fromtimestamp(os.path.getmtime(full)),
        "tables": stats["tables"],
        "rows": stats["rows"],
        "note": note,
    }


def prune_backups(keep: int | None = None) -> list[str]:
    """只保留最近 N 份备份，返回被删除的文件名。``keep<=0`` 表示不清理。"""
    limit = settings.BACKUP_KEEP if keep is None else keep
    if not limit or limit <= 0:
        return []
    files = backup_files()
    removed = []
    for item in files[limit:]:
        try:
            os.remove(os.path.join(settings.BACKUP_DIR, item["name"]))
            removed.append(item["name"])
        except OSError:
            logger.warning("清理旧备份失败：%s", item["name"], exc_info=True)
    if removed:
        logger.info("已清理 %s 份旧备份（保留最近 %s 份）", len(removed), limit)
    return removed


# ---------------- 对外操作 ----------------

def environment() -> dict:
    """备份能力自检（前端据此决定是否显示功能、提示什么）。"""
    try:
        params = connection_params()
    except HTTPException as exc:
        return {
            "supported": False,
            "reason": exc.detail,
            "dir": settings.BACKUP_DIR,
            "keep": settings.BACKUP_KEEP,
        }
    return {
        "supported": True,
        "reason": "",
        "database": params["database"],
        "host": params["host"],
        "dir": settings.BACKUP_DIR,
        "keep": settings.BACKUP_KEEP,
        "max_rows": settings.BACKUP_MAX_ROWS,
        "restore_confirm_token": RESTORE_CONFIRM_TOKEN,
    }


def list_backups() -> dict:
    return {"items": backup_files(), "environment": environment()}


def create_backup(db: Session, user, note: str = "") -> dict:
    """立即备份并落盘，随后按保留策略清理旧文件。"""
    item = _write_backup(note=note)
    audit(
        db,
        user,
        "create_backup",
        target=f"数据库备份-{item['name']}",
        detail=f"{item['tables']} 张表 / {item['rows']} 行 / {item['size_text']}",
    )
    db.commit()
    removed = prune_backups()
    item["pruned"] = removed
    return item


def read_backup(name: str) -> tuple[str, str]:
    """返回 ``(磁盘路径, 文件名)``，供下载接口下发。"""
    full = _safe_name(name)
    if not os.path.isfile(full):
        raise HTTPException(status_code=404, detail="备份文件不存在")
    return full, os.path.basename(full)


def save_uploaded_backup(data: bytes, filename: str) -> dict:
    """把用户上传的 ``.sql`` 存进备份目录（随后可在列表里恢复）。

    只做「存」不做「恢复」：上传与恢复分成两步，用户能先在列表里确认文件名与大小
    再动手。上传后**不自动执行**，避免「选错文件立刻把库冲掉」。
    审计由 router 带着 session 写（本函数不碰库，便于在无 session 场景复用）。
    """
    if not data:
        raise HTTPException(status_code=400, detail="上传内容为空")
    if len(data) > settings.MAX_UPLOAD_SIZE:
        limit_mb = settings.MAX_UPLOAD_SIZE / 1024 / 1024
        raise HTTPException(status_code=413, detail=f"备份文件超过 {limit_mb:g}MB 上限")
    base = os.path.basename((filename or "upload.sql").replace("\\", "/"))
    if not base.lower().endswith(".sql"):
        raise HTTPException(status_code=400, detail="只接受 .sql 备份文件")
    safe_stem = re.sub(r"[^A-Za-z0-9_.-]", "_", base[:-4])[:80] or "upload"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"teachhub_upload_{stamp}_{safe_stem}.sql"
    full = _safe_name(name)
    _ensure_dir()
    with open(full, "wb") as fh:
        fh.write(data)
    return {
        "name": name,
        "size": len(data),
        "size_text": _human_size(len(data)),
        "created_at": datetime.fromtimestamp(os.path.getmtime(full)),
    }


def delete_backup(db: Session, name: str, user) -> dict:
    full = _safe_name(name)
    if not os.path.isfile(full):
        raise HTTPException(status_code=404, detail="备份文件不存在")
    os.remove(full)
    audit(db, user, "delete_backup", target=f"数据库备份-{name}")
    db.commit()
    return {"ok": True, "name": name}


def restore_backup(db: Session, name: str, user, confirm: str) -> dict:
    """从备份文件恢复整个数据库。

    Args:
        confirm: 必须**原样等于** :data:`RESTORE_CONFIRM_TOKEN`（「恢复」）。这是
            不可回滚操作，前端会让用户手输这两个字，后端二次校验。

    流程：校验 → 自动备份当前库 → 逐条执行 → 重置连接池 → 写审计。
    """
    if (confirm or "").strip() != RESTORE_CONFIRM_TOKEN:
        raise HTTPException(
            status_code=400,
            detail=f"恢复操作不可撤销，请输入「{RESTORE_CONFIRM_TOKEN}」以确认",
        )
    full = _safe_name(name)
    if not os.path.isfile(full):
        raise HTTPException(status_code=404, detail="备份文件不存在")

    try:
        with open(full, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        logger.exception("读取备份文件失败：%s", name)
        raise HTTPException(status_code=400, detail="备份文件无法读取")

    statements = split_sql(text)
    if not statements:
        raise HTTPException(status_code=400, detail="备份文件里没有可执行的 SQL 语句")

    # 🔴 顺序是硬要求：**先拍快照，再 rollback**。
    # rollback 会让 ORM 对象全部过期，之后再读 ``user.username`` 会触发一次 SELECT，
    # 于是又开了一个事务、又拿回 ``users`` 的共享 MDL —— 恢复继续卡在自己身上
    # （探针实测：1205 Lock wait timeout，且是在「已经加了 lock_wait_timeout」之后）。
    actor = _actor_snapshot(user)

    # 🔴 必须先把「当前请求自己的事务」结束掉，否则恢复一定卡死。
    # 机制：MySQL 的 MDL（metadata lock）默认 ``lock_wait_timeout = 31536000``（一年）。
    # 本请求前面已经查过 users（鉴权），SQLAlchemy 在 autocommit=False 下会一直留着
    # 这个事务，于是它持有 ``users`` 的共享 MDL —— 恢复执行 ``DROP TABLE users`` 时
    # 会**无限等待自己**，表现为接口一直转圈直到 nginx/浏览器超时，且库里已被改了一半。
    # 因此这里结束本会话事务，并给恢复连接设 30s 的锁等待上限（见下）。
    try:
        db.rollback()
    except Exception:  # noqa: BLE001 - 会话已断开也不该挡住恢复
        pass

    # 🔴 先自动备份当前库：MySQL 的 DDL 不进事务，恢复失败/恢复错了只能靠它回退。
    # 这一步失败就直接放弃恢复 —— 没有退路的破坏性操作不值得做。
    auto = _write_backup(note=f"恢复 {name} 前自动备份")

    executed = 0
    conn = _connect(autocommit=True)
    try:
        cur = conn.cursor()
        # 锁等待上限：让「其他会话正在用库」变成 30 秒后的一句明确报错，
        # 而不是挂一年。既包括元数据锁也包括行锁。
        cur.execute("SET SESSION lock_wait_timeout = 30")
        cur.execute("SET SESSION innodb_lock_wait_timeout = 30")
        cur.execute("SET FOREIGN_KEY_CHECKS = 0")
        for statement in statements:
            try:
                cur.execute(statement)
            except pymysql.MySQLError as exc:
                preview = statement.strip().splitlines()[0][:120]
                logger.error("恢复失败于第 %s 条语句：%s", executed + 1, preview, exc_info=True)
                lock_hit = exc.args and exc.args[0] in (1205, 1213)
                hint = (
                    "数据库正被其他会话占用（锁等待超时），请稍后重试"
                    if lock_hit
                    else f"恢复在第 {executed + 1} 条语句失败：{exc}"
                )
                raise HTTPException(
                    status_code=400 if not lock_hit else 409,
                    detail=(
                        f"{hint}；当前库可能已被部分修改，"
                        f"可用自动备份「{auto['name']}」恢复原状"
                    ),
                )
            executed += 1
        cur.execute("SET FOREIGN_KEY_CHECKS = 1")
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - 关闭失败不应遮蔽真正的恢复结果
            logger.warning("恢复后关闭连接失败", exc_info=True)

    # 🔴 连接池里的连接现在指向「恢复前」的表结构/会话变量。不重置的话，
    # 后续请求拿到的旧连接会读到自己缓存里的元数据，表现为「恢复成功了但页面还是旧数据」。
    from app.database import SessionLocal, engine

    engine.dispose()

    logger.warning("数据库已从备份 %s 恢复（%s 条语句），恢复前自动备份：%s",
                   name, executed, auto["name"])
    try:
        with SessionLocal() as fresh:
            audit(
                fresh,
                actor,
                "restore_backup",
                target=f"数据库备份-{name}",
                detail=f"{executed} 条语句；恢复前自动备份 {auto['name']}",
            )
            fresh.commit()
    except Exception:  # noqa: BLE001 - 审计失败不应让「恢复成功」变成 500
        logger.exception("恢复成功但写审计失败")

    return {
        "ok": True,
        "restored_from": name,
        "executed": executed,
        "auto_backup": auto["name"],
        "message": f"已从「{name}」恢复 {executed} 条语句；恢复前的数据已备份为「{auto['name']}」",
    }


def _actor_snapshot(user):
    """把审计需要的操作人字段拍成快照。

    恢复会把整库替换掉，原来的 ``User`` ORM 对象在恢复后是脏的；再去访问
    ``user.username`` 会触发一次 Lazy 刷新（甚至因旧连接失效而抛异常）。
    用 ``SimpleNamespace`` 带着四个标量字段走，审计就不依赖任何库状态。
    """
    from types import SimpleNamespace

    return SimpleNamespace(
        id=getattr(user, "id", None),
        username=getattr(user, "username", None),
        role=getattr(user, "role", None),
        school_id=getattr(user, "school_id", None),
    )
