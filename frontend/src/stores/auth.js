import { defineStore } from 'pinia'
import { ref, computed } from 'vue'

import {
  clearAuthStorage,
  readLastSchoolId,
  readToken,
  readUser,
  writeAuth,
  writeLastSchoolId,
} from '../utils/tokenStorage'

/**
 * 认证状态 store：统一管理 token / 用户信息 / 角色判断 / 学校上下文，
 * 作为响应式视图层（组件内用）。持久化读写统一走 `utils/tokenStorage`（唯一真源），
 * 因此本 store 与 `utils/auth.js` 的数据永远一致。
 *
 * 注意：本 store 的 setAuth/clearAuth 直接调 `tokenStorage`（不调 utils 的 setAuth），
 * 避免「store→utils→_syncStore→store」的递归。
 * 反向路径（utils.setAuth 被调用）由 utils 的 _syncStore 同步回本 store。
 */
export const useAuthStore = defineStore('auth', () => {
  const token = ref(readToken())
  const user = ref(readUser())

  // 角色判断（响应式）
  const isStudent = computed(() => user.value?.role === 'student')
  const isTeacher = computed(() =>
    ['teacher', 'school_admin', 'super_admin'].includes(user.value?.role)
  )
  const isPlatformAdmin = computed(() => user.value?.role === 'super_admin')
  const isSchoolAdmin = computed(() => user.value?.role === 'school_admin')
  // 班主任：教师且至少带一个班主任班（`head_classes` 由登录响应提供）
  const isHeadTeacher = computed(
    () => Array.isArray(user.value?.head_classes) && user.value.head_classes.length > 0
  )

  // 当前用户所属学校（平台超管为 null）
  const schoolId = computed(() => user.value?.school_id ?? null)

  function setAuth(t, u, rt) {
    token.value = t
    user.value = u
    // 「仅显式传入才更新 refresh token」的语义在 tokenStorage.writeAuth 内
    writeAuth(t, u, rt)
  }

  function clearAuth() {
    token.value = ''
    user.value = null
    clearAuthStorage()
  }

  return {
    token,
    user,
    isStudent,
    isTeacher,
    isPlatformAdmin,
    isSchoolAdmin,
    isHeadTeacher,
    schoolId,
    setAuth,
    clearAuth,
    // 对外仍沿用这两个名字（调用方一直这么取），实现下沉到 tokenStorage
    getLastSchoolId: readLastSchoolId,
    setLastSchoolId: writeLastSchoolId,
  }
})
