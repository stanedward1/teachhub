<!--
  移动端「已有旧数据、本次刷新失败」的黄色横幅（SMP-93 收敛）。

  收敛来源：LeaveList.vue 与 StudentList.vue 各自复制了一份模板 + 样式（像素完全一致），
  第三处再复制就会失控。抽成组件时**样式逐字搬过来**（margin/padding/圆角/颜色/font-size 不变），
  保证可见行为零变化。

  语义边界 —— **只在「列表里还有数据」时用**：一条数据都没有时，失败态必须走 `van-empty`
  （占满屏、文案明确、按钮更大），两种形态不可互换；否则「失败」与「空」又混到一起（VUE-16）。
-->
<template>
  <div class="m-error-bar">
    <van-icon name="warning-o" size="16" />
    <span class="m-error-text">{{ text }}</span>
    <van-button size="mini" type="primary" plain @click="emit('retry')">重试</van-button>
  </div>
</template>

<script setup>
/**
 * @property {string} text 失败说明（如「请假记录加载失败」），各页只传文案，不传结构。
 * @event retry 点「重试」触发；调用方传自己的 `load`（复用既有函数，不新写请求）。
 */
defineProps({
  text: { type: String, required: true },
})

const emit = defineEmits(['retry'])
</script>

<style scoped>
.m-error-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 8px 16px 0;
  padding: 8px 12px;
  border-radius: 8px;
  background: #fff7e6;
  color: #d46b08;
  font-size: 13px;
}
.m-error-text {
  flex: 1;
}
</style>
