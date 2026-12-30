# 审核清单

## 首次发布前

- [ ] 确认 Google 构建器只修改 `rules/Google` 与 `reports/google`。
- [ ] 确认 `Google.list` 只以 v2fly 为正式源。
- [ ] 确认 BlackMatrix7 与 Sukka 不会自动混入规则产物；报告只持久化已
      确认例外和多来源共同指出的未决最小集合。
- [ ] 确认 Google 官方核心断言没有未覆盖项。
- [ ] 审阅 `include.txt` 与 `exclude.txt` 两个补丁文件。
- [ ] 运行 `python3 -m unittest discover -s tests/google -v`。
- [ ] 运行一次手动构建，查看 `Google.list` 和两份报告。
- [ ] 检查报告里的 unsupported 数量与类型；异常时回到上游固定提交人工核对。
- [ ] 抽查 `google.com`、`googleapis.com`、`gstatic.com` 仍在 `Google.list`。
- [ ] 抽查 Gemini/YouTube 的精确条目已从 `Google.list` 移出。
- [ ] 确认 Google 主表构建没有越权改写 GoogleCN、GoogleAI 或 AI 产物。
- [ ] 确认 GitHub Actions 默认只允许最小权限。
- [ ] 确认定时同步变量默认未开启。

## 仅在风险分级要求时审核

删除、新增超过 20 条或变动率超过 2% 先做[自动复核](../VERIFICATION.md#自动复核)。
未通过、语法集合变化或缺少基线才请求人工审核。变动率超过 10% 或核心断言失败仍停止构建。

- [ ] 查看 v2fly 提交 SHA 和提交时间是否合理。
- [ ] 先查看 `change-assessment.json` 中的 `reasons`、`added` 和 `removed`。
- [ ] 查看 `Google.list` 数量变化。
- [ ] 查看 Gemini、YouTube 精确排除数量以及 `@cn`、`@ads` 标记数量是否突变。
- [ ] 查看 BlackMatrix7 差异只作为参考，没有自动混入。
- [ ] 查看 `reference-audit.json` 的 `verification.manual_review`；只有
      这里的未决集合增加时才逐项审核并保留 PR。
- [ ] 查看 Sukka AI 的 unsupported 类型统计，特别是 URL-REGEX 和 DOMAIN-KEYWORD。
- [ ] 确认官方核心断言 `needs_review` 为 0。
- [ ] 查看是否出现新的 `keyword:` 或 `regexp:`。
- [ ] 查看是否删除了账号、认证、搜索和 API 核心域名。
- [ ] 查看补丁文件是否仍能应用。
- [ ] 测试通过后再人工合并。
