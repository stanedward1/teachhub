<template>
  <div>
    <h2 class="page-title">我的提交</h2>
    <p class="page-subtitle">查看你提交过的所有作业</p>

    <StateView
      :loading="loading"
      :error="error"
      :empty="!items.length"
      :columns="7"
      empty-description="暂无提交记录"
      @retry="load"
    >
      <el-table :data="items" v-loading="loading" style="width: 100%">
        <el-table-column prop="assignment_title" label="作业任务" min-width="200" />
        <el-table-column label="内容预览" min-width="240">
          <template #default="{ row }">{{ (row.content || '').slice(0, 60) || '—' }}</template>
        </el-table-column>
        <el-table-column prop="created_at" label="提交时间" width="180" />
        <!-- 互评进度（P1）：x/N 为该作业下分配给你的互评完成情况；未开启互评显示 — -->
        <el-table-column label="互评进度" width="100">
          <template #default="{ row }">
            <span v-if="peerProgressOf(row)" class="peer-progress">{{ peerProgressOf(row) }}</span>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="110">
          <template #default="{ row }">
            <el-tag :type="row.is_excellent ? 'success' : 'info'" size="small">
              {{ row.is_excellent ? '优秀作品' : '已提交' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="AI 批改" width="110">
          <template #default="{ row }">
            <el-tag v-if="row.ai_grading_status === 'success'" type="success" size="small"
              >已批改</el-tag
            >
            <el-tag v-else-if="row.ai_grading_status === 'pending'" type="warning" size="small"
              >批改中</el-tag
            >
            <el-tag v-else-if="row.ai_grading_status === 'failed'" type="info" size="small"
              >未完成</el-tag
            >
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="110" align="center">
          <template #default="{ row }">
            <el-button link type="primary" @click="goDetail(row.id)">查看详情</el-button>
          </template>
        </el-table-column>
      </el-table>
    </StateView>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import StateView from '../../components/StateView.vue'
import { homeworkApi } from '../../api'

const router = useRouter()
const items = ref([])
const loading = ref(true)
const error = ref(false)
// 互评进度（P1，附加信息）：assignment_id -> "x/N"。
// 数据搭车 homeworkApi.myPeerReviews（作者匿名），拉取失败降级为空，不阻断列表。
const peerProgressMap = ref({})

function peerProgressOf(row) {
  return peerProgressMap.value[row.assignment_id] || null
}

function goDetail(id) {
  router.push(`/my-submissions/${id}`)
}

async function load() {
  loading.value = true
  error.value = false
  try {
    const res = await homeworkApi.mySubmissions()
    items.value = res.items
  } catch (e) {
    error.value = true
  } finally {
    loading.value = false
  }
  loadPeerProgress()
}

/** 拉取互评任务进度（附加信息，失败静默降级为空） */
async function loadPeerProgress() {
  try {
    const mine = await homeworkApi.myPeerReviews()
    const map = {}
    for (const t of mine.items || []) {
      const cur = map[t.assignment_id] || { done: 0, total: 0 }
      cur.total += 1
      if (t.status === 'submitted') cur.done += 1
      map[t.assignment_id] = cur
    }
    peerProgressMap.value = Object.fromEntries(
      Object.entries(map).map(([aid, p]) => [aid, `${p.done}/${p.total}`])
    )
  } catch (e) {
    peerProgressMap.value = {}
  }
}

onMounted(load)
</script>

<style scoped>
.muted {
  color: #9ca3af;
}
.peer-progress {
  color: #6366f1;
  font-weight: 600;
}
</style>
