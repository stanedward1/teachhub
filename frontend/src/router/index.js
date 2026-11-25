import { createRouter, createWebHistory } from 'vue-router'
import {
  isStudent,
  isTeacher,
  isSchoolAdmin,
  isPlatformAdmin,
  isTeacherHead,
  getToken,
  getUser,
} from '../utils/auth'
import { routeDenied, normalizeRoutePath } from '../layout/admin/menuConfig.js'

const routes = [
  // ============ 学生端 ============
  {
    path: '/login',
    name: 'student-login',
    component: () => import('../views/student/Login.vue'),
  },
  {
    path: '/',
    component: () => import('../layout/StudentLayout.vue'),
    meta: { requiresStudent: true },
    children: [
      { path: '', redirect: '/homework' },
      {
        path: 'homework',
        name: 'homework',
        component: () => import('../views/student/HomeworkList.vue'),
      },
      {
        path: 'homework/:id',
        name: 'homework-detail',
        component: () => import('../views/student/HomeworkDetail.vue'),
      },
      {
        path: 'excellent',
        name: 'excellent',
        component: () => import('../views/student/ExcellentList.vue'),
      },
      {
        path: 'excellent/:id',
        name: 'excellent-detail',
        component: () => import('../views/student/ExcellentDetail.vue'),
      },
      {
        path: 'my-submissions',
        name: 'my-submissions',
        component: () => import('../views/student/MySubmissions.vue'),
      },
      {
        path: 'my-submissions/:id',
        name: 'my-submission-detail',
        component: () => import('../views/student/SubmissionDetail.vue'),
      },
      {
        // 路径沿用 /practice：学生书签与历史链接不能失效，页面语义已升级为「学习资源」
        // （编程 / 打字 / 图文新闻 / 法治 / 科普 / 职教，由后端 meta 下发分组）
        path: 'practice',
        name: 'practice',
        component: () => import('../views/student/Practice.vue'),
      },
      {
        // 在线测验：列表 → 作答 → 成绩。与 /homework（上机作业）并列而非合并，
        // 因为测验有独立的三段流程（限时作答、自动判分、逐题解析）。
        path: 'quizzes',
        name: 'student-quizzes',
        component: () => import('../views/student/QuizList.vue'),
      },
      {
        path: 'quizzes/:id/take',
        name: 'student-quiz-take',
        component: () => import('../views/student/QuizTake.vue'),
      },
      {
        path: 'quizzes/:id/result',
        name: 'student-quiz-result',
        component: () => import('../views/student/QuizResult.vue'),
      },
      { path: 'profile', name: 'profile', component: () => import('../views/student/Profile.vue') },
    ],
  },

  // ============ 管理端 ============
  {
    path: '/admin/login',
    name: 'admin-login',
    component: () => import('../views/admin/Login.vue'),
  },
  {
    path: '/admin/change-password',
    name: 'admin-change-password',
    component: () => import('../views/admin/ChangePassword.vue'),
    meta: { requiresTeacher: true },
  },
  {
    path: '/admin',
    component: () => import('../layout/AdminLayout.vue'),
    meta: { requiresTeacher: true },
    children: [
      { path: '', redirect: '/admin/dashboard' },
      {
        path: 'dashboard',
        name: 'dashboard',
        component: () => import('../views/admin/Dashboard.vue'),
      },
      {
        path: 'homework',
        name: 'admin-homework',
        component: () => import('../views/admin/Assignments.vue'),
      },
      {
        path: 'homework/:id/submissions',
        name: 'admin-submissions',
        component: () => import('../views/admin/AssignmentSubmissions.vue'),
      },
      {
        path: 'homework/:id/submissions/:submissionId',
        name: 'admin-submission-detail',
        component: () => import('../views/admin/SubmissionDetail.vue'),
      },
      {
        // 在线测验（与「试卷管理」/exams 是两套东西：那张表只是文件归档）
        path: 'quizzes',
        name: 'admin-quizzes',
        component: () => import('../views/admin/Quizzes.vue'),
      },
      {
        path: 'quizzes/new',
        name: 'admin-quiz-new',
        component: () => import('../views/admin/QuizEditor.vue'),
      },
      {
        path: 'quizzes/:id/edit',
        name: 'admin-quiz-edit',
        component: () => import('../views/admin/QuizEditor.vue'),
      },
      {
        path: 'quizzes/:id/attempts',
        name: 'admin-quiz-attempts',
        component: () => import('../views/admin/QuizAttempts.vue'),
      },
      {
        path: 'promotion',
        name: 'admin-promotion',
        component: () => import('../views/admin/Promotion.vue'),
      },
      {
        path: 'backups',
        name: 'admin-backups',
        component: () => import('../views/admin/Backups.vue'),
      },
      {
        path: 'students',
        name: 'admin-students',
        component: () => import('../views/admin/Students.vue'),
      },
      {
        path: 'students/:id/profile',
        name: 'admin-student-profile',
        component: () => import('../views/admin/StudentProfile.vue'),
      },
      {
        path: 'classrooms',
        name: 'admin-classrooms',
        component: () => import('../views/admin/Classrooms.vue'),
      },
      {
        path: 'scores',
        name: 'admin-scores',
        component: () => import('../views/admin/Scores.vue'),
      },
      {
        path: 'attendance',
        name: 'admin-attendance',
        component: () => import('../views/admin/Attendance.vue'),
      },
      {
        path: 'leaves',
        name: 'admin-leaves',
        component: () => import('../views/admin/Leaves.vue'),
      },
      {
        path: 'communications',
        name: 'admin-communications',
        component: () => import('../views/admin/Communications.vue'),
      },
      {
        path: 'resources',
        name: 'admin-resources',
        component: () => import('../views/admin/Resources.vue'),
      },
      { path: 'exams', name: 'admin-exams', component: () => import('../views/admin/Exams.vue') },
      { path: 'seats', name: 'admin-seats', component: () => import('../views/admin/Seats.vue') },
      {
        path: 'worklogs',
        name: 'admin-worklogs',
        component: () => import('../views/admin/WorkLogs.vue'),
      },
      { path: 'plans', name: 'admin-plans', component: () => import('../views/admin/Plans.vue') },
      {
        path: 'schedules',
        name: 'admin-schedules',
        component: () => import('../views/admin/Schedules.vue'),
      },
      {
        path: 'activities',
        name: 'admin-activities',
        component: () => import('../views/admin/Activities.vue'),
      },
      { path: 'talks', name: 'admin-talks', component: () => import('../views/admin/Talks.vue') },
      {
        path: 'return-records',
        name: 'admin-return-records',
        component: () => import('../views/admin/ReturnRecords.vue'),
      },
      {
        path: 'performances',
        name: 'admin-performances',
        component: () => import('../views/admin/Performances.vue'),
      },
      {
        path: 'student-comments',
        name: 'admin-student-comments',
        component: () => import('../views/admin/StudentComments.vue'),
      },
      {
        path: 'reports',
        name: 'admin-reports',
        component: () => import('../views/admin/WeeklyReport.vue'),
      },
      { path: 'users', name: 'admin-users', component: () => import('../views/admin/Users.vue') },
      {
        path: 'schools',
        name: 'admin-schools',
        component: () => import('../views/admin/Schools.vue'),
      },
      {
        path: 'audit-logs',
        name: 'admin-audit-logs',
        component: () => import('../views/admin/AuditLogs.vue'),
      },
      {
        path: 'settings',
        name: 'admin-settings',
        component: () => import('../views/admin/Settings.vue'),
      },
      {
        path: 'platform-settings',
        name: 'admin-platform-settings',
        component: () => import('../views/admin/PlatformSettings.vue'),
      },
    ],
  },

  // ============ 移动端（班主任/管理员） ============
  {
    path: '/m/login',
    name: 'mobile-login',
    component: () => import('../mobile/views/Login.vue'),
  },
  {
    path: '/m/change-password',
    name: 'mobile-change-password',
    component: () => import('../mobile/views/ChangePassword.vue'),
    meta: { requiresTeacher: true },
  },
  {
    path: '/m',
    component: () => import('../mobile/layout/MobileLayout.vue'),
    meta: { requiresTeacher: true },
    children: [
      { path: '', redirect: '/m/home' },
      { path: 'home', name: 'm-home', component: () => import('../mobile/views/Home.vue') },
      {
        path: 'students',
        name: 'm-students',
        component: () => import('../mobile/views/StudentList.vue'),
      },
      {
        path: 'students/:id',
        name: 'm-student-overview',
        component: () => import('../mobile/views/StudentOverview.vue'),
      },
      {
        path: 'checkin',
        name: 'm-checkin',
        component: () => import('../mobile/views/Checkin.vue'),
      },
      {
        path: 'attendance-stats',
        name: 'm-attendance-stats',
        component: () => import('../mobile/views/AttendanceStats.vue'),
      },
      { path: 'record', name: 'm-record', component: () => import('../mobile/views/Record.vue') },
      {
        path: 'leaves',
        name: 'm-leaves',
        component: () => import('../mobile/views/LeaveList.vue'),
      },
    ],
  },

  // ============ 错误页 ============
  // 403 无权限专页：不设 meta 门控 —— 能到这里的都是已登录用户（守卫 403 分支跳转），
  // 路径不在 /admin、/m、学生端前缀内，不会与登录/角色门控形成死循环。
  {
    path: '/403',
    name: 'forbidden',
    component: () => import('../views/error/ForbiddenView.vue'),
  },

  // catch-all 必须保持在路由表末位：坏链接不再静默吞掉，而是落到 404 专页
  {
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('../views/error/NotFoundView.vue'),
  },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
})

router.beforeEach((to) => {
  const hasToken = !!getToken()
  const user = getUser()
  // 统一用**归一化后**的路径做归属判断与门控比对：`to.path` 会原样保留用户输入的大小写
  // 与尾斜杠，而 vue-router 的匹配是「大小写不敏感 + strict:false」—— 直接拿 `to.path`
  // 比会被 `/ADMIN/users`、`/admin/users/` 绕过（后者连登录拦截一起跳过）。
  // 注意：仅用于**比对**；跳转目标与回跳参数仍用 `to.fullPath` 保留原始形态。
  const path = normalizeRoutePath(to.path)
  const isTeacherArea = path.startsWith('/admin') || path.startsWith('/m')
  const isMobileArea = path.startsWith('/m')

  // 学生端页面：仅学生可访问（教师/管理员跳后台，不再预览）
  if (to.meta.requiresStudent) {
    if (!hasToken) return { path: '/login', query: { redirect: to.fullPath } }
    if (isTeacher()) return { path: '/admin' }
    // 学生强制改密
    if (user?.must_change_password && path !== '/profile') {
      return { path: '/profile' }
    }
    return true
  }

  // 管理端 + 移动端访问控制（教师/管理员）
  if (isTeacherArea && path !== '/admin/login' && path !== '/m/login') {
    if (!hasToken || !isTeacher()) {
      const loginPath = isMobileArea ? '/m/login' : '/admin/login'
      return { path: loginPath, query: { redirect: to.fullPath } }
    }
    // 强制改密：未改密的用户只能访问改密页
    const pwdPath = isMobileArea ? '/m/change-password' : '/admin/change-password'
    if (user?.must_change_password && path !== pwdPath) {
      return { path: pwdPath, query: { first: 1 } }
    }
    // 角色门控：与侧边栏菜单**同一口径**（由 MENU 的 need 派生，见 menuConfig）。
    // 菜单隐藏只是「看不见」，手输 URL 依旧可以直达 —— 这里补上真正的可达性拦截：
    //   need=admin        → 学校管理员及以上（/admin/users、/admin/settings）
    //   need=platform     → 仅平台超管（/admin/schools、/admin/platform-settings）
    //   need=head_teacher → 学校管理员及以上**或**班主任（/admin/audit-logs）
    //                       后端刻意允许班主任查看本班审计日志（科任老师 403），
    //                       故此处不能用 isSchoolAdmin 一刀切 —— 那会把班主任的能力封掉。
    // 判定逻辑放在 menuConfig.routeDenied（纯函数，可单测），避免与菜单过滤各写一份。
    // 后端各写接口另有 require_school_admin / require_super_admin 门槛，本处是第二道防线。
    if (!isMobileArea) {
      const denied = routeDenied(path, {
        isAdmin: isSchoolAdmin() || isPlatformAdmin(),
        isPlatform: isPlatformAdmin(),
        isHeadTeacher: isTeacherHead(),
      })
      if (denied) {
        // 跳 403 专页（仅 admin 区域会走到这里；mobile 区域不受影响）。
        // /403 不在受控前缀内，守卫对其直接放行，不会形成重定向死循环。
        return { path: '/403' }
      }
    }
  }

  // 已登录访问登录页 → 跳转对应首页/改密页
  if (path === '/admin/login' && hasToken && isTeacher()) {
    return { path: user?.must_change_password ? '/admin/change-password' : '/admin' }
  }
  if (path === '/m/login' && hasToken && isTeacher()) {
    return { path: user?.must_change_password ? '/m/change-password' : '/m/home' }
  }
  if (path === '/login' && hasToken && isStudent()) {
    return { path: user?.must_change_password ? '/profile' : '/' }
  }
  if (path === '/login' && hasToken && isTeacher()) {
    return { path: '/admin' }
  }

  // 已登录学生访问后台/移动端时，跳转到学生端
  if (hasToken && isStudent() && isTeacherArea) {
    return { path: '/' }
  }

  return true
})

export default router
