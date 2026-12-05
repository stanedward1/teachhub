<template>
  <div v-if="assignment">
    <el-page-header content="作业详情" @back="$router.back()" class="mb" />
    <div class="page-card">
      <div class="hd">
        <div>
          <h2 class="page-title">{{ assignment.title }}</h2>
          <p class="page-subtitle">
            {{ assignment.class_name }} · {{ assignment.creator_name }} · 截止
            {{ assignment.deadline || '不限' }}
          </p>
        </div>
        <el-tag :type="submitted ? 'success' : 'warning'">{{
          submitted ? '已提交' : '待提交'
        }}</el-tag>
      </div>
      <el-divider />
      <Markdown :content="assignment.content" />
      <div v-if="assignment.attachments && assignment.attachments.length" class="attach-box">
        <span class="attach-label">任务附件：</span>
        <div v-for="(att, i) in assignment.attachments" :key="i" class="attach-link">
          <el-link type="primary" :href="'/uploads/' + att.filepath" target="_blank">{{
            att.filename
          }}</el-link>
        </div>
      </div>
    </div>

    <div v-if="submitted && submission" class="page-card feedback-card">
      <div class="fb-head">
        <h3>教师反馈</h3>
        <el-tag v-if="submission.is_excellent" type="success" size="small">优秀作品</el-tag>
      </div>
      <div v-if="submission.is_excellent && submission.excellent_note" class="note-box">
        <el-icon><Star /></el-icon>
        <span>评优评语：{{ submission.excellent_note }}</span>
      </div>
      <div class="teacher-panel">
        <div class="tp-title">
          <el-icon><ChatDotRound /></el-icon>
          教师点评（{{ submission.comments?.length || 0 }}）
        </div>
        <div v-if="submission.comments?.length" class="tp-list">
          <div v-for="c in submission.comments" :key="c.id" class="tp-item">
            <el-avatar :size="28">{{ c.teacher_name?.[0] || '师' }}</el-avatar>
            <div class="tp-body">
              <div class="tp-head">
                <span class="tp-name">{{ c.teacher_name }}</span>
                <el-tag v-if="c.score != null" size="small" type="warning">{{ c.score }} 分</el-tag>
                <span class="tp-time">{{ c.created_at }}</span>
              </div>
              <div class="tp-content">{{ c.content }}</div>
            </div>
          </div>
        </div>
        <div v-else class="tp-empty">教师暂未点评，请耐心等待</div>
      </div>
      <!-- AI 批改意见（与教师点评并列展示，仅供参考） -->
      <AiGradingPanel :ai="submission.ai_grading" />
    </div>

    <!-- 作品互评面板：待互评任务（作者匿名）+ 解锁后收评明细；
         :key 随提交动作自增，重交后强制重建以刷新失效/补分后的任务列表 -->
    <PeerReviewPanel v-if="submitted" :key="peerReviewKey" :assignment-id="route.params.id" />

    <!-- 我的小组（docs/ARCH-2026-11-29-GROUPS.md）：组名（可编辑一次）+ 组员状态/分数。
         🔴 不按 submitted 挂载（2026-12-04 修复）：未提交学生也要看到小组与「未提交标红
         0 分」（D7），且「暂未分组：提交后将自动加入」分支正是给未提交者看的——
         组件内部按 enabled/grouped 自行分态。:key 随提交动作自增，首次提交触发 D5
         补入最小组后重建面板即刷新 -->
    <GroupPanel :key="groupPanelKey" :assignment-id="route.params.id" />

    <div class="page-card submit-card">
      <h3>提交作业</h3>
      <MarkdownEditor v-model="content" :rows="8" />
      <div class="upload-row">
        <el-upload :show-file-list="true" :http-request="doUpload" :limit="1">
          <el-button>上传附件</el-button>
        </el-upload>
        <span v-if="filename" class="file-tip">已选择：{{ filename }}</span>
      </div>
      <div class="actions">
        <el-button type="primary" :loading="submitting" @click="submit">提交作业</el-button>
      </div>
    </div>

    <!-- AI 学伴：浮动入口（开关关闭时隐藏，不置灰；设计 §6.2）。
         :key=assignment.id 强制切作业时重建组件 ⇒ 会话内存态天然隔离（设计 §6）。 -->
    <button
      v-if="assignment?.ai_companion_enabled"
      class="companion-fab"
      title="AI 学伴"
      @click="companionOpen = true"
    >
      <el-icon><MagicStick /></el-icon>
      <span>AI 学伴</span>
    </button>
    <AiCompanionDrawer
      v-if="assignment?.ai_companion_enabled"
      :key="assignment.id"
      v-model="companionOpen"
      :assignment-id="assignment.id"
    />
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import Markdown from '../../components/Markdown.vue'
import MarkdownEditor from '../../components/MarkdownEditor.vue'
import AiGradingPanel from '../../components/AiGradingPanel.vue'
import AiCompanionDrawer from '../../components/AiCompanionDrawer.vue'
import PeerReviewPanel from '../../components/PeerReviewPanel.vue'
import GroupPanel from '../../components/GroupPanel.vue'
import { homeworkApi, uploadFile } from '../../api'

const route = useRoute()
const assignment = ref(null)
const content = ref('')
const submitted = ref(false)
const submitting = ref(false)
const filepath = ref('')
const filename = ref('')
const submission = ref(null)
// AI 学伴抽屉开关
const companionOpen = ref(false)
// 互评面板重建 key：提交/重交成功后自增，让面板重新拉取（重交会失效旧互评并补分）
const peerReviewKey = ref(0)
// 小组面板重建 key：首次提交触发 D5 补入最小组，提交成功后自增刷新
const groupPanelKey = ref(0)

onMounted(async () => {
  await load()
})

async function load() {
  const res = await homeworkApi.assignment(route.params.id)
  assignment.value = res
  const subs = await homeworkApi.submissions(route.params.id)
  if (subs.items.length > 0) {
    submitted.value = true
    const s = subs.items[0]
    content.value = s.content || ''
    filepath.value = s.filepath || ''
    filename.value = s.filename || ''
    await loadFeedback(s.id)
  }
}

async function loadFeedback(submissionId) {
  try {
    submission.value = await homeworkApi.submissionDetail(submissionId)
  } catch (e) {
    console.error('[HomeworkDetail] 加载教师反馈失败:', e)
  }
}

async function doUpload({ file }) {
  const res = await uploadFile(file)
  filepath.value = res.filepath
  filename.value = res.filename
  ElMessage.success('附件上传成功')
}

async function submit() {
  if (!content.value.trim() && !filepath.value) {
    return ElMessage.warning('请填写作业内容或上传附件')
  }
  submitting.value = true
  try {
    const res = await homeworkApi.submit(route.params.id, {
      content: content.value,
      filepath: filepath.value,
      filename: filename.value,
    })
    ElMessage.success('提交成功')
    submitted.value = true
    peerReviewKey.value += 1 // 重交会失效旧互评并补分，强制互评面板刷新
    groupPanelKey.value += 1 // 首次提交会补入最小组（D5），强制小组面板刷新
    if (res?.id) await loadFeedback(res.id)
  } catch (e) {
    console.error('[HomeworkDetail] 提交作业失败:', e)
  } finally {
    submitting.value = false
  }
}
</script>

<style scoped>
.mb {
  margin-bottom: 16px;
}
.hd {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
}
.submit-card {
  margin-top: 16px;
}
.feedback-card {
  margin-top: 16px;
}
.fb-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.fb-head h3 {
  margin: 0;
}
.note-box {
  margin-top: 12px;
  padding: 10px 14px;
  background: #fffbeb;
  border: 1px solid #fde68a;
  border-radius: 8px;
  color: #92400e;
  font-size: 13px;
  display: flex;
  align-items: center;
  gap: 6px;
}
.teacher-panel {
  margin-top: 12px;
  padding: 12px 14px;
  background: #eff6ff;
  border: 1px solid #bfdbfe;
  border-radius: 8px;
}
.tp-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: #1e40af;
  margin-bottom: 10px;
}
.tp-item {
  display: flex;
  gap: 10px;
  padding: 8px 0;
  border-bottom: 1px dashed #dbeafe;
}
.tp-item:last-child {
  border-bottom: none;
}
.tp-body {
  flex: 1;
}
.tp-head {
  display: flex;
  align-items: center;
  gap: 8px;
}
.tp-name {
  font-size: 13px;
  font-weight: 600;
  color: #374151;
}
.tp-time {
  font-size: 12px;
  color: #9ca3af;
}
.tp-content {
  font-size: 14px;
  color: #111827;
  margin-top: 2px;
  white-space: pre-wrap;
}
.tp-empty {
  font-size: 13px;
  color: #9ca3af;
  padding: 6px 0;
}
.submit-card h3 {
  margin: 0 0 12px;
}
.upload-row {
  display: flex;
  align-items: center;
  gap: 12px;
  margin: 12px 0;
}
.file-tip {
  font-size: 13px;
  color: #6b7280;
}
.actions {
  text-align: right;
}
.attach-box {
  margin-top: 16px;
  padding: 12px 16px;
  background: #f8fafc;
  border-radius: 6px;
}
.attach-label {
  color: #6b7280;
  font-size: 13px;
  margin-bottom: 6px;
}
.attach-link {
  margin: 4px 0;
}
/* AI 学伴浮动入口：固定右下角，不遮挡「提交作业」区（设计 §6.2） */
.companion-fab {
  position: fixed;
  right: 24px;
  bottom: 24px;
  z-index: 2000;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 12px 18px;
  border: none;
  border-radius: 999px;
  background: linear-gradient(135deg, #6366f1, #0ea5e9);
  color: #fff;
  font-size: 14px;
  font-weight: 600;
  cursor: pointer;
  box-shadow: 0 6px 18px rgba(99, 102, 241, 0.4);
  transition: transform 0.15s ease;
}
.companion-fab:hover {
  transform: translateY(-2px);
}
</style>
