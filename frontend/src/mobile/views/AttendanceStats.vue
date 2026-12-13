<template>
  <div class="m-stats">
    <van-dropdown-menu>
      <van-dropdown-item v-model="classId" :options="classOptions" @change="onFilterChange" />
    </van-dropdown-menu>

    <van-tabs v-model:active="range" @change="onFilterChange" style="margin-top: 4px">
      <van-tab title="近 7 天" name="7" />
      <van-tab title="近 30 天" name="30" />
    </van-tabs>

    <div v-if="summary" class="m-body">
      <!-- 出勤率 -->
      <div class="m-rate-card">
        <van-circle
          :current-rate="summary.attendance_rate"
          :rate="summary.attendance_rate"
          :size="140"
          :stroke-width="60"
          color="#2563eb"
          layer-color="#eef2ff"
          :text="`${summary.attendance_rate}%`"
        />
        <div class="m-rate-label">
          <div>出勤率</div>
          <div class="m-rate-sub">
            在籍 {{ summary.student_count }} 人 · 记录 {{ summary.total }} 人次
          </div>
        </div>
      </div>

      <!-- 状态分布 -->
      <div class="m-grid">
        <div class="m-grid-item" v-for="s in statusList" :key="s.name">
          <div class="m-num" :style="{ color: s.color }">{{ summary.status_count[s.name] }}</div>
          <div class="m-label">{{ s.name }}</div>
        </div>
      </div>

      <!-- 逐日趋势 -->
      <van-cell-group inset title="逐日趋势">
        <van-cell
          v-for="t in summary.trend"
          :key="t.date"
          :title="t.date"
          :label="`出勤 ${t['出勤']} · 缺勤 ${t['缺勤']} · 请假 ${t['请假']} · 迟到 ${t['迟到']}`"
        >
          <template #value>
            <span :style="{ color: rateColor(t.rate) }">{{ t.rate }}%</span>
          </template>
        </van-cell>
        <van-cell v-if="!summary.trend.length" title="暂无考勤数据" />
      </van-cell-group>
    </div>
    <!--
      无数据时**四态**互斥且无缝隙（VUE-16 失败态 / VUE-19 加载态）：
      ①班级列表加载失败 ②统计接口加载失败 ③加载中 ④真的没数据。
      ③ 不可省：重试或首载期间 ①② 因 `loadError`/`classesError` 为假而落空、④ 因 `loading` 为真而
      落空，缺了它整屏就是纯白（慢网下点「重新加载」后只看到空白）。挂到 `<template v-else>` 上是为了
      让「有数据」与这四态在结构上就不可能同时成立，无需每支再重复 `!summary`。
    -->
    <template v-else>
      <van-empty v-if="classesError" description="班级列表加载失败">
        <van-button round type="primary" size="small" @click="reloadClasses">重新加载</van-button>
      </van-empty>
      <van-empty v-else-if="loadError" description="统计数据加载失败">
        <van-button round type="primary" size="small" @click="load">重新加载</van-button>
      </van-empty>
      <MLoading v-else-if="loading || classesLoading" />
      <van-empty v-else :description="emptyText" />
    </template>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { attendanceApi } from '../../api'
import { formatDate } from '../../utils/date'
import { useClassOptions } from '../composables/useClassOptions'
import { useLoadError } from '../composables/useLoadError'
import MLoading from '../components/MLoading.vue'

const { classId, classOptions, classesError, classesLoading, loadClasses, reloadClasses } =
  useClassOptions(load)
const range = ref('7')
const summary = ref(null)
const loading = ref(false)
/** 统计接口是否加载失败（共享实现，见 composables/useLoadError.js）：与「该班真的没有考勤数据」必须分开。 */
const { loadError, resetLoadError, setLoadError } = useLoadError()

/** 空态文案：只在「既没失败、也不在加载中」时才会被读到（失败两态由各自的分支先行拦下），
 * 因此这里只需区分「没带班 / 还没选班 / 该班没数据」三种真实业务成因。 */
const emptyText = computed(() => {
  if (!classOptions.value.length) return '你还没有带班班级'
  if (!classId.value) return '请先选择班级'
  return '暂无考勤数据'
})

const statusList = [
  { name: '出勤', color: '#16a34a' },
  { name: '缺勤', color: '#dc2626' },
  { name: '请假', color: '#f59e0b' },
  { name: '迟到', color: '#2563eb' },
]

function rangeDates() {
  const end = new Date()
  const start = new Date()
  start.setDate(start.getDate() - (Number(range.value) - 1))
  return { start_date: formatDate(start), end_date: formatDate(end) }
}

function rateColor(rate) {
  if (rate >= 95) return '#16a34a'
  if (rate >= 85) return '#f59e0b'
  return '#dc2626'
}

// 竞态守卫：班级/区间切换并发在途时，旧响应晚到不覆盖新数据
let loadSeq = 0

/**
 * 换班 / 换区间：**先清 summary 再请求**。换条件即换数据集 —— 只请求不清数据的话，「A→B 且 B 请求失败」
 * 会让下拉显示 B 班、报表还是 A 班的数字，等于把失败装成「这班就是这些数据」，比显示空态更误导老师。
 * 先清空后该场景天然落到「无数据 + loadError」的失败态。判据与 Checkin.vue 的 onClassChange 一致。
 */
function onFilterChange() {
  summary.value = null
  resetLoadError()
  load()
}

async function load() {
  // 还没选中班级（含「班级列表没拉回来」）：清掉失败标志，由 emptyText / classesError 决定展示哪一态
  if (!classId.value) {
    resetLoadError()
    return
  }
  const seq = ++loadSeq
  // 固定本次目标：await 期间 classId/range 可能已被改掉，不能用实时值写结果判定
  const targetClassId = classId.value
  loading.value = true
  resetLoadError()
  try {
    const { start_date, end_date } = rangeDates()
    const res = await attendanceApi.summary({ class_id: targetClassId, start_date, end_date })
    if (seq !== loadSeq) return
    summary.value = res
  } catch (e) {
    if (seq !== loadSeq) return
    // 只置失败标志：清屏由 onFilterChange 负责（换条件时先清），这里不清 —— 「无数据 + loadError」
    // 落到失败态，「数据在途」落到 MLoading，两者互斥。
    setLoadError()
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

onMounted(loadClasses)
</script>

<style scoped>
.m-stats {
  padding-bottom: 20px;
}
.m-body {
  padding: 16px;
}
.m-rate-card {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 20px;
  background: #fff;
  border-radius: 12px;
  padding: 20px;
  margin-bottom: 12px;
}
.m-rate-label {
  font-size: 15px;
  font-weight: 600;
}
.m-rate-sub {
  font-size: 12px;
  font-weight: 400;
  color: #6b7280;
  margin-top: 4px;
}
.m-grid {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 8px;
  margin-bottom: 12px;
}
.m-grid-item {
  background: #fff;
  border-radius: 10px;
  padding: 14px 0;
  text-align: center;
}
.m-num {
  font-size: 22px;
  font-weight: 700;
}
.m-label {
  font-size: 12px;
  color: #6b7280;
  margin-top: 4px;
}
</style>
