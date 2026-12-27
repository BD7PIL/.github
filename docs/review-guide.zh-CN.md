# PR 评审机器人 — 评审指南（中文）

本仓库群在每个 Pull Request 上运行自动化的**建议性**评审机器人。它以
`github-actions[bot]` 身份对每个被评审的 HEAD 只发表**一条**评论。它从不
阻止、批准或合并任何东西 —— 工头（仓库所有者）在核对验收标准后自行合并。

**边界：** 机器人只评审 diff 引入的内容；全仓库审计由 CI 门禁负责。

## 两条评审车道

**车道 A —— 代码评审。** 正确性（竞态、数据丢失、吞错、破坏不变量、排序
错误、清理泄漏、热路径回归、以小改动掩护特权行为变更）、仓库指南合规
（`guidance_paths` 列出的文件）、测试质量（对照 diff 引入的风险来判断，
绝不要求截图/录屏），以及 PR 描述与代码的一致性。

**车道 B —— 开源卫生（仅限 diff 范围）。** 针对 diff 引入的问题，按
13 条检查单执行，对齐 OpenSSF Scorecard 的可按 diff 判定子集，外加 PR
元数据卫生：

| # | 项目 | 严重级 |
| --- | --- | --- |
| 1 | diff 内密钥扫描（各厂商密钥形态、通用凭据赋值、疑似机器生成的密钥样串）—— 绝不回显值 | critical |
| 2 | 内网地址 / 真实内部主机名泄漏 | high |
| 3 | 个人主目录路径（`/home/<user>`、`C:\Users\<user>`、`/Users/<user>`） | high |
| 4 | 注释中的内部叙事代号 | medium |
| 5 | 公开仓库文案中的内部痕迹措辞 | medium |
| 6 | 死链（格式错误或明显过期的 URL） | low |
| 7 | 许可证/REUSE 门禁：缺 SPDX 头 = low；LICENSE/manifest 许可态势被破坏 = high | low / high |
| 8 | 危险工作流扫描（`pull_request_target`/`workflow_run` 下的 PR-head checkout、事件字段注入 run 块、执行 fork 代码） | high |
| 9 | 工作流 token 权限与 action 钉版（缺 `permissions:`、`write-all`、第三方 action 未按 SHA 钉版） | high / medium |
| 10 | 新增依赖卫生，对照预取的 OSV 数据（已知通告 = high，改 manifest 未动锁文件 = medium，无数据 = unverified） | high–low |
| 11 | 二进制/生成产物门禁（可执行文件、压缩 JS、归档、>1 MB 大文件） | medium |
| 12 | PR 元数据卫生（标题、描述、issue 关联、CHANGELOG、破坏性变更说明） | low |
| 13 | 文档同步提示（公开接口变更未触及 README/docs） | low |

低于配置的 `hygiene_severity_floor` 的发现不写入评论 —— 评论只说明抑制了
几条，完整细节仅进 Actions 日志。

## 评论契约

每条评审评论是一个顶层评论：

- 以 `<h3>PR Review</h3>` 开头。
- `**Verdict: PASS**` 或 `**Verdict: NEEDS_CHANGES**`（无论正 文语言，判定
  关键词恒为英文）。
- 发现与卫生章节放在 `<details>` 折叠块内。
- 以机器可读的元数据行结尾：
  `<!-- pr-review-bot {"head":"<40 位 sha>","verdict":"pass|needs-changes"} -->`

`needs-changes` 表示 diff 应在合并前修复的具体缺陷。任何 critical/high
卫生发现强制 `NEEDS_CHANGES`；仅 note 级（及其以下被抑制的）保持 `PASS`。

## 重新触发评审

- 在 PR 上评论 `/review`（首行精确匹配）—— 需要写权限；即使该 HEAD 已被
  评审过（去重被绕过）也会重新评审，但受每日上限约束。
- `gh workflow run pr-review.yml -f pr_number=N` —— 语义相同，用于试点与
  恢复。

## 每仓库配置（`.github/review-bot.yml`）

扁平 `key: value` YAML；所有字段可选；列表值用逗号分隔。

| 字段 | 取值 | 默认 | 含义 |
| --- | --- | --- | --- |
| `language` | `en` / `zh-CN` | 公开仓 `en`，私有仓 `zh-CN` | 评论正文语言；判定关键词与元数据行恒为英文 |
| `daily_cap` | 整数 0–100 | `15` | 每个 UTC 日最多发布的机器人评审评论数 |
| `hygiene_lane` | `on` / `off` | `on` | 启用车道 B |
| `hygiene_severity_floor` | `critical`/`high`/`medium`/`low` | `high` | 低于下限的发现只进日志，不进评论 |
| `skip_dependabot` | `true` / `false` | `false` | 跳过 Dependabot PR |
| `guidance_paths` | 逗号分隔路径 | `AGENTS.md` | 从 base ref 取作评审指南的文件 |
| `model` | `provider/model` | `deepseek/deepseek-flash` | 评审模型；换模型 = 改这一行 + 换对应 secret |
| `timeout_minutes` | 10–28 | `25` | 评审内部超时（job 级硬上限仍为 30） |

## 失败模式（可见，绝不静默）

评审失败会发布 `Review unavailable (<class>) — see the Actions run.`，
class 为 `API error`（密钥无效、厂商 4xx/5xx、余额不足）、`timeout`、
`config`（配置非法或输出残缺）或 `infra`。Fork PR 与缺少 secret 属于跳过
而非失败：运行成功、发一条通知、无评论（fork 运行的 token 只读）。

## 信任边界

触及评审策略或信任边界文件（`.github/workflows/`、`.github/scripts/`、
`review-bot.yml`、`dependabot.yml`、`AGENTS.md`、`CONTRIBUTING.md`、
`.opencode/`、PR 模板）的 PR 不由机器人评审 —— 这些改动必须由人评审。
评审配置始终从 base ref 读取，因此 PR 无法放松针对自身的评审。
