#!/usr/bin/env bash
# ============================================================
# TeachHub 一键启动脚本（本地开发 / 服务器部署通用）
#
# 用法:
#   bash start.sh                 # 开发：后端 :8080 + Vite dev :5173（热更新）
#   bash start.sh --prod          # 生产：构建前端 + 静态服务 :5173 + 后端 API :8080
#   bash start.sh --prod-single   # 生产（单端口）：构建前端 + 后端 :8080 托管产物
#   DB_ENGINE=mysql bash start.sh # 使用 MySQL（需先填写下方连接信息）
#   bash start.sh --install-only  # 只装依赖，不启动服务
#
# ⚠️ 生产环境必须用 --prod 或 --prod-single。默认（dev）模式跑的是 `npm run dev` ——
# Vite 开发服务器按模块原样下发、不做压缩、每个模块都带 `Cache-Control: no-cache`，
# 首屏实测 23 个请求 / 4.5MB，公网访问会表现为「页面很久加载不出来」。
# 两个生产模式都用构建产物 + gzip：首屏 5 个请求 / 约 84KB。
# ============================================================

# 必须用 bash 运行（脚本使用了 bash 数组等特性）
if [ -z "${BASH_VERSION:-}" ]; then
  echo "[ERROR] 请用 bash 运行本脚本：bash start.sh"
  exit 1
fi

set -euo pipefail

# ---------- 颜色输出 ----------
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
info()  { echo -e "${GREEN}[INFO]${NC} $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC} $*"; }
error() { echo -e "${RED}[ERROR]${NC} $*"; }

# ---------- 随机密钥生成 ----------
# 🔴 绝不硬编码密钥。本脚本曾把一个随仓库公开的字面量写死成 JWT 签名密钥，
# 于是任何读过仓库的人都能：
#   ① 伪造任意身份的 access token（`security.py:62` 用它签 JWT，实测可伪造 super_admin）；
#   ② 由 `crypto._fernet()` 的回落规则离线解开 `ai_credentials` 里的 API Key 明文。
# 这把密钥一旦泄露就不可"修复"，只能轮换（scripts/rotate_secrets.py）。
gen_secret() {
  # 32 字节 = 64 位十六进制；满足 config.py 生产校验的 >=32 位门槛
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets; print(secrets.token_hex(32))'
  elif command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    od -An -tx1 -N32 /dev/urandom | tr -d ' \n'
  fi
}

# ---------- 弱熵检测（R13-① 配套） ----------
# 🔴 黑名单不能只做**精确匹配**：「公开串 + 40 个 0」就能绕过（2026-11-26 实测绕过路径）。
# 改为三重判据：①包含公开串 ②最长连续重复字符 ③唯一字符数下限。
# 随机 64 位 hex 串的最长连续重复几乎必然 <8、唯一字符 12~16；而「公开串+40 个 0」
# 最长重复 = 40，必中。三条判据对正常随机密钥零误伤。
max_char_run() {
  # 最长连续相同字符长度（用于识破「真串 + 大片填充」的绕过形态）
  local s="$1" i len max=0 cur=1
  len=${#s}
  for ((i=1; i<len; i++)); do
    if [ "${s:i:1}" = "${s:i-1:1}" ]; then
      cur=$((cur+1))
    else
      [ "$cur" -gt "$max" ] && max=$cur
      cur=1
    fi
  done
  [ "$cur" -gt "$max" ] && max=$cur
  echo "$max"
}

unique_char_count() {
  # 唯一字符数（识破「aaaa…」这类高重复、无公开串特征的弱口令）
  printf '%s' "$1" | fold -w1 | sort -u | wc -l
}

# ---------- 路径配置 ----------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$SCRIPT_DIR/backend"
FRONTEND_DIR="$SCRIPT_DIR/frontend"
ENV_FILE="$BACKEND_DIR/.env"

# ---------- 数据库配置 ----------
# 默认 SQLite（零配置）。切换 MySQL：export DB_ENGINE=mysql 后运行，
# 并确认下方账号/密码与服务器实际一致。
DB_ENGINE="${DB_ENGINE:-sqlite}"   # sqlite | mysql
DB_USER="root"
DB_PASSWORD="password"
DB_NAME="teachhub"
DB_HOST="127.0.0.1"
DB_PORT="3306"

# ---------- 架构检测 ----------
ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|amd64)  ARCH_LABEL="x86_64" ;;
  aarch64|arm64) ARCH_LABEL="arm64" ;;
  *)             ARCH_LABEL="$ARCH" ;;
esac
info "检测到 CPU 架构: $ARCH_LABEL"
info "数据库引擎: $DB_ENGINE"

# ---------- 依赖检查：系统包 ----------
check_system_deps() {
  info "检查系统依赖..."
  local missing=()

  # Python 3
  if ! command -v python3 >/dev/null 2>&1; then missing+=(python3); fi

  # MariaDB/MySQL 服务端（仅 MySQL 模式需要）
  if [ "$DB_ENGINE" = "mysql" ]; then
    if ! systemctl is-active --quiet mariadb 2>/dev/null && \
       ! systemctl is-active --quiet mysql 2>/dev/null && \
       ! command -v mysqld >/dev/null 2>&1 && \
       ! command -v mariadbd >/dev/null 2>&1; then
      missing+=(mariadb-server)
    fi
  fi

  # Node.js 由 check_nodejs 单独处理（需用 nodesource 装高版本，apt 默认源版本过低）

  if [ ${#missing[@]} -gt 0 ]; then
    warn "缺少系统包: ${missing[*]}，尝试安装（需要 root/sudo 权限）..."
    if command -v apt-get >/dev/null 2>&1; then
      sudo DEBIAN_FRONTEND=noninteractive apt-get update -y
      sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
        "${missing[@]}" python3-venv python3-pip curl
    elif command -v yum >/dev/null 2>&1; then
      sudo yum install -y "${missing[@]}" python3-venv python3-pip nodejs npm
    elif command -v dnf >/dev/null 2>&1; then
      sudo dnf install -y "${missing[@]}" python3-venv python3-pip nodejs npm
    else
      error "不支持的包管理器，请手动安装: ${missing[*]}"
      exit 1
    fi
  fi
  info "系统依赖 OK"
}

# ---------- Node.js 检查/安装（前端需要 18+，用 nodesource 装 20 LTS） ----------
check_nodejs() {
  local need_install=false
  local node_major=0

  # 检测 node + npm 是否都存在，且主版本 >= 18
  if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
    need_install=true
  else
    node_major="$(node -v 2>/dev/null | sed 's/^v//' | cut -d. -f1)"
    if ! [[ "$node_major" =~ ^[0-9]+$ ]] || [ "$node_major" -lt 18 ]; then
      need_install=true
    fi
  fi

  if [ "$need_install" = true ]; then
    warn "Node.js 缺失或版本过低（需要 18+），尝试安装 Node 20 LTS（需要 sudo 权限）..."
    if command -v apt-get >/dev/null 2>&1; then
      # Debian/Ubuntu
      sudo apt-get update -y
      sudo apt-get install -y curl ca-certificates
      curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
      sudo apt-get install -y nodejs
    elif command -v dnf >/dev/null 2>&1; then
      # Fedora / RHEL 8+
      curl -fsSL https://rpm.nodesource.com/setup_20.x | sudo bash -
      sudo dnf install -y nodejs
    elif command -v yum >/dev/null 2>&1; then
      # CentOS / RHEL 7
      curl -fsSL https://rpm.nodesource.com/setup_20.x | sudo bash -
      sudo yum install -y nodejs
    else
      error "无法自动安装 Node.js，请手动安装 Node 18+ 后重试"
      exit 1
    fi
  fi

  # 最终校验
  if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
    error "Node.js 安装失败，请手动安装 Node 18+ 后重试"
    exit 1
  fi
  info "Node.js $(node -v) / npm $(npm -v) OK"
}

# ---------- 数据库初始化（仅 MySQL 模式） ----------
setup_database() {
  if [ "$DB_ENGINE" != "mysql" ]; then
    info "使用 SQLite，跳过数据库服务检查"
    return 0
  fi

  info "检查 MariaDB/MySQL 服务..."
  if ! systemctl is-active --quiet mariadb 2>/dev/null && \
     ! systemctl is-active --quiet mysql 2>/dev/null; then
    sudo systemctl start mariadb 2>/dev/null || sudo systemctl start mysql 2>/dev/null || true
    sleep 2
  fi

  info "初始化数据库 ${DB_NAME} ..."
  # 优先尝试 unix_socket 认证的 root（Debian/Ubuntu 默认）
  if sudo mysql -e "SELECT 1" >/dev/null 2>&1; then
    sudo mysql -e "ALTER USER 'root'@'localhost' IDENTIFIED BY '${DB_PASSWORD}'; FLUSH PRIVILEGES;" 2>/dev/null || true
    sudo mysql -e "CREATE DATABASE IF NOT EXISTS ${DB_NAME} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
  elif mysql -u"$DB_USER" -p"$DB_PASSWORD" -h"$DB_HOST" -P"$DB_PORT" -e "SELECT 1" >/dev/null 2>&1; then
    mysql -u"$DB_USER" -p"$DB_PASSWORD" -h"$DB_HOST" -P"$DB_PORT" \
      -e "CREATE DATABASE IF NOT EXISTS ${DB_NAME} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
  else
    error "无法连接数据库。请确认："
    error "  1. MariaDB/MySQL 已安装并启动"
    error "  2. 脚本顶部的 DB_USER / DB_PASSWORD 与实际一致（当前: ${DB_USER}/${DB_PASSWORD}）"
    error "  或改用 SQLite：DB_ENGINE=sqlite bash start.sh"
    exit 1
  fi
  info "数据库 ${DB_NAME} 就绪"
}

# ---------- 后端依赖安装 ----------
setup_backend() {
  info "配置后端虚拟环境..."
  cd "$BACKEND_DIR"

  # 创建 venv（若不存在或损坏）
  if [ ! -x ".venv/bin/python" ]; then
    rm -rf .venv
    python3 -m venv .venv
  fi

  # 安装依赖（阿里云镜像，国内友好）
  info "安装后端依赖（阿里云镜像）..."
  .venv/bin/pip install --upgrade pip -i https://mirrors.aliyun.com/pypi/simple/ -q
  .venv/bin/pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/ -q

  # 确定 DATABASE_URL
  if [ "$DB_ENGINE" = "mysql" ]; then
    DATABASE_URL_VALUE="mysql+pymysql://${DB_USER}:${DB_PASSWORD}@${DB_HOST}:${DB_PORT}/${DB_NAME}?charset=utf8mb4"
  else
    DATABASE_URL_VALUE="sqlite:///./teachhub.db"
  fi

  # 生成 .env（不存在时）；已存在则尊重用户已有配置
  if [ ! -f "$ENV_FILE" ]; then
    warn "未找到 .env，基于当前配置生成..."
    # 两把密钥**各自独立随机**：一把泄露不应连带另一把（SECRET_KEY 泄露 = JWT 可伪造；
    # AI_CREDENTIAL_KEY 泄露 = 库内 AI 凭证可解密，两者影响面完全不同）。
    local new_secret new_ai_key
    new_secret="$(gen_secret)"
    new_ai_key="$(gen_secret)"
    cat > "$ENV_FILE" <<EOF
# 运行环境：development / production
# 注意：`bash start.sh --prod` / `--prod-single` 会强制以 production 启动（覆盖此值），
# 并校验 SECRET_KEY 必须为 >=32 位的强随机串，不合格则拒绝启动。
ENV=development

# 数据库连接串
DATABASE_URL=${DATABASE_URL_VALUE}

# JWT 签名密钥（修改后全部既有登录态立即失效，需重新登录）
SECRET_KEY=${new_secret}
ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=1440

# AI 凭证加密主密钥（用于加密 ai_credentials.api_key_encrypted）
# 修改后库内已加密的 AI Key 将无法解密，须先运行 scripts/rotate_secrets.py 重新加密。
AI_CREDENTIAL_KEY=${new_ai_key}

# CORS 允许来源（逗号分隔）
CORS_ORIGINS=http://localhost:5173,http://127.0.0.1:5173,http://0.0.0.0:5173

# 文件上传上限（字节，默认 20MB）
MAX_UPLOAD_SIZE=20971520
EOF
    chmod 600 "$ENV_FILE" 2>/dev/null || true
    info ".env 已生成（SECRET_KEY / AI_CREDENTIAL_KEY 均为随机生成，未入库、勿提交）"
  else
    # 🔴 R13-③：取**最后一行**（tail -1）。python-dotenv 读取 .env 时是「后者覆盖」，
    # 此前用 head -1（先者胜）与运行时语义相反 —— 同名键出现两次时，preflight 校验的
    # 是第一处、真正生效的却是第二处，校验形同虚设。
    DATABASE_URL_VALUE="$(grep -E '^DATABASE_URL=' "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '[:space:]')"
    info "使用已有 .env 配置（DATABASE_URL=$DATABASE_URL_VALUE）"
  fi
  export DATABASE_URL="$DATABASE_URL_VALUE"

  info "后端依赖 OK"
}

# ---------- 数据库迁移 + 首次 seed ----------
migrate_and_seed() {
  cd "$BACKEND_DIR"
  info "执行数据库迁移 (alembic upgrade head)..."
  if ! .venv/bin/python -m alembic upgrade head; then
    error "数据库迁移失败，无法连接数据库。请检查: $DATABASE_URL"
    error "  - SQLite：确认 backend/ 目录可写"
    error "  - MySQL：确认服务已启动、账号密码正确"
    exit 1
  fi

  info "检查演示数据..."
  .venv/bin/python - <<'PYEOF'
from app.database import SessionLocal
from app.models import User

db = SessionLocal()
try:
    if db.query(User).count() == 0:
        from app.seed import seed_all
        seed_all()
        print("[seed] 已初始化演示数据（admin/admin123, teacher/123456 等）")
    else:
        print("[seed] 数据库已有数据，跳过初始化")
finally:
    db.close()
PYEOF
}

# ---------- esbuild 原生二进制完整性检查 ----------
# 背景：npm 从镜像源（npmmirror 等）安装时，optionalDependencies 的原生
# 二进制可能未正确下载（@esbuild/linux-arm64 只有 JS 包装、缺 ELF 二进制），
# 导致 vite/esbuild 卡死无输出。此函数检测并自动修复。
check_esbuild_binary() {
  cd "$FRONTEND_DIR"

  local esbuild_pkg=""
  case "$ARCH_LABEL" in
    x86_64) esbuild_pkg="@esbuild/linux-x64" ;;
    arm64)  esbuild_pkg="@esbuild/linux-arm64" ;;
    *)      info "非主流架构，跳过 esbuild 原生二进制检查"; return 0 ;;
  esac

  local pkg_dir="node_modules/$esbuild_pkg"
  local bin_path="$pkg_dir/bin/esbuild"

  local binary_ok=false
  if [ -f "$bin_path" ]; then
    local magic
    magic="$(head -c 4 "$bin_path" 2>/dev/null | od -An -tx1 | tr -d ' \n')"
    if [ "$magic" = "7f454c46" ]; then
      binary_ok=true
    fi
  fi

  if [ "$binary_ok" = true ]; then
    info "esbuild 原生二进制 OK ($esbuild_pkg)"
    return 0
  fi

  warn "esbuild 原生二进制缺失/损坏（$esbuild_pkg），尝试自动修复..."
  local esbuild_version
  esbuild_version="$(node -e "console.log(require('esbuild/package.json').version)" 2>/dev/null || echo "0.21.5")"
  info "检测到 esbuild 版本: $esbuild_version"

  local tmp_dir
  tmp_dir="$(mktemp -d)"
  local tgz_path="$tmp_dir/pkg.tgz"

  if command -v npm >/dev/null 2>&1; then
    (cd "$tmp_dir" && npm pack "$esbuild_pkg@$esbuild_version" \
      --registry=https://registry.npmjs.org >/dev/null 2>&1 && \
      tar -xzf ./*.tgz) || {
      error "下载 $esbuild_pkg@$esbuild_version 失败，请手动运行:"
      error "  cd $FRONTEND_DIR && npm rebuild esbuild --registry=https://registry.npmjs.org"
      rm -rf "$tmp_dir"
      return 1
    }
  else
    error "npm 不可用，无法修复 esbuild"
    rm -rf "$tmp_dir"
    return 1
  fi

  if [ -f "$tmp_dir/package/bin/esbuild" ]; then
    mkdir -p "$pkg_dir/bin"
    cp "$tmp_dir/package/bin/esbuild" "$bin_path"
    chmod 755 "$bin_path"
    local magic2
    magic2="$(head -c 4 "$bin_path" | od -An -tx1 | tr -d ' \n')"
    if [ "$magic2" = "7f454c46" ]; then
      info "esbuild 原生二进制修复成功: $bin_path ($(stat -c%s "$bin_path") bytes)"
      rm -rf "$tmp_dir"
      return 0
    else
      error "修复后仍非 ELF 二进制，请手动检查"
      rm -rf "$tmp_dir"
      return 1
    fi
  fi

  error "下载包中未找到二进制，修复失败"
  rm -rf "$tmp_dir"
  return 1
}

# ---------- 前端依赖安装 ----------
setup_frontend() {
  info "配置前端依赖..."
  cd "$FRONTEND_DIR"

  if [ ! -d "node_modules" ] || [ ! -x "node_modules/.bin/vite" ]; then
    warn "node_modules 缺失或不完整，重新安装..."
    rm -rf node_modules package-lock.json
    npm install --registry=https://registry.npmmirror.com
  fi

  check_esbuild_binary
  info "前端依赖 OK"
}

# ---------- 停止旧进程 ----------
# 按进程名 + 端口多管齐下：残留实例会让新实例绑定失败，表现为「改了配置没生效」。
stop_existing_services() {
  pkill -f "uvicorn" 2>/dev/null || true
  pkill -f "run.py" 2>/dev/null || true
  pkill -f "vite" 2>/dev/null || true
  pkill -f "npm run dev" 2>/dev/null || true
  pkill -f "serve.mjs" 2>/dev/null || true
  if command -v fuser >/dev/null 2>&1; then
    fuser -k 8080/tcp 2>/dev/null || true
    fuser -k 5173/tcp 2>/dev/null || true
  fi
  sleep 2
}

# ---------- 构建前端 ----------
build_frontend() {
  info "构建前端（npm run build）..."
  cd "$FRONTEND_DIR"
  # NODE_OPTIONS 置空：部分环境的全局 --max-old-space-size 会让 vite 构建失败
  if ! NODE_OPTIONS="" npm run build; then
    error "前端构建失败，终止部署（未改动线上服务）"
    exit 1
  fi
  info "构建产物: $FRONTEND_DIR/dist"
}

# ---------- 启动服务 ----------
start_services() {
  stop_existing_services

  info "启动后端 (uvicorn :8080)..."
  cd "$BACKEND_DIR"
  # 开发态前端走 Vite dev，后端只做 API（防止 .env 里残留 SERVE_FRONTEND=1）
  export SERVE_FRONTEND=0
  nohup .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8080 > /tmp/teachhub_backend.log 2>&1 &
  echo "  后端日志: /tmp/teachhub_backend.log"

  info "启动前端 (vite :5173)..."
  cd "$FRONTEND_DIR"
  nohup npm run dev -- --host 0.0.0.0 > /tmp/teachhub_frontend.log 2>&1 &
  echo "  前端日志: /tmp/teachhub_frontend.log"

  # 等待端口就绪
  info "等待服务启动..."
  local ok=0
  for ((i=0; i<30; i++)); do
    if curl -sf http://127.0.0.1:8080/health >/dev/null 2>&1 && \
       curl -sf -o /dev/null http://127.0.0.1:5173/ >/dev/null 2>&1; then
      ok=1
      break
    fi
    sleep 1
  done

  echo ""
  echo "======================================================"
  if [ "$ok" = "1" ]; then
    echo "  TeachHub 启动完成!"
    echo "  前端:  http://localhost:5173/   (局域网: http://<本机IP>:5173/)"
    echo "  后端:  http://localhost:8080/   (API 文档: /docs)"
    echo "  数据库: $DB_ENGINE ($DATABASE_URL)"
    echo ""
    echo "  登录账号（seed 数据）："
    echo "    管理员 admin / admin123"
    echo "    教师   teacher / 123456"
    echo "    学生   班级+姓名 / 123456"
  else
    echo "  服务可能未就绪，请查看日志排查："
    echo "    后端: tail -50 /tmp/teachhub_backend.log"
    echo "    前端: tail -50 /tmp/teachhub_frontend.log"
  fi
  echo "======================================================"
  echo ""
}

# ---------- 生产模式前置校验（CRITICAL） ----------
# 修复前的两个问题，缺一不可：
#   ① `--prod` **不设** ENV=production ⇒ config.py 的生产密钥校验根本不触发；
#   ② 脚本自己给了一个随仓库公开的 SECRET_KEY ⇒ 生产部署静默用着公开密钥。
# 现在：生产模式**强制** export ENV=production（环境变量优先级高于 .env），
# 并在启动前校验密钥；不合格就带指引退出，而不是抛一段 pydantic traceback。
preflight_prod_env() {
  local env_val secret secret_len

  if [ ! -f "$ENV_FILE" ]; then
    error ".env 不存在，拒绝以生产模式启动。先执行一次 bash start.sh 生成配置。"
    exit 1
  fi

  # 🔴 R13-③：tail -1 取最后一行（与 python-dotenv「后者覆盖」语义一致，见 setup_backend）
  env_val="$(grep -E '^ENV=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '[:space:]' || true)"
  secret="$(grep -E '^SECRET_KEY=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '[:space:]' || true)"
  secret_len="${#secret}"

  if [ -z "$secret" ]; then
    error ".env 中的 SECRET_KEY 为空，拒绝以生产模式启动。"
    error "  修复：python3 scripts/rotate_secrets.py   （生成随机密钥并重新加密已存 AI 凭证）"
    exit 1
  fi

  # 🔴 R13-①：黑名单用**包含**匹配（原 case 精确匹配可被「公开串+40 个 0」绕过），
  # 并叠加弱熵检测 —— 与 config.py 的 _secret_weakness_reason() 同一套判据。
  # 🔴 R13-① 补遗（2026-11-27 复扫）：case 必须先**小写化**再匹配 —— bash 的 case
  # 是大小写敏感的，而 config.py 是 lower() 后包含匹配；混合大小写的公开串
  # （如 TeachHub-Dev-Secret-Key…）会「preflight 放行、pydantic 启动时才拒」，
  # 两边口径不一致（R13-③ 同族问题：校验脚本与运行时各说各话）。
  case "${secret,,}" in
    *teachhub-dev-secret-key*)
      error "SECRET_KEY 包含随仓库公开的字面量，等同于「密钥已泄露」，拒绝以生产模式启动。"
      error "  风险：任何读过仓库的人都能伪造任意身份的 JWT（含平台超管），"
      error "        并能据此派生出 Fernet 主密钥、离线解密库内的 AI API Key 明文。"
      error "  修复：python3 scripts/rotate_secrets.py"
      error "        完成后还须到 AI 服务商后台作废旧 Key 并换新（旧 Key 视同已泄露）。"
      exit 1
      ;;
  esac

  if [ "$(max_char_run "$secret")" -ge 8 ]; then
    error "SECRET_KEY 含大片重复字符（疑似「真串+填充」的绕过形态），拒绝以生产模式启动。"
    error "  修复：python3 scripts/rotate_secrets.py"
    exit 1
  fi

  if [ "$(unique_char_count "$secret")" -lt 10 ]; then
    error "SECRET_KEY 字符种类过少（熵不足），拒绝以生产模式启动。"
    error "  修复：python3 scripts/rotate_secrets.py"
    exit 1
  fi

  if [ "$secret_len" -lt 32 ]; then
    error "SECRET_KEY 长度只有 ${secret_len} 位（生产要求 >=32 位），拒绝启动。"
    error "  修复：python3 scripts/rotate_secrets.py"
    exit 1
  fi

  # 强制生产环境：环境变量 > .env，因此这一行会覆盖 .env 里的 ENV=development
  export ENV=production
  if [ "$(printf '%s' "$env_val" | tr '[:upper:]' '[:lower:]')" != "production" ]; then
    warn ".env 中 ENV=${env_val:-<未设置>}，已按生产模式覆盖为 ENV=production（仅本次进程）"
  fi
  info "生产模式校验通过（ENV=production，SECRET_KEY ${secret_len} 位）"
}

# ---------- 生产模式 A（默认）：前端 :5173 静态服务 + 后端 :8080 API ----------
# 用 frontend/serve.mjs 而不是 `npm run dev` / `vite preview`：
#   npm run dev   → 首屏 23 请求 / 4.5MB，逐模块 no-cache（线上卡顿的根因）
#   vite preview  → 面向本地验收，不压缩（sirv 只在磁盘已有 .gz 时才走压缩）
#   serve.mjs     → 构建产物 + gzip + /assets 一年 immutable + SPA 回落 + /api 反代，零依赖
start_services_prod() {
  preflight_prod_env
  stop_existing_services
  build_frontend

  info "启动后端 (uvicorn :8080，仅 API)..."
  cd "$BACKEND_DIR"
  # 前端已由 :5173 提供，后端不该再托管一份产物。
  # 用显式 export 0 而不是 unset：.env 里若写了 SERVE_FRONTEND=1，unset 环境变量
  # 是盖不住文件值的（pydantic-settings 的优先级是 环境变量 > .env）。
  export SERVE_FRONTEND=0
  # WORKERS 默认 1；FA-01 后多 worker 不再因「import 期跑迁移」而并发冲突，
  # 但日志轮转 / 进程内指标与限流 /**AI 批改的在途去重**（_inflight，BE-03）
  # 仍按进程独立 —— 调大前请读 start_services_single 里同位置的详细说明。
  nohup .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8080 \
    --workers "${WORKERS:-1}" > /tmp/teachhub_backend.log 2>&1 &
  echo "  后端日志: /tmp/teachhub_backend.log"

  info "启动前端 (静态服务 :5173)..."
  cd "$FRONTEND_DIR"
  nohup env PORT=5173 HOST=0.0.0.0 API_ORIGIN="http://127.0.0.1:8080" \
    node serve.mjs > /tmp/teachhub_frontend.log 2>&1 &
  echo "  前端日志: /tmp/teachhub_frontend.log"

  info "等待服务启动..."
  local ok=0
  for ((i=0; i<30; i++)); do
    if curl -sf http://127.0.0.1:8080/health >/dev/null 2>&1 && \
       curl -sf -o /dev/null http://127.0.0.1:5173/ >/dev/null 2>&1; then
      ok=1
      break
    fi
    sleep 1
  done

  echo ""
  echo "======================================================"
  if [ "$ok" = "1" ]; then
    echo "  TeachHub 启动完成（生产模式：前端 :5173 / 后端 :8080）!"
    echo "  前端:  http://<本机IP>:5173/   (局域网同地址)"
    echo "  后端:  http://<本机IP>:8080/   (API 文档: /docs)"
    echo "  数据库: $DB_ENGINE"
    echo "  校验:  curl -sI http://127.0.0.1:5173/assets/ -H 'Accept-Encoding: gzip'"
    echo ""
    echo "  注意：后续改前端代码需重新执行 bash start.sh --prod（静态产物不热更新）"
  else
    echo "  服务可能未就绪，请查看日志排查："
    echo "    后端: tail -50 /tmp/teachhub_backend.log"
    echo "    前端: tail -50 /tmp/teachhub_frontend.log"
  fi
  echo "======================================================"
  echo ""
}

# ---------- 生产模式 B：前端产物由后端单端口 :8080 托管 ----------
# 适合「只对外开放一个端口」的服务器（或已在前置反向代理里统一入口）。
start_services_single() {
  preflight_prod_env
  stop_existing_services
  build_frontend

  info "启动后端 (uvicorn :8080，托管前端产物)..."
  cd "$BACKEND_DIR"
  # SERVE_FRONTEND 让后端下发 dist 并启用 GZip + 长缓存（见 app/main.py）。
  # workers 默认仍为 1，但**已不再是硬约束**（FA-01）：迁移/建日志/启动对账已从
  # import 期迁到 FastAPI 的 lifespan，且迁移用 <backend>/logs/.migrate.lock 跨进程
  # 串行化，多 worker 并发跑 alembic 的死锁风险已消除。
  # 调大 WORKERS 前请自行确认**三点**（不是三个「建议」，是三个会静默出错的点）：
  #   1) 日志：每个 worker 都会挂一个 TimedRotatingFileHandler 到同一份
  #      backend/logs/teachhub.log，午夜轮转会在多进程间打架（轮转可能失败但并不丢日志）。
  #      要么把日志改成集中收集/按进程分文件，要么接受轮转在 workers>1 时退化。
  #   2) /metrics 与限流是**进程内**状态（见 app/observability.py 顶部说明），
  #      workers=N 时指标是 N 份、限流额度也被放大 N 倍
  #      （`routers/auth.py` 的 `Limiter(key_func=_client_key)` 没配 storage_uri）。
  #   3) AI 批改的「在途去重」也是进程内：`services/ai_analysis.py` 的
  #      `_inflight: set[int]` + `_inflight_lock`（BE-03）。它的语义是「同一份作业已有
  #      一次分析在跑时，后来的请求直接 409」，且这道闸门**排在 reserve_quota 之前**
  #      （被挡下的请求不扣额度）—— 所以单进程下它同时是「防重复消耗」的一道保险。
  #      workers=N 时，两个并发请求会落到不同进程、各自 _acquire_inflight 都成功 ⇒
  #      **重复外呼 + 双扣额度**；而 ai_grading_results.submission_id 是 unique，
  #      结果行只会被后写的那次覆盖成一条 —— **钱花了、账面上看不出来**（最难查的一种）。
  #      ⚠️ 要与 2) 成对处理：迁 _inflight 到 DB/Redis 的同时，Limiter 也得配 storage_uri，
  #      否则只是把「重复扣额度」换成了「限流额度放大 N 倍」。
  export SERVE_FRONTEND=1
  nohup .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8080 \
    --workers "${WORKERS:-1}" > /tmp/teachhub_backend.log 2>&1 &
  echo "  后端日志: /tmp/teachhub_backend.log"

  info "等待服务启动..."
  local ok=0
  for ((i=0; i<30; i++)); do
    if curl -sf http://127.0.0.1:8080/health >/dev/null 2>&1; then ok=1; break; fi
    sleep 1
  done

  echo ""
  echo "======================================================"
  if [ "$ok" = "1" ]; then
    echo "  TeachHub 启动完成（生产模式，单端口）!"
    echo "  访问:  http://<本机IP>:8080/   (API 文档: /docs)"
    echo "  数据库: $DB_ENGINE"
    echo "  校验:  curl -sI http://127.0.0.1:8080/assets/ | grep -i cache"
    echo ""
    echo "  注意：后续改前端代码需重新执行 bash start.sh --prod-single（不会热更新）"
  else
    echo "  服务可能未就绪，请查看日志:"
    echo "    tail -50 /tmp/teachhub_backend.log"
  fi
  echo "======================================================"
  echo ""
}

# ---------- 主流程 ----------
main() {
  # 密钥轮换子命令（仅显式触发；正常启动绝不执行 —— 否则每次重启都会更换
  # JWT 密钥把全体用户踢下线，并让库内 AI 凭证经历一次无谓的解密-重加密）。
  # 用法：bash start.sh rotate-secrets [--dry-run] [--keep-jwt-secret] ...
  if [ "${1:-}" = "rotate-secrets" ]; then
    shift
    local ROTATE_PY="$BACKEND_DIR/.venv/bin/python"
    # Windows venv 布局是 Scripts/python.exe：bin/python 缺失时兜底探测，避免误拦
    if [ ! -x "$ROTATE_PY" ] && [ -x "$BACKEND_DIR/.venv/Scripts/python.exe" ]; then
      ROTATE_PY="$BACKEND_DIR/.venv/Scripts/python.exe"
    fi
    local ROTATE_SCRIPT="$SCRIPT_DIR/scripts/rotate_secrets.py"
    if [ ! -x "$ROTATE_PY" ]; then
      error "后端 venv 不存在（$ROTATE_PY）。先执行一次 bash start.sh --install-only 建好环境再轮换。"
    fi
    if [ ! -f "$ROTATE_SCRIPT" ]; then
      error "轮换脚本不存在（$ROTATE_SCRIPT）。该脚本已随仓库分发（scripts/rotate_secrets.py 在 git 内），请先 git pull 同步后再执行。"
    fi
    info "执行密钥轮换（scripts/rotate_secrets.py）..."
    exec "$ROTATE_PY" "$ROTATE_SCRIPT" "$@"
  fi

  check_system_deps
  check_nodejs
  setup_database
  setup_backend
  migrate_and_seed
  setup_frontend

  if [ "${1:-}" = "--install-only" ]; then
    info "依赖安装完成（--install-only），未启动服务"
    exit 0
  fi

  case "${1:-}" in
    --prod)        start_services_prod ;;
    --prod-single) start_services_single ;;
    *)             start_services ;;
  esac
}

main "$@"
