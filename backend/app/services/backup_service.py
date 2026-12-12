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
from pathlib import Path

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
# 上传接收的分块大小（R-4）：必须**边读边判**，不能 `read()` 全量再比大小
_UPLOAD_CHUNK = 1 << 20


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


# ---------------- schema 版本校验（恢复前） ----------------

def dump_alembic_versions(statements: list[str]) -> set[str]:
    """从 dump 的语句里抽出 ``alembic_version`` 被写入的版本号。

    导出形态固定为::

        DROP TABLE IF EXISTS `alembic_version`;
        CREATE TABLE `alembic_version` (...);
        INSERT INTO `alembic_version` (`version_num`) VALUES ('b8c9d0e1f2a3');

    只认 ``INSERT``：``CREATE TABLE`` 里也有表名，误把 DDL 当版本会得出空集。
    """
    versions: set[str] = set()
    for statement in statements:
        if "alembic_version" not in statement:
            continue
        if not statement.lstrip().upper().startswith("INSERT"):
            continue
        match = re.search(r"VALUES\s*\((.*)\)\s*$", statement, re.S | re.I)
        if not match:
            continue
        versions.update(re.findall(r"'([^']*)'", match.group(1)))
    return {v for v in versions if v}


def _migration_chain() -> tuple[set[str], set[str]] | None:
    """读当前代码的 ``(heads, 全部 revision)``；读不到返回 ``None``（不阻断恢复）。"""
    try:
        from alembic.config import Config as AlembicConfig
        from alembic.script import ScriptDirectory

        # __file__ = <backend>/app/services/backup_service.py ⇒ parents[2] = <backend>
        backend_dir = Path(__file__).resolve().parents[2]
        script = ScriptDirectory.from_config(AlembicConfig(str(backend_dir / "alembic.ini")))
        heads = set(script.get_heads())
        known = {rev.revision for rev in script.walk_revisions()}
        return heads, known
    except Exception:  # noqa: BLE001 - 校验是「加分项」，读不到不该让恢复失败
        logger.warning("无法读取 alembic 迁移链，跳过 schema 版本校验", exc_info=True)
        return None


def check_schema_version(dump_versions: set[str]) -> str | None:
    """恢复前比对备份的 schema 版本与当前代码（R-3）。

    恢复是**运行中**发生的，不会触发启动迁移。若恢复的是旧版本备份，恢复完成那一刻
    库里就少了后续迁移加的表/列，此后每个请求都打在错误 schema 上 —— 表现为
    「恢复成功，然后全站 500」，是最难现场的一类故障。

    Returns:
        ``None`` = 版本一致；否则返回需要原样带回前端的警告文案。

    Raises:
        HTTPException 400: 备份的版本不在当前迁移链里（比代码还新 / 来自别的分支）——
            这种备份用当前代码恢复出来必然对不上，直接拒绝好过让它半路失败。
    """
    info = _migration_chain()
    if info is None or not dump_versions:
        return (
            "无法校验备份的 schema 版本（备份里没有 alembic_version 记录，或迁移链不可读）；"
            "恢复后请确认服务正常"
        )
    heads, known = info
    if dump_versions == heads:
        return None
    unknown = dump_versions - known
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=(
                f"备份的 schema 版本「{'、'.join(sorted(unknown))}」不在当前迁移链里，"
                f"不能直接用当前代码恢复（当前 head：{'、'.join(sorted(heads))}）。"
                "请先切到对应版本的代码再恢复。"
            ),
        )
    return (
        f"备份的 schema 版本是「{'、'.join(sorted(dump_versions))}」，"
        f"当前代码是「{'、'.join(sorted(heads))}」。恢复后请立即执行 "
        "`python -m alembic upgrade head`，否则缺失的表/列会让相关接口直接 500。"
    )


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
    """把**已读完的** ``.sql`` 字节写进备份目录（供内部/测试复用）。

    对外上传入口请用 :func:`receive_uploaded_backup` —— 它先分块读、边读边判大小。
    本函数仍保留长度校验，是为「非 HTTP 调用方」兜底。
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


def receive_uploaded_backup(db: Session, user, stream, filename: str) -> dict:
    """**分块限额读取**上传的 ``.sql``，落盘 + 写审计并提交，返回文件条目。

    🔴 事务边界归 service（与 ``create_backup`` / ``delete_backup`` 同口径）：路由层
    只做参数转发，不再自行 ``audit()`` + ``db.commit()``（原 ``routers/backups.py:66``
    是全仓唯一自行提交的 router，见 REVIEW-2026-12-08 §四）。

    🔴 必须分块读（R-4）：``file.file.read()`` 会把整个请求体先读进内存，而
    ``MAX_UPLOAD_SIZE``（20MB）的 413 是在内存已被占满**之后**才触发的 —— 一个 2GB 的
    body 足以先把进程打爆，413 永远发不出去。与 SEC4-03（全局无请求体上限）同一失效模式，
    也和 ``zip_expansion_reason`` 的「先判后读」相反。这里边读边累计，超限立刻放弃。

    ⚠️ **注意本函数不是流式落盘**：分块只用于「限额」，通过校验后仍会 ``b"".join()``
    再交给 :func:`save_uploaded_backup`，因此峰值内存约为 2×上限。这样做是因为
    「先挡住 2GB body」才是 R-4 要解决的问题，20MB 量级的双份拷贝不值得再引入一套
    分块写文件 + 失败清理的代码。真流式（边读边写、超限即删）留给 R-2 一起做。
    """
    limit = settings.MAX_UPLOAD_SIZE
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(_UPLOAD_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=413, detail=f"备份文件超过 {limit / 1024 / 1024:g}MB 上限"
            )
        chunks.append(chunk)
    item = save_uploaded_backup(b"".join(chunks), filename)
    audit(db, user, "upload_backup", target=f"数据库备份-{item['name']}",
          detail=item["size_text"])
    db.commit()
    return item


def delete_backup(db: Session, name: str, user) -> dict:
    """删除一份备份文件。

    🔴 顺序是硬要求：**先 audit + commit，再 ``os.remove``**（S-4；同 RBT-71 系列）。
    反过来的写法（先删文件、后提交审计）一旦 commit 失败，就变成「文件没了、审计也没留」，
    连「谁删的」都查不出来。事务能回滚，``os.remove()`` 不能。

    🔴 但「先提交」会把删除失败的后果留给调用方，所以 ``os.remove`` 失败必须**分流**：
    - ``FileNotFoundError``：文件已被别处删掉，删除的*结果*已经达成 → 照常成功，
      审计成立，返回 ``removed: False``。
    - 其他 ``OSError``（Windows 上是占用/只读导致的 ``PermissionError``）：**文件还在**。
      此时绝不能返回成功，否则前端提示「已删除」而列表里文件还在（本项目的头号缺陷型）。
      处理方式是**撤回刚提交的审计行**再抛 409，让「审计记录」与「文件实际状态」一致。
    """
    full = _safe_name(name)
    if not os.path.isfile(full):
        raise HTTPException(status_code=404, detail="备份文件不存在")
    log = audit(db, user, "delete_backup", target=f"数据库备份-{name}")
    db.commit()
    try:
        os.remove(full)
    except FileNotFoundError:
        # 并发下被别人先删了：结果与预期一致，不回滚审计。
        return {"ok": True, "name": name, "removed": False}
    except OSError:
        logger.warning("删除备份文件失败，文件仍在：%s", name, exc_info=True)
        try:
            db.delete(log)
            db.commit()
        except Exception:
            # 撤回失败只能留在日志里：此时审计会显示「已删除」而文件还在，
            # 需要人工核实（日志是本函数的最后一道线索）。
            logger.exception("撤回删除审计失败，审计与文件状态可能不一致：%s", name)
        raise HTTPException(
            status_code=409,
            detail="删除备份文件失败，文件可能正被占用，请稍后重试",
        )
    return {"ok": True, "name": name, "removed": True}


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

    # 🔴 schema 版本校验放在这里（R-3）：早于「自动备份」与任何 DROP，不合规直接 400，
    # 库里不会留下任何已改动的状态。版本落后则放行但带警告（用户可能是刻意回退）。
    schema_warning = check_schema_version(dump_alembic_versions(statements))

    # 🔴 顺序是硬要求：**先拍快照，再 rollback**。rollback 会让 ORM 对象全部过期，之后再读
    # ``user.username`` 会触发一次 SELECT ⇒ 又开一个事务、又拿回 ``users`` 的共享 MDL，恢复继续
    # 卡在自己身上（探针实测：1205 Lock wait timeout，且是在「已经加了 lock_wait_timeout」之后）。
    actor = _actor_snapshot(user)

    # 🔴 必须先把「当前请求自己的事务」结束掉，否则恢复一定卡死。机制：MySQL 的 MDL 默认
    # ``lock_wait_timeout = 31536000``（一年），本请求前面已查过 users（鉴权），
    # autocommit=False 下 SQLAlchemy 会一直留着这个事务 ⇒ 持有 ``users`` 的共享 MDL ——
    # 恢复执行 ``DROP TABLE users`` 时会**无限等待自己**，表现为接口一直转圈直到超时，
    # 且库里已被改了一半。故这里结束本会话事务，并给恢复连接设 30s 锁等待上限（见下）。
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
        "schema_warning": schema_warning,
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
