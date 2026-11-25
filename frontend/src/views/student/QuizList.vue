<template>
  <div>
    <h2 class="page-title">在线测验</h2>
    <p class="page-subtitle">老师发布的课堂测验与单元检测，提交后系统自动判分</p>

    <StateView
      :loading="loading"
      :error="error"
      :empty="!items.length"
      :rows="4"
      :columns="3"
      empty-description="暂无测验，等待老师发布"
      @retry="load"
    >
      <div class="grid">
        <el-card v-for="q in items" :key="q.id" class="quiz-card" shadow="hover">
          <div class="quiz-head">
            <h3>{{ q.title }}</h3>
            <el-tag :type="stateOf(q).type" size="small">{{ stateOf(q).text }}</el-tag>
          </div>
          <p class="quiz-desc">{{ q.description || q.subject || '暂无说明' }}</p>
          <div class="quiz-meta">
            <span>{{ q.question_count }} 题</span>
            <span>满分 {{ trimNum(q.total_score) }}</span>
            <span>{{ q.duration_minutes ? q.duration_minutes + ' 分钟' : '不限时' }}</span>
          </div>
          <div class="quiz-foot">
            <span v-if="q.my_attempt && q.my_attempt.status === 'graded'" class="score">
              {{ trimNum(q.my_attempt.total_score) }} 分
            </span>
            <span v-else-if="q.my_attempt" class="muted">
              {{ q.my_attempt.status === 'submitted' ? '已交卷，等待老师判分' : '作答中' }}
            </span>
            <span v-else class="muted">尚未作答</span>
            <el-button size="small" :type="stateOf(q).btnType" @click="enter(q)">
              {{ stateOf(q).btn }}
            </el-button>
          </div>
        </el-card>
      </div>
    </StateView>
  </div>
</template>

<script setup>
/**
 * 学生端：在线测验列表。
 *
 * 可见性由后端决定（只返回本班已发布/已截止的），前端不再过滤 —— 否则
 * 「前端过滤 + 后端也过滤」两份口径迟早对不上。
 */
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import StateView from '../../components/StateView.vue'
import { quizApi } from '../../api'

const router = useRouter()
const items = ref([])
const loading = ref(true)
const error = ref(false)

onMounted(load)

async function load() {
  loading.value = true
  error.value = false
  try {
    const res = await quizApi.list()
    items.value = res.items || []
  } catch (e) {
    error.value = true
  } finally {
    loading.value = false
  }
}

function trimNum(v) {
  const n = Number(v || 0)
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}

/** 一张卡片的按钮与状态文案，集中一处避免模板里嵌三层三元表达式 */
function stateOf(q) {
  const a = q.my_attempt
  if (!a) {
    return q.status === 'closed'
      ? { text: '已截止', type: 'info', btn: '已截止', btnType: 'info' }
      : { text: '待作答', type: 'warning', btn: '开始作答', btnType: 'primary' }
  }
  if (a.status === 'in_progress') return { text: '作答中', type: 'warning', btn: '继续作答', btnType: 'primary' }
  if (a.status === 'submitted') return { text: '待判分', type: 'info', btn: '查看', btnType: 'default' }
  return { text: '已判分', type: 'success', btn: '查看成绩', btnType: 'success' }
}

function enter(q) {
  const a = q.my_attempt
  if (a && a.status !== 'in_progress') {
    router.push(`/quizzes/${q.id}/result`)
    return
  }
  router.push(`/quizzes/${q.id}/take`)
}
</script>

<style scoped>
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
  gap: 16px;
}
.quiz-card {
  border-radius: 12px;
}
.quiz-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 8px;
}
.quiz-head h3 {
  margin: 0;
  font-size: 16px;
  color: #111827;
}
.quiz-desc {
  color: #6b7280;
  font-size: 13px;
  min-height: 40px;
  margin: 8px 0;
}
.quiz-meta {
  display: flex;
  gap: 14px;
  color: #9ca3af;
  font-size: 12px;
  margin-bottom: 10px;
}
.quiz-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.muted {
  color: #9ca3af;
  font-size: 12px;
}
.score {
  color: #dc2626;
  font-weight: 600;
  font-size: 18px;
}
</style>
