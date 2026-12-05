module.exports = {
  extends: ['@commitlint/config-conventional'],
  rules: {
    // 允许的提交类型
    'type-enum': [
      2,
      'always',
      ['feat', 'fix', 'refactor', 'docs', 'chore', 'test', 'perf', 'build', 'ci']
    ],
    // 允许的 scope（scope 本身可选：不写 scope 时不校验）
    'scope-enum': [2, 'always', ['backend', 'frontend', 'docs', 'deps']]
  }
}
