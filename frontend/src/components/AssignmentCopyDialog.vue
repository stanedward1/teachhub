<template>
  <el-dialog
    :model-value="modelValue"
    title="复制任务到其他班级"
    width="420px"
    @update:model-value="(v) => emit('update:modelValue', v)"
    @open="load"
  >
    <el-alert
      v-if="source"
      type="info"
      :closable="false"
      show-icon
      style="margin-bottom: 12px"
    >
      在其他班级生成一份与「{{ source.title }}」相同的任务。<b>原班任务保留不动</b>
      （提交、互评、分组均不受影响）；新任务的提交记录从零开始，附件沿用原文件，
      分组按新班重新随机生成，组名统一使用默认的「第 1 组」「第 2 组」。
    </el-alert>
    <el-select
      v-model="copyTarget"
      placeholder="选择目标班级（仅显示你任教的班级）"
      style="width: 100%"
    >
      <el-option
        v-for="c in copyableClasses"
        :key="c.id"
        :label="c.name"
        :value="c.id"
      />
    </el-select>
    <!-- 截止时间可覆盖：源任务已过期时默认置空，避免新班一发布即过期 -->
    <el-date-picker
      v-model="copyDeadline"
      type="datetime"
      placeholder="新任务截止时间（可清空表示不限）"
      value-format="YYYY-MM-DD HH:mm"
      style="width: 100%; margin-top: 12px"
    />
    <el-alert
      v-if="copyTargetsFailed"
      type="error"
      :closable="false"
      show-icon
      style="margin-top: 12px"
    >
      目标班级列表加载失败，请关闭弹窗后重试。
    </el-alert>
    <el-alert
      v-else-if="source && !copyTargetsLoading && copyableClasses.length === 0"
      type="warning"
      :closable="false"
      show-icon
      style="margin-top: 12px"
    >
      没有可复制的班级：你任教的其他班级都已存在相同标题和内容的任务（或仅剩当前班级）。
    </el-alert>
    <template #footer>
      <el-button @click="emit('update:modelValue', false)">取消</el-button>
      <el-button
        type="primary"
        :loading="copying"
        :disabled="!copyTarget"
        @click="doCopy"
        >确认复制</el-button
      >
    </template>
  </el-dialog>
</template>

<script setup>
import { ref, computed } from 'vue'
import { ElMessage } from 'element-plus'
import { homeworkApi } from '../api'

/**
 * 复制任务弹窗（自 Assignments.vue 拆出的独立组件 —— 架构审查候选 5）：
 * 原班任务保留不动，在自己任教的其他班生成内容相同的新任务（2026-12-02 口径）。
 * 职责闭环：候选班查询 → 按 has_duplicate 过滤 → 全滤光 warning → 提交与 409 处理。
 *
 * 🔴 查重口径唯一真源在后端 ``homework_service.copy_assignment``
 * （同班 + 同标题 + 同内容、不限创建者 ⇒ 409）。本组件的候选班过滤只消费
 * copy-targets 端点下发的 ``has_duplicate`` 标记，**不复刻判据** —— 口径一改
 * 前端自动跟随；后端 409 作为双保险兜底（由全局拦截器提示）。
 */
const props = defineProps({
  modelValue: { type: Boolean, default: false },
  // 源任务行（Assignments.vue 列表行；含 id / title / deadline）
  source: { type: Object, default: null },
})
const emit = defineEmits(['update:modelValue', 'copied'])

const copyTarget = ref(null)
const copying = ref(false)
// 新任务截止时间（可覆盖源任务；源任务已过期时默认置空，避免新班一发布即过期）
const copyDeadline = ref(null)
// 候选班级与 has_duplicate 标记由后端 copy-targets 端点给出（口径真源在后端 copy_assignment）
const copyTargets = ref([])
const copyTargetsLoading = ref(false)
const copyTargetsFailed = ref(false)

// 过滤掉已存在相同任务的班级（学生不必做两遍）
const copyableClasses = computed(() => copyTargets.value.filter((c) => !c.has_duplicate))

async function load() {
  const row = props.source
  if (!row) return
  copyTarget.value = null
  copyTargets.value = []
  copyTargetsFailed.value = false
  // 截止时间预填：源任务未过期 → 原样带出；已过期 → 置空由教师重填
  const srcDeadline = row.deadline ? String(row.deadline) : ''
  const expired = srcDeadline && new Date(srcDeadline.replace(' ', 'T')) < new Date()
  copyDeadline.value = expired ? null : srcDeadline
  copyTargetsLoading.value = true
  try {
    const res = await homeworkApi.copyTargets(row.id)
    copyTargets.value = res.items || []
  } catch (e) {
    copyTargetsFailed.value = true // 失败装成「无可复制班」会误导，单列错误态给重试入口
  } finally {
    copyTargetsLoading.value = false
  }
}

async function doCopy() {
  if (!copyTarget.value) return
  copying.value = true
  try {
    await homeworkApi.copyAssignment(props.source.id, {
      target_class_id: copyTarget.value,
      deadline: copyDeadline.value, // null=不限（显式覆盖）；不传则后端继承源任务
    })
    ElMessage.success('任务已复制到目标班级，原班任务保留不动')
    emit('update:modelValue', false)
    emit('copied')
  } catch (e) {
    // 400（相同班级/班级不存在/截止时间非法）/403（非任教班级）/409（重复复制）由全局拦截器提示
  } finally {
    copying.value = false
  }
}
</script>
