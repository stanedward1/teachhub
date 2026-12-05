/**
 * D7「分数单元格」展示原子（前端唯一真源）。
 *
 * 后端口径真源：assignment_access.display_score_rows（终评 → AI 分 → 未评分；
 * 未提交单独标记）。前端只做渲染 —— GroupPanel（学生端小组卡片）与
 * GroupManageDialog（教师端小组总览）此前各手写一条 D7 渲染规则，
 * 现统一复用本函数；口径演进时只需改后端 + 这里。
 *
 * 输入行（后端组员行）：{ score, is_unsubmitted, submitted }
 * 返回：{ text, cls }
 *  - 未提交 → 「0 分」+ score-zero（展示层计 0 分标红，不写库）
 *  - 已提交有分 → 分数 + score（教师端表格单元样式）
 *  - 已提交未评分 → 「未评分」+ muted
 * withUnit=true 时有分数值后拼「 分」（学生端小组卡片口径）；
 * cls 由调用方决定是否套用（学生端卡片整行已标红，仅需文案）。
 */
export function scoreCell(member, { withUnit = false } = {}) {
  const m = member || {}
  if (m.is_unsubmitted) {
    return { text: '0 分', cls: 'score-zero' }
  }
  if (m.score != null) {
    return { text: withUnit ? `${m.score} 分` : String(m.score), cls: 'score' }
  }
  return { text: '未评分', cls: 'muted' }
}
