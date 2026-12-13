<template>
  <div class="m-leaves">
    <van-tabs v-model:active="statusTab" @change="load">
      <van-tab title="待销假" name="登记" />
      <van-tab title="已销假" name="已销假" />
      <van-tab title="全部" name="" />
    </van-tabs>

    <van-pull-refresh v-model="refreshing" @refresh="load">
      <van-cell-group inset style="margin-top: 12px">
        <van-cell
          v-for="l in items"
          :key="l.id"
          :title="l.student_name"
          :label="`${l.reason || '未填写'} · ${l.start_date || ''} ~ ${l.end_date || ''}`"
        >
          <template #value>
            <!--
              销假按钮：`:loading` 只做视觉，**连点仍会触发两次** ⇒ approve() 里另有在途守卫
              （照 Assignments.vue 的 aiGradingId 样板：`:loading` + 在途变量）。按行比对 id，
              只有正在销假的那一行转圈。
            -->
            <van-button
              v-if="l.status !== '已销假'"
              size="small"
              type="primary"
              plain
              :loading="approvingId === l.id"
              @click.stop="approve(l)"
            >
              销假
            </van-button>
            <van-tag v-else type="success" size="small">已销假</van-tag>
          </template>
        </van-cell>
      </van-cell-group>
      <!--
        失败态 / 加载中 / 真空态 三态互斥且无缝隙（VUE-16 + VUE-19）：
        「已有数据 → 顶部横幅」「无数据且失败 → 整屏失败态」「无数据且在途 → 加载中」「无数据且成功 → 空态」。
        少了「加载中」这一支，重试/首载期间前两者都因条件为假而落空 ⇒ 整屏纯白。
      -->
      <MErrorBar v-if="loadError && items.length" text="请假记录加载失败" @retry="load" />
      <van-empty v-if="loadError && items.length === 0" description="请假记录加载失败">
        <van-button round type="primary" size="small" @click="load">重新加载</van-button>
      </van-empty>
      <MLoading v-else-if="items.length === 0 && loading" />
      <van-empty v-else-if="!loading && items.length === 0" description="暂无请假记录" />
    </van-pull-refresh>

    <!-- 浮动新增按钮 -->
    <div class="m-fab" @click="openCreate">
      <van-icon name="plus" size="22" />
    </div>

    <!-- 新增请假弹窗 -->
    <van-popup v-model:show="showCreate" position="bottom" round :style="{ height: '88%' }">
      <div class="m-create">
        <van-nav-bar title="新增请假" left-arrow @click-left="showCreate = false" />
        <van-cell-group inset>
          <van-field
            :model-value="form.student_name"
            readonly
            is-link
            label="学生"
            placeholder="选择学生"
            @click="showStudentPicker = true"
          />
          <van-field v-model="form.reason" label="事由" placeholder="如：感冒发烧" />
          <van-field
            :model-value="dateRangeText"
            readonly
            is-link
            label="请假时间"
            placeholder="选择开始和结束日期"
            @click="showCalendar = true"
          />
        </van-cell-group>
        <div style="margin: 16px">
          <van-button round block type="primary" :loading="saving" @click="submit">提交</van-button>
        </div>
      </div>
    </van-popup>

    <!-- 学生选择弹窗 -->
    <van-popup v-model:show="showStudentPicker" position="bottom" :style="{ height: '80%' }">
      <div class="m-picker">
        <van-search v-model="pickKeyword" placeholder="搜索学生" @search="loadPicker" />
        <van-cell
          v-for="s in pickList"
          :key="s.id"
          :title="s.name"
          :label="`${s.student_no} · ${s.class_name || ''}`"
          @click="chooseStudent(s)"
        />
        <van-empty v-if="!pickList.length" description="未找到学生" />
      </div>
    </van-popup>

    <!-- 日期范围选择 -->
    <van-calendar v-model:show="showCalendar" type="range" @confirm="onDateConfirm" />
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { showConfirmDialog, showSuccessToast, showToast } from '../vant-fn'
import { leaveApi } from '../../api'
import { mobileApi } from '../api/mobile'
import { formatDate } from '../../utils/date'
import { useLoadError } from '../composables/useLoadError'
import MErrorBar from '../components/MErrorBar.vue'
import MLoading from '../components/MLoading.vue'

const statusTab = ref('登记')
const items = ref([])
const loading = ref(false)
const refreshing = ref(false)
/** 请假记录是否加载失败（共享实现）：与「真的没有请假记录」必须分开。 */
const { loadError, resetLoadError, setLoadError } = useLoadError()
/** 正在销假的记录 id：null 表示无在途请求。Vant 的 `:loading` 只是视觉，连点仍会二次触发。 */
const approvingId = ref(null)

// 新增请假
const showCreate = ref(false)
const saving = ref(false)
const form = reactive({
  student_id: null,
  student_name: '',
  reason: '',
  start_date: '',
  end_date: '',
})
const showStudentPicker = ref(false)
const pickKeyword = ref('')
const pickList = ref([])
const showCalendar = ref(false)

const dateRangeText = computed(() => {
  if (form.start_date && form.end_date) return `${form.start_date} ~ ${form.end_date}`
  return ''
})

// 竞态守卫：状态 tab/下拉刷新并发在途时，旧响应晚到不覆盖新数据
let loadSeq = 0

async function load() {
  const seq = ++loadSeq
  loading.value = true
  resetLoadError()
  try {
    const res = await leaveApi.list({ status: statusTab.value, page_size: 100 })
    if (seq !== loadSeq) return
    items.value = res.items || []
  } catch (e) {
    if (seq !== loadSeq) return
    // 刻意**不弹 toast**：错误在页面内呈现（失败态 + 重试按钮）。也不清 items —— 有数据时保留上次结果，
    // 由顶部横幅告知「这次刷新失败」，避免一次网络抖动把已看到的记录整屏抹掉。
    setLoadError()
  } finally {
    if (seq === loadSeq) {
      loading.value = false
      refreshing.value = false
    }
  }
}

/**
 * 销假：**必须防重入**。`showConfirmDialog` 是异步的、`leaveApi.update` 也是，连点两次会走两遍
 * 「确认 → PATCH → 成功 toast + 刷新」，于是同一条记录被重复 PATCH、连弹两次「已销假」。
 *
 * 守卫刻意放在**确认框之前**：连点时第二次点击要尽早被挡住，否则会叠出两个确认框
 * （模态框渲染出来之前的那一小段窗口足够双击）。因此 `finally` 必须复位 —— 取消/异常都要解锁，
 * 否则一次取消就把整页的销假按钮永久锁死。`removing`（Assignments 的删除）是同一范式。
 */
async function approve(l) {
  if (approvingId.value !== null) return // 已有一行在销假（含确认框在等用户点）：忽略本次触发
  approvingId.value = l.id
  try {
    try {
      await showConfirmDialog({
        title: '销假确认',
        message: `确认为「${l.student_name}」办理销假？`,
      })
    } catch {
      return // 用户取消：静默返回，不弹任何提示（finally 仍会复位）
    }
    await leaveApi.update(l.id, { status: '已销假' })
    showSuccessToast('已销假')
    load()
  } catch (e) {
    // 已由全局拦截器提示（request.js 在 /m* 路由走 showToast），不重复弹窗
  } finally {
    approvingId.value = null
  }
}

function openCreate() {
  Object.assign(form, {
    student_id: null,
    student_name: '',
    reason: '',
    start_date: '',
    end_date: '',
  })
  showCreate.value = true
}

async function loadPicker() {
  try {
    const res = await mobileApi.students({ keyword: pickKeyword.value })
    pickList.value = res.items || []
  } catch (e) {
    // 已由全局拦截器提示（request.js 在 /m* 路由走 showToast），不重复弹窗
  }
}

function chooseStudent(s) {
  form.student_id = s.id
  form.student_name = s.name
  showStudentPicker.value = false
}

function onDateConfirm(dates) {
  if (dates && dates.length >= 2) {
    form.start_date = formatDate(dates[0])
    form.end_date = formatDate(dates[1])
  }
  showCalendar.value = false
}

async function submit() {
  if (!form.student_id) return showToast('请选择学生')
  if (!form.reason.trim()) return showToast('请填写事由')
  if (!form.start_date || !form.end_date) return showToast('请选择请假时间')
  saving.value = true
  try {
    await leaveApi.create({
      student_id: form.student_id,
      reason: form.reason.trim(),
      start_date: form.start_date,
      end_date: form.end_date,
    })
    showSuccessToast('新增成功')
    showCreate.value = false
    load()
  } catch (e) {
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<style scoped>
.m-leaves {
  padding-bottom: 70px;
}
.m-fab {
  position: fixed;
  right: 20px;
  bottom: 80px;
  width: 52px;
  height: 52px;
  border-radius: 50%;
  background: #2563eb;
  color: #fff;
  display: flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 4px 12px rgba(37, 99, 235, 0.4);
  z-index: 10;
}
.m-picker {
  padding-bottom: 16px;
}
</style>
