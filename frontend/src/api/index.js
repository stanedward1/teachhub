import request from './request'

// 「任务 AI 综合分析」的等待上限（毫秒）。**必须与后端 `settings.AI_ANALYSIS_TIMEOUT`
// 满足 `2 × 60 秒 + 余量 < 本值`**：该接口是同步外呼，最坏情况会因输出截断重试一次，
// 而额度在后端预留时就已 commit（失败不退还）。若前端先放弃，教师看到的只是「请求超时」，
// 服务端却可能已经算完并扣了 1~2 次额度 —— 于是「超时 → 按提示重试 → 再扣一次」变成
// 必然路径（2026-11 审计 RBT-51）。全局 axios 超时是 30 秒，远小于这里的耗时，所以
// 这一个接口必须单独放宽；后端同时用「在途去重」让重试拿到 409 而不是第二次扣费。
const ANALYSIS_TIMEOUT_MS = 180000

// 「AI 出题」的等待上限（毫秒）。与 ANALYSIS_TIMEOUT_MS 同构：后端同步外呼走
// `settings.AI_ANALYSIS_TIMEOUT`，最坏因截断重试 2 次；⚠️ 超时配置必须放在 axios
// 的**第三个参数**（config）——放第二参会整个被当成请求体，静默退回全局 30 秒。
const AI_QUIZ_TIMEOUT_MS = 180000

// ============ 通用 CRUD 工厂 ============
// 各资源接口的四件套只有 URL 段不同，统一由此生成，避免 13 份逐字复制。
// `methods` 显式声明该资源真实存在的方法：后端没有 update 的资源不要凭空暴露。
const CRUD_METHODS = {
  list: (base) => (params) => request.get(`/api/${base}`, { params }),
  create: (base) => (data) => request.post(`/api/${base}`, data),
  update: (base) => (id, data) => request.put(`/api/${base}/${id}`, data),
  remove: (base) => (id) => request.delete(`/api/${base}/${id}`),
}

function crud(base, methods = Object.keys(CRUD_METHODS)) {
  return Object.fromEntries(methods.map((m) => [m, CRUD_METHODS[m](base)]))
}

// ============ 认证 ============
export const authApi = {
  login: (data) => request.post('/api/auth/login', data),
  // 注意：刷新令牌（/api/auth/refresh）刻意**不在**本封装内。access token 过期的静默刷新
  // 由 api/request.js 的 401 拦截器用「裸 axios 实例」直接发起（避免刷新请求自身 401 时递归），
  // 前端无其他刷新入口（原 authApi.refresh 零调用，已删除）。
  // 退出登录：注销服务端 refresh token
  logout: (refreshToken) => request.post('/api/auth/logout', { refresh_token: refreshToken }),
  register: (data) => request.post('/api/auth/register', data),
  changePassword: (data) => request.put('/api/auth/password', data),
  uploadAvatar: (formData) =>
    request.post('/api/auth/avatar', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    }),
  // 登录页学校下拉（无需登录）
  publicSchools: () => request.get('/api/auth/schools'),
  // 学生登录页注册开关（无需登录）
  registrationStatus: () => request.get('/api/auth/registration-status'),
}

// ============ 公共 ============
export const metaApi = {
  classes: (schoolId) =>
    request.get('/api/meta/classes', { params: schoolId ? { school_id: schoolId } : {} }),
  practice: () => request.get('/api/meta/practice'),
}

// ============ 租户（学校）管理：平台超管 ============
export const schoolApi = {
  ...crud('schools'),
  setStatus: (id, status) => request.put(`/api/schools/${id}/status`, { status }),
}

// ============ 作业提交平台 ============
export const homeworkApi = {
  assignments: (params) => request.get('/api/homework/assignments', { params }),
  assignment: (id) => request.get(`/api/homework/assignments/${id}`),
  createAssignment: (data) => request.post('/api/homework/assignments', data),
  updateAssignment: (id, data) => request.put(`/api/homework/assignments/${id}`, data),
  copyAssignment: (id, data) => request.post(`/api/homework/assignments/${id}/copy`, data),
  // 复制弹窗候选班级：后端逐班带 has_duplicate（查重口径唯一真源，不限创建者）
  copyTargets: (id) => request.get(`/api/homework/assignments/${id}/copy-targets`),
  deleteAssignment: (id) => request.delete(`/api/homework/assignments/${id}`),
  submissions: (id, params) =>
    request.get(`/api/homework/assignments/${id}/submissions`, { params }),
  // 未交名单：该作业下发班级中尚未提交的学生
  unsubmitted: (id) => request.get(`/api/homework/assignments/${id}/unsubmitted`),
  // 分数段分布：各分数段人数 + 已评分学生（含有效分）+ 未交学生单列
  scoreDistribution: (id) =>
    request.get(`/api/homework/assignments/${id}/score-distribution`),
  submissionDetail: (id) => request.get(`/api/homework/submissions/${id}`),
  // AI 批改（教师手动触发）：整份作业批量批改 / 单份提交批改
  aiGradeAssignment: (id) => request.post(`/api/homework/assignments/${id}/ai-grade`),
  // AI 批改进度（轮询用）：返回 {total,success,failed,pending,ungraded,done,finished}
  aiGradeProgress: (id) => request.get(`/api/homework/assignments/${id}/ai-grade/progress`),
  // 任务 AI 综合分析（基于逐生 AI 批改结论 + 教师评分 + 班级统计，**不含提交原文**；
  // 每次消耗 1~2 次 AI 额度）。同步接口 ⇒ 单独放宽超时，见 ANALYSIS_TIMEOUT_MS。
  analyzeAssignment: (id) =>
    request.post(`/api/homework/assignments/${id}/ai-analysis`, null, {
      timeout: ANALYSIS_TIMEOUT_MS,
    }),
  aiGradeSubmission: (id) => request.post(`/api/homework/submissions/${id}/ai-grade`),
  addSubmissionComment: (id, data) =>
    request.post(`/api/homework/submissions/${id}/comments`, data),
  deleteSubmissionComment: (submissionId, commentId) =>
    request.delete(`/api/homework/submissions/${submissionId}/comments/${commentId}`),
  submit: (id, data) => request.post(`/api/homework/assignments/${id}/submissions`, data),
  mySubmissions: () => request.get('/api/homework/my-submissions'),
  markExcellent: (submissionId, data) =>
    request.post(`/api/homework/submissions/${submissionId}/excellent`, data),
  unmarkExcellent: (submissionId) =>
    request.delete(`/api/homework/submissions/${submissionId}/excellent`),
  excellent: () => request.get('/api/homework/excellent'),
  excellentDetail: (id) => request.get(`/api/homework/excellent/${id}`),
  addComment: (id, data) => request.post(`/api/homework/excellent/${id}/comments`, data),
  // ============ AI 学伴（设计 §4.2）============
  // 学生侧（可写）：提问 / 取历史 / 清空本会话。依赖 require_student，教师不可调用。
  // 注意：ask 无幂等性，重试会再扣 1 次额度（设计 §2.2.2 方案 A）。
  companionAsk: (id, data) => request.post(`/api/homework/assignments/${id}/companion/ask`, data),
  companionHistory: (id) => request.get(`/api/homework/assignments/${id}/companion/history`),
  // 每生独立配额：查询本生今日剩余次数（只读；同学伴开关由后端统一判定）
  companionQuota: (id) => request.get(`/api/homework/assignments/${id}/companion/quota`),
  clearCompanion: (id) => request.delete(`/api/homework/assignments/${id}/companion`),
  // 教师侧（只读，设计 §14.2）：本班学生的学伴会话列表 / 单会话完整消息。
  // 🔴 会话列表是纯附加信息：调用方（AssignmentSubmissions）已按失败降级为空处理，
  // 故允许传 `_silent: true` 抑制全局拦截器的错误弹窗（避免噪音）。
  companionConversations: (id, params, config = {}) =>
    request.get(`/api/homework/assignments/${id}/companion/conversations`, { params, ...config }),
  companionConversationDetail: (conversationId) =>
    request.get(`/api/homework/companion/conversations/${conversationId}`),

  // ============ 作品互评（docs/ARCH-2026-11-28-PEER-REVIEW.md §3.4） ============
  // 学生侧：待互评任务列表（作者匿名）/ 提交互评 / 查看自己收到的互评。
  // received 在未完成全部互评时返回 409 —— 属预期分支，调用方应传 `_silent: true`
  // 自行兜底展示进度提示，避免全局拦截器弹红字。
  myPeerReviews: () => request.get('/api/homework/peer-reviews/mine'),
  submitPeerReview: (id, data) => request.post(`/api/homework/peer-reviews/${id}/submit`, data),
  receivedPeerReviews: (id, config = {}) =>
    request.get(`/api/homework/assignments/${id}/peer-reviews/received`, { ...config }),
  // 教师侧：一键分配（n 2~5 缺省 3）/ 互评明细（reviewer 实名）/ 进度看板 / 删除恶意互评
  assignPeerReviews: (id, data) =>
    request.post(`/api/homework/assignments/${id}/peer-reviews`, data || {}),
  assignmentPeerReviews: (id, params) =>
    request.get(`/api/homework/assignments/${id}/peer-reviews`, { params }),
  peerReviewProgress: (id) =>
    request.get(`/api/homework/assignments/${id}/peer-reviews/progress`),
  deletePeerReview: (id) => request.delete(`/api/homework/peer-reviews/${id}`),

  // ============ 作业自动分组（docs/ARCH-2026-11-29-GROUPS.md） ============
  // 学生侧：我的小组（组名/组员/展示分，D8 只返回本组）/ 一次改名
  // （重复改名 409、组名非法 400 —— 文案后端给足，由全局拦截器提示）。
  // grouped=false 属预期分支，调用方应传 `_silent: true` 自行兜底展示，
  // 避免未分组作业弹红字噪音。
  myGroup: (id, config = {}) =>
    request.get(`/api/homework/assignments/${id}/group`, { ...config }),
  renameGroup: (id, data) =>
    request.put(`/api/homework/assignments/${id}/group/rename`, data),
  // 教师侧：小组总览（统计头 + 各组完成率，完成率低在前）
  assignmentGroups: (id, config = {}) =>
    request.get(`/api/homework/assignments/${id}/groups`, { ...config }),
  // 教师侧：修改组名（随时可改、无次数限制；组名非法 400 / 组不存在 404）
  teacherRenameGroup: (id, groupId, data) =>
    request.put(`/api/homework/assignments/${id}/groups/${groupId}/rename`, data),
}

// ============ 基础数据 ============
export const studentApi = {
  classrooms: (params) => request.get('/api/classrooms', { params }),
  createClassroom: (data) => request.post('/api/classrooms', data),
  updateClassroom: (id, data) => request.put(`/api/classrooms/${id}`, data),
  deleteClassroom: (id) => request.delete(`/api/classrooms/${id}`),
  classTeachers: (classId) => request.get(`/api/classrooms/${classId}/teachers`),
  addClassTeacher: (classId, data) => request.post(`/api/classrooms/${classId}/teachers`, data),
  removeClassTeacher: (classId, teacherId) =>
    request.delete(`/api/classrooms/${classId}/teachers/${teacherId}`),
  list: (params) => request.get('/api/students', { params }),
  create: (data) => request.post('/api/students', data),
  update: (id, data) => request.put(`/api/students/${id}`, data),
  remove: (id) => request.delete(`/api/students/${id}`),
  export: (params) => request.get('/api/students/export', { params, responseType: 'blob' }),
  resetPassword: (id, data) => request.put(`/api/students/${id}/password`, data),
  batchResetPassword: (data) => request.put('/api/students/password/batch', data),
  boardTypeStats: (params) => request.get('/api/students/board-type-stats', { params }),
  template: () => request.get('/api/students/template', { responseType: 'blob' }),
  import: (formData) =>
    request.post('/api/students/import', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    }),
  profile: (id) => request.get(`/api/students/${id}/profile`),
  addTag: (id, data) => request.post(`/api/students/${id}/tags`, data),
  removeTag: (studentId, tagId) => request.delete(`/api/students/${studentId}/tags/${tagId}`),
  uploadAvatar: (id, formData) =>
    request.post(`/api/students/${id}/avatar`, formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    }),
  boardHistory: (id) => request.get(`/api/students/${id}/board-history`),
}

// ============ 教师工作台 ============
export const scoreApi = {
  ...crud('scores'),
  analysis: (params) => request.get('/api/scores/analysis', { params }),
  export: (params) => request.get('/api/scores/export', { params, responseType: 'blob' }),
  template: () => request.get('/api/scores/template', { responseType: 'blob' }),
  import: (formData) =>
    request.post('/api/scores/import', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    }),
}

export const leaveApi = crud('leaves')

export const attendanceApi = {
  list: (params) => request.get('/api/attendance', { params }),
  checkin: (data) => request.post('/api/attendance/checkin', data),
  summary: (params) => request.get('/api/attendance/summary', { params }),
}

export const communicationApi = crud('communications', ['list', 'create', 'remove'])

export const resourceApi = crud('resources', ['list', 'create', 'remove'])

export const examApi = {
  list: (params) => request.get('/api/exams', { params }),
  upload: (formData, params = {}) =>
    request.post('/api/exams/upload', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
      params,
    }),
  update: (id, data) => request.put(`/api/exams/${id}`, data),
  download: (id) => request.get(`/api/exams/${id}/download`, { responseType: 'blob' }),
  remove: (id) => request.delete(`/api/exams/${id}`),
}

export const seatApi = {
  get: (classId) => request.get('/api/seats', { params: { class_id: classId } }),
  save: (data) => request.put('/api/seats', data),
}

// ============ 班级日志 ============
export const workLogApi = crud('work-logs')

const classPlan = crud('class-plans')
const teacherPlan = crud('teacher-plans')

export const planApi = {
  classPlans: classPlan.list,
  createClassPlan: classPlan.create,
  updateClassPlan: classPlan.update,
  removeClassPlan: classPlan.remove,
  teacherPlans: teacherPlan.list,
  createTeacherPlan: teacherPlan.create,
  updateTeacherPlan: teacherPlan.update,
  removeTeacherPlan: teacherPlan.remove,
}

export const scheduleApi = crud('schedules')

export const activityApi = crud('activities', ['list', 'create', 'remove'])

export const talkApi = crud('talks', ['list', 'create', 'remove'])

export const returnRecordApi = crud('return-records', ['list', 'create', 'remove'])

export const performanceApi = {
  ...crud('performances', ['list', 'create', 'remove']),
  // 筛选范围内的积分汇总（净变动 / 累计加分 / 累计扣分 / 记录数 / 涉及学生数）
  summary: (params) => request.get('/api/performances/summary', { params }),
}

export const studentCommentApi = {
  ...crud('student-comments'),
  suggest: (studentId) =>
    request.get('/api/student-comments/suggest', { params: { student_id: studentId } }),
}

// ============ 系统管理 ============
export const adminApi = {
  users: (params) => request.get('/api/admin/users', { params }),
  createUser: (data) => request.post('/api/admin/users', data),
  updateUser: (id, data) => request.put(`/api/admin/users/${id}`, data),
  resetPassword: (id, data) => request.put(`/api/admin/users/${id}/password`, data),
  removeUser: (id) => request.delete(`/api/admin/users/${id}`),
  settings: () => request.get('/api/settings'),
  setSetting: (key, value) => request.put(`/api/settings/${key}`, { value }),
  upgradeGrade: () => request.post('/api/settings/upgrade-grade'),
  dashboard: () => request.get('/api/stats/dashboard'),
  auditLogs: (params) => request.get('/api/admin/audit-logs', { params }),
  auditLogActions: () => request.get('/api/admin/audit-logs/actions'),
  auditLogStats: (params) => request.get('/api/admin/audit-logs/stats', { params }),
  platformOverview: () => request.get('/api/admin/platform/overview'),
  platformRegistration: () => request.get('/api/admin/platform/registration'),
  setPlatformRegistration: (data) => request.put('/api/admin/platform/registration', data),
  // 学生单设备在线（平台级，缺省开启）：开启后学生登录会把先登录的设备挤下线
  platformStudentDevice: () => request.get('/api/admin/platform/student-device'),
  setPlatformStudentDevice: (data) => request.put('/api/admin/platform/student-device', data),
  // AI 批改（平台超管专属）：凭证只写不回显，读接口仅返回掩码
  aiCredential: () => request.get('/api/admin/platform/ai-credential'),
  setAiCredential: (data) => request.put('/api/admin/platform/ai-credential', data),
  testAiCredential: (data) => request.post('/api/admin/platform/ai-credential/test', data),
  aiGrading: () => request.get('/api/admin/platform/ai-grading'),
  setAiGrading: (data) => request.put('/api/admin/platform/ai-grading', data),
  // 校级 AI 能力配置（超管专用，docs/DESIGN-AI校级能力.md §3 D5）
  schoolAiSettings: (schoolId) => request.get(`/api/admin/schools/${schoolId}/ai-settings`),
  setSchoolAiSettings: (schoolId, data) =>
    request.put(`/api/admin/schools/${schoolId}/ai-settings`, data),
}

// ============ 在线测验 ============
// 与「试卷管理」(`examApi`) 无关：那张表只是 doc/pdf 文件归档。
// 这里是完整的组卷 → 发布 → 作答 → 判分 → 统计闭环。
export const quizApi = {
  list: (params) => request.get('/api/quizzes', { params }),
  detail: (id) => request.get(`/api/quizzes/${id}`),
  create: (data) => request.post('/api/quizzes', data),
  update: (id, data) => request.put(`/api/quizzes/${id}`, data),
  remove: (id) => request.delete(`/api/quizzes/${id}`),
  publish: (id) => request.post(`/api/quizzes/${id}/publish`),
  close: (id) => request.post(`/api/quizzes/${id}/close`),
  attempts: (id, params) => request.get(`/api/quizzes/${id}/attempts`, { params }),
  // 单份答卷详情（判分弹窗用）：题干 + 标准答案 + 学生作答 + 当前得分
  attempt: (id, attemptId) => request.get(`/api/quizzes/${id}/attempts/${attemptId}`),
  // 判主观题：body { grades: [{question_id, score, comment}] }，一次提交即最终结果
  grade: (id, attemptId, data) =>
    request.post(`/api/quizzes/${id}/attempts/${attemptId}/grade`, data),
  stats: (id) => request.get(`/api/quizzes/${id}/stats`),
  importTemplate: () =>
    request.get('/api/quizzes/import-template', { responseType: 'blob' }),
  importQuestions: (id, formData) =>
    request.post(`/api/quizzes/${id}/questions/import`, formData),
  aiStatus: () => request.get('/api/quizzes/ai-status'),
  // aiGenerate 的第三组可选参数（difficulty / type_mix）与 count 一样走查询串：
  // extra 是 { difficulty, type_mix } 形态的普通对象，axios 会序列化成查询参数；
  // 不传 extra 时请求与旧版完全同形（只带 count）。
  aiGenerate: (id, formData, count, extra = {}) =>
    request.post(`/api/quizzes/${id}/questions/ai-generate`, formData, {
      params: { count, ...extra },
      timeout: AI_QUIZ_TIMEOUT_MS,
    }),
  // 学生端
  start: (id) => request.post(`/api/quizzes/${id}/start`),
  submit: (id, data) => request.post(`/api/quizzes/${id}/submit`, data),
  result: (id) => request.get(`/api/quizzes/${id}/result`),
}

// ============ 学年升班 ============
// 预览 → 确认 → 执行。执行时把预览里每个班的 `grade` 一并回传，服务端据此做
// 乐观并发校验（连点两次确认不会连升两档）。
export const promotionApi = {
  preview: (params) => request.get('/api/admin/promotion/preview', { params }),
  execute: (data) => request.post('/api/admin/promotion/execute', data),
}

// ============ 数据库备份 / 恢复 ============
// 仅平台超管可用（整库快照含全部租户数据）。
// 恢复必须在 body 里传 confirm: '恢复' —— 不可回滚，前端让用户手输这两个字。
export const backupApi = {
  list: () => request.get('/api/admin/backups'),
  create: (data) => request.post('/api/admin/backups', data || {}),
  upload: (formData) =>
    request.post('/api/admin/backups/upload', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    }),
  download: (name) =>
    request.get(`/api/admin/backups/${encodeURIComponent(name)}/download`, {
      responseType: 'blob',
    }),
  restore: (name, confirm) =>
    request.post(`/api/admin/backups/${encodeURIComponent(name)}/restore`, { confirm }),
  remove: (name) => request.delete(`/api/admin/backups/${encodeURIComponent(name)}`),
}

// ============ 文件上传 ============
export function uploadFile(file) {
  const form = new FormData()
  form.append('file', file)
  return request.post('/api/uploads', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
}

// ============ 导入历史 ============
export const importApi = {
  // 第二参 config 用于传输层开关（如 `_silent: true`），
  // 不要混进 params —— 那会被 axios 序列化成查询参数发给服务端。
  history: (params, config = {}) => request.get('/api/import-history', { params, ...config }),
}

// ============ 班级周报 ============
export const reportApi = {
  weeklyData: (params) => request.get('/api/reports/weekly-data', { params }),
  list: (params) => request.get('/api/reports', { params }),
  save: (data) => request.post('/api/reports', data),
  remove: (id) => request.delete(`/api/reports/${id}`),
}
