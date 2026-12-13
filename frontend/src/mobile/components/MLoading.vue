<!--
  移动端页面级「加载中」（VUE-19 / SMP-93 收敛）。

  为什么这一态必须显式存在：三态互斥里失败态靠 `loadError` 亮、空态靠 `!loading` 亮，当请求
  **正在途、尚未失败、也还没数据**时两者同时为假 —— 若模板里没有这一支，整屏就是纯白（用户点了
  「重新加载」后只看到空白，慢网可持续数秒）。此前 AttendanceStats / LeaveList / StudentList 三页
  都漏了这一支，只有 StudentOverview 写了内联版本。

  样式与 StudentOverview 原内联写法逐像素一致（上下 padding 80px、水平居中），抽出来后四页共用。
-->
<template>
  <div class="m-loading">
    <van-loading size="24">加载中…</van-loading>
  </div>
</template>

<style scoped>
.m-loading {
  padding: 80px 0;
  text-align: center;
}
</style>
