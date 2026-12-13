import { ref } from 'vue'

/**
 * 移动端「列表/详情加载失败」标志的共享实现（SMP-93）。
 *
 * 为什么必须是独立的一态、而不能只靠「数据为空」推断：拉取失败后若不留标志，页面只剩
 * 「暂无数据 / 请先选择班级 / 未找到学生」这类空态可显示 —— 等于把网络/权限故障说成业务事实，
 * 老师会以为这个班真的没数据，且页面上没有任何重试入口。两者在 UI 上必须是互斥的两态。
 *
 * 与 `loading` 的三态约定（VUE-19）：失败态靠 `loadError` 亮、空态靠 `!loading` 亮。二者同时为假
 * （请求在途、本次尚未失败）时必须显式渲染「加载中」，否则整屏纯白 —— 这就是此前的 VUE-19。
 *
 * 用法（各页只需这三样，不要把 ref 再 local 定义一份）：
 * ```js
 * const { loadError, resetLoadError, setLoadError } = useLoadError()
 * async function load() {
 *   resetLoadError()          // 每次请求开始：先清失败，失败态不残留
 *   loading.value = true
 *   try { ... } catch (e) { setLoadError() } finally { loading.value = false }
 * }
 * ```
 * `loadError` 仍是普通 ref：需要在 JS 里读取（如 Checkin 的提交前提示）时用 `loadError.value`。
 */
export function useLoadError() {
  const loadError = ref(false)

  /** 请求开始（或条件变更导致失败态失效）时复位；语义化命名是为了让「清标志」与「置标志」成对出现，
   * 避免各页散落 `loadError.value = false/true` 而漏掉其中一侧。 */
  function resetLoadError() {
    loadError.value = false
  }

  /** 请求失败时置位：只表达「这次没拿到」，**不清已有数据** —— 有旧数据时由页面顶部横幅提示刷新失败，
   * 无数据时才落到整屏失败态（清数据会把「刷新失败」伪装成空态）。 */
  function setLoadError() {
    loadError.value = true
  }

  return { loadError, resetLoadError, setLoadError }
}
