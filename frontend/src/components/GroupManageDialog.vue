<template>
  <el-dialog
    :model-value="modelValue"
    title="小组完成情况"
    width="860px"
    @update:model-value="(v) => emit('update:modelValue', v)"
    @open="load"
  >
    <!-- 统计头（F7）：班级总完成率 -->
    <template v-if="grouped">
      <div class="summary-box">
        <span class="summary-label">班级总完成率：</span>
        <el-progress
          :percentage="Number(summary.completion_rate) || 0"
          :stroke-width="12"
          style="flex: 1"
        />
        <span class="summary-text">
          {{ summary.submitted_count }}/{{ summary.member_count }} 人已提交 ·
          共 {{ groups.length }} 组
        </span>
      </div>

      <!-- 各组明细：完成率低在前（F7，后端已排序），便于催收 -->
      <div v-for="g in groups" :key="g.id" class="group-block">
        <div class="group-head">
          <span class="group-name">{{ g.name }}</span>
          <!-- 教师随时可改组名（无次数限制），ElMessageBox.prompt 内联输入 -->
          <el-button
            link
            type="primary"
            size="small"
            class="rename-btn"
            @click="renameGroup(g)"
          >改名</el-button>
          <el-tag size="small" :type="completionTagType(g.completion_rate)">
            完成率 {{ g.completion_rate }}%（{{ g.submitted_count }}/{{ g.member_count }}）
          </el-tag>
          <span v-if="g.renamed_by_name" class="renamed-tip">
            由 {{ g.renamed_by_name }} 修改
          </span>
        </div>
        <el-table :data="g.members" size="small" style="width: 100%">
          <el-table-column prop="name" label="组员" width="140" />
          <el-table-column label="提交状态" width="110">
            <template #default="{ row }">
              <el-tag v-if="row.submitted" size="small" type="success">已提交</el-tag>
              <el-tag v-else size="small" type="danger">未提交</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="分数" width="100">
            <template #default="{ row }">
              <!-- D7 渲染口径统一走 scoreCell 原子（utils/scoreDisplay.js）：
                   未提交 0 分标红（不写库）；已提交未评分为「未评分」 -->
              <span :class="scoreCell(row).cls">{{ scoreCell(row).text }}</span>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </template>
    <div v-else-if="loadError" class="empty error-row">
      <span>小组数据加载失败</span>
      <el-button link type="primary" size="small" @click="load">重试</el-button>
    </div>
    <div v-else class="empty">该作业未启用分组</div>

    <template #footer>
      <el-button @click="emit('update:modelValue', false)">关闭</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { homeworkApi } from '../api'
import { scoreCell } from '../utils/scoreDisplay'

/**
 * 教师端小组总览弹窗（docs/ARCH-2026-11-29-GROUPS.md §5，复刻 PeerReviewManageDialog 风格）：
 * 统计头（班级总完成率，F7）+ 按完成率升序的组卡片 + 组员表格（未提交标红 0 分，D7）。
 * 分组在作业发布时自动生成；教师可随时改组名（无次数限制，2026-11-30 新增写入口）。
 */
const props = defineProps({
  modelValue: { type: Boolean, default: false },
  assignmentId: { type: [String, Number], required: true },
})
const emit = defineEmits(['update:modelValue'])

const grouped = ref(false)
const loadError = ref(false)
const summary = ref({ member_count: 0, submitted_count: 0, completion_rate: 0 })
const groups = ref([])

async function load() {
  // 先清错误态：网络失败与「未启用分组」是两回事，不能把失败装成空态（FRONTEND 铁律）
  loadError.value = false
  grouped.value = false
  groups.value = []
  try {
    const res = await homeworkApi.assignmentGroups(props.assignmentId, { _silent: true })
    if (!res || res.grouped !== true) {
      grouped.value = false
      return
    }
    grouped.value = true
    summary.value = res.summary || { member_count: 0, submitted_count: 0, completion_rate: 0 }
    // 后端已按完成率升序（低在前，平局按组序号）；前端不再重排，保持单一排序真源
    groups.value = res.groups || []
  } catch (e) {
    // 加载失败：单列错误态（可重试），不断言成业务事实「未启用分组」
    loadError.value = true
  }
}

/** 完成率 → 标签颜色：低红催收、中黄、高绿 */
function completionTagType(rate) {
  const v = Number(rate) || 0
  if (v >= 100) return 'success'
  if (v > 0) return 'warning'
  return 'danger'
}

/** 教师改组名：prompt 输入（前端拦空白与超长）→ 后端校验（重名 409 由拦截器提示）→ 刷新 */
async function renameGroup(g) {
  let name
  try {
    const res = await ElMessageBox.prompt(`修改小组「${g.name}」的名称`, '修改组名', {
      confirmButtonText: '保存',
      cancelButtonText: '取消',
      inputValue: g.name,
      // 与学生端同口径：非空、1~20 字（后端 GROUP_NAME_MAX_CHARS=20，前端先行拦截）
      inputValidator: (v) => {
        const s = (v || '').trim()
        if (!s) return '组名不能为空'
        if (s.length > 20) return '组名过长（最多 20 字）'
        return true
      },
    })
    name = (res.value || '').trim()
  } catch {
    return // 用户取消
  }
  try {
    await homeworkApi.teacherRenameGroup(props.assignmentId, g.id, { name })
    ElMessage.success('组名已修改，学生端同步生效')
    load()
  } catch (e) {
    // 400/404 文案由全局拦截器提示
  }
}
</script>

<style scoped>
.summary-box {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 12px;
  background: #f8fafc;
  border-radius: 6px;
  margin-bottom: 12px;
}
.summary-label {
  font-size: 13px;
  color: #374151;
  white-space: nowrap;
}
.summary-text {
  font-size: 13px;
  color: #6b7280;
  white-space: nowrap;
}
.group-block {
  margin-bottom: 16px;
}
.group-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
}
.group-name {
  font-size: 14px;
  font-weight: 600;
  color: #1f2937;
}
.rename-btn {
  padding: 0;
}
.renamed-tip {
  font-size: 12px;
  color: #9ca3af;
}
.score {
  color: #d97706;
  font-weight: 600;
}
/* 未提交 0 分标红（D7 展示层口径） */
.score-zero {
  color: #dc2626;
  font-weight: 600;
}
.muted {
  color: #9ca3af;
}
.empty {
  font-size: 13px;
  color: #9ca3af;
  padding: 8px 0;
}
.error-row {
  display: flex;
  align-items: center;
  gap: 10px;
  color: #dc2626;
}
</style>
