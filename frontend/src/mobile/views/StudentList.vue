<template>
  <div class="m-students">
    <van-search v-model="keyword" placeholder="搜索姓名 / 学号" @search="load" @clear="load" />
    <van-pull-refresh v-model="refreshing" @refresh="load">
      <van-cell-group inset>
        <van-cell
          v-for="s in items"
          :key="s.id"
          :title="s.name"
          :label="`${s.student_no} · ${s.class_name || '未分班'}`"
          is-link
          @click="$router.push(`/m/students/${s.id}`)"
        >
          <template #icon>
            <div class="m-stu-avatar">{{ s.name?.[0] }}</div>
          </template>
          <template #value>
            <van-tag :type="s.student_type === 'day' ? 'primary' : 'warning'" plain size="small">
              {{ s.student_type === 'day' ? '通学生' : '寄宿生' }}
            </van-tag>
          </template>
        </van-cell>
      </van-cell-group>
      <!--
        失败态与空态必须互斥（VUE-16）：搜索/列表接口挂掉时不能落成「未找到学生」，否则老师会以为
        这个关键词真的没有匹配。已有数据时不清屏，只在顶部给横幅 + 重试。
      -->
      <div v-if="loadError && items.length" class="m-error-bar">
        <van-icon name="warning-o" size="16" />
        <span class="m-error-text">学生列表加载失败</span>
        <van-button size="mini" type="primary" plain @click="load">重试</van-button>
      </div>
      <van-empty v-if="loadError && items.length === 0" description="学生列表加载失败">
        <van-button round type="primary" size="small" @click="load">重新加载</van-button>
      </van-empty>
      <van-empty v-else-if="!loading && items.length === 0" description="未找到学生" />
    </van-pull-refresh>
  </div>
</template>

<script setup>
import { ref, onMounted, watch } from 'vue'
import { useDebouncedRef } from '../../composables/useDebouncedRef'
import { mobileApi } from '../api/mobile'

const keyword = useDebouncedRef('', 300)
watch(keyword, () => load())
const items = ref([])
const loading = ref(false)
const refreshing = ref(false)
/** 学生列表是否加载失败：与「真的没匹配到学生」必须分开 —— 失败后若不留标志，页面只能落到
 * 「未找到学生」，等于把网络故障说成了业务事实，且没有重试入口。 */
const loadError = ref(false)
// 竞态守卫：搜索/下拉刷新并发在途时，旧响应晚到不覆盖新数据
let loadSeq = 0

async function load() {
  const seq = ++loadSeq
  loading.value = true
  loadError.value = false
  try {
    const res = await mobileApi.students({ keyword: keyword.value })
    if (seq !== loadSeq) return
    items.value = res.items || []
  } catch (e) {
    if (seq !== loadSeq) return
    // 错误在页面内呈现（失败态 + 重试按钮）；不清 items —— 有数据时保留上次结果，
    // 由模板顶部的横幅告知「这次刷新失败」。
    loadError.value = true
  } finally {
    if (seq === loadSeq) {
      loading.value = false
      refreshing.value = false
    }
  }
}

onMounted(load)
</script>

<style scoped>
.m-students {
  padding-bottom: 12px;
}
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
.m-stu-avatar {
  width: 40px;
  height: 40px;
  line-height: 40px;
  text-align: center;
  border-radius: 50%;
  background: linear-gradient(135deg, #2563eb, #4f46e5);
  color: #fff;
  font-weight: 600;
  margin-right: 12px;
}
</style>
