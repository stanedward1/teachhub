/**
 * Element Plus 图标的按需注册表。
 *
 * 背景（`@element-plus/icons-vue` 导出 293 个图标，本项目实际只用 40 个，这里手工维护白名单）：
 * 全量注册会让首屏多下载可观的体积。
 *
 * ⚠️ 新增图标（尤其在模板里写 `<Edit />`，或在 menuConfig / 看板配置里写
 * `icon: 'Edit'` 这类**字符串名**）必须同步加进下面的表 —— 字符串形式走
 * `<component :is="name" />`，解析不到全局组件时只会静默渲染空白。
 * 开发模式下 `assertMenuIcons()` 会对菜单树做一次校验并在控制台报错，
 * 但**模板里直接写的标签**无法自动校验，改模板时请一并检查本文件。
 */
import {
  ArrowDown,
  Back,
  Bell,
  Box,
  Briefcase,
  Calendar,
  ChatDotRound,
  ChatLineSquare,
  Clock,
  CollectionTag,
  Document,
  Expand,
  Fold,
  Folder,
  InfoFilled,
  Key,
  Loading,
  Lock,
  MagicStick,
  Menu,
  Notebook,
  Odometer,
  Phone,
  Right,
  School,
  Setting,
  SortDown,
  SortUp,
  Star,
  Switch,
  Tickets,
  Timer,
  TopRight,
  TrendCharts,
  Trophy,
  Upload,
  UploadFilled,
  User,
  View,
  WarningFilled,
} from '@element-plus/icons-vue'
// 🔴 静态导入（原为 `await import()`）：menuConfig.js **零 import**，与本模块无循环依赖，
// 而它已被 `router/index.js` 与 `AdminLayout.vue` 静态导入 ⇒ 必在主 chunk，动态导入
// 不产生任何分包，只留下一条 rollup warning（REVIEW-2026-12-08 §四「假懒加载」）。
import { MENU } from '../layout/admin/menuConfig.js'

const ICONS = {
  ArrowDown,
  Back,
  Bell,
  Box,
  Briefcase,
  Calendar,
  ChatDotRound,
  ChatLineSquare,
  Clock,
  CollectionTag,
  Document,
  Expand,
  Fold,
  Folder,
  InfoFilled,
  Key,
  Loading,
  Lock,
  MagicStick,
  Menu,
  Notebook,
  Odometer,
  Phone,
  Right,
  School,
  Setting,
  SortDown,
  SortUp,
  Star,
  Switch,
  Tickets,
  Timer,
  TopRight,
  TrendCharts,
  Trophy,
  Upload,
  UploadFilled,
  User,
  View,
  WarningFilled,
}

/**
 * 全局注册白名单内的图标。
 *
 * @param {import('vue').App} app
 */
export function registerElementIcons(app) {
  for (const [name, component] of Object.entries(ICONS)) {
    app.component(name, component)
  }
}

/**
 * 开发期校验：菜单树里出现的图标名是否都已注册。
 *
 * 只覆盖 `menuConfig.MENU`（字符串图标名的主要来源）；模板里直接写的标签
 * 无法在运行时枚举，靠改代码时的自觉 + 本文件白名单。
 *
 * 同步函数：`MENU` 已改为静态导入（无循环依赖，见文件头说明）。调用方 `main.js`
 * 在 `import.meta.env.DEV` 下直接调用即可 —— 同步抛出比原先的未处理 Promise 更容易被发现。
 */
export function assertMenuIcons() {
  const missing = new Set()
  const walk = (items) => {
    for (const item of items || []) {
      if (item.icon && !ICONS[item.icon]) missing.add(item.icon)
      if (item.children) walk(item.children)
    }
  }
  walk(MENU)
  if (missing.size) {
    console.error(
      '[icons] 菜单使用了未注册的图标：' + [...missing].join(', ') + '，请加入 src/plugins/icons.js'
    )
  }
}
