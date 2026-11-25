/**
 * TeachHub 后台布局的菜单配置与派生逻辑。
 *
 * 本模块是纯数据 + 纯函数：不含任何 Vue 依赖，也不含样式，
 * 便于单独测试与复用（从 AdminLayout.vue 抽取，行为与原文件完全一致）。
 */

/**
 * 后台侧边栏菜单树。
 *
 * 结构约定：
 * - 叶子项：`{ index, label, icon?, need? }`，`index` 即路由路径，点击后由 el-menu 的 router 模式跳转。
 * - 分组项：`{ key, label, icon, children: [...] }`，`key` 作为 el-sub-menu 的 index。
 * - `need`：角色门控，`'admin'` 需学校管理员及以上，`'platform'` 需平台管理员，
 *   `'head_teacher'` 需「学校管理员及以上 **或** 班主任（教师且带班主任班）」；
 *   缺省表示对所有角色可见。
 *
 * 注意：菜单顺序、文案、图标与原 AdminLayout.vue 逐字保持一致。
 *
 * @type {Array<{index?: string, key?: string, label: string, icon?: string, need?: string, children?: Array<object>}>}
 */
export const MENU = [
  { index: '/admin/dashboard', label: '数据看板', icon: 'Odometer' },
  {
    key: 'hw',
    label: '上机作业管理',
    icon: 'Document',
    children: [
      { index: '/admin/homework', label: '任务列表' },
      // 在线测验：结构化组卷 + 自动判分，和「任务列表」（交文件）是两条业务线。
      // 与「试卷管理」也不重叠 —— 那张表只是 doc/pdf 文件归档。
      { index: '/admin/quizzes', label: '在线测验' },
    ],
  },
  {
    key: 'workbench',
    label: '教师工作台',
    icon: 'Briefcase',
    children: [
      { index: '/admin/students', label: '学生管理' },
      { index: '/admin/scores', label: '成绩管理' },
      // 考勤点名**刻意不设 need**（RBT-124 返工）：后端 `is_teacher_class_owner`
      // 的判据是「`Classroom.teacher_id` == 教师 **或** `class_teacher` 表存在该
      // (class_id, 教师) 行」，即**班主任 ∪ 科任老师**都放行（见 permissions.py:197-210）；
      // /api/attendance* 三接口用的正是它。此前标 `head_teacher`（只认班主任）比后端更严，
      // 会把科任老师挡在 /403，而同一批人在移动端 /m/checkin 却能点名（移动端不受
      // routeDenied 约束）—— 属「前端比后端更窄」的能力缺失，不是安全加固。
      //
      // 不设 need 不会越权：本页的班级下拉来自 `GET /api/classrooms`，该接口同样走
      // `filter_classrooms_by_teacher`（班主任 ∪ 科任），教师选不到别人的班；后端各接口
      // 还会再按 `is_teacher_class_owner` 403 兜底。完全不带班的教师进来只会看到空下拉
      // （页面给「你还没有带班班级」文案），无副作用。
      { index: '/admin/attendance', label: '考勤点名' },
      // 本页只是请假登记/销假，与考勤无关，RBT-124 把原「考勤管理」正名为「请假管理」
      { index: '/admin/leaves', label: '请假管理' },
      { index: '/admin/communications', label: '家校沟通' },
      { index: '/admin/resources', label: '资源管理' },
      { index: '/admin/exams', label: '试卷管理' },
      { index: '/admin/seats', label: '座位表' },
    ],
  },
  {
    key: 'classlog',
    label: '班级日志',
    icon: 'Notebook',
    children: [
      { index: '/admin/classrooms', label: '班级管理' },
      { index: '/admin/worklogs', label: '工作日志' },
      { index: '/admin/plans', label: '计划总结' },
      { index: '/admin/schedules', label: '课程表' },
      { index: '/admin/activities', label: '班级活动' },
      { index: '/admin/talks', label: '师生谈心' },
      { index: '/admin/return-records', label: '返校记录' },
      { index: '/admin/performances', label: '学生表现（含积分）' },
      { index: '/admin/student-comments', label: '学生评语' },
      { index: '/admin/reports', label: '班级报告' },
    ],
  },
  {
    key: 'system',
    label: '系统管理',
    icon: 'Setting',
    children: [
      { index: '/admin/users', label: '账号管理', need: 'admin' },
      { index: '/admin/schools', label: '学校管理', need: 'platform' },
      { index: '/admin/platform-settings', label: '平台设置', need: 'platform' },
      // 审计日志：后端 `/admin/audit-logs` 刻意允许**班主任**查看本班日志
      // （科任老师 403，见 admin_service._visible_audit_class_ids），因此这里用
      // `head_teacher` 而不是 `admin` —— 否则班主任的这项能力会被前端菜单/守卫
      // 一并封掉（此前就是这种「后端给、前端不给」的半开状态）。
      { index: '/admin/audit-logs', label: '审计日志', need: 'head_teacher' },
      // 学年升班：一次操作改全校班级的年级/毕业状态，属系统级操作，对齐「学校管理员及以上」
      { index: '/admin/promotion', label: '学年升班', need: 'admin' },
      // 数据库备份：导出的是**整库快照**（含所有学校数据），只给平台超管
      { index: '/admin/backups', label: '数据库备份', need: 'platform' },
      { index: '/admin/settings', label: '系统设置', need: 'admin' },
    ],
  },
]

/**
 * 路由路径 -> 页面标题（用于顶栏面包屑）。
 *
 * 注意：本映射刻意与路由表保持一致的原文件内容（24 条）。
 * 其中不含 `/admin/audit-logs`，该路径的面包屑会退化为 `['TeachHub']`，属既有行为，保持不变。
 *
 * @type {Record<string, string>}
 */
export const PAGE_TITLES = {
  '/admin/dashboard': '数据看板',
  '/admin/homework': '作业任务',
  '/admin/quizzes': '在线测验',
  '/admin/students': '学生管理',
  '/admin/classrooms': '班级管理',
  '/admin/scores': '成绩管理',
  '/admin/attendance': '考勤点名',
  '/admin/leaves': '请假管理',
  '/admin/communications': '家校沟通',
  '/admin/resources': '资源管理',
  '/admin/exams': '试卷管理',
  '/admin/seats': '座位表',
  '/admin/worklogs': '工作日志',
  '/admin/plans': '计划总结',
  '/admin/schedules': '课程表',
  '/admin/activities': '班级活动',
  '/admin/talks': '师生谈心',
  '/admin/return-records': '返校记录',
  '/admin/performances': '学生表现（含积分）',
  '/admin/student-comments': '学生评语',
  '/admin/reports': '班级报告',
  '/admin/users': '账号管理',
  '/admin/schools': '学校管理',
  '/admin/settings': '系统设置',
  '/admin/platform-settings': '平台设置',
  '/admin/promotion': '学年升班',
  '/admin/backups': '数据库备份',
}

/**
 * 按角色过滤菜单树。
 *
 * 仅为分组项过滤其 `children`，分组外壳始终保留（与原模板中 el-sub-menu
 * 恒渲染、仅子项用 v-if 的行为一致）；叶子项无 `need` 时对所有角色可见。
 *
 * @param {Array<object>} menu 原始菜单树（通常为 {@link MENU}）。
 * @param {{ isAdmin?: boolean, isPlatform?: boolean, isHeadTeacher?: boolean }} roles 当前用户角色标志。
 *        `isHeadTeacher` 指「教师且担任至少一个班的班主任」，用于 `need: 'head_teacher'`。
 * @returns {Array<object>} 过滤后的菜单树（不修改入参）。
 */
export function filterMenuByRole(
  menu,
  { isAdmin = false, isPlatform = false, isHeadTeacher = false } = {}
) {
  return menu.map((group) => {
    if (!group.children) return group
    const children = group.children.filter((leaf) => {
      if (leaf.need === 'admin') return isAdmin
      if (leaf.need === 'platform') return isPlatform
      // 管理员及以上本就包含在「可看审计日志」范围内，故与 isAdmin 取或
      if (leaf.need === 'head_teacher') return isAdmin || isHeadTeacher
      return true
    })
    return { ...group, children }
  })
}

/**
 * 路由路径 -> 角色门控（由 {@link MENU} 的 `need` 派生）。
 *
 * **单一事实来源**：路由守卫按本函数拦截，侧边栏按 `need` 隐藏，二者永不走样。
 * 历史上二者各写一份，导致「菜单看不见、手输 URL 却能直达」的越权页面
 * （`/admin/users`、`/admin/schools`、`/admin/platform-settings`、`/admin/settings`、
 * `/admin/audit-logs`）。新增受控页面只需在 {@link MENU} 里写一次 `need`。
 *
 * @param {string} path 目标路由路径。
 * @returns {'admin'|'platform'|'head_teacher'|undefined} `'admin'` 需学校管理员及以上；
 *          `'platform'` 需平台超管；`'head_teacher'` 需学校管理员及以上**或**班主任；
 *          `undefined` 表示不做角色门控。
 */
export function routeNeed(path) {
  const target = normalizeRoutePath(path)
  for (const group of MENU) {
    for (const leaf of group.children || []) {
      if (normalizeRoutePath(leaf.index) === target) return leaf.need
    }
  }
  return undefined
}

/**
 * 归一化路由路径：去掉末尾斜杠并转小写。
 *
 * 必须归一化才能做「路径 → 门控」比对：vue-router 默认**大小写不敏感**且
 * `strict: false`，所以 `/admin/users/`、`/ADMIN/users` 都会匹配到同一个页面，
 * 而 `to.path` 会**原样保留**用户输入的形态。基于原始 `to.path` 做精确比对或前缀
 * 判断都会被绕开（实测后果）：
 * - `/admin/users/` → `routeNeed` 拿到带尾斜杠的串，精确匹配失败 → 返回 `undefined`
 *   → 门控整体放行（5 个受控页面全部可越权进入）；
 * - `/ADMIN/users` → 连守卫外层的 `startsWith('/admin')` 都失效，整段管理端分支被跳过
 *   → **连 `!hasToken || !isTeacher()` 登录拦截也一并跳过**。
 *
 * @param {string} path 原始路径（通常是 `to.path`）。
 * @returns {string} 归一化后的路径（至少为 `'/'`）。
 */
export function normalizeRoutePath(path) {
  return (path || '').replace(/\/+$/, '').toLowerCase() || '/'
}

/**
 * 判断某路径对给定角色**是否应被拒绝**（与 {@link routeNeed} 同源，供路由守卫使用）。
 *
 * 抽成纯函数的目的：守卫里的多条件与菜单过滤必须永远一致，而内联在 `router/index.js`
 * 里的条件无法被单独验证。此函数可脱离 vue-router 直接测试（见本轮验证 harness）。
 *
 * 角色语义（调用方需按此口径传参）：
 * - `isAdmin`：学校管理员**或**平台超管（即「管理员及以上」）；
 * - `isPlatform`：仅平台超管；
 * - `isHeadTeacher`：教师且担任至少一个班的班主任。
 *
 * @param {string} path 目标路由路径（内部会归一化）。
 * @param {{ isAdmin?: boolean, isPlatform?: boolean, isHeadTeacher?: boolean }} roles 角色标志。
 * @returns {boolean} `true` 表示无权访问该页面。
 */
export function routeDenied(
  path,
  { isAdmin = false, isPlatform = false, isHeadTeacher = false } = {}
) {
  const need = routeNeed(path)
  if (need === 'admin') return !isAdmin
  if (need === 'platform') return !isPlatform
  if (need === 'head_teacher') return !isAdmin && !isHeadTeacher
  return false
}

/**
 * 由当前路由路径推导 el-menu 的激活项。
 *
 * 作业提交审阅等子页面（路径含 `/submissions`）归属「任务列表」。
 *
 * @param {string} path 当前路由路径。
 * @returns {string} 应高亮的菜单 index。
 */
export function resolveActiveMenu(path) {
  if (path.includes('/submissions')) return '/admin/homework'
  // 测验的三个子页（组卷 / 判分）在菜单里只有一个入口，必须归到列表项上，
  // 否则进子页时侧边栏整块不高亮，用户会以为「点丢了」
  if (path.startsWith('/admin/quizzes')) return '/admin/quizzes'
  return path
}

/**
 * 由当前路由路径推导顶栏面包屑。
 *
 * 规则与原实现一致：
 * 1. 路径含 `/submissions` -> `['上机作业管理', '提交审阅']`；
 * 2. 命中 {@link PAGE_TITLES} -> `[标题]`；
 * 3. 否则 -> `['TeachHub']`。
 *
 * @param {string} path 当前路由路径。
 * @returns {string[]} 面包屑文本数组。
 */
export function resolveBreadcrumb(path) {
  if (path.includes('/submissions')) return ['上机作业管理', '提交审阅']
  if (path === '/admin/quizzes/new') return ['上机作业管理', '新建测验']
  if (/^\/admin\/quizzes\/[^/]+\/edit$/.test(path)) return ['上机作业管理', '编辑测验']
  if (/^\/admin\/quizzes\/[^/]+\/attempts$/.test(path)) return ['上机作业管理', '测验作答情况']
  const name = PAGE_TITLES[path]
  if (!name) return ['TeachHub']
  return [name]
}
