<template>
  <div>
    <div class="toolbar">
      <el-button link @click="$router.push('/admin/quizzes')">← 返回列表</el-button>
      <h3 class="card-title" style="margin: 0">{{ quiz.title || '作答情况' }}</h3>
      <el-tag v-if="quiz.status" size="small" :type="statusTagType(quiz.status)">
        {{ statusText(quiz.status) }}
      </el-tag>
      <div class="spacer"></div>
      <el-button @click="loadAll">刷新</el-button>
      <el-button v-if="quiz.status === 'draft'" type="primary" @click="publish">发布测验</el-button>
      <el-button v-else-if="quiz.status === 'published'" type="warning" plain @click="closeQuiz">
        截止测验
      </el-button>
    </div>

    <el-tabs v-model="tab">
      <el-tab-pane label="交卷情况" name="attempts">
        <div class="page-card">
          <StateView
            :loading="loading"
            :error="error"
            :empty="!items.length"
            :columns="6"
            empty-description="还没有学生作答"
            @retry="loadAttempts"
          >
            <el-table :data="items" v-loading="loading" style="width: 100%">
              <el-table-column label="学生" min-width="140">
                <template #default="{ row }">
                  <span>{{ row.student_name }}</span>
                  <span class="muted">{{ row.student_no }}</span>
                </template>
              </el-table-column>
              <el-table-column label="状态" width="110">
                <template #default="{ row }">
                  <el-tag size="small" :type="attemptTagType(row.status)">
                    {{ attemptText(row.status) }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="客观题" width="90">
                <template #default="{ row }">{{ trimNum(row.objective_score) }}</template>
              </el-table-column>
              <el-table-column label="主观题" width="90">
                <template #default="{ row }">{{ trimNum(row.subjective_score) }}</template>
              </el-table-column>
              <el-table-column label="总分" width="110">
                <template #default="{ row }">
                  <b>{{ trimNum(row.total_score) }}</b>
                  <span class="muted"> / {{ trimNum(quiz.total_score) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="用时" width="110">
                <template #default="{ row }">
                  {{ fmtDuration(row.duration_seconds) }}
                  <el-tag v-if="row.overtime" size="small" type="danger">超时</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="submitted_at" label="交卷时间" width="170" />
              <el-table-column label="操作" width="110" fixed="right">
                <template #default="{ row }">
                  <el-button link type="primary" @click="openGrade(row)">
                    {{ row.status === 'graded' ? '查看/重判' : '判分' }}
                  </el-button>
                </template>
              </el-table-column>
            </el-table>
          </StateView>
          <PaginationBar
            v-model:page="page"
            v-model:page-size="pageSize"
            :total="total"
            @change="loadAttempts"
          />
        </div>

        <div v-if="pending.length" class="page-card">
          <h3 class="card-title">未交卷（{{ pending.length }} 人）</h3>
          <div class="pending-list">
            <el-tag v-for="s in pending" :key="s.id" type="info" effect="plain">
              {{ s.name }}<span class="muted"> {{ s.student_no }}</span>
            </el-tag>
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane label="统计" name="stats">
        <div class="page-card">
          <div class="stat-grid">
            <div class="stat">
              <div class="stat-label">应交</div>
              <div class="stat-value">{{ stats.class_size ?? '—' }}</div>
            </div>
            <div class="stat">
              <div class="stat-label">已交</div>
              <div class="stat-value">{{ stats.submitted ?? '—' }}</div>
            </div>
            <div class="stat">
              <div class="stat-label">已判分</div>
              <div class="stat-value">{{ stats.graded ?? '—' }}</div>
            </div>
            <div class="stat">
              <div class="stat-label">待判分</div>
              <div class="stat-value" :class="{ warn: stats.pending_grading > 0 }">
                {{ stats.pending_grading ?? '—' }}
              </div>
            </div>
            <div class="stat">
              <div class="stat-label">平均分</div>
              <div class="stat-value">{{ stats.avg_score ?? '—' }}</div>
            </div>
            <div class="stat">
              <div class="stat-label">最高 / 最低</div>
              <div class="stat-value">
                {{ stats.max_score ?? '—' }} / {{ stats.min_score ?? '—' }}
              </div>
            </div>
            <div class="stat">
              <div class="stat-label">及格率</div>
              <div class="stat-value">
                {{ stats.pass_rate == null ? '未设及格线' : stats.pass_rate + '%' }}
              </div>
            </div>
            <div class="stat">
              <div class="stat-label">平均得分率</div>
              <div class="stat-value">{{ stats.avg_percent ?? '—' }}%</div>
            </div>
          </div>

          <h3 class="card-title" style="margin-top: 20px">分数分布（按百分制）</h3>
          <div v-if="!stats.distribution?.some((b) => b.count)" class="empty-state">
            还没有已判分的答卷
          </div>
          <div v-else class="dist">
            <div v-for="b in stats.distribution" :key="b.key" class="dist-row">
              <span class="dist-name">{{ b.name }}</span>
              <span class="dist-range">{{ b.label }}</span>
              <div class="dist-bar">
                <div class="dist-fill" :style="{ width: distPct(b.count) + '%' }"></div>
              </div>
              <span class="dist-count">{{ b.count }} 人</span>
            </div>
          </div>
        </div>

        <div class="page-card">
          <h3 class="card-title">逐题正确率</h3>
          <el-table :data="stats.questions || []" style="width: 100%">
            <el-table-column prop="order_no" label="#" width="56" />
            <el-table-column label="题目" min-width="240">
              <template #default="{ row }">
                <span class="qtype-tag">{{ typeText(row.qtype) }}</span>
                {{ row.content }}
              </template>
            </el-table-column>
            <el-table-column label="分值" width="70">
              <template #default="{ row }">{{ trimNum(row.score) }}</template>
            </el-table-column>
            <el-table-column label="作答人数" width="100">
              <template #default="{ row }">{{ row.answered }}</template>
            </el-table-column>
            <el-table-column label="正确率" width="110">
              <template #default="{ row }">
                <span v-if="row.correct_rate == null" class="muted">主观题</span>
                <el-tag v-else size="small" :type="rateTagType(row.correct_rate)">
                  {{ row.correct_rate }}%
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="平均得分" width="110">
              <template #default="{ row }">{{ row.avg_score }}</template>
            </el-table-column>
          </el-table>
        </div>
      </el-tab-pane>
    </el-tabs>

    <!-- 判分弹窗 -->
    <el-dialog v-model="gradeDialog" title="判分" width="820px" @closed="gradeForm.reset()">
      <div v-if="gradeForm.sheet" class="grade-head">
        <b>{{ gradeForm.sheet.student_name }}</b>
        <span class="muted">{{ gradeForm.sheet.student_no }}</span>
        <div class="spacer"></div>
        <span class="muted">
          客观题 {{ trimNum(gradeForm.sheet.objective_score) }} /
          主观题 {{ trimNum(gradeForm.sheet.subjective_score) }} /
          满分 {{ trimNum(gradeForm.sheet.max_score) }}
        </span>
      </div>
      <el-alert
        v-if="gradeForm.sheet && !gradeForm.subjective.length"
        type="success"
        :closable="false"
        show-icon
        title="本次测验没有主观题，全部由系统自动判分"
      />
      <div v-for="q in gradeForm.subjective" :key="q.id" class="grade-q">
        <div class="grade-q-title">
          {{ q.order_no }}. {{ q.content }}
          <span class="muted">（{{ trimNum(q.score) }} 分）</span>
        </div>
        <div class="grade-block">
          <span class="grade-label">学生答案</span>
          <div class="grade-text">{{ q.my_answer || '（未作答）' }}</div>
        </div>
        <div v-if="q.answer" class="grade-block">
          <span class="grade-label">参考答案</span>
          <div class="grade-text muted-text">{{ q.answer }}</div>
        </div>
        <div class="grade-row">
          <span class="grade-label">得分</span>
          <el-input-number
            v-model="gradeForm.scores[q.id]"
            :min="0"
            :max="Number(q.score) || 0"
            :precision="1"
            size="small"
          />
          <el-input
            v-model="gradeForm.comments[q.id]"
            placeholder="评语（可选）"
            size="small"
            style="max-width: 380px"
          />
        </div>
      </div>
      <template #footer>
        <el-button @click="gradeDialog = false">取消</el-button>
        <el-button
          type="primary"
          :loading="grading"
          :disabled="!gradeForm.subjective.length"
          @click="submitGrade"
        >
          提交判分
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
/**
 * 测验作答情况：交卷列表 / 人工判主观题 / 统计。
 *
 * 判分口径（与后端一致）：**一次提交即最终结果**。弹窗里只列主观题，
 * 未改动的按 0 分计 —— 因此「只给第一题打分就提交」会把其余主观题判 0。
 * 弹窗里每道主观题的输入框初值取自当前得分，避免误清零。
 */
import { onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import PaginationBar from '../../components/PaginationBar.vue'
import StateView from '../../components/StateView.vue'
import { quizApi } from '../../api'

const route = useRoute()
const quizId = Number(route.params.id)
const tab = ref('attempts')

const quiz = ref({})
const items = ref([])
const pending = ref([])
const page = ref(1)
const pageSize = ref(20)
const total = ref(0)
const loading = ref(false)
const error = ref(false)

const stats = ref({})

onMounted(async () => {
  await loadQuiz()
  loadAttempts()
})

async function loadQuiz() {
  try {
    quiz.value = await quizApi.detail(quizId)
  } catch (e) {
    /* 拦截器已提示 */
  }
}

async function loadAll() {
  await loadQuiz()
  await Promise.all([loadAttempts(), loadStats()])
}

async function loadAttempts() {
  loading.value = true
  error.value = false
  try {
    const res = await quizApi.attempts(quizId, { page: page.value, page_size: pageSize.value })
    items.value = res.items || []
    pending.value = res.pending || []
    total.value = res.total || 0
  } catch (e) {
    error.value = true
  } finally {
    loading.value = false
  }
}

async function loadStats() {
  try {
    stats.value = await quizApi.stats(quizId)
  } catch (e) {
    /* 统计失败不影响列表，只在页签里显示占位 */
  }
}

// 切到「统计」页签时才拉统计（进页面就拉会多一次没人看的请求）。
// el-tabs 的 v-model 只改值、不发事件，所以用 watch 而不是 @tab-change。
watch(tab, (name) => {
  if (name === 'stats') loadStats()
})

/* ---------------- 判分 ---------------- */
const gradeDialog = ref(false)
const grading = ref(false)
const gradeForm = reactive({
  sheet: null,
  subjective: [],
  scores: {},
  comments: {},
  reset() {
    this.sheet = null
    this.subjective = []
    this.scores = {}
    this.comments = {}
  },
})

async function openGrade(row) {
  gradeForm.reset()
  try {
    const sheet = await quizApi.attempt(quizId, row.id)
    gradeForm.sheet = sheet
    gradeForm.subjective = (sheet.details || []).filter((q) => q.manual)
    for (const q of gradeForm.subjective) {
      gradeForm.scores[q.id] = Number(q.got_score) || 0
      gradeForm.comments[q.id] = q.comment || ''
    }
    gradeDialog.value = true
  } catch (e) {
    /* 拦截器已提示 */
  }
}

async function submitGrade() {
  const grades = gradeForm.subjective.map((q) => ({
    question_id: q.id,
    score: Number(gradeForm.scores[q.id]) || 0,
    comment: (gradeForm.comments[q.id] || '').trim(),
  }))
  grading.value = true
  try {
    await quizApi.grade(quizId, gradeForm.sheet.id, { grades })
    ElMessage.success('判分已保存')
    gradeDialog.value = false
    await Promise.all([loadAttempts(), loadStats()])
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    grading.value = false
  }
}

/* ---------------- 发布 / 截止 ---------------- */
async function publish() {
  try {
    await ElMessageBox.confirm('发布后学生可作答，且不能再修改题目。确定发布吗？', '发布测验', {
      type: 'warning',
      confirmButtonText: '发布',
    })
  } catch (e) {
    return
  }
  try {
    await quizApi.publish(quizId)
    ElMessage.success('已发布')
    loadAll()
  } catch (e) {
    /* 同上 */
  }
}

async function closeQuiz() {
  try {
    await ElMessageBox.confirm('截止后学生不能再开始作答，已在作答的学生仍可交卷。', '截止测验', {
      type: 'warning',
      confirmButtonText: '截止',
    })
  } catch (e) {
    return
  }
  try {
    await quizApi.close(quizId)
    ElMessage.success('已截止')
    loadAll()
  } catch (e) {
    /* 同上 */
  }
}

/* ---------------- 展示辅助 ---------------- */
function statusText(s) {
  return { draft: '未发布', published: '进行中', closed: '已截止' }[s] || s
}
function statusTagType(s) {
  return { draft: 'info', published: 'success', closed: 'warning' }[s] || 'info'
}
function attemptText(s) {
  return { in_progress: '作答中', submitted: '待判分', graded: '已判分' }[s] || s
}
function attemptTagType(s) {
  return { in_progress: 'info', submitted: 'warning', graded: 'success' }[s] || 'info'
}
function typeText(t) {
  return { single: '单选', multiple: '多选', judge: '判断', fill: '填空', short: '简答' }[t] || t
}
function rateTagType(rate) {
  if (rate >= 80) return 'success'
  if (rate >= 60) return 'warning'
  return 'danger'
}
function trimNum(v) {
  const n = Number(v || 0)
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}
function fmtDuration(sec) {
  if (sec == null) return '—'
  const m = Math.floor(sec / 60)
  const s = sec % 60
  return `${m} 分 ${s} 秒`
}
function distPct(count) {
  const max = Math.max(...(stats.value.distribution || []).map((b) => b.count), 1)
  return Math.round((count / max) * 100)
}
</script>

<style scoped>
.spacer {
  flex: 1;
}
.muted {
  color: var(--text-tertiary);
  font-size: 12px;
  margin-left: 6px;
}
.pending-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.stat-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
  gap: 12px;
}
.stat {
  background: var(--bg-subtle, #f8fafc);
  border-radius: 10px;
  padding: 12px 14px;
}
.stat-label {
  font-size: 12px;
  color: var(--text-tertiary);
  margin-bottom: 6px;
}
.stat-value {
  font-size: 20px;
  font-weight: 600;
  color: var(--text-primary);
}
.stat-value.warn {
  color: #d97706;
}
.dist-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
}
.dist-name {
  width: 64px;
  font-size: 13px;
  color: var(--text-secondary);
}
.dist-range {
  width: 90px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.dist-bar {
  flex: 1;
  height: 10px;
  background: var(--bg-subtle, #f1f5f9);
  border-radius: 6px;
  overflow: hidden;
}
.dist-fill {
  height: 100%;
  background: linear-gradient(90deg, #2563eb, #4f46e5);
  border-radius: 6px;
}
.dist-count {
  width: 60px;
  text-align: right;
  font-size: 13px;
  color: var(--text-secondary);
}
.qtype-tag {
  display: inline-block;
  font-size: 11px;
  color: #2563eb;
  background: #eff6ff;
  border-radius: 4px;
  padding: 0 5px;
  margin-right: 6px;
}
.grade-head {
  display: flex;
  align-items: center;
  margin-bottom: 12px;
}
.grade-q {
  border: 1px solid var(--border-color, #e5e7eb);
  border-radius: 10px;
  padding: 12px;
  margin-bottom: 10px;
}
.grade-q-title {
  font-weight: 600;
  margin-bottom: 8px;
}
.grade-block {
  display: flex;
  gap: 8px;
  margin-bottom: 6px;
}
.grade-label {
  flex: none;
  width: 64px;
  font-size: 12px;
  color: var(--text-tertiary);
  padding-top: 2px;
}
.grade-text {
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 13px;
}
.muted-text {
  color: var(--text-secondary);
}
.grade-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
}
</style>
