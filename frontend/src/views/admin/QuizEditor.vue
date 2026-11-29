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
        <el-button v-if="!locked" @click="downloadTemplate">下载模板</el-button>
        <el-upload
          v-if="!locked"
          :auto-upload="false"
          :limit="1"
          :show-file-list="false"
          accept=".xlsx"
          :on-change="(file) => doImport(file)"
        >
          <el-button :disabled="!isEdit" title="题目会追加进当前草稿；请先保存测验">导入题目</el-button>
        </el-upload>
        <el-button v-if="!locked && aiEnabled" type="warning" plain @click="openAiDialog">
          AI 出题
        </el-button>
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

    <!-- AI 出题弹窗：上传材料/图片 → 生成草稿 → 勾选后追加进编辑器（不直接写库） -->
    <el-dialog v-model="aiDialog.visible" title="AI 出题" width="680px" :close-on-click-modal="false">
      <el-alert
        v-if="!aiDialog.results.length"
        type="info"
        :closable="false"
        show-icon
        title="上传一份教学材料（txt / docx / pdf 或图片），AI 将据此生成含标准答案的题目草稿"
        description="每次生成消耗 1 次 AI 额度；生成结果先预览勾选，确认后才追加进本测验"
        style="margin-bottom: 14px"
      />
      <template v-if="!aiDialog.results.length">
        <el-upload
          drag
          :auto-upload="false"
          :limit="1"
          :on-change="(file) => (aiDialog.file = file)"
          :on-remove="() => (aiDialog.file = null)"
          accept=".txt,.md,.csv,.json,.log,.xml,.yml,.yaml,.docx,.pdf,image/*"
        >
          <el-icon style="font-size: 32px; color: var(--text-tertiary, #9ca3af)"><UploadFilled /></el-icon>
          <div class="el-upload__text">拖拽材料到此处，或<em>点击选择文件</em></div>
          <template #tip>
            <div class="el-upload__tip">支持文本 / Word(.docx) / PDF / 图片；单文件不超过 20MB</div>
          </template>
        </el-upload>
        <div style="margin-top: 12px; display: flex; align-items: center; gap: 10px">
          <span class="hint">出题数量</span>
          <el-input-number v-model="aiDialog.count" :min="1" :max="20" />
          <span class="hint">难度</span>
          <el-select v-model="aiDialog.difficulty" style="width: 150px">
            <el-option label="均衡覆盖" value="balanced" />
            <el-option label="基础为主" value="basic" />
            <el-option label="中等为主" value="intermediate" />
            <el-option label="较难为主" value="advanced" />
          </el-select>
        </div>
        <div
          style="
            margin-top: 12px;
            display: flex;
            align-items: center;
            gap: 10px;
            flex-wrap: wrap;
          "
        >
          <span class="hint">自定义题型分配</span>
          <el-switch v-model="aiDialog.useTypeMix" />
          <template v-if="aiDialog.useTypeMix">
            <div
              v-for="(label, key) in typeMixLabels"
              :key="key"
              style="display: flex; align-items: center; gap: 2px"
            >
              <span class="hint" style="margin-left: 0">{{ label }}</span>
              <el-input-number v-model="aiDialog.typeMix[key]" :min="0" :max="20" style="width: 96px" />
            </div>
            <span class="hint">合计 {{ aiTypeMixSum }} / {{ aiDialog.count }}</span>
          </template>
        </div>
        <el-alert
          v-if="aiTypeMixInvalid"
          type="error"
          :closable="false"
          show-icon
          :title="`题型分配总和（${aiTypeMixSum}）须等于出题数量（${aiDialog.count}），请调整`"
          style="margin-top: 10px"
        />
      </template>
      <template v-else>
        <el-alert
          v-if="aiDialog.invalid.length"
          type="warning"
          :closable="false"
          show-icon
          :title="`有 ${aiDialog.invalid.length} 题格式不合规已被丢弃（计入本次额度）`"
          style="margin-bottom: 10px"
        />
        <el-checkbox
          :model-value="aiDialog.selected.length === aiDialog.results.length"
          :indeterminate="aiDialog.selected.length > 0 && aiDialog.selected.length < aiDialog.results.length"
          @change="toggleAllAi"
          >全选</el-checkbox
        >
        <div class="ai-q-list">
          <div v-for="(q, qi) in aiDialog.results" :key="qi" class="ai-q-item">
            <el-checkbox-group v-model="aiDialog.selected">
              <el-checkbox :value="qi" />
            </el-checkbox-group>
            <div class="ai-q-body">
              <div class="ai-q-title">
                {{ qi + 1 }}. [{{ typeName[q.qtype] || q.qtype }} {{ q.score }}分] {{ q.content }}
              </div>
              <div v-if="q.options && q.options.length" class="ai-q-opts">
                <span v-for="opt in q.options" :key="opt.key">{{ opt.key }}. {{ opt.text }}</span>
              </div>
              <div class="ai-q-ans">答案：{{ q.qtype === 'judge' ? (q.answer === 'A' ? '正确' : '错误') : q.answer }}</div>
            </div>
          </div>
        </div>
      </template>
      <template #footer>
        <template v-if="!aiDialog.results.length">
          <el-button @click="aiDialog.visible = false">取消</el-button>
          <el-button
            type="primary"
            :loading="aiDialog.generating"
            :disabled="!aiDialog.file || aiTypeMixInvalid"
            @click="startAiGenerate"
            >生成题目</el-button
          >
        </template>
        <template v-else>
          <el-button @click="resetAiDialog">重新生成</el-button>
          <el-button
            type="primary"
            :disabled="!aiDialog.selected.length"
            @click="applyAiQuestions"
            >追加选中的 {{ aiDialog.selected.length }} 道题</el-button
          >
        </template>
      </template>
    </el-dialog>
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
import { ArrowDown, UploadFilled } from '@element-plus/icons-vue'
import { quizApi, studentApi } from '../../api'
import { downloadExcel } from '../../composables/useDownload'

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

// ===== 题目导入 / AI 出题 =====
// aiEnabled 是**本校 AI 功能开关**（平台开关 ∧ 本校开关 ∧ 凭证已配置，后端 /ai-status），
// 学校没开启时教师端不渲染「AI 出题」按钮——这是需求要求，不是装饰。
const aiEnabled = ref(false)
const aiDialog = reactive({
  visible: false,
  file: null,
  count: 5,
  // 难度分布（可选）：balanced=均衡覆盖（后端缺省口径，不注入难度要求）
  difficulty: 'balanced',
  // 题型强制分配（可选）：开关默认关，开启后按各题型数量拼 "single:5,judge:3" 提交
  useTypeMix: false,
  typeMix: { single: 0, multiple: 0, judge: 0, fill: 0, short: 0 },
  generating: false,
  results: [],
  invalid: [],
  selected: [],
})

// 题型强制分配的中文标签（key 顺序即提交顺序，与后端 allowed 集合一一对应）
const typeMixLabels = { single: '单选', multiple: '多选', judge: '判断', fill: '填空', short: '简答' }

const aiTypeMixSum = computed(() =>
  Object.values(aiDialog.typeMix).reduce((s, n) => s + (Number(n) || 0), 0)
)
// 总和 ≠ 出题数量时生成按钮禁用（后端也会 400，这里前置拦下省一次额度无关的往返）
const aiTypeMixInvalid = computed(
  () => aiDialog.useTypeMix && aiTypeMixSum.value !== aiDialog.count
)

const typeName = {
  single: '单选题',
  multiple: '多选题',
  judge: '判断题',
  fill: '填空题',
  short: '简答题',
}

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
  // AI 开关独立获取：失败时按钮隐藏（宁可少一个入口，不可误点后 400）
  try {
    const st = await quizApi.aiStatus()
    aiEnabled.value = !!st.enabled
  } catch (e) {
    aiEnabled.value = false
  }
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

// ===== 题目导入（模板 Excel → 追加进当前草稿） =====
function downloadTemplate() {
  quizApi.importTemplate().then((res) => downloadExcel(res, '题目导入模板.xlsx'))
}

async function doImport(file) {
  // 导入是服务端写库（追加进已保存的草稿），新建未保存的卷子没有 quiz_id
  if (!isEdit.value) return ElMessage.info('请先保存为草稿，再导入题目')
  if (file?.raw) {
    const fd = new FormData()
    fd.append('file', file.raw)
    try {
      const res = await quizApi.importQuestions(quizId.value, fd)
      ;(res.questions || []).forEach((q) => questions.value.push(toEditable(q)))
      ElMessage.success(`已导入 ${res.added} 道题，当前满分 ${res.total_score} 分`)
    } catch (e) {
      /* 拦截器已提示（含逐行校验失败的整体 400 文案） */
    }
  }
}

// ===== AI 出题 =====
function openAiDialog() {
  resetAiDialog()
  aiDialog.visible = true
}

function resetAiDialog() {
  aiDialog.file = null
  aiDialog.count = 5
  aiDialog.difficulty = 'balanced'
  aiDialog.useTypeMix = false
  aiDialog.typeMix = { single: 0, multiple: 0, judge: 0, fill: 0, short: 0 }
  aiDialog.results = []
  aiDialog.invalid = []
  aiDialog.selected = []
}

async function startAiGenerate() {
  if (!isEdit.value) {
    aiDialog.visible = false
    return ElMessage.info('请先保存为草稿，再使用 AI 出题')
  }
  if (!aiDialog.file?.raw) return ElMessage.warning('请先选择材料文件或图片')
  aiDialog.generating = true
  try {
    const fd = new FormData()
    fd.append('file', aiDialog.file.raw)
    // difficulty 恒传（balanced 即后端缺省口径，行为与旧版一致）；
    // type_mix 仅在开关开启且至少一个数量 > 0 时拼串，开关关 ⇒ 请求与旧版完全同形
    const extra = { difficulty: aiDialog.difficulty }
    if (aiDialog.useTypeMix && aiTypeMixSum.value > 0) {
      extra.type_mix = Object.entries(aiDialog.typeMix)
        .filter(([, n]) => Number(n) > 0)
        .map(([k, n]) => `${k}:${n}`)
        .join(',')
    }
    const res = await quizApi.aiGenerate(quizId.value, fd, aiDialog.count, extra)
    aiDialog.results = res.questions || []
    aiDialog.invalid = res.invalid || []
    aiDialog.selected = aiDialog.results.map((_, i) => i)
    if (!aiDialog.results.length) ElMessage.warning('AI 未生成可用题目，请重试或改用模板导入')
  } catch (e) {
    /* 拦截器已提示（额度不足 / 材料不合规 / 502 等） */
  } finally {
    aiDialog.generating = false
  }
}

function toggleAllAi(checked) {
  aiDialog.selected = checked ? aiDialog.results.map((_, i) => i) : []
}

function applyAiQuestions() {
  const chosen = [...aiDialog.selected].sort((a, b) => a - b)
  chosen.forEach((i) => questions.value.push(toEditable(aiDialog.results[i])))
  ElMessage.success(`已追加 ${chosen.length} 道题`)
  aiDialog.visible = false
  // 追加后本地内容与后端不一致：提醒教师保存（保存走既有整卷 PUT，校验兜底）
  if (!isEdit.value) return
  ElMessage.info('题目已加入编辑器，记得点「保存」写入测验')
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
.ai-q-list {
  max-height: 46vh;
  overflow-y: auto;
  margin-top: 10px;
}
.ai-q-item {
  display: flex;
  gap: 4px;
  padding: 8px 0;
  border-bottom: 1px dashed var(--border-color, #e5e7eb);
}
.ai-q-body {
  flex: 1;
  min-width: 0;
}
.ai-q-title {
  font-weight: 600;
  line-height: 1.5;
}
.ai-q-opts {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  margin: 4px 0 0 16px;
  color: var(--text-secondary, #4b5563);
  font-size: 13px;
}
.ai-q-ans {
  margin: 4px 0 0 16px;
  color: #dc2626;
  font-size: 13px;
}
</style>
