<template>
  <div>
    <div class="toolbar">
      <el-select
        v-model="classId"
        placeholder="全部班级"
        clearable
        style="width: 170px"
        @change="reload"
      >
        <el-option v-for="c in classes" :key="c.id" :label="c.name" :value="c.id" />
      </el-select>
      <el-select
        v-model="status"
        placeholder="全部状态"
        clearable
        style="width: 130px"
        @change="reload"
      >
        <el-option label="未发布" value="draft" />
        <el-option label="进行中" value="published" />
        <el-option label="已截止" value="closed" />
      </el-select>
      <el-input
        v-model="keyword"
        placeholder="搜索测验标题"
        clearable
        style="width: 200px"
        @keyup.enter="reload"
        @clear="reload"
      />
      <el-button @click="reload">查询</el-button>
      <div class="spacer"></div>
      <el-button type="primary" :disabled="!classes.length" @click="goCreate">
        新建测验
      </el-button>
    </div>

    <!-- 班级下拉拉取失败：与「真的没带班」区分开，并给重试入口。
         没有这段时会表现为「新建测验按钮永远是灰的，且不知道为什么」。 -->
    <el-alert
      v-if="classesError"
      type="error"
      show-icon
      :closable="false"
      title="班级列表加载失败"
      style="margin-bottom: 12px"
    >
      <template #default>
        可能是网络或权限问题，班级下拉为空。
        <el-button link type="primary" @click="loadClasses">重试</el-button>
      </template>
    </el-alert>

    <div class="page-card">
      <StateView
        :loading="loading"
        :error="error"
        :empty="!items.length"
        :columns="7"
        empty-description="还没有测验，点右上角「新建测验」开始组卷"
        @retry="load"
      >
        <el-table :data="items" v-loading="loading" style="width: 100%">
          <el-table-column prop="title" label="测验标题" min-width="200">
            <template #default="{ row }">
              <el-button link type="primary" @click="goDetail(row)">{{ row.title }}</el-button>
            </template>
          </el-table-column>
          <el-table-column prop="class_name" label="班级" width="150" />
          <el-table-column label="状态" width="100">
            <template #default="{ row }">
              <el-tag size="small" :type="statusTagType(row.status)">
                {{ statusText(row.status) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="题数 / 满分" width="120">
            <template #default="{ row }">
              {{ row.question_count }} 题 / {{ trimNum(row.total_score) }} 分
            </template>
          </el-table-column>
          <el-table-column label="参与" width="90">
            <template #default="{ row }">{{ row.attempt_count }} 人</template>
          </el-table-column>
          <el-table-column label="限时" width="90">
            <template #default="{ row }">
              {{ row.duration_minutes ? row.duration_minutes + ' 分钟' : '不限时' }}
            </template>
          </el-table-column>
          <el-table-column prop="created_at" label="创建时间" width="170" />
          <el-table-column label="操作" width="260" fixed="right">
            <template #default="{ row }">
              <el-button
                v-if="row.status === 'draft'"
                link
                type="primary"
                @click="$router.push(`/admin/quizzes/${row.id}/edit`)"
                >组卷</el-button
              >
              <el-button v-else link type="primary" @click="goDetail(row)">作答情况</el-button>
              <el-button
                v-if="row.status === 'draft'"
                link
                type="success"
                @click="publish(row)"
                >发布</el-button
              >
              <el-button
                v-else-if="row.status === 'published'"
                link
                type="warning"
                @click="closeQuiz(row)"
                >截止</el-button
              >
              <el-button link type="danger" @click="removeQuiz(row)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </StateView>
      <PaginationBar
        v-model:page="page"
        v-model:page-size="pageSize"
        :total="total"
        @change="load"
      />
    </div>
  </div>
</template>

<script setup>
/**
 * 在线测验列表（教师端）。
 *
 * 与「试卷管理」页的区别：那张表只是 doc/pdf 文件归档，本页是结构化测验
 * （题目、作答、判分、统计）。两处共用「单元测验」这类词，但数据完全不同。
 */
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import PaginationBar from '../../components/PaginationBar.vue'
import StateView from '../../components/StateView.vue'
import { useCrudList } from '../../composables/useCrudList'
import { quizApi, studentApi } from '../../api'

const router = useRouter()
const classes = ref([])
const classId = ref(null)
const status = ref('')
const keyword = ref('')

const {
  items,
  page,
  pageSize,
  total,
  loading,
  error,
  load,
  reload,
  remove,
} = useCrudList(quizApi.list, {
  buildParams: () => ({
    class_id: classId.value || undefined,
    status: status.value || undefined,
    keyword: keyword.value || undefined,
  }),
  removeApi: quizApi.remove,
  removeTip: (row) => `确定删除测验「${row.title}」吗？题目会一并删除，且不可恢复。`,
})

const classesError = ref(false)

onMounted(async () => {
  await loadClasses()
  load()
})

async function loadClasses() {
  classesError.value = false
  try {
    const res = await studentApi.classrooms({ graduated: 'false' })
    classes.value = res.items || []
  } catch (e) {
    // 全局拦截器已提示；这里单独标状态，避免「没带班」与「请求失败」看起来一样
    classesError.value = true
    classes.value = []
  }
}

function goCreate() {
  if (!classes.value.length) return ElMessage.warning('你还没有可用的班级')
  router.push('/admin/quizzes/new')
}

function goDetail(row) {
  router.push(`/admin/quizzes/${row.id}/attempts`)
}

function statusText(s) {
  return { draft: '未发布', published: '进行中', closed: '已截止' }[s] || s
}

function statusTagType(s) {
  return { draft: 'info', published: 'success', closed: 'warning' }[s] || 'info'
}

// 满分是 Float：40.0 显示成「40」，39.5 保持「39.5」
function trimNum(v) {
  const n = Number(v || 0)
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}

async function publish(row) {
  if (!row.question_count) return ElMessage.warning('这张卷还没有题目，不能发布')
  try {
    await ElMessageBox.confirm(
      `发布后学生即可在「在线测验」里作答，且**不能再修改题目**。确定发布「${row.title}」吗？`,
      '发布测验',
      { type: 'warning', confirmButtonText: '发布' }
    )
  } catch (e) {
    return
  }
  try {
    await quizApi.publish(row.id)
    ElMessage.success('已发布')
    load()
  } catch (e) {
    /* 错误提示由全局拦截器统一处理 */
  }
}

async function closeQuiz(row) {
  try {
    await ElMessageBox.confirm(
      '截止后学生不能再开始作答；已经在作答的学生仍可交卷。确定截止吗？',
      '截止测验',
      { type: 'warning', confirmButtonText: '截止' }
    )
  } catch (e) {
    return
  }
  try {
    await quizApi.close(row.id)
    ElMessage.success('已截止')
    load()
  } catch (e) {
    /* 同上 */
  }
}

async function removeQuiz(row) {
  // useCrudList.remove 已含确认框与失败处理，但「已有作答」会被后端 409 拦下，
  // 那种情况的文案由全局拦截器展示，这里只负责成功后刷新
  await remove(row)
}
</script>
