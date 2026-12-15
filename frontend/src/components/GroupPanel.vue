<template>
  <div v-if="visible" class="page-card group-panel">
    <div class="hd">
      <h3>我的小组</h3>
      <el-tag v-if="grouped" size="small" type="primary">{{ group.name }}</el-tag>
    </div>

    <!-- ① 未入组（发布后转入且未提交 —— D5 边界）：仅提示，无组员列表 -->
    <div v-if="!grouped" class="empty">暂未分组：提交作业后将自动加入人数最少的小组</div>

    <!-- ② 我的组：组名（可编辑一次）+ 组员卡片（姓名 / 提交状态 / 分数） -->
    <template v-else>
      <div class="name-row">
        <span class="group-name">{{ group.name }}</span>
        <el-button
          v-if="canRename"
          link
          type="primary"
          size="small"
          @click="rename"
        >
          修改组名
        </el-button>
        <!-- can_rename=false 有两种成因，文案必须分开（后端 rename_block_reason）：
             合并成一句会把「还没提交作业」误导成「机会已用完」 -->
        <span v-else class="muted-tip">{{ renameBlockTip }}</span>
      </div>

      <div class="member-list">
        <div
          v-for="m in group.members"
          :key="m.student_id"
          class="member-item"
          :class="{ 'is-unsubmitted': m.is_unsubmitted }"
        >
          <span class="member-name">{{ m.name }}</span>
          <el-tag v-if="m.submitted" size="small" type="success">已提交</el-tag>
          <el-tag v-else size="small" type="danger">未提交</el-tag>
          <span class="member-score">
            <!-- D7 渲染口径统一走 scoreCell 原子（utils/scoreDisplay.js） -->
            {{ scoreCell(m, { withUnit: true }).text }}
          </span>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { homeworkApi } from '../api'
import { scoreCell } from '../utils/scoreDisplay'

/**
 * 学生端「我的小组」卡片（docs/ARCH-2026-11-29-GROUPS.md §5，复刻 PeerReviewPanel 风格）。
 * - 后端强制只返回本人所在组（D8），未提交组员 score=0 + is_unsubmitted=true 标红（D7）；
 * - 组名修改一次机会（按人计数）：can_rename=false 后入口消失；409/400 由全局拦截器提示；
 * - 不能改名有两种成因（后端 rename_block_reason）：`"used"` = 机会已用完 / `"unsubmitted"` =
 *   本人本作业**还没提交**（2026-12-14 规则：没做完任务不许改组名，交完即可改）。
 *   两者必须分别提示 —— 都写「机会已用完」会让学生以为再也改不了，而其实交完作业就还能改；
 * - 作业未启用分组（enabled=false）整块隐藏；已启用但未入组显示「暂未分组」。
 */
const props = defineProps({
  assignmentId: { type: [String, Number], required: true },
})

const visible = ref(false)
const grouped = ref(false)
const canRename = ref(false)
/** @type {import('vue').Ref<'used'|'unsubmitted'|null>} 不能改名的成因，后端给的唯一真源 */
const renameBlockReason = ref(null)
const group = ref({ name: '', members: [] })

/** 按钮消失后的说明文案：按成因区分，与后端 detail 口径一致 */
const renameBlockTip = computed(() => {
  if (renameBlockReason.value === 'unsubmitted') return '提交作业后即可修改组名'
  return '每人仅有一次组名修改机会'
})

async function load() {
  try {
    const res = await homeworkApi.myGroup(props.assignmentId, { _silent: true })
    // enabled=false（作业未启用分组）⇒ 整块隐藏，不给未分组作业加视觉噪音
    if (!res || res.enabled === false) {
      visible.value = false
      return
    }
    visible.value = true
    grouped.value = res.grouped === true
    canRename.value = res.can_rename === true
    renameBlockReason.value = res.rename_block_reason ?? null
    if (grouped.value) {
      group.value = res.group || { name: '', members: [] }
    }
  } catch (e) {
    // 加载失败降级为隐藏（404/403 已由全局拦截器提示）
    console.error('[GroupPanel] 加载小组数据失败:', e)
    visible.value = false
  }
}

async function rename() {
  let name
  try {
    const res = await ElMessageBox.prompt(
      '为你们小组取一个名字（1~20 字，全组立即生效，每人仅有一次机会）',
      '修改组名',
      {
        inputValue: group.value.name,
        inputPattern: /^.{1,20}$/,
        inputErrorMessage: '组名需为 1~20 个字符',
      }
    )
    name = (res.value || '').trim()
    if (!name) return
  } catch (e) {
    return // 用户取消
  }
  try {
    await homeworkApi.renameGroup(props.assignmentId, { name })
    ElMessage.success('组名已修改，全组可见')
    await load()
  } catch (e) {
    // 失败原因（机会已用完 409 / 未提交作业 409 / 组名非法或重名 400·409）由全局拦截器提示
  }
}

onMounted(load)

defineExpose({ reload: load })
</script>

<style scoped>
.group-panel {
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
.name-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 10px;
}
.group-name {
  font-size: 15px;
  font-weight: 600;
  color: #1f2937;
}
.muted-tip {
  font-size: 12px;
  color: #9ca3af;
}
.member-list {
  margin-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.member-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  background: #f9fafb;
  font-size: 13px;
}
/* 未提交组员整行标红（D7：展示层计 0 分，不写库） */
.member-item.is-unsubmitted {
  border-color: #fecaca;
  background: #fef2f2;
}
.member-item.is-unsubmitted .member-name {
  color: #b91c1c;
}
.member-name {
  flex: 1;
  font-weight: 500;
  color: #374151;
}
.member-score {
  min-width: 64px;
  text-align: right;
  color: #d97706;
  font-weight: 600;
}
.empty {
  font-size: 13px;
  color: #9ca3af;
  padding: 8px 0;
  margin-top: 8px;
}
</style>
