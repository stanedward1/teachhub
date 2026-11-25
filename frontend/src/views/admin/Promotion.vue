<template>
  <div>
    <div class="toolbar">
      <el-select
        v-if="isPlatform"
        v-model="schoolId"
        placeholder="选择学校"
        filterable
        style="width: 220px"
        @change="load"
      >
        <el-option v-for="s in schools" :key="s.id" :label="s.name" :value="s.id" />
      </el-select>
      <el-button @click="load" :loading="loading">重新预览</el-button>
      <div class="spacer"></div>
      <el-button type="primary" :disabled="!selected.length" :loading="executing" @click="openConfirm">
        执行升班（{{ selected.length }} 个班）
      </el-button>
    </div>

    <el-alert
      type="warning"
      :closable="false"
      show-icon
      title="升班是不可自动回退的操作"
      style="margin-bottom: 12px"
    >
      一年级 → 二年级 → …；最后一个年级的班级会被标记为「已毕业」（学生仍留在班里，
      历史数据不动）。请先核对下方预览，再执行。
    </el-alert>

    <el-alert
      v-if="hint.note"
      type="info"
      :closable="false"
      show-icon
      :title="hint.note"
      style="margin-bottom: 12px"
    >
      当前「年级」={{ hint.grade || '未设置' }}，「学期」={{ hint.semester || '未设置' }}
    </el-alert>

    <div class="page-card">
      <div class="preview-head">
        <span>
          年级序列：<b>{{ (data.grade_sequence || []).join(' → ') }}</b>
        </span>
        <span class="muted">
          可升 {{ data.summary?.promote || 0 }} 个班 · 毕业 {{ data.summary?.graduate || 0 }} 个班 ·
          跳过 {{ data.summary?.skip || 0 }} 个班
        </span>
      </div>

      <StateView
        :loading="loading"
        :error="error"
        :empty="!items.length"
        :columns="6"
        empty-description="该校还没有班级"
        @retry="load"
      >
        <el-table
          :data="items"
          v-loading="loading"
          style="width: 100%"
          @selection-change="onSelect"
        >
          <el-table-column type="selection" width="46" :selectable="rowSelectable" />
          <el-table-column prop="class_name" label="班级" min-width="160" />
          <el-table-column prop="class_code" label="班号" width="100" />
          <el-table-column label="当前年级" width="110">
            <template #default="{ row }">
              <span :class="{ muted: !row.grade }">{{ row.grade || '未设置' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="在读人数" width="100">
            <template #default="{ row }">{{ row.student_count }}</template>
          </el-table-column>
          <el-table-column label="本次动作" width="200">
            <template #default="{ row }">
              <el-tag v-if="row.action === 'promote'" type="success" size="small">
                {{ row.grade }} → {{ row.new_grade }}
              </el-tag>
              <el-tag v-else-if="row.action === 'graduate'" type="warning" size="small">
                毕业归档
              </el-tag>
              <el-tag v-else type="info" size="small">跳过</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="说明" min-width="220">
            <template #default="{ row }">
              <span v-if="row.reason" class="muted">{{ row.reason }}</span>
              <span v-else-if="row.action === 'graduate'" class="muted">
                该班级学生将无法再进行新的业务操作（历史数据保留）
              </span>
              <span v-else class="muted">—</span>
            </template>
          </el-table-column>
        </el-table>
      </StateView>
    </div>

    <!-- 确认弹窗：列出将要发生的变化，必须勾选确认 -->
    <el-dialog v-model="confirmDialog" title="确认执行升班" width="600px">
      <p class="confirm-tip">以下变化将立即生效：</p>
      <ul class="change-list">
        <li v-for="c in selected" :key="c.class_id">
          <b>{{ c.class_name }}</b>
          <span v-if="c.action === 'promote'">
            ：{{ c.grade }} → {{ c.new_grade }}（{{ c.student_count }} 人）
          </span>
          <span v-else>：毕业归档（{{ c.student_count }} 人）</span>
        </li>
      </ul>
      <el-checkbox v-model="confirmed">我已核对以上内容，确认执行</el-checkbox>
      <template #footer>
        <el-button @click="confirmDialog = false">取消</el-button>
        <el-button type="primary" :disabled="!confirmed" :loading="executing" @click="doExecute">
          确认执行
        </el-button>
      </template>
    </el-dialog>

    <!-- 执行结果 -->
    <el-dialog v-model="resultDialog" title="升班完成" width="600px">
      <el-alert type="success" :closable="false" show-icon :title="resultTitle" />
      <div v-if="result" class="result-body">
        <div v-if="result.promoted?.length">
          <h4>已升班</h4>
          <div v-for="p in result.promoted" :key="p.class_id" class="result-row">
            {{ p.class_name }}：{{ p.from_grade }} → {{ p.to_grade }}（{{ p.student_count }} 人）
          </div>
        </div>
        <div v-if="result.graduated?.length">
          <h4>已毕业</h4>
          <div v-for="g in result.graduated" :key="g.class_id" class="result-row">
            {{ g.class_name }}（{{ g.student_count }} 人）
          </div>
        </div>
        <div v-if="result.skipped?.length">
          <h4>已跳过</h4>
          <div v-for="s in result.skipped" :key="s.class_id" class="result-row muted">
            {{ s.class_name }}：{{ s.reason }}
          </div>
        </div>
        <el-alert
          v-if="result.settings_hint?.note"
          type="info"
          :closable="false"
          :title="result.settings_hint.note"
          style="margin-top: 12px"
        />
      </div>
      <template #footer>
        <el-button type="primary" @click="resultDialog = false">知道了</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
/**
 * 学年升班向导：预览 → 勾选 → 确认 → 执行。
 *
 * 执行请求里把预览时看到的 `grade` 一并回传（`classes: [{class_id, grade}]`），
 * 后端据此做乐观并发校验。这样「连点两次确认」不会连升两档，也不会因为
 * 「预览之后别人又改了班级」而执行出错误结果。
 */
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import StateView from '../../components/StateView.vue'
import { promotionApi, schoolApi } from '../../api'
import { isPlatformAdmin } from '../../utils/auth'

const isPlatform = isPlatformAdmin()
const schools = ref([])
const schoolId = ref(null)

const data = ref({})
const loading = ref(false)
const error = ref(false)
const selected = ref([])
const confirmDialog = ref(false)
const resultDialog = ref(false)
const confirmed = ref(false)
const executing = ref(false)
const result = ref(null)

const items = computed(() => data.value.items || [])
const hint = computed(() => data.value.settings_hint || {})
const resultTitle = computed(() => {
  const s = result.value?.summary
  if (!s) return '已完成'
  const parts = []
  if (s.promote) parts.push(`升班 ${s.promote} 个班`)
  if (s.graduate) parts.push(`毕业 ${s.graduate} 个班`)
  return parts.join('，') || '已完成'
})

onMounted(async () => {
  if (isPlatform) {
    try {
      const res = await schoolApi.list()
      schools.value = res.items || []
      if (schools.value.length) {
        schoolId.value = schools.value[0].id
      }
    } catch (e) {
      /* 拦截器已提示 */
    }
  }
  load()
})

async function load() {
  loading.value = true
  error.value = false
  selected.value = []
  try {
    const res = await promotionApi.preview(
      isPlatform ? { school_id: schoolId.value } : {}
    )
    data.value = res
  } catch (e) {
    error.value = true
    data.value = {}
  } finally {
    loading.value = false
  }
}

/** 只有 promote / graduate 可勾选；skip 行不给选（选了也没有动作） */
function rowSelectable(row) {
  return row.action !== 'skip'
}

function onSelect(rows) {
  selected.value = rows || []
}

function openConfirm() {
  if (!selected.value.length) return ElMessage.warning('请先勾选要升班的班级')
  confirmed.value = false
  confirmDialog.value = true
}

async function doExecute() {
  executing.value = true
  try {
    const payload = {
      // 带上预览时看到的年级做乐观并发校验（后端只认 class_id 与 grade）
      classes: selected.value.map((c) => ({ class_id: c.class_id, grade: c.grade })),
    }
    if (isPlatform) payload.school_id = schoolId.value
    const res = await promotionApi.execute(payload)
    confirmDialog.value = false
    result.value = res
    resultDialog.value = true
    ElMessage.success(resultTitle.value)
    await load()
  } catch (e) {
    // 409 = 班级年级已变化（双击或他人改动），提示后重新预览
    if (e?.response?.status === 409) {
      confirmDialog.value = false
      await load()
    }
  } finally {
    executing.value = false
  }
}
</script>

<style scoped>
.spacer {
  flex: 1;
}
.muted {
  color: var(--text-tertiary);
  font-size: 12px;
}
.preview-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
  font-size: 13px;
}
.confirm-tip {
  margin: 0 0 8px;
  font-size: 13px;
  color: var(--text-secondary);
}
.change-list {
  margin: 0 0 14px;
  padding-left: 20px;
  font-size: 13px;
  line-height: 1.9;
}
.result-body h4 {
  margin: 14px 0 6px;
  font-size: 13px;
  color: var(--text-secondary);
}
.result-row {
  font-size: 13px;
  line-height: 1.8;
}
</style>
