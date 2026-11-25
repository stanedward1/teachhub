# TeachHub 架构设计文档

> 版本：2.11 ｜ 更新：2026-10-01 ｜ 适用对象：后端 / 前端 / 测试 / 运维

## 1. 项目定位

TeachHub 是一套面向中职学校的「教学 + 班主任一体化工作平台」，将原先分散的三个系统合并为**一套前后端分离**的应用：

| 原系统 | 定位 | 合并后形态 |
| ------ | ---- | ---------- |
| 上机作业提交平台 | 学生交作业、教师评优 | **学生端**（`/`） |
| 班级日志管理系统 | 班主任班级事务 | **管理端**模块（`/admin`） |
| 教师工作台 | 教师日常教务 | **管理端**模块（`/admin`） |

**核心设计目标**：一个账号、四角色（平台超管 / 学校管理员 / 教师 / 学生）、多租户数据严格隔离。

## 2. 技术栈

| 层 | 技术 | 版本 | 说明 |
| --- | ---- | ---- | ---- |
| 后端框架 | FastAPI | 0.115 | 自动生成 OpenAPI 文档 |
| ORM | SQLAlchemy | 2.0 | 声明式模型 |
| 数据库 | MySQL | 8.0+ | 生产默认；兼容 SQLite / MariaDB / PostgreSQL |
| 迁移 | Alembic | 1.13 | schema 唯一来源，`upgrade head` 建表/加列 |
| 认证 | PyJWT + bcrypt + slowapi | — | JWT（HS256）+ bcrypt 密码哈希 + 登录限流 |
| 前端框架 | Vue 3 | 3.4 | Composition API + `<script setup>` |
| 状态管理 | Pinia | 2 | 认证状态（auth store）响应式管理 |
| UI 库 | Element Plus | 2.7 | 后台与表单（桌面端） |
| 移动端 UI 库 | Vant | 4.10 | 移动端 H5（`/m`） |
| 图表 | ECharts | 5.5 | 数据看板、通宿生统计（按需引入） |
| 构建 | Vite | 5.4 | 开发热更新 + 生产构建 |
| Markdown | marked + DOMPurify | 12 | 作业正文/日志渲染 + XSS 防护 |
| Excel | openpyxl | 3.1 | 导入/导出 |
| AI 批改 | httpx + cryptography + python-docx / pypdf | — | OpenAI 兼容 Chat Completions；凭证 Fernet 加密；附件文本解析 |
| 代码规范 | ESLint + Prettier | 10 / 3 | flat config + 格式化 |
| 测试 | pytest | — | 后端自动化测试 |
| 部署 | 一键脚本（`start.sh` / `stop.sh`） | — | 开发 = 后端 :8080 + Vite dev :5173；生产 `--prod` = 前端静态服务 :5173 + 后端 API :8080，`--prod-single` = 单端口 :8080（无 Docker / Nginx） |

## 3. 目录结构

```
teachhub/
├── backend/
│   ├── app/
│   │   ├── main.py            # 应用入口：CORS、静态挂载、路由注册、迁移、租户中间件
│   │   ├── config.py          # 配置（pydantic-settings + .env，绝对路径加载，env 驱动）
│   │   ├── database.py        # engine / SessionLocal / Base / get_db / run_migrations
│   │   ├── security.py        # 密码哈希 + JWT 签发/校验（payload 含 school_id）
│   │   ├── crypto.py          # 对称加密（Fernet）：AI 凭证密钥加解密 encrypt/decrypt_secret + mask_secret 掩码
│   │   ├── deps.py            # 依赖：get_current_user / require_roles（含停用学校拦截）
│   │   ├── tenant.py          # 多租户核心：ContextVar 上下文 + ORM 层 school_id 自动隔离
│   │   ├── permissions.py     # 班级权限 + 租户辅助（is_any_admin / get_student_account 等）
│   │   ├── utils.py           # to_dict / safe_filename / gen_student_no / normalize_page
│   │   ├── audit.py           # 操作审计日志（含 school_id）+ 批量查询辅助
│   │   ├── platform_settings.py # 平台级全局配置（school_id IS NULL 作用域）：get/set_global_setting、is_registration_allowed、AI 批改开关与限额、**AI 学伴开关 + 平台池限额（`ai_companion_enabled` / `ai_companion_daily_limit`）+ 每生配额限额（`ai_companion_per_student_daily_limit`）**（查询显式 skip_tenant_filter）
│   │   ├── school_settings.py # 校级 AI 配置（settings 表 school 级行，`school_ai_*` 4 key）：get/set_school_setting（写 None=删行）、校级开关（缺省开 = 跟随平台闸）与校池限额（缺省不限）；读用 query() 禁 db.get、不加 skip_tenant_filter（实测依据见模块 docstring）
│   │   ├── observability.py   # 可观测性：访问日志中间件 + /metrics（Prometheus 指标，零依赖）
│   │   ├── pagination.py      # 单查询分页：paginate(db, stmt, page, page_size)（COUNT(*) OVER () 一次往返取「数据 + 总数」；只接受 select()，传 Query 抛 TypeError）
│   │   ├── logging_config.py  # 结构化日志：X-Request-ID 透传 + RequestIdFilter + StructuredFormatter + setup_logging()
│   │   ├── schemas.py         # Pydantic 请求/响应模型
│   │   ├── cleanup.py         # 级联清理（purge_student_data / purge_user_data，叶子→根拓扑倒序）
│   │   ├── models/            # SQLAlchemy 模型（按域分组）
│   │   │   ├── user.py        #   User
│   │   │   ├── school.py      #   School / Classroom / ClassTeacher / Student
│   │   │   ├── homework.py    #   Assignment / AssignmentAttachment / Submission / ExcellentWork / WorkComment / SubmissionComment
│   │   │   ├── ai.py          #   AiCredential（平台凭证，刻意无 school_id）/ AiGradingResult（批改结果，submission_id 唯一）
│   │   │   ├── workbench.py   #   Score / Leave / Communication / Resource / Exam / Seat / Setting / ImportHistory / StudentProfileTag / WeeklyReport / StudentBoardHistory
│   │   │   ├── classlog.py    #   WorkLog / ClassPlan / TeacherPlan / Schedule / Activity / Talk / ReturnRecord / Performance / StudentComment
│   │   │   ├── refresh_token.py #   RefreshToken（刷新令牌：轮换 + 撤销，仅存 sha256 摘要）
│   │   │   ├── quiz.py        #   Quiz / QuizQuestion / QuizAttempt / QuizAnswer（在线测验，4 张表**全部**带 school_id，含从属表）
│   │   │   └── operation_log.py
│   │   ├── routers/           # 按业务域分组的 API 路由
│   │   │   ├── auth.py        #   登录/注册/注册开关状态/密码/学校下拉（含登录限流）
│   │   │   ├── meta.py        #   班级选项、学习资源分组（公开）
│   │   │   ├── homework.py    #   作业/提交/优秀作品/评论
│   │   │   ├── students.py    #   学校/班级/学生 CRUD + 班级教师（班主任+科任）+ 密码管理 + 通宿生统计
│   │   │   ├── workbench/     #   教师工作台子包（原单文件 1374 行按资源域拆分）
│   │   │   │   ├── _common.py       #   共享依赖与辅助
│   │   │   │   ├── scores.py        #   成绩 + 导入导出
│   │   │   │   ├── leaves.py        #   请假
│   │   │   │   ├── communications.py#   家校沟通
│   │   │   │   ├── resources.py     #   教学资源
│   │   │   │   ├── exams.py         #   试卷上传/下载
│   │   │   │   ├── seats.py         #   座位表
│   │   │   │   ├── imports.py       #   导入历史
│   │   │   │   ├── profile.py       #   学生画像
│   │   │   │   ├── reports.py       #   班级周报
│   │   │   │   └── __init__.py      #   聚合导出统一 router
│   │   │   ├── classlog.py    #   班级日志（日志/计划/课表/活动/谈心/返校/表现/评语）
│   │   │   ├── quizzes.py     #   在线测验（组卷/发布/截止/作答/判分/统计，14 个 operation）
│   │   │   ├── backups.py     #   数据库备份/恢复（6 个 operation，全部 require_super_admin）
│   │   │   ├── attendance.py  #   考勤点名 + 出勤率统计
│   │   │   ├── mobile.py      #   移动端专用接口（学生速查 + 画像概览）
│   │   │   ├── admin.py       #   账号管理 / 系统设置 / 数据看板 / 审计日志 / 平台概览 / 平台注册开关 / AI 凭证与批改开关 / **校级 AI 配置（GET/PUT `/admin/schools/{id}/ai-settings`，require_super_admin）**
│   │   │   └── uploads.py     #   通用文件上传
│   │   ├── services/          # 业务服务层（B1 分层）：router 只做路由/依赖/参数解析/调用/返回
│   │   │   ├── auth_service.py / students_service.py / classlog_service.py / homework_service.py / admin_service.py
│   │   │   ├── mobile_service.py / meta_service.py / attendance_service.py / uploads_service.py
│   │   │   ├── ai_client.py / ai_attachments.py / ai_image.py / ai_grading.py / ai_admin_service.py  # AI 批改：模型客户端 / 附件解析 / 图片管线（内容嗅探·缩放·EXIF）/ 批改调度与降级 / 超管凭证与开关
│   │   │   ├── ai_analysis.py  # 任务分数分布「AI 综合分析」：复用 score_distribution 取数 + ai_grading 的凭证/双池额度/_call_model，只读出班级综合评价（不写批改结果、不落缓存）
│   │   │   ├── ai_companion.py / ai_companion_teacher.py  # AI 学伴：学生问答链路（上下文组装 + 模型调用 + V1 启发式护栏 + 落库 + **平台池四原语 + 每生配额三原语 + 校池原语（三闸：每生→学校→平台）**）/ 教师侧**只读**查询（本班会话列表 + 单会话详情 + 审计）
│   │   │   ├── quiz_service.py      # 在线测验：组卷校验 / 服务端判分（多选升序、填空多解）/ 作答与交卷 / 统计（先换百分制再分档）
│   │   │   ├── promotion_service.py # 学年升班：预览→确认两步，年级序列可配（settings.grade_sequence），执行带乐观并发校验
│   │   │   ├── backup_service.py    # 数据库备份/恢复：纯 Python dump（无 mysqldump）、手写 split_sql、恢复前自动备份 + MDL 自锁规避
│   │   │   └── workbench/     #   工作台子包：_common.py + scores/leaves/communications/resources/exams/seats/imports/profile/reports_service.py
│   │   └── seed.py            # 假数据生成（多租户：默认校 + 第二校）
│   ├── alembic/               # 数据库迁移（Alembic，schema 唯一来源，当前 37 个 revision，head b8c9d0e1f2a3）
│   ├── logs/                  # 运行日志（teachhub.log，按天滚动保留 30 天，不入库）
│   ├── tests/                 # pytest 自动化测试（含 test_multi_tenant.py）
│   ├── pytest.ini            # pytest 配置（testpaths = tests，仅收集 tests/）
│   ├── clean_data.sql         # 数据清理 SQL（事务包裹，清空业务数据保留账号）
│   ├── repair_student_profiles.py   # 存量学生档案修复脚本（可重复执行）
│   ├── repair_excellent_school_id.py # 运维脚本：按「提交→作业」回填 excellent_works.school_id，并报告各租户表 NULL 分布（幂等，支持 --dry-run）
│   ├── ensure_school_admin.py       # 幂等补建默认租户学校管理员
│   ├── requirements.txt       # 运行时依赖
│   ├── requirements-dev.txt   # 开发/测试依赖
│   ├── run.py                 # uvicorn 启动入口
│   └── .env.example
├── frontend/
│   ├── src/
│   │   ├── api/               # axios 封装 + 各域 API 函数
│   │   │   ├── request.js     # axios 实例：令牌注入 + 401 单飞静默刷新 + 同键去重 + 路由切换撤销在途请求
│   │   │   └── index.js       # 所有 API 接口定义
│   │   ├── router/            # 路由 + 角色守卫（四角色 + 强制改密）
│   │   ├── utils/             # 认证工具（auth.js：setAuth/clearAuth/getToken/角色判断）
│   │   ├── stores/            # Pinia store（auth）
│   │   ├── layout/            # StudentLayout / AdminLayout（可折叠外壳）
│   │   │   └── admin/         #   AdminLayout 子件：AdminSidebar / AdminHeader / menuConfig.js
│   │   ├── composables/       # 可组合函数（useCrudList / useSort / useDebouncedRef / useDownload / useLogout）
│   │   ├── components/        # ImportDialog / Markdown / MarkdownEditor / StudentSelect / StudentCard / SortBar / PaginationBar / StateView（四态接入层）/ VirtualList / AiGradingPanel（AI 批改纯展示面板，学生口径）/ AiCompanionDrawer（AI 学伴**学生端可写**抽屉）/ CompanionConversationPanel（AI 学伴**教师端只读**面板）
│   │   ├── components/state/  # 三态原子组件 SkeletonTable / ErrorState / EmptyState（仅供 StateView 内部使用，外部勿直接引用）
│   │   ├── mobile/            # 移动端（Vant）：layout + views + api
│   │   ├── views/student/     # 学生端页面（登录/作业/优秀作品/我的提交+详情/学习资源/资料/在线测验三页：列表·作答·成绩）
│   │   └── views/admin/       # 管理端页面（35 个，含 Schools 学校管理、PlatformSettings 平台设置、Quizzes/QuizEditor/QuizAttempts 在线测验、Promotion 学年升班、Backups 数据库备份）
│   │       ├── students/      #   Students 子件：表单/密码/变更历史/饼图/头像单元格
│   │       └── scores/        #   Scores 子件：成绩分析 / 录入弹窗
│   ├── vite.config.js         # dev 代理 /api、/uploads → 8080（:5173）
│   ├── serve.mjs              # 生产静态服务：dist + gzip + 长缓存 + SPA 回落 + API 反代（:5173）
│   ├── eslint.config.js       # ESLint 10（flat config）
│   └── package.json
├── docs/                      # 本文档集（架构 / 接口 / ER / 规范 / 需求与技术方案 / 变更日志）
├── scripts/                   # 运维与造数脚本（班主任一致性诊断 / 作业与班级假数据）
├── start.sh / stop.sh         # 一键启动 / 停止（dev: :8080+:5173；--prod: 构建产物 :5173）
├── commitlint.config.cjs      # 提交信息规范；.lintstagedrc.json 暂存文件校验规则
└── README.md

> ℹ️ **Git 钩子**：`commitlint.config.cjs` / `.lintstagedrc.json` 与 `.husky` 依赖均在仓库内，
> 但 **`.husky/` 钩子目录当前未纳入版本控制**（`git config core.hooksPath` 指向 `.husky/_`），
> 需在仓库根执行一次 `npm install` 生成后才生效。
```

## 4. 权限模型

| 角色 | 登录入口 | 可访问范围 | 服务端约束 |
| ---- | -------- | ---------- | ---------- |
| `student` | `/`（学生端，选学校 → 班级 + 姓名） | 仅作业提交平台（本班） | `require_student` / `get_current_user` |
| `teacher` | `/admin`（管理端，选学校 → 用户名） | 自己负责班级（班主任 + 科任）的作业管理（另含**自己创建**的作业 —— 「创建者保留管理权」）+ 工作台 + 班级日志 | `require_teacher` |
| `school_admin` | `/admin`（管理端） | 本校全部班级/学生/账号 + 系统管理 | `require_school_admin` |
| `super_admin` | `/admin`（管理端） | 跨学校：学校开通/启停 + 全局概览 + 所有租户数据 | `require_super_admin` |

**双重校验**：
- 后端：`deps.require_roles(*roles)` 依赖注入，越权返回 `403`；另有多租户 `school_id` 隔离（由 ORM 层自动注入过滤，见下）。
- 前端：`router.beforeEach` 路由守卫，按角色重定向。

**多租户数据隔离**：每所学校是独立租户，通过 `school_id` 隔离——ORM 层自动为所有查询注入 `school_id` 过滤（含 `db.get`），跨校访问返回 `None`→404；平台超管 `school_id=NULL` 不受限。

**教师班级归属（班主任 + 科任）**：
- `classrooms.teacher_id` 绑定**班主任**，`class_teachers` 表关联多位**科任老师**
- 班主任与科任老师均可操作其所属班级的数据（成绩/积分/考勤/沟通/谈心/表现/评语/作业等）
- 权限判定统一走 `permissions.get_teacher_class_ids()`（返回班主任 + 科任班级，限定本校）与 `is_teacher_class_owner()`（判断教师是否可操作某班）

**学生登录**：学生通过「学校 + 班级 + 姓名 + 密码」登录，账号由教师创建学生档案时自动同步生成。

**认证与令牌刷新（F3）**：
- 登录返回短期 `access token`（JWT，payload 含 `school_id`）+ 长期 `refresh_token`（明文仅返回一次，库中存 sha256 摘要于 `refresh_tokens` 表，含 `school_id` 归属、`expires_at`；有效期 `REFRESH_TOKEN_EXPIRE_DAYS`，默认 30 天）。
- `POST /api/auth/refresh`：用 `refresh_token` 做**一次性轮换**——签发新 access + 新 refresh，旧行置 `revoked_at` 并记 `replaced_by`；未命中 / 已撤销 / 已过期一律返回 `401 {"detail":"登录已过期，请重新登录"}`（无需鉴权）。
- `POST /api/auth/logout`：幂等撤销（令牌不存在也返回成功）。
- 登录响应在原有 `token` / `user` / `must_change_password` 基础上**新增** `refresh_token`，原字段不变。
- 前端：`request.js` 对非登录接口的 `401` 做**单飞静默刷新**并重放原请求一次，刷新失败才跳登录。登出统一走 `composables/useLogout.js`（先撤销服务端刷新令牌，再清理本地登录态并跳登录页）。

## 5. 数据模型概览

### 5.1 表清单（47 张表）

| 域 | 表 | 关键字段 |
| --- | --- | -------- |
| 认证 | `users` / `refresh_tokens` | users：username、password_hash、role、school_id、class_id、name、`token_version`（会话代次，改密/重置后自增使旧 access token 失效）；refresh_tokens：user_id、school_id、token_hash、expires_at、revoked_at、replaced_by |
| 基础 | `schools` / `classrooms` / `class_teachers` / `students` | 学校（status 启用/停用）/班级/班级教师（班主任+科任）/学生档案（student_type 通学/寄宿） |
| 作业 | `assignments` / `assignment_attachments` / `submissions` / `submission_comments` / `excellent_works` / `work_comments` | 任务/任务附件（一对多）/提交/提交点评/优秀（含 `source` 来源：manual/ai_recommended）/评论 |
| AI 批改 | `ai_credentials` / `ai_grading_results` / `ai_usage_daily` / `ai_usage_daily_school` | 平台级 AI 凭证（**无 `school_id` 列**，密钥 Fernet 密文）/批改结果（`submission_id` 唯一，`status` pending/success/failed，与教师评语并列存储互不覆盖）/**平台级 AI 日用量计数**（`day` 唯一、`call_count`，与结果行生命周期解耦，额度投递前原子预留，无 `school_id` 列）/**校级 AI 日用量计数**（唯一 `(day, school_id)`，`school_id` NOT NULL → `schools.id`；校池为可选叠加层，未配置校池 = 不写本表） |
| AI 学伴 | `ai_companion_conversations` / `ai_companion_messages` / `ai_usage_daily_companion` / `ai_usage_daily_companion_school` / `ai_companion_usage_daily_student` | 学伴会话（`uq_ai_companion_conv_scope = (school_id, student_id, assignment_id)`，一学生×一作业一行，含 `school_id` 受 ORM 隔离）/学伴消息（`role` user/assistant，含 `refused` 拒答标记、`finish_reason`、token 计数；**冗余 `school_id`** 由 `before_flush` 自动回填）/学伴**独立额度计数**（`day` 唯一、`call_count`，🔴 **无 `school_id` 列**：平台级成本刹车，与批改的 `ai_usage_daily` **互不挤占**、两把行锁互不阻塞）/**校级学伴日用量计数**（唯一 `(day, school_id)`，`school_id` NOT NULL → `schools.id`；与批改校池同构、同哲学「每池一表一把锁」）/**每生独立配额计数**（唯一 `(day, student_id)`，含 `school_id`） |
| 工作台 | `scores` / `leaves` / `attendance` / `communications` / `resources` / `exams` / `seats` / `settings` / `student_profile_tags` / `weekly_reports` / `student_board_history` | 成绩/请假/考勤点名/沟通/资源/试卷/座位/设置/画像标签/周报/住宿历史 |
| 在线测验 | `quizzes` / `quiz_questions` / `quiz_attempts` / `quiz_answers` | 测验（`status` draft/published/closed，发布后锁题）/题目（唯一 `(quiz_id, order_no)`，`qtype` single/multiple/judge/fill/short，`options` 存 JSON）/作答记录（唯一 `(quiz_id, student_id)` ⇒ 一人一卷一条，双击由 `IntegrityError` 退化）/逐题作答（唯一 `(attempt_id, question_id)`，`is_correct` 三态：`1/0` 客观判定、`NULL` 主观待判）。**4 张表全部带 `school_id`**（含同属表，刻意不复制 `assignment_attachments` 那种隔离盲区）。⚠️ 与 `exams` 无关，后者只是试卷文件归档 |
| 日志 | `work_logs` / `class_plans` / `teacher_plans` / `schedules` / `activities` / `talks` / `return_records` / `performances` / `student_comments` | 日志/计划/课表/活动/谈心/返校/表现/评语 |
| 审计 | `operation_logs` | 操作审计日志（含 class_id 班级维度） |
| 导入 | `import_history` | 数据导入历史（类型/文件名/成功/失败/错误详情） |

> 说明：原独立的 `points` 积分表已并入 `performances`（新增 `points` 数值列承载积分语义），积分/画像/周报统计统一基于 `performances.points` 聚合，总分口径 `BASE_POINTS(100) + sum(points)`。

### 5.2 关键关联

- `performances.points` → 积分语义列（正数加分/负数减分，默认 ±1）；学生表现与积分合并为同一业务
- `students.class_id` → `classrooms.id`：学生归属班级
- `class_teachers.class_id + teacher_id` → 班级-教师多对多关联（科任老师，班主任由 `classrooms.teacher_id` 绑定）
- `users.school_id + class_id + name` → 学生账号唯一标识（取代原 username 唯一约束；教师用户名按 `school_id + username` 校内唯一）
- `settings.school_id + key` → 系统设置校内唯一（多租户下不同学校可设置同名配置项）
- `settings` 的**平台级全局配置**：`school_id IS NULL` 的行表示跨校全局配置（如 `allow_registration` 注册总开关、AI 批改的 `ai_grading_enabled`/`ai_daily_call_limit` 等），读写统一走 `app/platform_settings.py`，与校内配置（`school_id = 本校`）互不干扰；该模块查询显式 `skip_tenant_filter`，因全局行的 `school_id` 就是 `NULL`，不跳过过滤在带租户上下文里会永远查不到
- `ai_credentials` **刻意不含 `school_id` 列**：凭证是平台资产、跨校共用一套，不带 `school_id` 就不会被 ORM 租户过滤器命中，安全性由接口依赖 `require_super_admin` 保证；`ai_grading_results.school_id` 则是普通租户列，由 ORM 事件自动回填与过滤
- `users.token_version` → **会话代次**：access token 载荷内嵌 `tv` 声明，`deps.get_current_user` 校验 `tv == user.token_version`（老 token 无 `tv` 按 0 兼容）。改密（`auth_service.change_password`）与管理员重置密码（`admin_service.reset_password`）均调用 `invalidate_user_sessions()`，自增该值并批量置 `refresh_tokens.revoked_at`，使**已签发的旧 access token 立即失效**——弥补 JWT 无状态无法单个撤销的短板
- `ai_usage_daily.day` → **平台级 AI 日用量唯一键**（`school_id IS NULL`，跨校共用一道额度刹车）：`call_count` 与 `ai_grading_results` 行生命周期解耦（删结果不清额），`reserve_quota()` 以 `SELECT ... FOR UPDATE` 行锁 + 唯一键兜底**原子预留**，超限部分不再投递
- **AI 能力双维度（平台 / 学校）**（2026-10-01）：开关 = **平台闸 × 学校闸（AND），学校闸缺省开**（`settings` 表无 school 级行 = 跟随平台闸），4 个 `school_ai_*` key 存 school 级行（`school_settings.py` 读写；校内 `PUT /api/settings/{key}` 写 `school_` 前缀 → 400 黑名单，豁免 legacy `school_name`）。额度 = **学校池 + 平台池双闸门**（学伴另有每生闸，三闸：每生 → 学校 → 平台；批改双闸：学校 → 平台）：一次调用同时预留两池，任一不足即拒，沿用「每池一表一把行锁、互不阻塞」哲学（两张校池表 `ai_usage_daily_school` / `ai_usage_daily_companion_school`，唯一 `(day, school_id)`，写入显式赋 `school_id`）。**校池未配置（无行）= 不限 = 零 SQL 写入**，保证无校配置时全部行为与上线前一致（回归承诺）。配置入口：超管端点 `GET/PUT /api/admin/schools/{school_id}/ai-settings` + 学校管理页「AI 配置」弹窗
- `submissions` 唯一约束 `uq_submission_assignment_student`（`assignment_id + student_id`）→ 同一学生同一作业至多一条提交；并发首次提交由 `IntegrityError` 兜底退化为更新（双击幂等）
- `import_history.user_id` → `users.id`：导入操作人追溯

### 5.3 外键删除策略（分层）

外键共 95 个（模型定义口径，2026-11-24 实测 `Base.metadata` 逐列统计）。删除规则分四层：**30 个显式声明 `ondelete`（CASCADE 27 / SET NULL 2 / RESTRICT 1）**，其余 65 个**未显式设置**（`ondelete=None`，InnoDB 默认行为等价 RESTRICT）：

- **CASCADE（27 个，纯从属关系）**：作业链（`assignment_attachments`/`submissions`→`assignments`、`excellent_works`/`submission_comments`→`submissions`、`work_comments`→`excellent_works`、`ai_grading_results`→`submissions`）+ **AI 学伴链（`ai_companion_conversations`→`students`/`assignments`、`ai_companion_messages`→`ai_companion_conversations`、`ai_companion_usage_daily_student`→`students`）** + **在线测验链（`quiz_questions`→`quizzes`、`quiz_attempts`→`quizzes`/`students`、`quiz_answers`→`quiz_attempts`/`quiz_questions`）** + 学生业务链（`scores`/`attendance`/`leaves`/`performances`/`communications`/`talks`/`return_records`/`student_comments`/`student_profile_tags`/`student_board_history`/`submissions`→`students`）。删父记录自动级联删子记录。
- **SET NULL（2 个，归属可空）**：`refresh_tokens.school_id` → `schools.id`（学校删除后令牌保留但失去租户归属；平台超管的令牌本即 `NULL`）；`users.student_id` → `students.id`（学生档案删除后登录账号保留但断开硬关联，回退「班级+姓名」软关联）。
- **RESTRICT（1 个，显式声明）**：`users.class_id` → `classrooms.id`（班级下有账号时禁止删班，由 DB 兜底；应用层另有 `delete_classroom` 的前置校验）。
- **默认 RESTRICT 语义（65 个，`ondelete` 未显式设置）**：这些列在模型中**未声明** `ondelete`，依赖 InnoDB 默认行为（不级联、不置空）：`classrooms.teacher_id`、`class_teachers.teacher_id`、`assignments.created_by`、`excellent_works.selected_by`、`ai_credentials.updated_by`、各日志表的 `teacher_id`/`created_by`/`changed_by` 等、**测验的 `quizzes.school_id`/`class_id`/`created_by`、`quiz_questions.school_id`、`quiz_attempts.school_id`/`graded_by`、`quiz_answers.school_id`**，以及所有 `school_id`/`class_id` 引用（含 `ai_grading_results.school_id`、`ai_companion_conversations.school_id`、`ai_companion_messages.school_id`、`ai_companion_usage_daily_student.school_id`、**两张 AI 校池表的 `school_id`**：`ai_usage_daily_school` / `ai_usage_daily_companion_school`）。删归属主体时保留业务数据，由应用层显式处理。
- **代码双保险**：`cleanup.py` 的 `purge_student_data`/`purge_user_data` 按「叶子→根」拓扑倒序先删子表再删父表，与 DB CASCADE 兼容（先显式清空，CASCADE 无副作用）。

> 说明一：模型大多**不定义 ORM relationship**，关联查询通过 `db.get()` / `filter()` 手动完成，以避免模块间循环 import；唯一例外是同文件内的 `Assignment ↔ AssignmentAttachment`（一对多，用 `relationship` + `cascade="all, delete-orphan"` 实现附件级联删除）。

> 说明二（`student_id` 语义统一）：所有业务表的 `student_id` 均指向 `students.id`（学生档案），包括 `submissions` / `scores` / `talks` / `performances` / `leaves` / `communications` / `return_records` / `student_comments` / `attendance` / `student_board_history` / `student_profile_tags`。学生登录账号（`users.id`）与学生档案通过「`class_id + name`」关联，由 `permissions.get_student_by_account()` 定位。

## 6. API 约定

- **前缀**：`/api`
- **认证**：`Authorization: Bearer <token>`（`HTTPBearer`）
- **响应**：成功返回 JSON 对象或 `{items, total}`；错误用 `HTTPException`（`{detail: ...}`）
- **分页**：`?page=&page_size=`（默认 20），`keyword` / `class_id` / `student_id` 等过滤
- **文件**：`POST /api/uploads` 上传 → 返回 `{url, filepath, filename, size}`；`/uploads/**` 静态访问
- **文件上传**：试卷上传 `POST /api/exams/upload`（FormData），下载 `GET /api/exams/{id}/download`
- **批量导入**：`POST /api/students/import` / `POST /api/scores/import`（FormData），含模板下载
- **公开接口**：`/api/auth/login`、`/api/auth/register`、`/api/auth/registration-status`（注册开关状态）、`/api/auth/schools`、`/api/meta/*`
- **令牌刷新 / 登出（无需鉴权）**：`POST /api/auth/refresh`（refresh token 轮换）、`POST /api/auth/logout`（幂等撤销）
- **运维端点**：`/health`（健康检查）、`/metrics`（Prometheus 指标）
- **文档**：`/docs`（Swagger UI）、`/redoc`

## 7. 前端架构

### 7.1 布局系统

- **AdminLayout**：深色可折叠侧边栏（220px ↔ 64px）+ 顶部面包屑 + 用户菜单；外壳（`el-aside` / `el-header` / 盒子样式）留在 `AdminLayout.vue`，菜单与页头下沉 `layout/admin/`（`AdminSidebar` / `AdminHeader` / `menuConfig.js` 数据驱动）。**注意**：`el-container` 靠直接子节点组件名推断 flex 方向，外壳容器不得再下沉。
- **StudentLayout**：顶部导航栏 + 居中内容区 + 底部页脚
- **MobileLayout**：移动端底部 TabBar（首页/考勤/学生/记录/请假），基于 Vant
- 全局 CSS 变量系统：品牌色、中性色、阴影、圆角、间距统一管理

### 7.2 组件复用

| 组件 | 用途 | 使用页面 |
| ---- | ---- | ---- |
| `Markdown.vue` | Markdown 渲染（marked + DOMPurify 防 XSS） | 作业审阅、优秀作品、五大图文模块的详情弹窗 |
| `MarkdownEditor.vue` | Markdown 图文混排编辑器（`rows` / `height` 可配） | 作业创建、家校沟通、工作日志、计划总结、班级活动、师生谈心 |
| `StudentSelect.vue` | 学生下拉选择器 | 表现、成绩、谈心、请假等 |
| `StudentCard.vue` | 学生信息卡片 | 学生列表/画像 |
| `SortBar.vue` | 列表排序控件（最新/最早，偏好持久化） | 各业务列表页 |
| `PaginationBar.vue` | 统一分页条（居中换行、窄屏自适应） | 各业务列表页 |
| `ImportDialog.vue` | 通用 Excel 批量导入弹窗（模板下载 + 拖拽上传 + 错误明细；业务差异由 `importFn` / `templateUrl` 注入） | 学生管理、成绩管理 |
| `StateView.vue` | **列表四态接入层**：组合「骨架屏 / 错误+重试 / 空态 / 正常内容」，页面只传 `loading` / `error` / `empty` 三个布尔量；支持 `#skeleton` 具名插槽自定义骨架、`#empty` 插槽放操作按钮 | 全部 27 处列表视图（管理端 23 页 + 成绩分析页签 + 学生端 3 页） |
| `state/SkeletonTable.vue` | 表格加载骨架屏（表头 + 若干行占位，行高固定防 CLS）；**仅供 `StateView` 内部使用**（审计 S-07） | 经 `StateView` 接入各列表页 |
| `state/ErrorState.vue` | 统一错误态（含「重试」按钮，向上抛 `retry`）；**仅供 `StateView` 内部使用**（审计 S-07） | 经 `StateView` 接入各列表页 |
| `state/EmptyState.vue` | 统一空状态占位（默认插槽可放「新建」等按钮）；**仅供 `StateView` 内部使用**（审计 S-07） | 经 `StateView` 接入各列表页 |
| `VirtualList.vue` | 长列表虚拟滚动（固定行高窗口化，`requestAnimationFrame` 节流，DOM 节点数恒定） | 移动端「快捷记录」选学生弹窗（全校长列表） |
| `AiGradingPanel.vue` | **AI 批改意见纯展示面板（学生口径）**：状态标签 / 分数 / 总评 / 亮点 / 改进建议 / 「AI 生成，仅供参考」免责声明，`pending` 与无结果给占位。**不展示** `model` / `excellent_reason` / `attachment_used` 等教师专属字段 | 学生端「我的提交详情」（`/my-submissions/{id}`）、「作业详情」教师反馈区块（`/homework/{id}`）、「优秀作品详情」（`/excellent/{id}`） |
| `AiCompanionDrawer.vue` | **AI 学伴学生端可写抽屉**：引导式问答输入 + 「今日剩余次数」展示；提问成功后**重拉权威剩余值**（不本地减一），`remaining<=0` 时前置禁用避免反复撞 429 | 学生端「作业详情」（`/homework/{id}`） |
| `CompanionConversationPanel.vue` | **AI 学伴教师端只读面板**：展示某学生在本作业下的完整会话（学生提问原文 + AI 全文 + 转数），**无任何写操作** | 教师端「提交列表」（`views/admin/AssignmentSubmissions.vue`） |

> **AI 批改展示约定**：学生端三处统一复用 `AiGradingPanel`（纯展示）；**教师端刻意不复用** —— 教师端（提交详情 / 提交审阅）的 AI 区块带「采纳为优秀 / 重新批改」等交互，职责不同，保留各自实现。

> **P1 已全量落地**：四态接入层 `StateView` 及其三个原语组件（空 / 错误 / 骨架屏）已接入全部 27 处列表视图，`VirtualList` 接入移动端全校长列表。约定页面把 `<el-table>`（或自绘列表）包进 `<StateView ... @retry="load">`，并在 `load()` 中按「先 `loading = true`，再 `error = false`；`catch` 置 `error = true`」改造；**骨架屏与错误态只在首屏出现**，后续翻页/搜索刷新保留已有内容（仍由 `v-loading` 反馈）。
>
> 例外：`Schedules.vue` 的课表网格不接空态（空网格是「点 + 号加课」的交互入口）；Dashboard / `StudentProfile` / `WeeklyReport` 用 `#skeleton` 自定义骨架（图表页不适用表格骨架）。

> 巨型页面组件（`Students.vue` / `Scores.vue`）已按职责拆为「编排层 + 页内子组件」：编排层保留列表/分页/取数，子组件下沉同目录子文件夹（`views/admin/students/`、`views/admin/scores/`），子组件仅在本页复用、不提升为全局 `components/`。

> 五大图文模块（家校沟通 / 工作日志 / 计划总结 / 班级活动 / 师生谈心）统一采用「`MarkdownEditor` 图文混排编辑 + `Markdown` 详情弹窗纵览」的交互形态，图片以 `![图片](url)` 内嵌于正文任意位置。

### 7.3 移动端（`/m`）

- 独立移动端 H5（Vant 4），与桌面端（Element Plus）共存，通过路由前缀 `/m` 区分
- 复用后端接口与权限体系（班主任/科任隔离、退学/毕业拦截），新增 `/api/mobile/*` 轻量接口

### 7.4 数据可视化

- ECharts 用于数据看板（折线图、饼图）和学生管理（通宿生环形图）
- 图表支持点击交互（通宿生图点击跳转明细）

## 8. 部署架构

### 开发环境
```
浏览器 → Vite(:5173) ──/api,/uploads──▶ FastAPI(:8080) ──▶ MySQL(teachhub)
```

### 部署形态（2026-11-05 起，三种并存）

| 模式 | 命令 | 拓扑 |
| --- | --- | --- |
| 开发 | `bash start.sh` | 浏览器 → Vite dev(:5173) ──/api,/uploads──▶ FastAPI(:8080) |
| **生产（默认）** | `bash start.sh --prod` | 浏览器 → 前端静态服务(:5173，`serve.mjs`) ──/api,/uploads──▶ FastAPI(:8080) |
| 生产（单端口） | `bash start.sh --prod-single` | 浏览器 → FastAPI(:8080，`SERVE_FRONTEND=1` 直接托管 dist) |

- **生产默认仍在 :5173 提供入口**，但该端口上跑的是 `frontend/serve.mjs`（构建产物 + gzip + `/assets` 一年 immutable + SPA 回落 + API 反向代理），**不是** Vite dev server。dev server 只用于本地热更新。
- 两条生产路径的首屏都是 5 个请求 / 约 84KB（gzip）；差别只在谁监听前端入口。
- **无 Docker、无 Nginx**；仓库不附带容器化方案（`docker-compose.yml` / 各级 `Dockerfile` / `.dockerignore` / `docker-entrypoint.py` 均已移除，`frontend/nginx.conf` 早于 2026-09-20 删除）
- 因不再记录客户端 IP，`vite.config.js` 的 `server.proxy` 与 `serve.mjs` 的反向代理均**刻意未开 `xfwd` / `X-Forwarded-For`**；若日后需要还原客户端 IP，改这两处即可

### 生产环境（裸机，可选）
```
浏览器 → Nginx(:80)
         ├── /            → 前端静态产物(dist/)
         ├── /api、/uploads → uvicorn(多 worker, :8080)
         └── HTTPS 证书终止
```
- 数据库迁移到 MySQL/PostgreSQL（SQLAlchemy 连接串切换即可）
- 使用 `gunicorn -k uvicorn.workers.UvicornWorker` 多进程部署

## 9. 数据库迁移策略

- **Alembic 为 schema 唯一来源**：`alembic upgrade head` 一次性完成建表/加列/加索引
- 本地启动 `main.py` 时执行 `run_migrations()`（`alembic upgrade head`，失败即抛错 fail-fast）；**不再**用 `create_all` 兜底建表，避免与 Alembic 交叉导致版本号/表结构不一致
- 模型变更必须配套新增 Alembic revision（`backend/alembic/versions/`），保证「迁移链 = 模型 schema」
- 新增字段/表后，用 `alembic revision --autogenerate` 生成迁移脚本并人工核对

## 10. 可观测性

- **访问日志中间件**（`app/observability.py`）：最外层 HTTP 中间件，结构化记录每个请求的 `方法 + 路径 + 状态码 + 耗时`；耗时 ≥ 1s 的慢请求提升到 WARN 级别并附加 `[SLOW]` 标记，便于日志采集系统（ELK / Loki）快速定位。
- **请求链路 ID（`X-Request-ID`）**：中间件读入站 `X-Request-ID` 请求头（缺失则生成 `uuid4`）并写回响应头，每条日志行统一前缀 `[rid=...]`，便于把同一请求的多条日志在 ELK / Loki 中串联。
- **结构化日志（`app/logging_config.py`）**：`RequestIdFilter` 把当前 request-id 注入日志记录，`StructuredFormatter` 统一输出格式；`setup_logging()` 取代 `logging.basicConfig` 统一初始化 handler。
  - ⚠️ 文件 handler 仍**必须**在 `run_migrations()` 之后初始化——Alembic 会重置 root logger 的 handler，先挂会被清空（既有坑，务必保留）。
- **`/metrics` 端点**：输出 Prometheus 文本格式，聚合以下指标（进程内内存计数，零第三方依赖）：
  - `teachhub_http_requests_total`：累计请求数（按路径）
  - `teachhub_http_status_total`：响应状态码分布
  - `teachhub_http_duration_seconds_bucket`：请求耗时直方图（分桶，按路径）
  - `teachhub_slow_requests_total`：慢请求（≥1s）计数
  - `teachhub_inflight_requests`：当前进行中的请求数（gauge）
- **接入方式**：Prometheus 抓取 `/metrics`，Grafana 可视化。单实例部署下内存计数即可满足；多副本横向扩展时，应改用 Redis 共享计数或接入 `prometheus-fastapi` + 独立 exporter。

## 11. 关键设计决策（ADR 摘要）

| 决策 | 选择 | 理由 |
| ---- | ---- | ---- |
| 后端框架 | FastAPI（弃用原 Express） | 原生 OpenAPI、类型提示、异步支持 |
| 前端框架 | Vue3（弃用原 React） | 与班级日志系统一致，Element Plus 生态成熟 |
| ORM 尽量无 relationship | 手动查询 | 避免循环 import，换取模型文件解耦（仅同文件的 Assignment↔Attachment 用 relationship） |
| 数据库 | MySQL（生产默认，兼容 SQLite） | 强制外键约束暴露级联缺陷；SQLite 作零配置开发/单机备选 |
| 认证 | PyJWT + bcrypt + slowapi | 无状态、前后端分离友好；弃用已停维的 python-jose；登录限流防爆破 |
| 密码哈希 | bcrypt（弃用 passlib） | 规避 passlib/bcrypt 4.x 兼容问题 |
| 状态管理 | Pinia | 用户信息响应式，替代 localStorage 反复解析 |
| 积分与表现合并 | performances 加 points 列 | 消除重复建模（90% 语义重叠），统一统计口径 |
| 学生账号 | 班级+姓名 定位 | 解决重名问题，支持自助注册 |
| 积分联动 | 表现创建时自动生成积分 | 减少重复录入，积分可追溯 |
| 文件管理 | 试卷上传独立接口 | 格式校验、分块写入、大小限制 |
| 批量导入 | openpyxl + 逐行校验 | 精确错误定位，导入历史可追溯 |
| 平台级配置存储 | 复用 `settings` 表，`school_id IS NULL` 为全局作用域 | 免建新表与迁移，与校内配置共用一套读写约定 |
| 注册开关默认值 | 配置缺失时视为「开放注册」 | 引入开关不改变既有安装行为，避免升级即停摆 |
| 工作台路由组织 | `routers/workbench/` 子包按资源域拆分 | 单文件 1374 行难维护；拆分后对外路径与行为完全不变 |
| 可观测性 | 自研中间件 + `/metrics`，零第三方依赖 | 单实例部署零成本接入 Prometheus；多副本再换共享计数 |
| AI 凭证存储 | 专用 `ai_credentials` 表（**无 `school_id`**） | 绕过「塞进 `settings`」的三个坑：明文返回 / 值 255 容量 / `NULL` 唯一失效；安全性改由 `require_super_admin` 保证 |
| AI 批改触发 | **教师手动**（不做学生提交自动批改） | 成本可控、外发时机可控；提交链路上零 AI 调用，AI 不可用不影响交作业 |
| AI 综合分析 | **同步阻塞一次外呼** + **双池各 1 次** + 摘要硬预算（`AI_MAX_INPUT_CHARS`，系统提示也计入） | 教师在「分数分布」里当场要结论，不值得为一次调用引入线程池与轮询；与批改共用成本池，避免出现「第二个不受管的口子」。数据摘要而非全文：全班提交原文必然超预算，按五个分数段**轮转抽样**比「取前 N 个」更有代表性，跳过的学生数必须回传给教师看 |
| AI 学伴调用 | **同步阻塞**（学生当场等回答，后端超时 25s < 前端 axios 30s）+ **双额度闸门（平台池 + 每生配额）** + **启发式护栏** | 与批改的「异步线程池 + 投递即返回」范式不同：学生需即时反馈，故同步等待并压短超时留 5s 缓冲；额度用**两张独立表**：平台池 `ai_usage_daily_companion`（成本刹车）+ 每生配额 `ai_companion_usage_daily_student`（公平刹车，唯一约束 `(day, student_id)`），**叠加生效、互不挤占、各自行锁互不阻塞**；护栏为 system prompt 引导准则 + V1 **启发式**长代码块拦截（**非保证**，Hit/误杀率须抽检建立基线） |
| 推理模型调用 | **显式关闭思考**（`thinking.type=disabled`） | 思考 token 与正文共用 `max_tokens`，开启会把预算吃光导致正文为空（线上事故）；门控于 `base_url` 含 `deepseek` |
| 重复内容的成本 | 靠**上游前缀缓存**，不靠「少发」 | 批改无状态，任务附件必然随每份提交重复送入；把稳定内容放消息最前即可命中 DeepSeek 自动前缀缓存（1/10~1/50 计价）。⚠️ 依赖**官方直连端点**，中转/聚合平台返回 `cached_tokens: 0` |
| 任务附件纳入批改 | 读 `assignment_attachments`，但设预算与名额下限 | 上机任务常把要求只写在附件里；文本限 `AI_MAX_INPUT_CHARS` 的 25%，图片**至少为学生材料保留 1 个名额**，防附件把学生内容挤掉 |
| 附件抽取缓存 | 按 `(路径, mtime_ns, size, vision_enabled, 配置指纹)` 缓存，**默认关闭** | 任务附件在一个班内被抽 N 次 → 只解析 1 次；学生提交附件每份不同，开缓存零收益还占内存 |