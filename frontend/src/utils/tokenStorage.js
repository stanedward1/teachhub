/**
 * 登录态在 `localStorage` 里的**唯一**读写入口（存储 key 也只此一份）。
 *
 * 为什么单独成文件（VUE-20，2026-12-12）：`stores/auth.js` 与 `utils/auth.js` 曾经
 * 互相需要对方 —— store 要用 `getToken/getUser` 初始化 ref，utils 要在写完 localStorage
 * 后把新值同步回 store。两者直接互相 import 就是 ESM 循环依赖
 * （`store → utils/auth → stores/auth`，初始化期可能 TDZ）。当年的绕法是 utils 侧用
 * `await import('../stores/auth')`，代价是 rollup 报一条
 * 「dynamically imported but also statically imported ⇒ 不会分包」的 warning，
 * 而那句 await **不产生任何懒加载收益**（两个模块都必然在主 chunk）。
 *
 * 正确做法是把「读写 localStorage 的原始原语」下沉到本模块，让两侧都**向下**依赖：
 *
 *     stores/auth ─┐
 *                  ├─→ utils/tokenStorage
 *     utils/auth  ─┘
 *
 * 环随之解开，`utils/auth.js` 里对 store 的引用也可以回到普通静态 import。
 *
 * 🔴 不要为了「少一个文件」把这些逻辑并回 `utils/auth.js` —— 那会把循环依赖带回来，
 *    并且 warning 会复发。
 */

const TOKEN_KEY = 'teachhub_token'
const USER_KEY = 'teachhub_user'
const SCHOOL_KEY = 'teachhub_school_id'
// 刷新令牌：与 access token 分开持久化，供 401 静默刷新使用
const REFRESH_TOKEN_KEY = 'refresh_token'

/** access token（无则 null） */
export function readToken() {
  return localStorage.getItem(TOKEN_KEY)
}

/** 持久化的刷新令牌（无则 null） */
export function readRefreshToken() {
  return localStorage.getItem(REFRESH_TOKEN_KEY)
}

/** 持久化的用户信息（未登录或数据损坏时返回 null） */
export function readUser() {
  try {
    return JSON.parse(localStorage.getItem(USER_KEY) || 'null')
  } catch {
    return null
  }
}

/**
 * 写入登录态。
 *
 * @param {string} token          access token
 * @param {object} user           用户信息
 * @param {string} [refreshToken] 刷新令牌；**仅当显式传入（非 null/undefined）时**才更新，
 *                                以免既有调用方（改密 / 换头像等）误清除已有的 refresh token。
 */
export function writeAuth(token, user, refreshToken) {
  localStorage.setItem(TOKEN_KEY, token)
  localStorage.setItem(USER_KEY, JSON.stringify(user))
  if (refreshToken !== undefined && refreshToken !== null) {
    localStorage.setItem(REFRESH_TOKEN_KEY, refreshToken)
  }
}

/** 清空全部登录态（access token + 用户信息 + refresh token） */
export function clearAuthStorage() {
  localStorage.removeItem(TOKEN_KEY)
  localStorage.removeItem(USER_KEY)
  localStorage.removeItem(REFRESH_TOKEN_KEY)
}

/**
 * 仅清除持久化的刷新令牌（保留 access token 与用户信息）。用于「新会话已建立、但服务端未回传
 * refresh_token」的场景（如学生自助注册）：不清除则 localStorage 会残留上一个账号的 refresh token，
 * access token 过期后会拿旧账号身份去刷新，必须显式清除以避免身份串号。
 */
export function clearRefreshTokenStorage() {
  localStorage.removeItem(REFRESH_TOKEN_KEY)
}

/** 记住上次选择的学校（登录页用） */
export function readLastSchoolId() {
  const v = localStorage.getItem(SCHOOL_KEY)
  return v ? Number(v) : null
}

export function writeLastSchoolId(id) {
  if (id) localStorage.setItem(SCHOOL_KEY, String(id))
  else localStorage.removeItem(SCHOOL_KEY)
}
