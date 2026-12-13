import { getActivePinia } from 'pinia'

import { useAuthStore } from '../stores/auth'
import {
  clearAuthStorage,
  clearRefreshTokenStorage,
  readLastSchoolId,
  readRefreshToken,
  readToken,
  readUser,
  writeAuth,
  writeLastSchoolId,
} from './tokenStorage'

// 🔴 存储 key 与「读写 localStorage」的原语统一在 `./tokenStorage`（唯一真源，VUE-20）。
// 本模块现在是 store 的**上游**（store 只依赖 tokenStorage），所以下面可以直接静态
// import store —— 不再是循环依赖，也不需要 `await import()`。
export function getToken() {
  return readToken()
}

/** 读取持久化的刷新令牌（无则返回 null） */
export function getRefreshToken() {
  return readRefreshToken()
}

export function getUser() {
  return readUser()
}

/**
 * 写入登录态。
 *
 * @param {string} token        access token
 * @param {object} user         用户信息
 * @param {string} [refreshToken] 刷新令牌；仅当显式传入（非 null/undefined）时才更新，
 *                                以免既有调用方（改密 / 头像等）误清除已有的 refresh token。
 */
export function setAuth(token, user, refreshToken) {
  writeAuth(token, user, refreshToken)
  _syncStore()
}

export function clearAuth() {
  clearAuthStorage()
  _syncStore()
}

/**
 * 仅清除持久化的刷新令牌（保留 access token 与用户信息）。用于「新会话已建立、但服务端未回传
 * refresh_token」的场景（如学生自助注册）：不清除则 localStorage 会残留上一个账号的 refresh token，
 * access token 过期后会拿旧账号身份去刷新（§3.6），必须显式清除以避免身份串号。
 */
export function clearRefreshToken() {
  clearRefreshTokenStorage()
}

/**
 * 写完 localStorage 后同步已激活的 Pinia store 的 ref（若存在），使组件内的响应式登录态
 * （useAuthStore）与 localStorage 保持一致。store 的 setAuth/clearAuth 内部直接调
 * `tokenStorage`（不调用本模块的 setAuth），因此不会形成递归。
 *
 * VUE-20：`stores/auth.js` 已改为只依赖 `utils/tokenStorage`，本模块对它的引用因此是
 * **普通的静态 import**，不再需要 `await import()` 绕循环依赖 —— 那条动态 import 曾让
 * rollup 报「dynamically imported but also statically imported」warning，且不产生任何
 * 分包收益。
 */
function _syncStore() {
  const pinia = getActivePinia()
  if (!pinia) return
  const store = useAuthStore(pinia)
  const token = getToken()
  const user = getUser()
  if (store.token !== token) store.token = token
  if (store.user !== user) store.user = user
}

export function isStudent() {
  return getUser()?.role === 'student'
}

/** 后台角色：教师 / 学校管理员 / 平台超管 */
export function isTeacher() {
  return ['teacher', 'school_admin', 'super_admin'].includes(getUser()?.role)
}

/** 平台超管：跨学校管理 */
export function isPlatformAdmin() {
  return getUser()?.role === 'super_admin'
}

/** 学校管理员：本校最高管理员 */
export function isSchoolAdmin() {
  return getUser()?.role === 'school_admin'
}

/**
 * 班主任：教师角色且至少担任一个班的班主任。依赖登录响应里的 `head_classes`（由后端
 * `auth_service.public_user` 提供，与 `/admin/audit-logs` 的可见范围同源）。**仅用于前端展示层判断**
 * （是否展示审计日志菜单 / 是否放行该路由）；真正的数据边界由后端按班级过滤，科任老师直接调接口仍 403。
 */
export function isTeacherHead() {
  const headClasses = getUser()?.head_classes
  return Array.isArray(headClasses) && headClasses.length > 0
}

/** 记住上次选择的学校（登录页用） */
export function getLastSchoolId() {
  return readLastSchoolId()
}

export function setLastSchoolId(id) {
  writeLastSchoolId(id)
}
