<template>
  <div v-loading="loading">
    <template v-if="data">
      <div class="toolbar">
        <el-button link @click="$router.push('/quizzes')">← 返回列表</el-button>
        <div class="spacer"></div>
        <el-tag size="small" :type="data.attempt.status === 'graded' ? 'success' : 'warning'">
          {{ data.attempt.status === 'graded' ? '已判分' : '待老师判分' }}
        </el-tag>
      </div>

      <div class="page-card result-card">
        <h2 class="page-title">{{ data.quiz.title }}</h2>
        <p class="page-subtitle">
          交卷时间 {{ data.attempt.submitted_at || '—' }} · 用时
          {{ fmtDuration(data.attempt.duration_seconds) }}
        </p>

        <div v-if="data.reveal" class="score-line">
          <span class="score-num">{{ trimNum(data.attempt.total_score) }}</span>
          <span class="score-total">/ {{ trimNum(data.quiz.total_score) }} 分</span>
          <el-tag
            v-if="data.quiz.pass_score != null"
            :type="data.attempt.total_score >= data.quiz.pass_score ? 'success' : 'danger'"
            size="small"
            style="margin-left: 12px"
          >
            {{ data.attempt.total_score >= data.quiz.pass_score ? '及格' : '未及格' }}
          </el-tag>
        </div>
        <div v-else class="score-hint">
          老师暂未公布成绩。客观题已自动判分，简答题需要老师批阅后才会显示分数与答案。
        </div>
      </div>

      <div v-if="data.reveal" class="page-card">
        <div class="detail-head">
          <h3 class="card-title" style="margin: 0">逐题解析</h3>
          <span class="muted">
            答对
            {{ data.details.filter((d) => d.is_correct).length }} /
            {{ data.details.filter((d) => d.is_correct !== null).length }} 道客观题
          </span>
        </div>

        <div v-for="(q, i) in data.details" :key="q.id" class="q-block">
          <div class="q-title">
            <span class="q-no" :class="markClass(q)">{{ i + 1 }}</span>
            <span class="q-type">{{ typeText(q.qtype) }} · {{ trimNum(q.score) }} 分</span>
            <span class="q-got">得 {{ trimNum(q.got_score) }} 分</span>
          </div>
          <div class="q-content">{{ q.content }}</div>

          <div
            v-if="q.qtype === 'single' || q.qtype === 'multiple' || q.qtype === 'judge'"
            class="opt-list"
          >
            <div
              v-for="o in q.options"
              :key="o.key"
              class="opt-item"
              :class="{
                right: isRightOption(q, o.key),
                wrong: isWrongOption(q, o.key),
              }"
            >
              <b>{{ o.key }}.</b> {{ o.text }}
              <span v-if="isRightOption(q, o.key)" class="mark">正确答案</span>
              <span v-else-if="isWrongOption(q, o.key)" class="mark">你的选择</span>
            </div>
          </div>

          <div class="answer-line">
            <span class="label">你的答案</span>
            <span class="value">{{ displayAnswer(q, q.my_answer) || '（未作答）' }}</span>
          </div>
          <div class="answer-line">
            <span class="label">正确答案</span>
            <span class="value right-text">{{ displayAnswer(q, q.answer) || '（略）' }}</span>
          </div>
          <div v-if="q.comment" class="answer-line">
            <span class="label">老师评语</span>
            <span class="value">{{ q.comment }}</span>
          </div>
          <div v-if="q.analysis" class="analysis">
            <b>解析：</b>{{ q.analysis }}
          </div>
        </div>
      </div>
    </template>

    <StateView v-else :loading="loading" :error="error" :empty="false" @retry="load" />
  </div>
</template>

<script setup>
/**
 * 学生端：测验成绩与逐题解析。
 *
 * 「能不能看到分数与答案」完全由后端 `reveal` 决定（老师可以设成判完才公布），
 * 前端只读这个布尔，不自己根据状态推断 —— 避免两边口径不一致时泄露答案。
 */
import { onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import StateView from '../../components/StateView.vue'
import { quizApi } from '../../api'

const route = useRoute()
const router = useRouter()
const quizId = Number(route.params.id)
const data = ref(null)
const loading = ref(true)
const error = ref(false)

onMounted(load)

async function load() {
  loading.value = true
  error.value = false
  try {
    data.value = await quizApi.result(quizId)
    // 尚未交卷（比如直接从地址栏进来）→ 回答题页
    if (data.value.attempt?.status === 'in_progress') {
      router.replace(`/quizzes/${quizId}/take`)
      return
    }
  } catch (e) {
    error.value = true
  } finally {
    loading.value = false
  }
}

function typeText(t) {
  return { single: '单选题', multiple: '多选题', judge: '判断题', fill: '填空题', short: '简答题' }[t] || t
}
function trimNum(v) {
  const n = Number(v || 0)
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}
function fmtDuration(sec) {
  if (sec == null) return '—'
  const m = Math.floor(sec / 60)
  return `${m} 分 ${sec % 60} 秒`
}

/** 选择题/判断题把答案字母还原成人能读的「A. 中央处理器」 */
function displayAnswer(q, raw) {
  const s = String(raw || '').trim()
  if (!s) return ''
  if (q.qtype === 'single' || q.qtype === 'multiple' || q.qtype === 'judge') {
    const map = Object.fromEntries((q.options || []).map((o) => [o.key, o.text]))
    return s
      .split('')
      .filter((c) => /[A-Za-z]/.test(c))
      .map((c) => `${c.toUpperCase()}. ${map[c.toUpperCase()] || ''}`)
      .join('；')
  }
  return s
}

function isRightOption(q, key) {
  return String(q.answer || '').toUpperCase().includes(key)
}

function isWrongOption(q, key) {
  const mine = String(q.my_answer || '').toUpperCase()
  return mine.includes(key) && !String(q.answer || '').toUpperCase().includes(key)
}

function markClass(q) {
  if (q.is_correct === null) return 'pending'
  return q.is_correct ? 'ok' : 'bad'
}
</script>

<style scoped>
.spacer {
  flex: 1;
}
.muted {
  color: #9ca3af;
  font-size: 12px;
}
.result-card {
  text-align: left;
}
.score-line {
  display: flex;
  align-items: baseline;
  gap: 6px;
  margin-top: 8px;
}
.score-num {
  font-size: 40px;
  font-weight: 700;
  color: #dc2626;
  line-height: 1;
}
.score-total {
  color: #9ca3af;
  font-size: 14px;
}
.score-hint {
  color: #6b7280;
  font-size: 13px;
  background: #f8fafc;
  border-radius: 8px;
  padding: 12px 14px;
  margin-top: 10px;
}
.detail-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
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
  font-size: 12px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  background: #9ca3af;
}
.q-no.ok {
  background: #16a34a;
}
.q-no.bad {
  background: #dc2626;
}
.q-no.pending {
  background: #d97706;
}
.q-type {
  font-size: 12px;
  color: #9ca3af;
}
.q-got {
  margin-left: auto;
  font-size: 13px;
  font-weight: 600;
  color: #2563eb;
}
.q-content {
  font-size: 15px;
  color: #111827;
  line-height: 1.7;
  white-space: pre-wrap;
  margin-bottom: 10px;
}
.opt-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 10px;
}
.opt-item {
  padding: 6px 10px;
  border-radius: 8px;
  background: #f8fafc;
  font-size: 14px;
  color: #374151;
}
.opt-item.right {
  background: #ecfdf5;
  color: #166534;
}
.opt-item.wrong {
  background: #fef2f2;
  color: #991b1b;
}
.mark {
  font-size: 11px;
  margin-left: 8px;
  opacity: 0.8;
}
.answer-line {
  display: flex;
  gap: 8px;
  font-size: 13px;
  margin-bottom: 4px;
}
.label {
  flex: none;
  width: 68px;
  color: #9ca3af;
}
.value {
  color: #374151;
  word-break: break-word;
  white-space: pre-wrap;
}
.right-text {
  color: #16a34a;
}
.analysis {
  margin-top: 8px;
  font-size: 13px;
  color: #4b5563;
  background: #f8fafc;
  border-left: 3px solid #2563eb;
  padding: 8px 12px;
  border-radius: 0 8px 8px 0;
  white-space: pre-wrap;
}
</style>
