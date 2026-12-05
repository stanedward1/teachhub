from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import School, User
from app.permissions import is_platform_admin
from app.security import decode_token

# 🔴 SEC-04（2026-11-27）：``must_change_password`` 必须有**服务端**闸门 —— 否则默认
# 口令 ``123456`` 建号的账号拿旧 token 就能直接调任意业务接口（实测），前端的强制改密
# 守卫只挡得住浏览器。白名单只保留**完成强制改密闭环**所需的自身接口；其余一律 403。
# 与前端对齐：PC 路由守卫（`router/index.js` 的强制改密守卫段）与移动端
# （`mobile/views/Login.vue` 里 `must_change_password` 的分支）本来就只放改密页，本闸门
# 堵的是「绕过前端直接 curl」的路径，两边语义一致。
_MCP_ALLOWED_PREFIXES = (
    "/api/auth/password",   # 改密（闭环本体；依赖 get_current_user，必须放行）
    "/api/auth/logout",     # 登出（不依赖本依赖，列出仅为完整性）
    "/api/auth/me",         # 自身状态
    "/api/auth/avatar",     # 自身头像
)

bearer_scheme = HTTPBearer(auto_error=False)


def _as_int(value, *, detail: str) -> int:
    """把 JWT 声明转成 int；非法值一律 401（RBT-84）。

    原实现是裸 ``int(payload.get("sub"))`` / ``int(payload.get("tv") or 0)``：只要
    ``sub`` / ``tv`` 不是数字（签名密钥在开发环境是固定串，旁人可自行签发），
    ``ValueError`` 会一路冒到全局处理器 ⇒ **500 + 全栈日志**，
    而正确的语义是「凭证无效 ⇒ 401」。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail=detail)


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None:
        raise HTTPException(status_code=401, detail="未登录")
    try:
        payload = decode_token(credentials.credentials)
    except Exception:
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
    user_id = payload.get("sub")
    if user_id is None:
        raise HTTPException(status_code=401, detail="无效的凭证")

    user = db.get(User, _as_int(user_id, detail="登录已过期，请重新登录"))
    if user is None:
        raise HTTPException(status_code=401, detail="用户不存在")

    # 租户上下文校验一：token 记录的学校与账号当前归属不一致（换校/迁校）需重新登录
    token_school_id = payload.get("school_id")
    if token_school_id is not None and _as_int(
        token_school_id, detail="登录已过期，请重新登录"
    ) != user.school_id:
        raise HTTPException(status_code=401, detail="账号归属已变更，请重新登录")

    # 会话版本校验（token_version）：改密 / 重置密码会把 `users.token_version` 加一，
    # 旧 access token 的 `tv` 声明随之失配 ⇒ 该账号的全部旧会话**立即失效**。
    # 升级前签发的老 token 没有 `tv` 声明，按 0 处理，因此本次变更本身不会强制全体重登。
    if _as_int(payload.get("tv") or 0, detail="登录状态已失效，请重新登录") != _as_int(
        user.token_version or 0, detail="登录状态已失效，请重新登录"
    ):
        raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录")

    # 租户上下文校验二：停用学校的全部账号拒绝访问（平台超管不属于任何学校，不受限）
    if user.school_id is not None and not is_platform_admin(user):
        school = db.get(School, user.school_id)
        if school is None or school.status != "active":
            raise HTTPException(status_code=403, detail="所属学校已停用，请联系平台管理员")

    # 🔴 SEC-04：强制改密的服务端闸门（放最后 —— 前面的 401/403 语义优先级更高）。
    # 用前缀匹配而不是精确匹配：/api/auth/password/xxx 这类不存在，但前缀集合本身就是
    # 有限的字面量（无路径参数），不会出现 FA-02 那种字典无界增长的问题。
    if user.must_change_password and not request.url.path.startswith(_MCP_ALLOWED_PREFIXES):
        raise HTTPException(status_code=403, detail="首次登录请先修改密码，再进行其他操作")
    return user


def require_roles(*roles: str):
    def checker(user: User = Depends(get_current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=403, detail="无权限访问该资源")
        return user

    return checker


# 学生：仅能访问作业提交平台相关接口
require_student = require_roles("student")
# 教师/管理员：可访问后台全部功能
require_teacher = require_roles("teacher", "school_admin", "super_admin")
# 仅教师本人：**管理员不放行**。
# 用途：需要「严格限定为教师」的端点 —— 如教师查看本班学生 AI 学伴会话
# （docs/DESIGN-AI学伴.md §14.2.1 明确「本轮不给管理员开放」）。
# `require_teacher` 会把 school_admin / super_admin 一并放行，故不能复用它来
# 表达「仅教师」；需要严格教师语义时必须用本依赖。
require_teacher_only = require_roles("teacher")
# 学校管理员及以上
require_school_admin = require_roles("school_admin", "super_admin")
# 平台超管
require_super_admin = require_roles("super_admin")
