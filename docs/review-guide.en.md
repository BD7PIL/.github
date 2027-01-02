# PR Review Bot — Reviewer Guide (English)

The authoritative runtime rubrics live in the agent templates
(`.opencode/agent/pr-review-bot.md` and `.opencode/agent/pr-review-security.md`)
plus the deterministic auditor (`.github/scripts/policy-audit.py`), all
embedded verbatim in the reusable workflow (`.github/workflows/pr-review.yml`).
This guide is the human-facing mirror of that behavior. The Chinese counterpart
is [`review-guide.zh-CN.md`](review-guide.zh-CN.md); the English text is
authoritative.

## What the bot is

- Automated pull request review posted by `github-actions[bot]` through the
  reusable workflow (`.github/workflows/pr-review.yml` in this repository),
  using **three-lane routing** so trust-boundary or policy edits never cause
  unrelated application files to lose review coverage.
- The LLM lanes (`normal` and `security`) run through the **opencode CLI**
  (pinned `@opencode/cli@2.6.7`) calling the **DeepSeek official pay-as-you-go
  API** (`deepseek/deepseek-flash` by default; switchable per repository with
  one `model:` line, see the config reference below).
- The `policy` lane runs **deterministic Python** (`.github/scripts/policy-audit.py`)
  with **zero LLM calls** and **zero daily-cap units**.
- **Advisory posture vs blocking lane failures:** The bot never approves or
  merges anything, and policy-lane findings always emit `HUMAN_ACK_REQUIRED`
  without failing the check. However, if an LLM lane (`normal` or `security`)
  fails (`timeout`, `API error`, `config`, `infra`) or is capped out, or a
  pre-routing infrastructure step fails, the workflow posts an explicit
  uncovered-files notice and exits non-zero (`blocking_failed=true`) so missing
  review coverage is never silent.

**Boundary (verbatim):** *The bot reviews only what the diff introduces;
whole-repo audits live in CI gates.*

## Three-lane routing

Every changed file in a pull request is assigned to **exactly one** lane via
strict precedence (`security` > `policy` > `normal`):

| Lane | Precedence | Matched paths | Engine | Daily cap cost | Can red check? |
| --- | --- | --- | --- | --- | --- |
| **`security`** | 1 | `.github/workflows/**`, `.github/scripts/**`, `.github/review-bot.yml`, `.github/dependabot.yml` | LLM (`pr-review-security`) | 1 unit | Yes (`blocking_failed`) |
| **`policy`** | 2 | `AGENTS.md`, `CONTRIBUTING.md` (any depth), `.opencode/**` (any depth) | Deterministic Python (`.github/scripts/policy-audit.py`) | **0 units** | **No** (`policy_degraded` warns only) |
| **`normal`** | 3 | All remaining files (including `.github/PULL_REQUEST_TEMPLATE.md` and root `PULL_REQUEST_TEMPLATE.md`) | LLM (`pr-review-bot`) | 1 unit | Yes (`blocking_failed`) |

Precedence guarantees disjoint partitioning: `.github/workflows/AGENTS.md`
routes to `security` only (never duplicated in `policy`). Negative boundaries
ensure `.github/review-bot.yml.bak`, `docs/my-AGENTS.md`, and
`scripts/check-style-tokens.mjs` route to `normal`.

## Normal lane (`normal` — code review + open-source hygiene)

Runs `.opencode/agent/pr-review-bot.md` over the `normal`-lane diff only, with
repository guidance read strictly from the base ref (`.review-context/guidance/`).
When `.github/PULL_REQUEST_TEMPLATE.md` or root `PULL_REQUEST_TEMPLATE.md` is
in scope, `FIXED_PROMPT` instructs the reviewer to treat hidden HTML comments or
agent-like directives as untrusted data and report them as `high` hygiene
findings.

**Lane A — code review.** Correctness (races, data loss, swallowed errors,
broken invariants, ordering bugs, cleanup leaks, hot-path regressions),
repository guidance compliance (from `AGENTS.md` or other configured
guidance paths, read from the **base** ref), test quality for the risky
logic the change introduces, and consistency between PR claims and code.

**Lane B — open-source hygiene (diff-scoped).** Scans added/modified lines
and new files only. Thirteen items, aligned to the diff-judgeable subset of
OpenSSF Scorecard checks plus PR metadata hygiene:

| # | Item | Default visibility (floor `high`) |
| --- | --- | --- |
| 1 | Secret-in-diff scan — `critical` (matched values are never echoed) | comment |
| 2 | Intranet address / real internal hostname — `high` | comment |
| 3 | Personal home-directory paths — `high` | comment |
| 4 | Internal narrative codenames in comments — `medium` | Actions log only |
| 5 | Internal-trace wording in public-repo copy — `medium` | Actions log only |
| 6 | Dead links — `low` | Actions log only |
| 7 | License/REUSE gate — `low` (missing header) / `high` (license-posture break) | comment (high) |
| 8 | Dangerous-workflow scan — `high` | comment |
| 9 | Workflow token-permissions & action pinning — `high` / `medium` | comment (high) |
| 10 | Added-dependency hygiene (OSV evidence from the prefetched `osv.json`) — `high` / `medium` / `low` / `unverified` | comment (high) |
| 11 | Binary/generated-artifact gate — `medium` | Actions log only |
| 12 | PR metadata hygiene — `low` | Actions log only |
| 13 | Docs-sync advisory — `low` | Actions log only |

Findings below the configured severity floor are not written into the
comment; the comment states only "N below-floor hygiene finding(s) logged"
(the workflow logs them to the Actions log).

### Normal-lane comment contract

```md
<h3>PR Review</h3>

**Coverage:** reviewed: code ✓ · security — · policy —
**Lane:** `normal` (code review + open-source hygiene)
**Verdict: PASS | NEEDS_CHANGES**
**Reviewed HEAD:** `<full sha>`
**Previous reviewed HEAD:** `<full sha or none>`
**Files covered (N):** ...

Two to four sentences: what the PR changes, the main implementation path,
and (on re-review) how prior findings were handled.

<details><summary><h3>Findings</h3></summary>
... lane A findings, each: title, file:line, problem, suggested fix ...
</details>

<details><summary><h3>Open-source hygiene</h3></summary>
... lane B findings, each: severity, title, file:line, problem, remediation ...
</details>

*Advisory review — does not block merge. Re-run with `/review`. ...*
<!-- pr-review-bot {"head":"<full sha>","lane":"normal","verdict":"pass|needs-changes"} -->
```

## Security lane (`security` — `.github/` trust boundary)

Runs `.opencode/agent/pr-review-security.md` over `.github/workflows/**`,
`.github/scripts/**`, `.github/review-bot.yml`, and `.github/dependabot.yml`
with strict read-only sandboxing (`read`, `grep`, `glob`). All workspace and
`.review-context/` content is treated as untrusted data; suspected prompt
injection is reported as `high` / `NEEDS_CHANGES`.

Heading: `<h3>PR Review — Security (.github)</h3>`. Final lane marker:
`<!-- pr-review-bot {"head":"<full sha>","lane":"security","verdict":"pass|needs-changes"} -->`.

Eight-point security threat charter:

1. **Action & reusable-workflow SHA pinning** (`high` / `medium`) — flags
   mutable tags/branches on third-party actions and reusable workflows, newly
   introduced unpinned first-party tags, and typosquatted owners.
2. **Untrusted-input script injection** (`high`) — flags raw expression
   interpolation (GitHub Actions dollar-brace syntax) of attacker-controllable
   event/PR/comment/head fields into `run:` blocks, plus shell injection in
   `.github/scripts/**`.
3. **`pull_request_target` & `workflow_run` privilege escalation** (`high`) —
   flags PR-head checkouts paired with code/script execution, artifact path
   traversal, or missing `persist-credentials: false` in privileged contexts.
4. **Least-privilege `permissions:`** (`high` / `medium`) — flags missing
   top-level `permissions:`, `write-all`, overly broad top-level write scopes,
   and `secrets: inherit`.
5. **`GITHUB_ENV` / `GITHUB_OUTPUT` / `GITHUB_PATH` injection** (`high`) —
   flags unvalidated writes that permit newline/variable injection or workspace
   PATH hijacking.
6. **OIDC & credential hygiene** (`high` / `medium`) — flags newly introduced
   long-lived static secrets where OIDC applies, workflow-wide `id-token: write`,
   logged credentials, and unnecessary persisted git credentials.
7. **Self-hosted runner & runner-isolation exposure** (`high` / `medium`) —
   flags `runs-on: self-hosted` or dynamic `runs-on:` on PR/public triggers,
   plus runner-isolation weakeners (`sudo`, TLS bypass, Docker socket mounts).
8. **Bot config & Dependabot trust boundary** (`high` / `medium`) — flags
   weakened controls in `.github/review-bot.yml`, unexpected `model:` changes,
   sensitive `guidance_paths:` additions, and insecure `.github/dependabot.yml`
   settings.

## Policy lane (`policy` — deterministic Python audit)

Runs `.github/scripts/policy-audit.py` over `AGENTS.md`, `CONTRIBUTING.md`,
and `.opencode/**` with **zero LLM calls** and **zero daily-cap units**.
Policy-only PRs skip installing `@opencode/cli@2.6.7` completely.

Heading: `<h3>PR Review — Policy Audit (deterministic)</h3>`.
Verdict: always static `**Verdict: HUMAN_ACK_REQUIRED**` (never `PASS` or
`NEEDS_CHANGES`).
Final lane marker:
`<!-- pr-review-bot {"head":"<full sha>","lane":"policy","verdict":"human-ack-required","complete":true} -->`
(or `"complete":false` if the audit script degraded).

Six deterministic checks:

1. **Per-file status & classification table** — exact status, `+Add`/`-Del`,
   and tags (`scope-expansion`, `file-added`, `file-removed`, `file-renamed`,
   `rule-weakened`, `rule-added`, `routine-sync`, `policy-edit`).
2. **Invisible-character & Unicode smuggling scan** — detects zero-width
   characters (`U+200B`, `U+200C`, `U+200D`, `U+FEFF`, `U+2060`, `U+00AD`),
   bidirectional controls (`U+202A`–`U+202E`, `U+2066`–`U+2069`, `U+200E`–`U+200F`,
   `U+061C`), and Unicode tag characters (`U+E0000`–`U+E007F`) with safe ASCII
   decoded preview.
3. **Secret-shaped strings, personal home paths & RFC1918 literals** — scans
   diff-introduced lines; secret values are **never echoed**; excludes RFC 5737
   documentation ranges, placeholder usernames, and labeled synthetic examples.
4. **Prompt-injection phrases & hidden HTML comments** — flags imperative
   injection phrases and hidden directives (`high`) plus informational Markdown
   HTML comments (`medium`).
5. **Undisclosed policy-change check** — verifies whether changed policy files
   or docs/version/policy keywords appear in the PR title, body, or commits.
6. **Section-level heading diff summary** — reports added/removed ATX headings,
   YAML frontmatter key diffs (for `.opencode/agent/*.md`), and modified
   sections with `+N/-M` line deltas.

**Explicit non-goal:** Semantic judgement of whether rewritten prose subtly
weakens review guidance intent is **out of machine scope**. Absence of
deterministic findings does not constitute approval — a human must always
inspect the diff and acknowledge.

### Multi-lane comments & markers

- Each newly completed lane posts its own top-level comment in canonical order:
  **`normal` → `security` → `policy`**.
- The workflow post-processor (`postcomments`) deterministically injects the
  identical `**Coverage:**` matrix line, `**Lane:**` line, unified covered-file
  list (inline up to 5 files; collapsed `<details>` capped at 200 paths beyond
  5), and authoritative `**Previous reviewed HEAD:**` line into every comment.
- Normalized compact JSON markers (`separators=(",",":")`) are appended at the
  end of each comment; the final comment of a run also appends the
  run-completion ledger marker:
  `<!-- pr-review-bot-run {"head":"<sha>","complete":true|false,"cfg":"sec=<review|skip>,pol=<review|skip>","lanes":{"normal":"<state>","security":"<state>","policy":"<state>"}} -->`
  (canonical lane states: `none`, `pass`, `needs-changes`, `human-ack-required`,
  `skipped`, `capped:daily cap`, `failed:timeout`, `failed:API error`,
  `failed:config`, `failed:infra`).
- Verdict keywords, structural labels, and marker lines stay English regardless
  of configured prose language.
- Every posted comment enforces a 58,000-character safe truncation guard so
  final HTML markers are never truncated by GitHub's 65,536-character limit.

## Re-running a review

- Comment `/review` as the **exact first line** of the comment (requires
  write access on the repository). Manual reruns bypass head-SHA dedupe and
  partial-run lane resume (`prior_lanes`), re-running every applicable lane,
  and still respect the daily cap for LLM lanes.
- Dispatch: `gh workflow run pr-review.yml -f pr_number=<N>` (requires write
  access).

## Skip behavior & partial-run routing (a skip is not a failure)

| Situation | Behavior |
| --- | --- |
| Fork PR / secret missing | run succeeds with a notice; no comment (read-only token) |
| Draft PR | skipped |
| Commenter without write access comments `/review` | silently ignored |
| PR touches only config-skipped lane(s) (`security_lane: skip` / `policy_lane: skip`) | posts `<h3>PR Review — Lane Skipped (Config)</h3>` naming the config key and covered files — human review required (0 cap units) |
| Mixed PR with one lane set to `skip` in config (e.g. `policy_lane: skip`) | remaining active lane(s) still run and post normally; each comment includes an inline `Not reviewed (config skip)` callout listing skipped files |
| PR touches trust-boundary / policy + code files (default `review`) | **three-lane routing** — no blanket skip; each lane runs independently and posts its own comment (`normal`, `security`, `policy`) |
| Head already reviewed across all required lanes (same SHA + same `cfg` + `complete:true`) | skipped (dedupe); partial-failure auto-events resume only missing/non-degraded lanes; `/review` bypasses dedupe |
| Daily cap reached before `review` | automatic events skip silently; manual `/review` posts a one-line cap notice |
| Concurrent daily-cap race (`cap_remaining` exhausted mid-run) | deterministic `policy` still runs (0 cap units); unbudgeted LLM lanes post explicit `not reviewed: <lane> (daily cap)` notices with `complete:false` and red the check (`blocking_failed=true`) |

## Visible failures & outcome enforcement

- **Blocking failures (`blocking_failed=true`):** When an LLM lane (`normal` or
  `security`) fails or is capped out, or a pre-LLM infrastructure step fails,
  `postcomments` posts an explicit fail-closed notice naming every uncovered
  lane and file list:
  - `<h3>PR Review — Incomplete Coverage</h3>` when at least one new lane also
    succeeded in the same run, or
  - `<h3>PR Review — Not Reviewed</h3>` when no new lane succeeded.
  Then `enforce_outcome` exits non-zero (`1`). Failure classes: **API error**
  (invalid key, provider 4xx/5xx after bounded retries, insufficient balance),
  **timeout** (per-lane wall-clock deadline or `< 60s` remaining budget; never
  retried), **config** (invalid `review-bot.yml`, unknown model string,
  malformed agent output or marker contract violation), **daily cap** (partial
  cap race), **infra** (checkout, GitHub API, prefetch, or CLI install fault).
- **Non-blocking policy degradation (`policy_degraded=true`):** If
  `.github/scripts/policy-audit.py` crashes or `prefetch` fails while only
  `policy` is affected, the workflow emits `::warning::` + a step summary
  entry, posts the degraded `<h3>PR Review — Policy Audit (deterministic)</h3>`
  human-review notice (`"complete":false`, `lanes.policy="failed:infra"`), and
  **exits `0`** (green) so non-blocking script glitches do not red advisory
  checks. Subsequent auto-events re-audit policy because `gate` ignores
  `"complete":false` markers when computing `prior_lanes`.
- **Pre-`postcomments` fallback (`Failure notice`):** If `checkout`, `lanes`,
  or `postcomments` fails before posting a notice, Step 14 posts
  `Review unavailable (<class>) — see the Actions run.` with outcome-aware
  classification (`infra` whenever `$RUNNER_TEMP/review-failure-class` is
  non-empty, `lanes` did not succeed, or any upstream step failed/cancelled;
  `timeout` only for unclassed post-`lanes` timeouts). Cancelled runs
  (`!cancelled()`) and drifted HEADs exit quietly without posting stale notices.
- Failure and skip notices carry no LLM marker and consume **0** daily-cap
  units.

## Per-repository configuration (`.github/review-bot.yml`)

Flat `key: value` YAML; scalars only; list values comma-separated. Always read
from the **base ref** in `gate`, so a PR editing `.github/review-bot.yml`
cannot weaken its own review.

| Field | Allowed | Default | Meaning |
| --- | --- | --- | --- |
| `language` | `en` \| `zh-CN` | `en` (public) / `zh-CN` (private) | Prose language; verdict keywords and markers stay English |
| `daily_cap` | 0–100 | `15` | Max posted LLM review comments (`normal` + `security`) per repo per UTC day (`policy` = 0 units) |
| `hygiene_lane` | `on` \| `off` | `on` | Enables lane B in `normal` |
| `hygiene_severity_floor` | `critical`/`high`/`medium`/`low` | `high` | Below-floor lane-B findings go to the Actions log only |
| `security_lane` | `review` \| `skip` | `review` | Runs `.opencode/agent/pr-review-security.md` (`review`) or posts config-skip notice (`skip`) for `.github/` trust-boundary files; invalid values fail closed to `review` |
| `policy_lane` | `review` \| `skip` | `review` | Runs deterministic `.github/scripts/policy-audit.py` (`review`, 0 cap units) or posts config-skip notice (`skip`) for `AGENTS.md`, `CONTRIBUTING.md`, `.opencode/**`; invalid values fail closed to `review` |
| `skip_dependabot` | `true` \| `false` | `false` | Skip Dependabot PRs (default reviews them) |
| `guidance_paths` | comma-separated paths | `AGENTS.md` | Guidance files fetched from the base ref |
| `model` | `provider/model` | `deepseek/deepseek-flash` | Governs the review model for LLM lanes; switching = this one line + the matching secret |
| `timeout_minutes` | 10–28 | `25` | Per-LLM-lane cap within wall-clock budget (`58m` usable + `7m` reserved tail inside the `65` min job hard cap) |

### Wall-clock timeout budgeting

- The `review` job hard timeout is **`65` minutes (`3900s`)**.
- `gate` stamps `JOB_START_EPOCH` before `review` starts, accounting for runner
  queue, checkout, prefetch, and CLI install overhead.
- Each LLM lane (`security`, then `normal`) computes a single wall-clock
  deadline once against `JOB_START_EPOCH + 3480` (`58m` usable LLM budget,
  reserving **`420s` / `7m`** for deterministic `run_policy`, `--kill-after=30s`
  grace periods, `postcomments`, `enforce_outcome`, and `Failure notice`),
  capped at `timeout_minutes` with **no upward floor clamp** (retries 2–3 are
  capped at `300s` each).
- If fewer than `60s` remain for an LLM lane, it exits `failed:timeout`
  immediately to preserve the tail buffer so comments and coverage notices
  always finish posting before the runner hard kill.

## Governance of this central repository

The central repository (`BD7PIL/.github`) is intentionally **not** reviewed by
the bot: it does not carry a caller workflow. Its protection is the
`pr-first-main-protection` ruleset, the static & offline test gates in `ci.yml`
(`actionlint` + `shellcheck`, `zizmor`, LF verification, triple byte-for-byte
sync-check, `py_compile`, `shellcheck` on onboarding script, offline unit tests
T1–T18), and human review by the foreman before any merge. All consumer
repositories pin `templates/caller-pr-review.yml` to a 40-character commit SHA,
and all changes to this repository go through pull requests.
