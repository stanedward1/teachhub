<template>
  <div>
    <div class="toolbar">
      <el-button @click="load" :loading="loading">刷新</el-button>
      <div class="spacer"></div>
      <el-upload
        :show-file-list="false"
        :auto-upload="false"
        accept=".sql"
        :on-change="onUploadChange"
      >
        <el-button :loading="uploading">上传备份文件</el-button>
      </el-upload>
      <el-button type="primary" :loading="backingUp" @click="doBackup">立即备份</el-button>
    </div>

    <el-alert
      v-if="env.supported === false"
      type="error"
      show-icon
      :closable="false"
      title="当前环境不支持在线备份"
      style="margin-bottom: 12px"
    >
      {{ env.reason }}
    </el-alert>

    <el-alert
      v-else
      type="info"
      :closable="false"
      show-icon
      :title="`备份目录：${env.dir} · 保留最近 ${env.keep} 份`"
      style="margin-bottom: 12px"
    >
      备份是**整库快照**（含所有学校的数据），因此只有平台管理员可以操作。
      恢复会先自动备份当前库，然后覆盖数据库 —— 恢复前的数据可通过那份自动备份找回。
    </el-alert>

    <div class="page-card">
      <StateView
        :loading="loading"
        :error="error"
        :empty="!items.length"
        :columns="5"
        empty-description="还没有备份，点右上角「立即备份」创建一个"
        @retry="load"
      >
        <el-table :data="items" v-loading="loading" style="width: 100%">
          <el-table-column prop="name" label="备份文件" min-width="320" />
          <el-table-column label="大小" width="110">
            <template #default="{ row }">{{ row.size_text }}</template>
          </el-table-column>
          <el-table-column prop="created_at" label="创建时间" width="180" />
          <el-table-column label="操作" width="240" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" @click="download(row)">下载</el-button>
              <el-button link type="warning" @click="openRestore(row)">恢复</el-button>
              <el-button link type="danger" @click="remove(row)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </StateView>
    </div>

    <!-- 恢复：必须手输「恢复」二字 -->
    <el-dialog v-model="restoreDialog" title="恢复数据库" width="560px" @closed="resetRestore">
      <el-alert
        type="error"
        show-icon
        :closable="false"
        title="此操作会用备份覆盖整个数据库，且无法撤销"
        style="margin-bottom: 14px"
      >
        恢复前系统会自动备份当前数据；如果恢复错了，可以用那份自动备份再恢复回来。
        恢复过程中所有在线用户会被断开，请在下班时间操作。
      </el-alert>
      <p class="restore-file">
        将恢复：<b>{{ restoring?.name }}</b>
        <span class="muted">（{{ restoring?.size_text }}，{{ restoring?.created_at }}）</span>
      </p>
      <el-input v-model="confirmText" :placeholder="`请输入「${token}」以确认`" />
      <template #footer>
        <el-button @click="restoreDialog = false">取消</el-button>
        <el-button
          type="danger"
          :disabled="confirmText.trim() !== token"
          :loading="restoringNow"
          @click="doRestore"
        >
          确认恢复
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
/**
 * 数据库备份 / 恢复（仅平台超管）。
 *
 * 恢复的二次确认是「手输汉字」而不是勾选框：这是不可回滚的破坏性操作，
 * 一个能一键勾选的 checkbox 挡不住误触。后端同样校验这个字符串。
 */
import { onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import StateView from '../../components/StateView.vue'
import { backupApi } from '../../api'
import { downloadExcel } from '../../composables/useDownload'

const items = ref([])
const env = ref({})
const token = ref('恢复')
const loading = ref(true)
const error = ref(false)
const backingUp = ref(false)
const uploading = ref(false)

const restoreDialog = ref(false)
const restoring = ref(null)
const restoringNow = ref(false)
const confirmText = ref('')

onMounted(load)

async function load() {
  loading.value = true
  error.value = false
  try {
    const res = await backupApi.list()
    items.value = res.items || []
    env.value = res.environment || {}
    if (env.value.restore_confirm_token) token.value = env.value.restore_confirm_token
  } catch (e) {
    error.value = true
  } finally {
    loading.value = false
  }
}

async function doBackup() {
  backingUp.value = true
  try {
    const item = await backupApi.create({ note: '手动备份' })
    ElMessage.success(`备份完成：${item.name}（${item.size_text}）`)
    if (item.pruned?.length) {
      ElMessage.info(`已清理 ${item.pruned.length} 份旧备份（保留最近 ${env.value.keep} 份）`)
    }
    await load()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    backingUp.value = false
  }
}

async function onUploadChange(file) {
  const raw = file?.raw
  if (!raw) return
  if (!raw.name.toLowerCase().endsWith('.sql')) {
    return ElMessage.warning('只接受 .sql 备份文件')
  }
  const fd = new FormData()
  fd.append('file', raw)
  uploading.value = true
  try {
    const item = await backupApi.upload(fd)
    ElMessage.success(`已上传：${item.name}，可在列表中恢复`)
    await load()
  } catch (e) {
    /* 拦截器已提示（413 超限 / 400 格式） */
  } finally {
    uploading.value = false
  }
}

async function download(row) {
  try {
    const blob = await backupApi.download(row.name)
    downloadExcel(blob, row.name)
  } catch (e) {
    ElMessage.error('下载失败')
  }
}

function openRestore(row) {
  restoring.value = row
  confirmText.value = ''
  restoreDialog.value = true
}

function resetRestore() {
  restoring.value = null
  confirmText.value = ''
}

async function doRestore() {
  if (!restoring.value) return
  restoringNow.value = true
  try {
    const res = await backupApi.restore(restoring.value.name, confirmText.value.trim())
    restoreDialog.value = false
    ElMessage.success(res.message || '恢复完成')
    // 恢复后当前登录态可能失效（用户表被覆盖），刷新让前端重新拉取
    await load()
  } catch (e) {
    // 409 = 数据库正被占用；400 = 文件有问题或 confirm 不对；detail 里带自动备份名
    const detail = e?.response?.data?.detail
    if (detail) ElMessage.error(detail)
  } finally {
    restoringNow.value = false
  }
}

async function remove(row) {
  try {
    await ElMessageBox.confirm(
      `确定删除备份「${row.name}」吗？删除后无法找回。`,
      '删除备份',
      { type: 'warning', confirmButtonText: '删除' }
    )
  } catch (e) {
    return
  }
  try {
    await backupApi.remove(row.name)
    ElMessage.success('已删除')
    await load()
  } catch (e) {
    /* 拦截器已提示 */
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
.restore-file {
  font-size: 13px;
  margin: 0 0 10px;
}
</style>
