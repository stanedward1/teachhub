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
        失败态 / 加载中 / 真空态 三态互斥且无缝隙（VUE-16 + VUE-19）：搜索接口挂掉时不能落成
        「未找到学生」；无数据且在途时也不能什么都不画（重试/首载期间整屏纯白）。
      -->
      <MErrorBar v-if="loadError && items.length" text="学生列表加载失败" @retry="load" />
      <van-empty v-if="loadError && items.length === 0" description="学生列表加载失败">
        <van-button round type="primary" size="small" @click="load">重新加载</van-button>
      </van-empty>
      <MLoading v-else-if="items.length === 0 && loading" />
      <van-empty v-else-if="!loading && items.length === 0" description="未找到学生" />
    </van-pull-refresh>
  </div>
</template>

<script setup>
import { ref, onMounted, watch } from 'vue'
import { useDebouncedRef } from '../../composables/useDebouncedRef'
import { mobileApi } from '../api/mobile'
import { useLoadError } from '../composables/useLoadError'
import MErrorBar from '../components/MErrorBar.vue'
import MLoading from '../components/MLoading.vue'

const keyword = useDebouncedRef('', 300)
watch(keyword, () => load())
const items = ref([])
const loading = ref(false)
const refreshing = ref(false)
/** 学生列表是否加载失败（共享实现）：与「真的没匹配到学生」必须分开。 */
const { loadError, resetLoadError, setLoadError } = useLoadError()
// 竞态守卫：搜索/下拉刷新并发在途时，旧响应晚到不覆盖新数据
let loadSeq = 0

async function load() {
  const seq = ++loadSeq
  loading.value = true
  resetLoadError()
  try {
    const res = await mobileApi.students({ keyword: keyword.value })
    if (seq !== loadSeq) return
    items.value = res.items || []
  } catch (e) {
    if (seq !== loadSeq) return
    // 错误在页面内呈现（失败态 + 重试按钮）；不清 items —— 有数据时保留上次结果，
    // 由顶部横幅告知「这次刷新失败」。
    setLoadError()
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
