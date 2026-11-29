#!/usr/bin/env python3
"""轮换 SECRET_KEY / AI_CREDENTIAL_KEY，并把库内已加密的 AI 凭证重新加密。

## 为什么需要这个脚本

`start.sh` 曾把 `SECRET_KEY=teachhub-dev-secret-key-2026` 硬编码写进 `.env`，而该字面量
随仓库公开。它能做两件致命的事：

1. **伪造任意身份**：`security.py:62` 用它签 JWT，实测可签出 `role=super_admin` 的
   access token 并通过 `get_current_user` 的全部校验（租户 / token_version / 学校状态）。
2. **离线解密 AI 凭证**：`crypto.py:_fernet()` 在 `AI_CREDENTIAL_KEY` 未设置时回落到
   `SECRET_KEY` 派生 Fernet 主密钥 ⇒ 拿到数据库备份即可解出 `ai_credentials` 的明文 Key。

密钥一旦公开就**不能靠改代码挽回**，只能换掉。本脚本做三件事：

1. 用**当前**密钥解出 `ai_credentials` 里的明文（只在内存里，不落盘）；
2. 生成两把各自独立的随机密钥，写入 `.env`（原文件备份为 `.env.bak.<时间戳>`）；
3. 用**新的** `AI_CREDENTIAL_KEY` 重新加密并写回库（单事务）。

## 用法

    python3 scripts/rotate_secrets.py --dry-run     # 预演：只报告会发生什么，不改任何文件
    python3 scripts/rotate_secrets.py               # 执行
    python3 scripts/rotate_secrets.py --keep-jwt-secret
        # 只轮换 AI_CREDENTIAL_KEY，不动 JWT 密钥（不想让全部用户重新登录时用；
        # 但泄露的是 SECRET_KEY 本身，**不换 JWT 密钥等于没堵住伪造口子**，不推荐）

## 执行后必须做的两件事（脚本会再次提醒）

1. **重启服务** —— 进程内已加载的旧配置不会自动生效；
2. **到 AI 服务商后台作废旧 Key 并换新** —— 旧 Key 应视为已泄露，换库内密文并不
   让泄露出去的那个 Key 失效。

## 安全设计

- 明文只在内存中停留，不打印、不落盘、不进日志（只打印 `sk-****bd8c` 形式的掩码）；
- 解不开的密文默认**中止**（说明当前 `.env` 不是加密时用的那把钥匙，继续跑会把
  还能用的凭证弄坏）；确实要跳过用 `--allow-undecryptable`；
- 写库前先备份 `.env`，写库失败则自动恢复 `.env`，避免"库换了钥、配置还是旧的"；
- 不修改 `ai_credentials.updated_at` —— 那是「凭证最后修改时间」，换钥属于技术迁移，
  改它会让运维误判凭证何时被换过。
"""
import argparse
import base64
import datetime
import hashlib
import os
import secrets
import shutil
import sys
from urllib.parse import unquote, urlparse

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = os.path.join(REPO_ROOT, "backend", ".env")


def _venv_python():
    """返回项目自带 venv 的解释器路径（找不到则 None）。

    依赖（``cryptography`` / ``pymysql``）只装在 ``backend/.venv`` 里，**系统的
    ``python3`` 没有**。用错解释器是本脚本最常见的失败方式（真实现场：线上
    ``python3 scripts/rotate_secrets.py`` 直接 ``ModuleNotFoundError: pymysql``），
    所以把「该用哪个 python」直接写进报错，而不是让用户自己猜 venv 路径。
    """
    # 按平台优先取本平台真正的解释器：Linux 是 bin/python，Windows 是
    # Scripts/python.exe。两者可能同时存在（本机就有 bin/python 这个大文件），
    # 取错会给出「看起来对但跑不起来」的命令。
    candidates = (
        ((".venv", "Scripts", "python.exe"), (".venv", "bin", "python"))
        if os.name == "nt"
        else ((".venv", "bin", "python"), (".venv", "Scripts", "python.exe"))
    )
    for parts in candidates:
        candidate = os.path.join(REPO_ROOT, "backend", *parts)
        if os.path.isfile(candidate):
            return candidate
    return None


def _dep_hint(pkg):
    """依赖缺失时的可操作提示（含一条可直接复制的命令）。"""
    py = _venv_python() or "./backend/.venv/bin/python"
    return (
        f"[ERROR] 缺少 {pkg} —— 当前解释器不是项目虚拟环境。\n"
        f"        请改用：{py} scripts/rotate_secrets.py\n"
        f"        （当前解释器：{sys.executable}）"
    )


try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:  # 用错解释器（系统 python3），给出可复制命令而非 traceback
    sys.exit(_dep_hint("cryptography"))


def _perm_hint(path):
    """说明「为什么写不了」并给两条修复路径（含 sudo 跑法的副作用）。

    真实翻车现场：``/home/ubuntu/teachhub/backend/.env`` 属 ``root:root``（当初用
    ``sudo bash start.sh`` 生成），ubuntu 账号可读不可写 ⇒ 脚本跑到第 3 步才抛
    ``PermissionError``，备份已经生成、密钥已经生成，白跑一趟。
    """
    try:
        import pwd  # 仅 POSIX 有；Windows 走 except 分支

        st = os.stat(path)
        detail = f"{path} 属主 {pwd.getpwuid(st.st_uid).pw_name}、权限 {oct(st.st_mode & 0o777)[2:]}"
    except Exception:
        detail = f"{path}（属主/权限信息读取失败）"
    try:
        import getpass

        who = getpass.getuser()
    except Exception:
        who = "?"
    if os.name == "nt":
        fix = (
            "        Windows：把该文件「只读」属性去掉后重试（attrib -R backend\\.env），\n"
            "        或用有写权限的账号运行。\n"
        )
    else:
        fix = (
            "        常见原因：.env 由 root 创建（曾用 sudo bash start.sh），你的账号只能读。\n"
            "        修复（任选其一）：\n"
            '          1) sudo chown "$(id -un):$(id -gn)" backend/.env      # 推荐：属主改成你自己\n'
            "          2) sudo ./backend/.venv/bin/python scripts/rotate_secrets.py\n"
            "             ⚠️ 用 sudo 跑完必须把属主改回服务运行账号：脚本会把 .env 落成 600，\n"
            "                文件若属 root，以其它账号启动的后端将读不到配置（表现为全站 500）。\n"
            "                先确认服务用哪个账号：ps -o user= -p $(pgrep -f 'uvicorn|start.sh' | head -1)\n"
        )
    return (
        "[ERROR] 无法写入 .env，脚本在改动任何东西之前就停下了（库与配置均未改）。\n"
        f"        {detail}；当前用户：{who}\n" + fix
    )


def check_writable(path):
    """落盘前置检查：.env 本身与它所在目录都必须可写（备份要写在旁边）。"""
    problems = []
    if not os.access(path, os.W_OK):
        problems.append(f"{path} 不可写")
    parent = os.path.dirname(path) or "."
    if not os.access(parent, os.W_OK):
        problems.append(f"{parent} 不可写（无法创建 .env.bak.* 备份）")
    if problems:
        sys.exit(_perm_hint(path) + "        检测到：" + "；".join(problems))


# 曾在仓库里公开出现过的字面量（改动此集合前先确认对应字面量已从 git 历史中消失）
LEAKED_SECRET_KEYS = frozenset(
    {
        "teachhub-dev-secret-key",
        "teachhub-dev-secret-key-2026",
    }
)

# 生产要求的 SECRET_KEY 最小长度，与 app/config.py 的 _MIN_PROD_SECRET_KEY_LEN 保持一致
MIN_SECRET_LEN = 32

NEW_KEY_BYTES = 32  # token_hex(32) → 64 字符


# ---------------------------------------------------------------- .env 读写


def read_env(path):
    """返回 (原始行列表, 键值字典)。保留原始行，便于就地替换而不打乱注释与顺序。"""
    if not os.path.isfile(path):
        sys.exit(f"[ERROR] 找不到 {path}；请先执行一次 `bash start.sh` 生成配置。")
    with open(path, encoding="utf-8-sig") as f:
        lines = f.read().splitlines()

    data = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        data[key.strip()] = value.strip()
    return lines, data


def upsert(lines, key, value, comment=None):
    """就地替换 `key=...` 行；不存在则按需追加（可带一行说明注释）。

    🔴 R13-②（2026-11-27）：必须处理**同名键多次出现** —— 原实现用 ``not replaced``
    只替换第一处、后续同名行原样保留；而 python-dotenv 读取时**后者覆盖**。一旦 .env
    里同一键出现两次（历史编辑残留），轮换会改掉第一处、真正生效的却是没动过的第二处
    ⇒ **轮换静默无效**，且没有任何报错，操作者会以为已经安全。现在的语义是：第一处
    替换为新值，**其余同名行直接丢弃** —— 与 dotenv 的读取顺序相反，但最终生效值
    必然是新值，两种读法收敛到同一个结果。
    """
    out = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        is_target = (
            stripped
            and not stripped.startswith("#")
            and "=" in stripped
            and stripped.split("=", 1)[0].strip() == key
        )
        if is_target:
            if not replaced:
                out.append(f"{key}={value}")
                replaced = True
            # 后续同名行：dotenv 读取时后者覆盖 ⇒ 它们才是真正生效的旧值，必须丢弃
            continue
        out.append(line)

    if not replaced:
        if comment:
            out.append("")
            out.append(f"# {comment}")
        out.append(f"{key}={value}")
    return out


def write_env(path, lines):
    # 🔵 以 0o600 直接创建：open("w") 会先按 umask（通常 644）落盘，chmod 前存在
    # 毫秒级竞态窗口，同机其他本地用户理论上可在此窗口读到明文密钥。
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines).rstrip("\n") + "\n")
        f.flush()
        os.fsync(f.fileno())


# ---------------------------------------------------------------- 加密


def fernet_of(raw_key):
    """与 `app/crypto.py::_fernet` 逐字一致的派生方式（SHA-256 → urlsafe-b64）。"""
    digest = hashlib.sha256(raw_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def mask(plain):
    """与 `app/crypto.py::mask_secret` 同口径的掩码，用于日志输出。"""
    if not plain:
        return ""
    if len(plain) <= 10:
        return "*" * len(plain)
    return f"{plain[:3]}****{plain[-4:]}"


# ---------------------------------------------------------------- 数据库


def connect(db_url):
    """按 DATABASE_URL 建立连接，返回 (方言, 连接)。只支持项目实际使用的两种。"""
    if not db_url:
        sys.exit("[ERROR] .env 里没有 DATABASE_URL，无法定位 ai_credentials。")

    if db_url.startswith("sqlite"):
        import sqlite3

        path = db_url.split(":///", 1)[-1]
        if path.startswith("./"):
            path = os.path.join(REPO_ROOT, "backend", path[2:])
        if not os.path.isfile(path):
            sys.exit(f"[ERROR] SQLite 文件不存在：{path}")
        return "sqlite", sqlite3.connect(path)

    if db_url.startswith(("mysql", "mariadb")):
        try:
            import pymysql
        except ImportError:
            sys.exit(_dep_hint("pymysql"))

        parsed = urlparse(db_url)
        return "mysql", pymysql.connect(
            host=parsed.hostname or "127.0.0.1",
            port=parsed.port or 3306,
            user=unquote(parsed.username or "root"),
            password=unquote(parsed.password or ""),
            database=(parsed.path or "/").lstrip("/"),
            charset="utf8mb4",
        )

    sys.exit(f"[ERROR] 不支持的 DATABASE_URL 方言：{db_url.split('://')[0]}（仅 sqlite / mysql）")


def fetch_credentials(conn):
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, api_key_encrypted FROM ai_credentials ORDER BY id")
        rows = cur.fetchall()
    except Exception as exc:  # 表不存在 / 老库结构
        conn.close()
        sys.exit(f"[ERROR] 读取 ai_credentials 失败：{exc}\n        确认库已迁移到最新（alembic upgrade head）。")
    finally:
        try:
            cur.close()
        except Exception:
            pass
    return rows


def update_credentials(conn, dialect, updates):
    """单事务批量更新密文。updates = [(ciphertext, id), ...]。"""
    cur = conn.cursor()
    try:
        if dialect == "sqlite":
            cur.executemany(
                "UPDATE ai_credentials SET api_key_encrypted = ? WHERE id = ?",
                [(ct, rid) for ct, rid in updates],
            )
        else:
            cur.executemany(
                "UPDATE ai_credentials SET api_key_encrypted = %s WHERE id = %s",
                [(ct, rid) for ct, rid in updates],
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            cur.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 主流程


def parse_args():
    ap = argparse.ArgumentParser(
        description="轮换 SECRET_KEY / AI_CREDENTIAL_KEY 并重新加密库内 AI 凭证",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--dry-run", action="store_true", help="只报告将要做的改动，不写文件、不写库")
    ap.add_argument(
        "--keep-jwt-secret",
        action="store_true",
        help="只轮换 AI_CREDENTIAL_KEY（不推荐：泄露的是 SECRET_KEY，不换它堵不住 JWT 伪造）",
    )
    ap.add_argument(
        "--allow-undecryptable",
        action="store_true",
        help="允许跳过解不开的密文（默认中止，避免弄坏仍可用的凭证）",
    )
    ap.add_argument("--env-file", default=ENV_FILE, help=f"默认 {ENV_FILE}")
    return ap.parse_args()


def main():
    args = parse_args()
    env_path = os.path.abspath(args.env_file)

    lines, env = read_env(env_path)
    old_jwt = (env.get("SECRET_KEY") or "").strip()
    # 与 app/crypto.py 的回落语义一致：AI_CREDENTIAL_KEY 为空时用 SECRET_KEY
    old_ai = (env.get("AI_CREDENTIAL_KEY") or "").strip() or old_jwt

    print("=" * 62)
    print("TeachHub 密钥轮换")
    print("=" * 62)
    print(f"配置文件      : {env_path}")
    print(f"SECRET_KEY    : {len(old_jwt)} 位{'（公开字面量！）' if old_jwt in LEAKED_SECRET_KEYS else ''}")
    print(f"AI 主密钥来源 : {'AI_CREDENTIAL_KEY' if (env.get('AI_CREDENTIAL_KEY') or '').strip() else 'SECRET_KEY（回落）'}")
    print()

    if not old_ai:
        sys.exit("[ERROR] 两把密钥都为空，无法解密现有凭证。请检查 .env。")

    # 落盘前置检查：必须在连库/生成密钥**之前**。否则会像线上那次一样跑到第 3 步
    # 才抛 PermissionError —— 备份已生成、新密钥已生成，纯白跑，还留下一个孤儿备份。
    check_writable(env_path)

    # ---------- 1. 解密现有凭证 ----------
    dialect, conn = connect(env.get("DATABASE_URL", ""))
    try:
        rows = fetch_credentials(conn)
        print(f"[1/3] 解密现有 AI 凭证：共 {len(rows)} 行")

        fernet_old = fernet_of(old_ai)
        plaintexts = {}
        undecryptable = []
        for rid, token in rows:
            if not token:
                plaintexts[rid] = ""
                continue
            try:
                plaintexts[rid] = fernet_old.decrypt(str(token).encode("ascii")).decode("utf-8")
            except (InvalidToken, ValueError, TypeError):
                undecryptable.append(rid)

        for rid in plaintexts:
            shown = mask(plaintexts[rid]) if plaintexts[rid] else "<空>"
            print(f"      id={rid}  {shown}")

        if undecryptable:
            msg = (
                f"[ERROR] 以下凭证无法用当前 .env 的密钥解密：id={undecryptable}\n"
                "        说明这份 .env 不是加密它们时用的那把钥匙（可能被手工改过、\n"
                "        或已轮换过但库没跟上）。继续执行会把这些仍可能有效的凭证永久弄坏。\n"
                "        处理方式：先确认正确的 .env；确实要跳过请加 --allow-undecryptable。"
            )
            if not args.allow_undecryptable:
                conn.close()
                sys.exit(msg)
            print(f"[WARN] 跳过 {len(undecryptable)} 行无法解密的凭证（--allow-undecryptable）")
            for rid in undecryptable:
                plaintexts.pop(rid, None)

        # ---------- 2. 生成新密钥 ----------
        new_jwt = old_jwt if args.keep_jwt_secret else secrets.token_hex(NEW_KEY_BYTES)
        new_ai = secrets.token_hex(NEW_KEY_BYTES)
        while new_ai == new_jwt:  # 两把必须不同，否则一把泄露连带另一把
            new_ai = secrets.token_hex(NEW_KEY_BYTES)

        print()
        print("[2/3] 生成新密钥")
        print(f"      SECRET_KEY         : {'保持不变（--keep-jwt-secret）' if args.keep_jwt_secret else f'{len(new_jwt)} 位随机'}")
        print(f"      AI_CREDENTIAL_KEY  : {len(new_ai)} 位随机")

        # 用新 AI 主密钥预先把密文算好（写库前完成，失败时零副作用）
        fernet_new = fernet_of(new_ai)
        new_tokens = {
            rid: fernet_new.encrypt(pt.encode("utf-8")).decode("ascii")
            for rid, pt in plaintexts.items()
            if pt
        }

        if args.dry_run:
            print()
            print("[dry-run] 以下改动均未执行：")
            print(f"      · 重写 {env_path}（SECRET_KEY / AI_CREDENTIAL_KEY）")
            print(f"      · 重新加密 {len(new_tokens)} 条 AI 凭证并写回库")
            print("      · 备份原文件为 .env.bak.<时间戳>")
            print()
            print("去掉 --dry-run 即真正执行。")
            return 0

        # ---------- 3. 写 .env（先备份）→ 写库（失败则恢复 .env）----------
        print()
        print("[3/3] 落盘")
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = f"{env_path}.bak.{stamp}"
        shutil.copy2(env_path, backup)
        try:
            os.chmod(backup, 0o600)
        except OSError:
            pass
        print(f"      已备份原配置：{backup}")

        new_lines = upsert(lines, "SECRET_KEY", new_jwt)
        new_lines = upsert(
            new_lines,
            "AI_CREDENTIAL_KEY",
            new_ai,
            comment="AI 凭证加密主密钥（与 SECRET_KEY 独立；修改前须先跑 scripts/rotate_secrets.py）",
        )
        try:
            write_env(env_path, new_lines)
        except OSError as exc:
            # 磁盘满 / 写到一半失败：文件可能已被截断，绝不能让 .env 停在半截内容上
            # （服务重启即崩）。能还原就还原，还原不了也要把备份路径喊出来。
            try:
                shutil.copy2(backup, env_path)
                restored = "已用备份还原 .env"
            except OSError:
                restored = f"⚠️ 还原失败，请手工执行：cp {backup} {env_path}"
            conn.close()
            sys.exit(f"[ERROR] 写配置失败：{exc}\n        {restored}；库未改动。")
        print(f"      已写入新密钥：{env_path}")

        try:
            if new_tokens:
                update_credentials(conn, dialect, [(ct, rid) for rid, ct in new_tokens.items()])
            print(f"      已重新加密 {len(new_tokens)} 条 AI 凭证")
        except Exception as exc:
            shutil.copy2(backup, env_path)
            conn.close()
            sys.exit(
                f"[ERROR] 写库失败：{exc}\n"
                f"        已自动恢复 .env（{backup} → {env_path}），库未改动。可修正后重试。"
            )
    finally:
        try:
            conn.close()
        except Exception:
            pass

    print()
    print("=" * 62)
    print("完成。以下两件事必须做，否则密钥轮换等于没做：")
    print("=" * 62)
    print("1. 重启服务（进程内仍是旧配置）")
    print("   bash start.sh --prod        # 或 --prod-single")
    if not args.keep_jwt_secret:
        print("   ⚠️ 换 SECRET_KEY 会让所有用户当前登录态失效，需重新登录（这是预期的止血效果）")
    print("2. 到 AI 服务商后台作废旧 API Key 并签发新 Key，再在管理界面重填")
    print("   旧 Key 应视为已泄露 —— 换库内密文不会让泄露出去的那个 Key 失效")
    print("3. 确认 .env 已在 .gitignore 中（本脚本不会替你提交任何文件）")
    print()
    print(f"如需回滚：cp {os.path.basename(backup)} backend/.env")
    return 0


if __name__ == "__main__":
    sys.exit(main())
