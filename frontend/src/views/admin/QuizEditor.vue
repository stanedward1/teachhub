<template>
  <div>
    <div class="toolbar">
      <el-button link @click="$router.push('/admin/quizzes')">← 返回列表</el-button>
      <div class="spacer"></div>
      <el-tag v-if="isEdit && form.status !== 'draft'" type="warning" size="small">
        已发布，题目不可修改
      </el-tag>
      <el-button v-if="isEdit" @click="preview">预览</el-button>
      <el-button type="primary" :loading="saving" @click="save">保存</el-button>
    </div>

    <div class="page-card">
      <h3 class="card-title">基本信息</h3>
      <el-form label-width="96px">
        <el-form-item label="测验标题" required>
          <el-input v-model="form.title" placeholder="如：第一章 认识计算机 单元测验" />
        </el-form-item>
        <el-form-item label="班级" required>
          <el-select
            v-model="form.class_id"
            filterable
            placeholder="选择班级"
            style="width: 280px"
            :disabled="isEdit"
          >
            <el-option v-for="c in classes" :key="c.id" :label="c.name" :value="c.id" />
          </el-select>
          <span v-if="isEdit" class="hint">班级创建后不可变更（成绩与统计都按班级归集）</span>
        </el-form-item>
        <el-form-item label="科目">
          <el-input v-model="form.subject" placeholder="如：计算机应用基础" style="width: 280px" />
        </el-form-item>
        <el-form-item label="说明">
          <el-input
            v-model="form.description"
            type="textarea"
            :rows="2"
            placeholder="考试范围、注意事项等（学生作答前可见）"
          />
        </el-form-item>
        <el-form-item label="限时">
          <el-input-number v-model="form.duration_minutes" :min="1" :max="600" />
          <span class="hint">分钟；留空表示不限时（限时由前端倒计时，超时仍可交卷）</span>
        </el-form-item>
        <el-form-item label="及格分">
          <el-input-number v-model="form.pass_score" :min="0" :max="1000" :precision="1" />
          <span class="hint">留空则不统计及格率；不能高于满分 {{ totalScore }}</span>
        </el-form-item>
        <el-form-item label="开放时间">
          <el-date-picker
            v-model="form.start_at"
            type="datetime"
            placeholder="开始（留空=立即）"
            style="width: 200px"
          />
          <span style="margin: 0 8px">—</span>
          <el-date-picker
            v-model="form.end_at"
            type="datetime"
            placeholder="结束（留空=不截止）"
            style="width: 200px"
          />
        </el-form-item>
        <el-form-item label="选项">
          <el-checkbox v-model="form.shuffle_questions">题目乱序</el-checkbox>
          <el-checkbox v-model="form.show_result">交卷后立即显示成绩与答案</el-checkbox>
        </el-form-item>
      </el-form>
    </div>

    <div class="page-card">
      <div class="toolbar" style="margin-bottom: 12px">
        <h3 class="card-title" style="margin: 0">
          题目（共 {{ questions.length }} 题，满分 {{ totalScore }} 分）
        </h3>
        <div class="spacer"></div>
        <el-dropdown v-if="!locked" @command="addQuestion">
          <el-button type="primary" plain>
            添加题目<el-icon class="el-icon--right"><ArrowDown /></el-icon>
          </el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item command="single">单选题</el-dropdown-item>
              <el-dropdown-item command="multiple">多选题</el-dropdown-item>
              <el-dropdown-item command="judge">判断题</el-dropdown-item>
              <el-dropdown-item command="fill">填空题</el-dropdown-item>
              <el-dropdown-item command="short">简答题</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </div>

      <el-empty v-if="!questions.length" description="还没有题目，点右上角「添加题目」" />

      <div v-for="(q, qi) in questions" :key="qi" class="q-card">
        <div class="q-head">
          <span class="q-no">{{ qi + 1 }}</span>
          <el-select
            v-model="q.qtype"
            style="width: 110px"
            :disabled="locked"
            @change="onTypeChange(q)"
          >
            <el-option label="单选题" value="single" />
            <el-option label="多选题" value="multiple" />
            <el-option label="判断题" value="judge" />
            <el-option label="填空题" value="fill" />
            <el-option label="简答题" value="short" />
          </el-select>
          <span class="hint">分值</span>
          <el-input-number
            v-model="q.score"
            :min="0"
            :max="100"
            :precision="1"
            size="small"
            style="width: 110px"
            :disabled="locked"
          />
          <div class="spacer"></div>
          <el-button
            v-if="!locked"
            link
            type="danger"
            :disabled="questions.length <= 1"
            @click="questions.splice(qi, 1)"
            >删除本题</el-button
          >
        </div>

        <el-input
          v-model="q.content"
          type="textarea"
          :rows="2"
          placeholder="题干"
          :disabled="locked"
          style="margin-bottom: 10px"
        />

        <!-- 选择题：选项可增删；答案用单选/多选组点选，避免手打字母出错 -->
        <div v-if="q.qtype === 'single' || q.qtype === 'multiple'" class="options">
          <div v-for="(opt, oi) in q.options" :key="oi" class="opt-row">
            <span class="opt-key">{{ opt.key }}</span>
            <el-input
              v-model="opt.text"
              placeholder="选项内容"
              :disabled="locked"
              style="max-width: 420px"
            />
            <el-button
              v-if="!locked"
              link
              type="danger"
              :disabled="q.options.length <= 2"
              @click="removeOption(q, oi)"
              >删除</el-button
            >
          </div>
          <el-button v-if="!locked" link type="primary" @click="addOption(q)">+ 添加选项</el-button>
          <div class="answer-row">
            <span class="hint">标准答案</span>
            <el-radio-group v-if="q.qtype === 'single'" v-model="q.answer" :disabled="locked">
              <el-radio v-for="opt in q.options" :key="opt.key" :value="opt.key">
                {{ opt.key }}
              </el-radio>
            </el-radio-group>
            <el-checkbox-group v-else v-model="q.answerList" :disabled="locked">
              <el-checkbox v-for="opt in q.options" :key="opt.key" :value="opt.key">
                {{ opt.key }}
              </el-checkbox>
            </el-checkbox-group>
          </div>
        </div>

        <!-- 判断题：后端固定 A=正确 / B=错误 -->
        <div v-else-if="q.qtype === 'judge'" class="answer-row">
          <span class="hint">标准答案</span>
          <el-radio-group v-model="q.answer" :disabled="locked">
            <el-radio value="A">正确</el-radio>
            <el-radio value="B">错误</el-radio>
          </el-radio-group>
        </div>

        <!-- 填空题：多解用 || 分隔 -->
        <div v-else-if="q.qtype === 'fill'" class="answer-row">
          <span class="hint">标准答案</span>
          <el-input
            v-model="q.answer"
            placeholder="多个可接受答案用 || 分隔，如：网际协议||互联网协议"
            :disabled="locked"
            style="max-width: 520px"
          />
          <div class="hint" style="width: 100%">
            判分时忽略空格与大小写，多个答案命中任意一个即算对
          </div>
        </div>

        <!-- 简答题：参考答案，需教师人工判分 -->
        <div v-else class="answer-row">
          <span class="hint">参考答案</span>
          <el-input
            v-model="q.answer"
            type="textarea"
            :rows="2"
            placeholder="仅供教师判分时参考，不做自动比对；留空也可以"
            :disabled="locked"
          />
          <div class="hint" style="width: 100%">简答题交卷后状态为「待判分」，需在作答情况里打分</div>
        </div>

        <el-collapse v-if="!locked" style="margin-top: 8px">
          <el-collapse-item title="解析（交卷后展示给学生，可选）" name="a">
            <el-input v-model="q.analysis" type="textarea" :rows="2" />
          </el-collapse-item>
        </el-collapse>
      </div>
    </div>
  </div>
</template>

<script setup>
/**
 * 组卷页（新建 / 编辑）。
 *
 * 发布后题目锁定（`locked`）：改题会让历史 `quiz_answers` 指向另一道题，
 * 判分与统计全部失真且无法自动修复。后端也会 409，这里是前置提示。
 *
 * 多选题答案在界面上是数组（`answerList`），提交前拼成升序字母串 `"ACD"` ——
 * 与后端归一化口径一致（学生点选顺序不影响判分）。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { ArrowDown } from '@element-plus/icons-vue'
import { quizApi, studentApi } from '../../api'

const route = useRoute()
const router = useRouter()
const quizId = ref(route.params.id ? Number(route.params.id) : null)
const isEdit = computed(() => !!quizId.value)

const classes = ref([])
const saving = ref(false)
const loading = ref(false)
const status = ref('draft')

const form = reactive({
  title: '',
  class_id: null,
  subject: '',
  description: '',
  duration_minutes: null,
  pass_score: null,
  start_at: null,
  end_at: null,
  shuffle_questions: false,
  show_result: true,
  status: 'draft',
})

const questions = ref([])

const locked = computed(() => isEdit.value && status.value !== 'draft')
const totalScore = computed(() =>
  questions.value.reduce((s, q) => s + (Number(q.score) || 0), 0)
)

onMounted(async () => {
  try {
    const res = await studentApi.classrooms({ graduated: 'false' })
    classes.value = res.items || []
  } catch (e) {
    /* 全局拦截器已提示；下拉为空时保存会被「请选择班级」拦下 */
  }
  if (isEdit.value) await loadQuiz()
})

async function loadQuiz() {
  loading.value = true
  try {
    const data = await quizApi.detail(quizId.value)
    status.value = data.status
    Object.assign(form, {
      title: data.title || '',
      class_id: data.class_id,
      subject: data.subject || '',
      description: data.description || '',
      duration_minutes: data.duration_minutes || null,
      pass_score: data.pass_score ?? null,
      start_at: data.start_at || null,
      end_at: data.end_at || null,
      shuffle_questions: !!data.shuffle_questions,
      show_result: data.show_result !== false,
      status: data.status,
    })
    questions.value = (data.questions || []).map(toEditable)
    if (form.class_id && !classes.value.some((c) => c.id === form.class_id)) {
      // 编辑一张已毕业班级的卷：下拉里没有它，补一条只读项，否则下拉显示为空、
      // 看起来像「班级丢了」
      classes.value.push({ id: form.class_id, name: data.class_name || '（原班级）' })
    }
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

/** 后端题目 → 界面可编辑形态（多选答案拆成数组） */
function toEditable(q) {
  const options = Array.isArray(q.options) ? q.options.map((o) => ({ ...o })) : []
  return {
    qtype: q.qtype,
    content: q.content || '',
    score: Number(q.score ?? 5),
    options,
    answer: q.answer || '',
    answerList: (q.answer || '').split('').filter((c) => /[A-Za-z]/.test(c)),
    analysis: q.analysis || '',
  }
}

function addQuestion(type) {
  const base = {
    qtype: type,
    content: '',
    score: 5,
    options: [],
    answer: '',
    answerList: [],
    analysis: '',
  }
  if (type === 'single' || type === 'multiple') {
    base.options = [
      { key: 'A', text: '' },
      { key: 'B', text: '' },
      { key: 'C', text: '' },
      { key: 'D', text: '' },
    ]
  }
  questions.value.push(base)
}

function onTypeChange(q) {
  // 换题型后旧的选项/答案口径全部失效，彻底清空比「留一半」更不容易出错
  if (q.qtype === 'single' || q.qtype === 'multiple') {
    if (!q.options.length) {
      q.options = [
        { key: 'A', text: '' },
        { key: 'B', text: '' },
        { key: 'C', text: '' },
        { key: 'D', text: '' },
      ]
    }
    q.answer = ''
    q.answerList = []
  } else {
    q.options = []
    q.answer = ''
    q.answerList = []
  }
}

function addOption(q) {
  // 新增选项取「当前最大字母 + 1」，保证 key 不重复（后端会校验重复 key 并 400）
  const used = new Set(q.options.map((o) => o.key))
  let code = 65
  while (used.has(String.fromCharCode(code)) && code < 90) code += 1
  q.options.push({ key: String.fromCharCode(code), text: '' })
}

function removeOption(q, oi) {
  const removed = q.options[oi].key
  q.options.splice(oi, 1)
  // 同步清掉指向被删选项的答案，避免「答案引用了不存在的选项」被后端 400
  if (q.answer === removed) q.answer = ''
  q.answerList = q.answerList.filter((k) => k !== removed)
}

function collectPayload() {
  if (!form.title.trim()) throw new Error('请填写测验标题')
  if (!form.class_id) throw new Error('请选择班级')
  if (!questions.value.length) throw new Error('请至少添加一道题')

  const payloadQuestions = questions.value.map((q, i) => {
    if (!q.content.trim()) throw new Error(`第 ${i + 1} 题还没填题干`)
    // 下面每个分支都会赋值，故不给初值（避免 no-useless-assignment）
    let answer
    if (q.qtype === 'single') {
      answer = q.answer
      if (!answer) throw new Error(`第 ${i + 1} 题还没选标准答案`)
    } else if (q.qtype === 'multiple') {
      answer = [...new Set(q.answerList)].sort().join('')
      if (!answer) throw new Error(`第 ${i + 1} 题还没选标准答案`)
    } else if (q.qtype === 'judge') {
      answer = q.answer
      if (!answer) throw new Error(`第 ${i + 1} 题还没选标准答案`)
    } else if (q.qtype === 'fill') {
      answer = q.answer.trim()
      if (!answer) throw new Error(`第 ${i + 1} 题还没填标准答案`)
    } else {
      answer = q.answer.trim()
    }
    const item = {
      qtype: q.qtype,
      content: q.content.trim(),
      score: Number(q.score) || 0,
      answer,
      analysis: q.analysis.trim(),
    }
    if (q.qtype === 'single' || q.qtype === 'multiple') {
      item.options = q.options.map((o) => ({ key: o.key, text: (o.text || '').trim() }))
      if (item.options.some((o) => !o.text)) throw new Error(`第 ${i + 1} 题有选项内容为空`)
    }
    return item
  })

  return {
    title: form.title.trim(),
    class_id: form.class_id,
    subject: form.subject.trim(),
    description: form.description.trim(),
    duration_minutes: form.duration_minutes || null,
    pass_score: form.pass_score ?? null,
    start_at: fmtDate(form.start_at),
    end_at: fmtDate(form.end_at),
    shuffle_questions: form.shuffle_questions,
    show_result: form.show_result,
    questions: payloadQuestions,
  }
}

/**
 * 日期 → `YYYY-MM-DDTHH:mm:ss`（后端按 `datetime.fromisoformat` 解析）。
 *
 * 不能直接传 Date 对象：axios 会把它序列化成 ISO 的 `...Z`（UTC），后端去掉 tzinfo 后
 * 会整体偏移 8 小时 —— 老师设「15:00 开始」变成「07:00 开始」。
 * 这里用本地时间手工拼，不带时区后缀。
 */
function fmtDate(d) {
  if (!d) return null
  const dt = d instanceof Date ? d : new Date(d)
  if (Number.isNaN(dt.getTime())) return null
  const p = (n) => String(n).padStart(2, '0')
  return `${dt.getFullYear()}-${p(dt.getMonth() + 1)}-${p(dt.getDate())}T${p(
    dt.getHours()
  )}:${p(dt.getMinutes())}:${p(dt.getSeconds())}`
}

async function save() {
  let payload
  try {
    payload = collectPayload()
  } catch (e) {
    return ElMessage.warning(e.message)
  }
  if (locked.value) {
    // 已发布：只提交配置字段，题目不动（后端也会 409）
    delete payload.questions
    delete payload.class_id
  }
  saving.value = true
  try {
    if (isEdit.value) {
      await quizApi.update(quizId.value, payload)
      ElMessage.success('已保存')
    } else {
      const created = await quizApi.create(payload)
      ElMessage.success('已保存为草稿')
      quizId.value = created.id
      status.value = created.status
      // 换成编辑态地址，刷新页面不会又变成「新建」而重复创建
      router.replace(`/admin/quizzes/${created.id}/edit`)
    }
  } catch (e) {
    /* 全局拦截器已提示（含 409「已发布不能再改题目」） */
  } finally {
    saving.value = false
  }
}

function preview() {
  if (!quizId.value) return ElMessage.info('先保存后可以预览')
  const w = window.open('', '_blank')
  if (!w) return ElMessage.warning('浏览器拦截了新窗口，请允许弹窗后重试')
  // 预览用打印友好的静态页：不调用学生接口（那会创建作答记录）
  try {
    const data = collectPayload()
    w.document.write(buildPreviewHtml(data))
    w.document.close()
  } catch (e) {
    w.close()
    ElMessage.warning(e.message)
  }
}

function esc(s) {
  return String(s ?? '').replace(
    /[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]
  )
}

function buildPreviewHtml(data) {
  const typeName = {
    single: '单选题',
    multiple: '多选题',
    judge: '判断题',
    fill: '填空题',
    short: '简答题',
  }
  const body = data.questions
    .map((q, i) => {
      const opts = (q.options || [])
        .map((o) => `<div class="opt">${esc(o.key)}. ${esc(o.text)}</div>`)
        .join('')
      const ans =
        q.qtype === 'judge'
          ? q.answer === 'A'
            ? '正确'
            : '错误'
          : esc(q.answer) || '（略）'
      return `<div class="q">
        <div class="qt">${i + 1}. [${typeName[q.qtype] || q.qtype} ${q.score}分] ${esc(q.content)}</div>
        ${opts}
        <div class="ans">答案：${ans}</div>
      </div>`
    })
    .join('')
  return `<!doctype html><html><head><meta charset="utf-8"><title>${esc(data.title)}</title>
  <style>body{font-family:system-ui,"Microsoft YaHei",sans-serif;max-width:760px;margin:32px auto;padding:0 16px;color:#111827;line-height:1.7}
  h1{font-size:20px} .meta{color:#6b7280;font-size:13px;margin-bottom:20px}
  .q{margin:14px 0;page-break-inside:avoid} .qt{font-weight:600} .opt{margin-left:20px;color:#374151}
  .ans{margin-left:20px;color:#dc2626;font-size:13px} @media print{.ans{color:#111}}</style></head>
  <body><h1>${esc(data.title)}</h1>
  <div class="meta">${esc(data.subject || '')} · 共 ${data.questions.length} 题 ·
  满分 ${data.questions.reduce((s, q) => s + Number(q.score || 0), 0)} 分${
    data.duration_minutes ? ` · 限时 ${data.duration_minutes} 分钟` : ''
  }</div>
  ${esc(data.description || '')}${body}</body></html>`
}
</script>

<style scoped>
.hint {
  color: var(--text-tertiary);
  font-size: 12px;
  margin-left: 8px;
}
.q-card {
  border: 1px solid var(--border-color, #e5e7eb);
  border-radius: 10px;
  padding: 14px;
  margin-bottom: 12px;
}
.q-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
}
.q-no {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  background: var(--brand, #2563eb);
  color: #fff;
  font-size: 13px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
}
.spacer {
  flex: 1;
}
.opt-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.opt-key {
  width: 20px;
  font-weight: 600;
  color: var(--text-secondary, #4b5563);
}
.answer-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 8px;
}
</style>
