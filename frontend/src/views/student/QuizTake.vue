<template>
  <div v-loading="loading">
    <template v-if="paper">
      <div class="take-head">
        <div>
          <h2 class="page-title">{{ paper.quiz.title }}</h2>
          <p class="page-subtitle">
            {{ paper.quiz.subject || '' }}
            <span v-if="paper.class_name"> · {{ paper.class_name }}</span>
            · 共 {{ paper.questions.length }} 题 · 满分 {{ totalScore }} 分
          </p>
        </div>
        <div class="take-timer">
          <div v-if="remainText" class="timer" :class="{ urgent: remainSec <= 60 }">
            {{ remainText }}
          </div>
          <div v-else class="timer-info">不限时</div>
          <div class="answered">已答 {{ answeredCount }} / {{ paper.questions.length }}</div>
        </div>
      </div>

      <el-alert v-if="paper.quiz.description" type="info" :closable="false" show-icon>
        <span class="pre-wrap">{{ paper.quiz.description }}</span>
      </el-alert>

      <div class="page-card">
        <div v-for="(q, i) in paper.questions" :key="q.id" class="q-block">
          <div class="q-title">
            <span class="q-no">{{ i + 1 }}</span>
            <span class="q-type">{{ typeText(q.qtype) }} · {{ trimNum(q.score) }} 分</span>
          </div>
          <div class="q-content">{{ q.content }}</div>

          <!-- 单选 / 判断 -->
          <el-radio-group
            v-if="q.qtype === 'single' || q.qtype === 'judge'"
            v-model="answers[q.id]"
            class="opt-group"
          >
            <el-radio v-for="o in q.options" :key="o.key" :value="o.key" class="opt">
              <b>{{ o.key }}.</b> {{ o.text }}
            </el-radio>
          </el-radio-group>

          <!-- 多选 -->
          <el-checkbox-group v-else-if="q.qtype === 'multiple'" v-model="multi[q.id]" class="opt-group">
            <el-checkbox v-for="o in q.options" :key="o.key" :value="o.key" class="opt">
              <b>{{ o.key }}.</b> {{ o.text }}
            </el-checkbox>
          </el-checkbox-group>

          <!-- 填空 -->
          <el-input
            v-else-if="q.qtype === 'fill'"
            v-model="answers[q.id]"
            placeholder="请填写答案"
            style="max-width: 460px"
          />

          <!-- 简答 -->
          <el-input
            v-else
            v-model="answers[q.id]"
            type="textarea"
            :rows="4"
            placeholder="请作答"
          />
        </div>
      </div>

      <div v-if="submitFailed" class="submit-failed">
        <span>交卷失败，答案仍在本页（请勿关闭或刷新页面）</span>
        <el-button type="danger" size="small" :loading="submitting" @click="doSubmit(true)">
          重试交卷
        </el-button>
      </div>

      <div class="take-foot">
        <el-button @click="backToList">稍后再答</el-button>
        <el-button type="primary" :loading="submitting" @click="doSubmit">交卷</el-button>
      </div>
    </template>

    <StateView v-else :loading="loading" :error="error" :empty="false" @retry="load" />
  </div>
</template>

<script setup>
/**
 * 学生答题页。
 *
 * 计时口径：后端在 `attempt.deadline` 里给出「开始时间 + 限时」的绝对时刻，前端只做
 * 倒计时展示与到点自动交卷。**超时不会被后端拒收**（见 quiz_service 模块 docstring
 * 的「限时口径」）—— 网络抖动不该让一份答了半小时的卷子作废，超时只作为教师的参考。
 *
 * `deadline` 是不带时区的本地时间串（如 `2026-11-24T21:10:00`），`new Date()` 按浏览器
 * 本地时区解析。**前提是服务器与学生的时区一致**（校内局域网部署成立）；跨时区部署下
 * 倒计时会偏，但后端仍以 `end_at` 为硬闸，不会放出「超时也能答」的口子。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import StateView from '../../components/StateView.vue'
import { quizApi } from '../../api'

const route = useRoute()
const router = useRouter()
const quizId = Number(route.params.id)

const paper = ref(null)
const loading = ref(true)
const error = ref(false)
const submitting = ref(false)
/** 非 409 的提交失败：需要留在本页给出「重试交卷」入口（S-7） */
const submitFailed = ref(false)
/** 单选/判断/填空/简答：`{ [questionId]: '答案' }` */
const answers = reactive({})
/** 多选：`{ [questionId]: ['A','C'] }`，提交时拼成升序字母串 */
const multi = reactive({})

const remainSec = ref(0)
let timer = null
let autoSubmitting = false

const totalScore = computed(() =>
  (paper.value?.questions || []).reduce((s, q) => s + Number(q.score || 0), 0)
)

const answeredCount = computed(() => {
  if (!paper.value) return 0
  return paper.value.questions.filter((q) => {
    if (q.qtype === 'multiple') return (multi[q.id] || []).length > 0
    const v = answers[q.id]
    return v != null && String(v).trim() !== ''
  }).length
})

const remainText = computed(() => {
  if (!remainSec.value && !paper.value?.quiz.duration_minutes) return ''
  const s = Math.max(0, remainSec.value)
  const m = Math.floor(s / 60)
  const sec = s % 60
  return `剩余 ${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`
})

onMounted(load)
onBeforeUnmount(() => clearInterval(timer))

async function load() {
  loading.value = true
  error.value = false
  try {
    const data = await quizApi.start(quizId)
    paper.value = data
    // 回填已答内容：断线重连/刷新后不用重答一遍
    for (const q of data.questions) {
      const saved = (data.saved_answers || {})[q.id]
      if (saved == null) {
        if (q.qtype === 'multiple') multi[q.id] = []
        continue
      }
      if (q.qtype === 'multiple') {
        multi[q.id] = String(saved).split('').filter((c) => /[A-Za-z]/.test(c))
      } else {
        answers[q.id] = String(saved)
      }
    }
    startTimer(data.attempt)
  } catch (e) {
    // 409「已交卷」/「尚未发布」等都要让用户能回到列表，而不是停在错误页
    if (e?.response?.status === 409) {
      ElMessage.info(e.response.data?.detail || '无法作答')
      router.replace(`/quizzes/${quizId}/result`)
      return
    }
    error.value = true
  } finally {
    loading.value = false
  }
}

function startTimer(attempt) {
  clearInterval(timer)
  const deadline = attempt?.deadline ? new Date(attempt.deadline).getTime() : null
  if (!deadline || Number.isNaN(deadline)) {
    remainSec.value = 0
    return
  }
  const tick = () => {
    remainSec.value = Math.round((deadline - Date.now()) / 1000)
    if (remainSec.value <= 0) {
      clearInterval(timer)
      if (!autoSubmitting && !submitting.value) {
        autoSubmitting = true
        ElMessage.warning('已到限时，正在自动交卷')
        doSubmit(true)
      }
    }
  }
  tick()
  timer = setInterval(tick, 1000)
}

function typeText(t) {
  return { single: '单选题', multiple: '多选题', judge: '判断题', fill: '填空题', short: '简答题' }[t] || t
}

function trimNum(v) {
  const n = Number(v || 0)
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}

function buildAnswers() {
  return paper.value.questions.map((q) => {
    // 两个分支都会赋值，不给初值（避免 no-useless-assignment）
    let value
    if (q.qtype === 'multiple') {
      value = [...new Set(multi[q.id] || [])].sort().join('')
    } else {
      value = answers[q.id] ?? ''
    }
    return { question_id: q.id, answer: String(value) }
  })
}

async function doSubmit(auto = false) {
  if (!paper.value) return
  if (!auto) {
    const left = paper.value.questions.length - answeredCount.value
    const tip = left > 0 ? `还有 ${left} 题未作答，` : ''
    try {
      await ElMessageBox.confirm(`${tip}交卷后不能再修改答案。确定交卷吗？`, '交卷确认', {
        type: 'warning',
        confirmButtonText: '交卷',
      })
    } catch (e) {
      return
    }
  }
  submitting.value = true
  submitFailed.value = false
  try {
    const duration = paper.value.attempt?.started_at
      ? Math.max(
          0,
          Math.round((Date.now() - new Date(paper.value.attempt.started_at).getTime()) / 1000)
        )
      : null
    const res = await quizApi.submit(quizId, {
      answers: buildAnswers(),
      duration_seconds: duration,
    })
    clearInterval(timer)
    if (res.show_result) {
      ElMessage.success('已交卷，正在跳转成绩')
    } else {
      ElMessage.success('已交卷，成绩将在老师批阅后公布')
    }
    router.replace(`/quizzes/${quizId}/result`)
  } catch (e) {
    // 409 = 已经交过卷（比如自动交卷与手动交卷撞在一起），直接去结果页
    if (e?.response?.status === 409) {
      router.replace(`/quizzes/${quizId}/result`)
      return
    }
    // 其余错误：解除自动交卷锁，**并把「重试交卷」入口亮出来**（S-7）。
    // 自动交卷失败时倒计时已归零、tick 也已 clearInterval，若只复位锁而不提示，
    // 学生看到的就是「到点了但页面没反应」；刷新又会被后端 `_ensure_open` 挡住。
    // 有 response 的情况下全局拦截器已经弹过 toast，这里不再重复弹，只补页面内状态。
    autoSubmitting = false
    submitFailed.value = true
    if (!e?.response) {
      ElMessage.error('交卷失败：网络异常，请点「重试交卷」')
    }
  } finally {
    submitting.value = false
  }
}

function backToList() {
  router.push('/quizzes')
}
</script>

<style scoped>
.take-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  margin-bottom: 12px;
}
.take-timer {
  text-align: right;
  flex: none;
}
.timer {
  font-size: 22px;
  font-weight: 700;
  color: #2563eb;
  font-variant-numeric: tabular-nums;
}
.timer.urgent {
  color: #dc2626;
}
.timer-info {
  font-size: 14px;
  color: #9ca3af;
}
.answered {
  font-size: 12px;
  color: #9ca3af;
  margin-top: 2px;
}
.pre-wrap {
  white-space: pre-wrap;
}
.q-block {
  padding: 14px 0;
  border-bottom: 1px dashed #eef1f6;
}
.q-block:last-child {
  border-bottom: none;
}
.q-title {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.q-no {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: #2563eb;
  color: #fff;
  font-size: 12px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.q-type {
  font-size: 12px;
  color: #9ca3af;
}
.q-content {
  font-size: 15px;
  color: #111827;
  line-height: 1.7;
  white-space: pre-wrap;
  margin-bottom: 10px;
}
.opt-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
  align-items: flex-start;
}
.opt {
  height: auto;
  margin-right: 0;
}
.take-foot {
  display: flex;
  justify-content: flex-end;
  gap: 12px;
  margin: 16px 0 32px;
}
.submit-failed {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin: 16px 0 -4px;
  padding: 10px 14px;
  border: 1px solid #fecaca;
  border-radius: 6px;
  background: #fef2f2;
  color: #b91c1c;
  font-size: 13px;
}
</style>
