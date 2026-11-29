<template>
  <el-dialog
    :model-value="modelValue"
    title="互评管理"
    width="860px"
    @update:model-value="(v) => emit('update:modelValue', v)"
    @open="load"
  >
    <!-- ① 一键分配（未发起时显示；已发起后展示配置标签） -->
    <div class="assign-box">
      <template v-if="!assigned">
        <span class="assign-label">每人互评份数：</span>
        <el-input-number v-model="n" :min="2" :max="5" :step="1" size="small" />
        <el-button
          type="primary"
          size="small"
          :loading="assigning"
          style="margin-left: 12px"
          @click="assign"
        >
          一键随机分配互评
        </el-button>
        <span class="assign-tip">已提交人数 {{ submissionCount }}；人数 ≤ 2 时无法发起</span>
      </template>
      <template v-else>
        <el-tag type="success" size="small">已发起互评</el-tag>
        <span class="assign-tip">
          已分配 {{ progress.total_reviewers }} 名互评人，完成率 {{ progress.completion_rate }}%
        </span>
        <el-button
          v-if="lateCount > 0"
          type="primary"
          size="small"
          :loading="assigning"
          style="margin-left: 12px"
          @click="assign"
        >
          补充分配（{{ lateCount }} 人晚于分配提交）
        </el-button>
      </template>
    </div>

    <!-- ② 进度看板（F8）：完成率 / 未完成名单 / 每份作品收评数 -->
    <template v-if="assigned">
      <div class="sec-title">互评进度</div>
      <div class="progress-row">
        <el-progress
          :percentage="Number(progress.completion_rate) || 0"
          :stroke-width="12"
          style="flex: 1"
        />
        <span class="progress-text">
          {{ progress.done_reviewers }}/{{ progress.total_reviewers }} 人已完成
        </span>
      </div>
      <div v-if="progress.pending && progress.pending.length" class="pending-box">
        <span class="pending-label">未完成：</span>
        <el-tag
          v-for="p in progress.pending"
          :key="p.id"
          size="small"
          type="warning"
          style="margin-right: 6px"
        >
          {{ p.name }}（{{ p.done }}/{{ p.total }}）
        </el-tag>
      </div>
      <!-- 晚于分配提交的学生（ARCH-2026-11-29 §3.5）：点上方「补充分配」纳入本轮 -->
      <div v-if="lateCount > 0" class="pending-box">
        <span class="pending-label">晚于分配提交：</span>
        <el-tag
          v-for="s in progress.late_submitted"
          :key="s.id"
          size="small"
          type="danger"
          style="margin-right: 6px"
        >
          {{ s.name }}
        </el-tag>
        <span class="assign-tip">点击「补充分配」即可将其纳入本轮互评</span>
      </div>
      <div class="per-sub">
        <span class="pending-label">每份作品收评数：</span>
        <el-tag
          v-for="ps in progress.per_submission"
          :key="ps.submission_id"
          size="small"
          :type="ps.received > 0 ? 'info' : 'danger'"
          style="margin-right: 6px"
        >
          #{{ ps.submission_id }} 收 {{ ps.received }} 份
        </el-tag>
      </div>

      <el-divider />

      <!-- ③ 互评明细（reviewer 实名）+ 删除恶意互评（联动自动补分） -->
      <div class="sec-title">互评明细</div>
      <el-table :data="detail.items" v-loading="detailLoading" size="small" style="width: 100%">
        <el-table-column prop="reviewer_name" label="互评人" width="110" />
        <el-table-column prop="student_name" label="被评学生" width="110" />
        <el-table-column label="评分" width="80">
          <template #default="{ row }">{{ row.score ?? '—' }}</template>
        </el-table-column>
        <el-table-column prop="comment" label="评语" min-width="200" show-overflow-tooltip>
          <template #default="{ row }">{{ row.comment || '—' }}</template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag v-if="row.status === 'submitted'" size="small" type="success">已提交</el-tag>
            <el-tag v-else-if="row.status === 'invalidated'" size="small" type="danger"
              >已失效</el-tag
            >
            <el-tag v-else size="small" type="info">待完成</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="submitted_at" label="提交时间" width="160" />
        <el-table-column label="操作" width="90" fixed="right">
          <template #default="{ row }">
            <el-button
              v-if="row.status !== 'invalidated'"
              link
              type="danger"
              size="small"
              :loading="deletingId === row.id"
              @click="remove(row)"
              >删除</el-button
            >
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
      </el-table>
      <PaginationBar
        v-model:page="page"
        v-model:page-size="pageSize"
        :total="detail.total"
        @change="loadDetail"
      />
    </template>
    <div v-else class="empty">尚未发起互评分配</div>

    <template #footer>
      <el-button @click="emit('update:modelValue', false)">关闭</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import PaginationBar from './PaginationBar.vue'
import { homeworkApi } from '../api'

/**
 * 教师端互评管理弹窗（docs/ARCH-2026-11-28-PEER-REVIEW.md §5）：
 * ① 一键随机分配（N 2~5 缺省 3，重复发起 409）；② 完成率看板（F8）；
 * ③ 互评明细（reviewer 实名）+ 删除恶意互评（后端软失效并自动补分）。
 * 分配/删除成功后 emit('refresh')，让父页刷新「互评均分」列。
 */
const props = defineProps({
  modelValue: { type: Boolean, default: false },
  assignmentId: { type: [String, Number], required: true },
})
const emit = defineEmits(['update:modelValue', 'refresh'])

const n = ref(3)
const assigning = ref(false)
const deletingId = ref(null)
const assigned = ref(false)
const submissionCount = ref(0)
const page = ref(1)
const pageSize = ref(20)
const detailLoading = ref(false)
const progress = ref({
  total_reviewers: 0,
  done_reviewers: 0,
  completion_rate: 0,
  pending: [],
  per_submission: [],
  late_submitted: [],
})
const detail = ref({ items: [], total: 0 })

// 晚于分配提交的学生数（ARCH-2026-11-29 §3.5）：> 0 时显示「补充分配」按钮
const lateCount = computed(() => (progress.value.late_submitted || []).length)

async function load() {
  page.value = 1
  await loadProgress()
  await loadDetail()
}

async function loadProgress() {
  try {
    // 进度有数据 ⇒ 已发起；0 人 = 未发起（含 _silent：未发起时 200 返回 0，无报错噪音）
    const res = await homeworkApi.peerReviewProgress(props.assignmentId)
    progress.value = res
    assigned.value = (res.total_reviewers || 0) > 0
    submissionCount.value = (res.per_submission || []).length
  } catch (e) {
    progress.value = {
      total_reviewers: 0,
      done_reviewers: 0,
      completion_rate: 0,
      pending: [],
      per_submission: [],
      late_submitted: [],
    }
    assigned.value = false
  }
}

async function loadDetail() {
  if (!assigned.value) {
    detail.value = { items: [], total: 0 }
    return
  }
  detailLoading.value = true
  try {
    detail.value = await homeworkApi.assignmentPeerReviews(props.assignmentId, {
      page: page.value,
      page_size: pageSize.value,
    })
  } catch (e) {
    detail.value = { items: [], total: 0 }
  } finally {
    detailLoading.value = false
  }
}

async function assign() {
  const isSupplement = lateCount.value > 0
  const confirmText = isSupplement
    ? `将把 ${lateCount.value} 名晚于分配提交的同学纳入本轮互评（每人 ${n.value} 份任务，其作品由已完成互评的同学补评）。确认补充分配？`
    : `将为已提交的同学随机分配互评任务（每人 ${n.value} 份，人数不足时自动降级）。确认发起？`
  try {
    await ElMessageBox.confirm(confirmText, isSupplement ? '确认补充分配' : '确认发起互评', {
      type: 'warning',
    })
  } catch (e) {
    return // 用户取消
  }
  assigning.value = true
  try {
    const res = await homeworkApi.assignPeerReviews(props.assignmentId, { n: n.value })
    if (res.new_students != null) {
      // 补分配路径（ARCH-2026-11-29 §3.2）
      if (res.new_students === 0) {
        ElMessage.info(res.message || '没有新提交的学生需要补充分配')
      } else {
        ElMessage.success(
          `补充分配完成：${res.new_students} 名新提交学生各获得 ${res.effective_n} 份任务` +
            (res.supplemented > 0 ? `，作品补评 ${res.supplemented} 份` : '') +
            (res.message ? `。${res.message}` : '')
        )
      }
    } else {
      // 首轮分配路径
      ElMessage.success(
        `分配完成：${res.reviewers} 名同学每人 ${res.effective_n} 份` +
          (res.downgraded ? '（参与人数不足已自动降级）' : '')
      )
    }
    assigned.value = true
    await load()
    emit('refresh')
  } catch (e) {
    // 失败原因（并发冲突 409 / 人数不足 409 / N 非法 400）由全局拦截器提示
  } finally {
    assigning.value = false
  }
}

async function remove(row) {
  try {
    await ElMessageBox.confirm(
      `删除 ${row.reviewer_name} 对 ${row.student_name} 作品的互评？删除后系统会自动补分配替补任务。`,
      '确认删除互评',
      { type: 'warning' }
    )
  } catch (e) {
    return
  }
  deletingId.value = row.id
  try {
    await homeworkApi.deletePeerReview(row.id)
    ElMessage.success('已删除并自动补分')
    await loadProgress()
    await loadDetail()
    emit('refresh')
  } catch (e) {
    // 失败原因由全局拦截器提示
  } finally {
    deletingId.value = null
  }
}
</script>

<style scoped>
.assign-box {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  background: #f8fafc;
  border-radius: 6px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.assign-label {
  font-size: 13px;
  color: #374151;
}
.assign-tip {
  font-size: 12px;
  color: #9ca3af;
}
.sec-title {
  font-size: 13px;
  font-weight: 600;
  color: #374151;
  margin-bottom: 8px;
}
.progress-row {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 8px;
}
.progress-text {
  font-size: 13px;
  color: #6b7280;
  white-space: nowrap;
}
.pending-box,
.per-sub {
  font-size: 13px;
  margin-top: 6px;
}
.pending-label {
  color: #6b7280;
}
.muted {
  color: #9ca3af;
}
.empty {
  font-size: 13px;
  color: #9ca3af;
  padding: 8px 0;
}
</style>
