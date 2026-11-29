<template>
  <div v-if="visible" class="page-card peer-panel">
    <div class="hd">
      <h3>作品互评</h3>
      <el-tag
        v-if="progress.total > 0"
        :type="progress.done === progress.total ? 'success' : 'warning'"
        size="small"
      >
        互评进度 {{ progress.done }}/{{ progress.total }}
      </el-tag>
    </div>

    <!-- ① 待互评任务（作者匿名：仅展示作品内容与附件，不含任何身份信息） -->
    <div v-if="tasks.length" class="task-list">
      <div v-for="t in tasks" :key="t.id" class="task-item">
        <div class="task-head">
          <el-tag v-if="t.is_supplement" size="small" type="warning">补评任务</el-tag>
          <el-tag v-else size="small" type="info">匿名同学的作品</el-tag>
          <span v-if="t.deadline" class="task-meta">作业截止 {{ t.deadline }}</span>
          <el-tag v-if="t.status === 'submitted'" type="success" size="small">已点评</el-tag>
        </div>
        <!-- 与 SubmissionDetail 同款 Markdown 渲染：图片/加粗等正常显示（DOMPurify 白名单过滤） -->
        <Markdown v-if="t.content" :content="t.content" class="task-content" />
        <div v-else class="task-content task-no-content">（仅上传附件）</div>
        <a v-if="t.filepath" class="task-file" :href="'/uploads/' + t.filepath" target="_blank">
          附件：{{ t.filename || '下载' }}
        </a>
        <div v-if="t.status === 'assigned' && forms[t.id]" class="form">
          <div class="form-row">
            <span class="form-label">评分（0~100）：</span>
            <el-input-number
              v-model="forms[t.id].score"
              :min="0"
              :max="100"
              :step="5"
              size="small"
            />
          </div>
          <el-input
            v-model="forms[t.id].comment"
            type="textarea"
            :rows="2"
            maxlength="1000"
            show-word-limit
            placeholder="评语（可选，最多 1000 字）"
            class="form-comment"
          />
          <div class="form-actions">
            <el-button
              type="primary"
              size="small"
              :loading="submittingId === t.id"
              @click="submitTask(t)"
            >
              提交互评
            </el-button>
          </div>
        </div>
      </div>
    </div>
    <div v-else class="empty">该作业暂未开启互评，或暂无分配给你的互评任务</div>

    <el-divider />

    <!-- ② 我收到的互评（对被评者匿名；未完成全部互评任务前不可见 —— 防刷解锁） -->
    <div class="received">
      <div class="sec-title">我收到的互评</div>
      <template v-if="received">
        <div class="avg-row">
          互评均分：
          <b class="avg-value">{{ received.peer_avg_score ?? '暂无' }}</b>
        </div>
        <div v-if="received.items.length" class="received-list">
          <div v-for="(r, i) in received.items" :key="i" class="received-item">
            <el-tag size="small" type="warning">{{ r.score }} 分</el-tag>
            <span class="rc-content">{{ r.comment || '（无评语）' }}</span>
            <span class="rc-time">{{ r.submitted_at }}</span>
          </div>
        </div>
        <div v-else class="empty">暂无有效互评</div>
      </template>
      <div v-else class="empty">
        完成全部 {{ progress.total }} 份互评任务后，即可查看同学对你作品的评价
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, reactive, onMounted } from 'vue'
import { ElMessage } from 'element-plus'
import { homeworkApi } from '../api'
import Markdown from './Markdown.vue'

/**
 * 学生端作品互评面板（docs/ARCH-2026-11-28-PEER-REVIEW.md §5）。
 * - 待互评任务列表：作者匿名展示 + 打分(0~100)/评语表单，重复提交由后端 409 拦截；
 * - 防刷解锁：未完成全部分配份数时 received 返回 409（_silent 自行兜底为提示文案）。
 * 作业未开启互评（无任务且未解锁）时整块隐藏，不给未参与的班级加视觉噪音。
 */
const props = defineProps({
  assignmentId: { type: [String, Number], required: true },
})

const visible = ref(false)
const progress = ref({ done: 0, total: 0, unlocked: false })
const tasks = ref([])
const received = ref(null)
const forms = reactive({})
const submittingId = ref(null)

async function load() {
  try {
    const mine = await homeworkApi.myPeerReviews()
    progress.value = mine.progress || { done: 0, total: 0, unlocked: false }
    const aid = Number(props.assignmentId)
    tasks.value = (mine.items || []).filter((t) => t.assignment_id === aid)
    // 未提交的任务初始化表单
    for (const t of tasks.value) {
      if (t.status === 'assigned' && !forms[t.id]) {
        forms[t.id] = { score: 80, comment: '' }
      }
    }

    if (progress.value.unlocked) {
      try {
        received.value = await homeworkApi.receivedPeerReviews(aid, { _silent: true })
      } catch (e) {
        // 解锁态下仍 409（如补分期间进度回退）：降级为未解锁提示，不打断页面
        received.value = null
      }
    } else {
      received.value = null
    }
    // 作业未开启互评（无任务、未解锁、无收评）时隐藏整块
    visible.value = tasks.value.length > 0 || progress.value.total > 0 || received.value != null
  } catch (e) {
    console.error('[PeerReviewPanel] 加载互评数据失败:', e)
    visible.value = false
  }
}

async function submitTask(task) {
  const form = forms[task.id]
  if (!form) return
  if (form.score == null) {
    return ElMessage.warning('请先填写评分（0~100）')
  }
  submittingId.value = task.id
  try {
    await homeworkApi.submitPeerReview(task.id, {
      score: form.score,
      comment: form.comment || undefined,
    })
    ElMessage.success('互评提交成功')
    await load()
  } catch (e) {
    // 失败原因（重复提交 409 / 评语超限 400）由全局拦截器提示
  } finally {
    submittingId.value = null
  }
}

onMounted(load)

defineExpose({ reload: load })
</script>

<style scoped>
.peer-panel {
  margin-top: 16px;
}
.hd {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.hd h3 {
  margin: 0;
}
.task-list {
  margin-top: 12px;
}
.task-item {
  padding: 12px 14px;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  margin-bottom: 10px;
  background: #f9fafb;
}
.task-head {
  display: flex;
  align-items: center;
  gap: 10px;
}
.task-meta {
  font-size: 12px;
  color: #6b7280;
}
.task-content {
  margin-top: 8px;
  font-size: 13px;
  color: #374151;
}
.task-no-content {
  color: #9ca3af;
}
.task-file {
  display: inline-block;
  margin-top: 6px;
  font-size: 13px;
}
.form {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px dashed #d1d5db;
}
.form-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.form-label {
  font-size: 13px;
  color: #374151;
}
.form-comment {
  margin-bottom: 8px;
}
.form-actions {
  text-align: right;
}
.empty {
  font-size: 13px;
  color: #9ca3af;
  padding: 8px 0;
}
.sec-title {
  font-size: 13px;
  font-weight: 600;
  color: #374151;
  margin-bottom: 8px;
}
.avg-row {
  font-size: 14px;
  color: #374151;
  margin-bottom: 10px;
}
.avg-value {
  color: #d97706;
  font-size: 18px;
}
.received-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.received-item {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 8px 10px;
  background: #fffbeb;
  border: 1px solid #fde68a;
  border-radius: 6px;
  font-size: 13px;
}
.rc-content {
  flex: 1;
  color: #374151;
  white-space: pre-wrap;
}
.rc-time {
  font-size: 12px;
  color: #9ca3af;
  white-space: nowrap;
}
</style>
