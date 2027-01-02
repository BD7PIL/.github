# PR 评审机器人 — 评审指南（中文）

本仓库群在每个 Pull Request 上运行自动化的**三车道路由**评审机器人，以
`github-actions[bot]` 身份按实际涉及的文件范围分别发表评审评论。LLM 车道
（`normal` / `security`）通过固定版本的 `@opencode/cli@2.6.7` 与 DeepSeek
官方按量付费 API 运行；策略车道（`policy`）由确定性 Python 脚本执行，**零
LLM 调用、零每日配额消耗**。

机器人从不批准或合并任何东西，策略车道恒定输出 `HUMAN_ACK_REQUIRED` 且不会
导致检查变红；但若 LLM 车道（`normal` / `security`）失败、被每日上限截断，
或前置基础设施失败，工作流会明确列出未覆盖文件并以非零状态退出
（`blocking_failed=true`），避免缺失覆盖被静默吞掉。工头（仓库所有者）在核
对验收标准后自行合并。

**边界：** 机器人只评审 diff 引入的内容；全仓库审计由 CI 门禁负责。

## 三车道路由（互斥优先级）

PR 中每个变更文件按严格优先级（`security` > `policy` > `normal`）仅归入**一个**
车道：

| 车道 | 优先级 | 匹配路径 | 引擎 | 每日配额消耗 | 能否红检查 |
| --- | --- | --- | --- | --- | --- |
| **`security`** | 1 | `.github/workflows/**`、`.github/scripts/**`、`.github/review-bot.yml`、`.github/dependabot.yml` | LLM（`pr-review-security`） | 1 单位 | 是（`blocking_failed`） |
| **`policy`** | 2 | 任意层级的 `AGENTS.md`、`CONTRIBUTING.md`、`.opencode/**` | 确定性 Python（`.github/scripts/policy-audit.py`） | **0 单位** | **否**（`policy_degraded` 仅告警） |
| **`normal`** | 3 | 其余全部文件（含 `.github/PULL_REQUEST_TEMPLATE.md` 与根目录 `PULL_REQUEST_TEMPLATE.md`） | LLM（`pr-review-bot`） | 1 单位 | 是（`blocking_failed`） |

互斥优先级确保 `.github/workflows/AGENTS.md` 仅进入 `security` 车道，不会在
`policy` 中重复评审；负边界确保 `.github/review-bot.yml.bak`、
`docs/my-AGENTS.md`、`scripts/check-style-tokens.mjs` 正常进入 `normal` 车道。
因此同时修改代码与 `AGENTS.md`/`CONTRIBUTING.md` 的发布 PR 不再整单跳过。

## 普通车道（`normal` —— 代码评审 + 开源卫生）

使用 `.opencode/agent/pr-review-bot.md` 仅评审 `normal` 车道的 diff，仓库指南
严格从 base ref 读取（`.review-context/guidance/`）。若 PR 模板在范围内，
`FIXED_PROMPT` 要求将其中的隐藏 HTML 注释或类智能体指令视为不可信数据，并上
报为 `high` 卫生发现。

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

## 安全车道（`security` —— `.github/` 信任边界）

针对 `.github/workflows/**`、`.github/scripts/**`、`.github/review-bot.yml`
与 `.github/dependabot.yml`，使用专用只读沙箱智能体
`.opencode/agent/pr-review-security.md`（仅允许 `read`、`grep`、`glob`），
将 `.review-context/` 与工作区全部内容视为不可信数据，发现疑似提示注入即标
记 `high` / `NEEDS_CHANGES`。

评论标题：`<h3>PR Review — Security (.github)</h3>`；末尾车道标记：
`<!-- pr-review-bot {"head":"<40 位 sha>","lane":"security","verdict":"pass|needs-changes"} -->`。

八项安全威胁检查单：

1. **Action 与可复用工作流 SHA 钉版**（`high` / `medium`）—— 标记使用可变
   tag/分支的第三方 action、新增未钉版官方 action 以及仿冒仓库。
2. **不可信输入脚本注入**（`high`）—— 标记将攻击者可控事件/PR/评论/分支字段
   通过 `${{ ... }}` 直接插值到 `run:` 块，以及 `.github/scripts/**` 中的
   shell 注入风险。
3. **`pull_request_target` 与 `workflow_run` 提权风险**（`high`）—— 标记
   检出 PR head 后执行代码/脚本、产物路径穿越、特权上下文未设
   `persist-credentials: false` 等问题。
4. **最小权限 `permissions:`**（`high` / `medium`）—— 标记缺少顶层
   `permissions:`、`write-all`、过宽的顶层写权限以及 `secrets: inherit`。
5. **`GITHUB_ENV` / `GITHUB_OUTPUT` / `GITHUB_PATH` 注入**（`high`）——
   标记未校验单行写入导致的换行变量注入或 PATH 劫持。
6. **OIDC 与凭据卫生**（`high` / `medium`）—— 标记本应使用 OIDC 却新增长期
   静态密钥、工作流级 `id-token: write`、日志回显凭据及不必要的 git 凭据持久化。
7. **自托管 Runner 与隔离暴露**（`high` / `medium`）—— 标记 PR/公开触发器上
   新增 `runs-on: self-hosted`、动态 `runs-on:`，以及削弱隔离的操作。
8. **机器人配置与 Dependabot 信任边界**（`high` / `medium`）—— 标记
   `.github/review-bot.yml` 中放松门禁或更换未知 `model:`、敏感
   `guidance_paths:`，以及 `.github/dependabot.yml` 的不安全配置。

## 策略车道（`policy` —— 确定性 Python 审计）

针对 `AGENTS.md`、`CONTRIBUTING.md` 与 `.opencode/**`，运行确定性脚本
`.github/scripts/policy-audit.py`：**零 LLM 调用、零每日配额消耗**；纯策略
PR 会直接跳过安装 `@opencode/cli@2.6.7`。

评论标题：`<h3>PR Review — Policy Audit (deterministic)</h3>`。
判定行恒为静态文本：`**Verdict: HUMAN_ACK_REQUIRED**`（绝不输出 `PASS` 或
`NEEDS_CHANGES`）。
末尾车道标记：
`<!-- pr-review-bot {"head":"<40 位 sha>","lane":"policy","verdict":"human-ack-required","complete":true} -->`
（脚本降级时为 `"complete":false`）。

六项确定性检查：

1. **逐文件状态与分类表** —— 输出状态、`+Add`/`-Del` 与分类标签
   （`scope-expansion`、`file-added`、`file-removed`、`file-renamed`、
   `rule-weakened`、`rule-added`、`routine-sync`、`policy-edit`）。
2. **不可见字符与 Unicode 隐写扫描** —— 精确检测零宽字符（`U+200B`、
   `U+200C`、`U+200D`、`U+FEFF`、`U+2060`、`U+00AD`）、双向控制符
   （`U+202A`–`U+202E`、`U+2066`–`U+2069`、`U+200E`–`U+200F`、`U+061C`）
   及 Unicode 标签字符（`U+E0000`–`U+E007F`）并附带安全 ASCII 解码预览。
3. **密钥形态、个人主目录路径与 RFC1918 地址扫描** —— 仅扫描 diff 新增行；
   **绝不回显匹配到的密钥值**；排除 RFC 5737 文档网段、占位用户名及带标注的
   合成样例。
4. **提示注入短语与隐藏 HTML 注释扫描** —— 标记祈使注入短语与隐藏指令
   （`high`），并提示 Markdown 中的普通 HTML 注释（`medium`）。
5. **未披露策略变更检查** —— 核对 PR 标题、正文或提交信息是否提及变更的策
   略文件或相关文档/版本同步关键词。
6. **章节级标题 diff 摘要** —— 提取 Markdown ATX 标题及 `.opencode/agent/*.md`
   YAML frontmatter 键，汇总新增/删除标题与各章节 `+N/-M` 行变更。

**明确边界说明：** 判断重写后的自然语言规则是否在语义上悄悄放松了评审意图，
**不在机器评审范围内**。确定性扫描无发现并不代表批准，仍必须由人类审阅 diff
并确认。

## 评论契约与多车道标记

- 每条新完成的车道按固定顺序独立发表顶层评论：**`normal` → `security` → `policy`**。
- 后处理步骤（`postcomments`）在每条评论顶部确定性注入统一的 `**Coverage:**`
  覆盖矩阵、`**Lane:**` 行、统一格式覆盖文件清单（≤5 个文件单行展示，>5 个
  文件折叠 `<details>` 且上限 200 条），以及权威 `**Previous reviewed HEAD:**`。
- 每条评论结尾附加紧凑单行 JSON 标记（`separators=(",",":")`）；整次运行的
  最后一条评论追加运行账本标记：
  `<!-- pr-review-bot-run {"head":"<40 位 sha>","complete":true|false,"cfg":"sec=<review|skip>,pol=<review|skip>","lanes":{"normal":"<state>","security":"<state>","policy":"<state>"}} -->`
  （规范状态值：`none`、`pass`、`needs-changes`、`human-ack-required`、
  `skipped`、`capped:daily cap`、`failed:timeout`、`failed:API error`、
  `failed:config`、`failed:infra`）。
- 无论正文语言如何，判定关键词（`PASS`、`NEEDS_CHANGES`、`HUMAN_ACK_REQUIRED`）、
  结构标签与元数据标记恒为英文。
- 每条评论均受 58,000 字符安全截断保护，确保末尾标记永不被 GitHub
  65,536 字符上限截断。

## 重新触发评审

- 在 PR 上评论 `/review`（首行精确匹配）—— 需要写权限；会绕过 HEAD 去重与
  断点续跑（`prior_lanes`），重跑所有相关车道；LLM 车道仍受每日上限约束。
- `gh workflow run pr-review.yml -f pr_number=N` —— 语义相同，用于试点与
  恢复。

## 跳过行为与分车道路由（跳过不是失败）

| 场景 | 行为 |
| --- | --- |
| Fork PR / 缺少 secret | 运行成功并输出通知；无评论（fork 运行 token 只读） |
| 草稿 PR | 跳过 |
| 无写权限用户评论 `/review` | 静默忽略 |
| PR 仅触及配置跳过车道（`security_lane: skip` / `policy_lane: skip`） | 发表 `<h3>PR Review — Lane Skipped (Config)</h3>`，写明配置项与覆盖文件清单，要求人工评审（0 配额） |
| 混合 PR 中部分车道配置为 `skip` | 其余启用的车道照常执行并发表评论，评论顶部附带 `Not reviewed (config skip)` 提示 |
| PR 同时触及代码与信任边界/策略文件（默认均为 `review`） | 按三车道独立路由并分别发表评论，不再整单跳过 |
| 同一 HEAD 已在相同 `cfg` 下完整评审（`complete:true`） | 自动事件跳过（去重）；部分失败的自动事件仅补跑缺失或降级车道；`/review` 绕过去重 |
| 触发前已达每日上限 | 自动事件静默跳过；手动 `/review` 发一行上限提示 |
| 运行中并发触发每日上限竞争（`cap_remaining` 耗尽） | 确定性 `policy` 照常运行（0 配额）；未获预算的 LLM 车道发布 `not reviewed: <lane> (daily cap)` 通知、`complete:false` 并使检查变红（`blocking_failed=true`） |

## 每仓库配置（`.github/review-bot.yml`）

扁平 `key: value` YAML；所有字段可选；列表值用逗号分隔。配置始终由 `gate`
从 **base ref** 读取，因此 PR 无法通过修改 `.github/review-bot.yml` 来削弱
对自身的评审。

| 字段 | 取值 | 默认 | 含义 |
| --- | --- | --- | --- |
| `language` | `en` / `zh-CN` | 公开仓 `en`，私有仓 `zh-CN` | 评论正文语言；判定关键词与元数据行恒为英文 |
| `daily_cap` | 整数 0–100 | `15` | 每个 UTC 日最多发布的 LLM 评审评论数（`normal` + `security`；`policy` 占 0 单位） |
| `hygiene_lane` | `on` / `off` | `on` | 启用 `normal` 的车道 B |
| `hygiene_severity_floor` | `critical`/`high`/`medium`/`low` | `high` | 低于下限的发现只进日志，不进评论 |
| `security_lane` | `review` / `skip` | `review` | 对 `.github/` 信任边界文件运行安全 LLM 车道（`review`）或发布配置跳过提示（`skip`）；非法值默认 fail-closed 为 `review` |
| `policy_lane` | `review` / `skip` | `review` | 对 `AGENTS.md`、`CONTRIBUTING.md`、`.opencode/**` 运行确定性 Python 审计（`review`，0 配额）或发布配置跳过提示（`skip`）；非法值默认 fail-closed 为 `review` |
| `skip_dependabot` | `true` / `false` | `false` | 跳过 Dependabot PR |
| `guidance_paths` | 逗号分隔路径 | `AGENTS.md` | 从 base ref 取作评审指南的文件 |
| `model` | `provider/model` | `deepseek/deepseek-flash` | LLM 车道评审模型；换模型 = 改这一行 + 换对应 secret |
| `timeout_minutes` | 10–28 | `25` | 单个 LLM 车道上限（位于 `65` 分钟 job 硬上限内的 `58m` 可用墙钟预算 + `7m` 尾部缓冲） |

## 失败模式（可见，绝不静默）与结果强制

- **阻塞型失败（`blocking_failed=true`）：** 当 LLM 车道（`normal` /
  `security`）失败或被上限截断，或前置基础设施失败时，`postcomments` 发布
  `<h3>PR Review — Incomplete Coverage</h3>`（部分成功）或
  `<h3>PR Review — Not Reviewed</h3>`（无新成功车道），逐条列出未覆盖车道
  与文件清单；随后 `enforce_outcome` 以状态 `1` 退出。失败类别包括：
  `API error`（密钥无效、厂商 4xx/5xx、余额不足）、`timeout`（墙钟截止或
  剩余预算不足 60 秒，不重试）、`config`（配置非法、模型未知、输出或标记
  不合约）、`daily cap`（并发上限竞争）与 `infra`（checkout/API/预取/CLI
  安装故障）。
- **非阻塞策略降级（`policy_degraded=true`）：** 若 `.github/scripts/policy-audit.py`
  崩溃或仅 `policy` 受预取故障影响，工作流输出 `::warning::` 并写入
  Actions 摘要，发布降级版 `<h3>PR Review — Policy Audit (deterministic)</h3>`
  人工评审通知（`"complete":false`、`lanes.policy="failed:infra"`），但作业
  **以 `0`（绿）退出**，避免非阻塞脚本故障误红建议性检查。由于 `gate` 提取
  `prior_lanes` 时会忽略 `"complete":false`，后续自动事件会自动重跑策略审计。
- **兜底失败通知（`Failure notice`）：** 若在 `postcomments` 发布通知前即
  发生故障，Step 14 会根据步骤结果智能分类：`review-failure-class` 非空、
  `lanes` 未成功或任意前置步骤为 `failure`/`cancelled` 时一律归类为 `infra`；
  仅在 `lanes` 成功之后无分类文件超时时才归类为 `timeout`，发布
  `Review unavailable (<class>) — see the Actions run.`。被并发取消
  （`!cancelled()`）或发生 HEAD 漂移的运行静默退出，不发过期通知。
- 失败与跳过通知均不带 LLM 标记，消耗 **0** 每日配额。

## 墙钟超时预算

- `review` 作业硬上限为 **`65` 分钟（`3900s`）**。
- `gate` 在最开始记录 `JOB_START_EPOCH`，将排队、检出、预取与 CLI 安装耗时
  全部计入。
- 两个 LLM 车道（先 `security` 后 `normal`）各自在开始时基于
  `JOB_START_EPOCH + 3480`（`58m` 可用 LLM 预算，预留 **`420s` / `7m`** 给
  确定性 `run_policy`、`--kill-after=30s` 宽限期、`postcomments`、
  `enforce_outcome` 与 `Failure notice`）一次性计算绝对截止时间，上限为
  `timeout_minutes` 且**不做向上钳制**（第 2–3 次重试单次上限 `300s`）。
- 若某 LLM 车道可用预算不足 `60s`，立即记为 `failed:timeout` 退出，保住尾部
  缓冲，确保评论与覆盖通知在 runner 硬杀前完成发布。

## 信任边界

策略文件与 `.github/` 信任边界文件不再触发整单跳过，而是分别进入只读沙箱
`security` 车道与零 LLM 的确定性 `policy` 车道。运行任何 LLM 前，Step 5
（`neutralize`）会清理工作区中的 `.opencode`、`.claude`、`.opencode-agent`
及深度 ≤4 的所有 `AGENTS*.md`、`CLAUDE*.md`、`CONTEXT.md`、`*opencode.json(c)`，
所有评审上下文均通过 git 对象固定在精确的 HEAD/BASE 提交上。评审配置始终从
base ref 读取，因此 PR 无法放松针对自身的评审。
