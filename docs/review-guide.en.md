# PR Review Bot — Reviewer Guide (English)

The authoritative runtime rubric lives in the agent template
(`.opencode/agent/pr-review-bot.md`) and is embedded in the reusable
workflow. This guide is the human-facing mirror of that rubric. The
Chinese counterpart is [`review-guide.zh-CN.md`](review-guide.zh-CN.md);
the English text is authoritative.

## What the bot is

- One advisory review comment per pull request, posted by
  `github-actions[bot]` through the reusable workflow
  (`.github/workflows/pr-review.yml` in this repository).
- The review model runs through the **opencode CLI** (pinned
  `@opencode/cli@2.6.7`) calling the **DeepSeek official pay-as-you-go API**
  (`deepseek/deepseek-flash` by default; switchable per repository with one
  `model:` line, see the config reference below).
- The bot **never blocks, approves, or merges anything**. There is no
  required check and no label machinery. The foreman verifies the PR against
  its acceptance criteria and merges on their own judgement.

**Boundary (verbatim):** *The bot reviews only what the diff introduces;
whole-repo audits live in CI gates.*

## The two lanes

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

## The review comment

```md
<h3>PR Review</h3>

**Verdict: PASS | NEEDS_CHANGES**
**Reviewed HEAD:** `<full sha>`
**Previous reviewed HEAD:** `<full sha or none>`

Two to four sentences: what the PR changes, the main implementation path,
and (on re-review) how prior findings were handled.

<details><summary><h3>Findings</h3></summary>
... lane A findings, each: title, file:line, problem, suggested fix ...
</details>

<details><summary><h3>Open-source hygiene</h3></summary>
... lane B findings, each: severity, title, file:line, problem, remediation ...
</details>

*Advisory review — does not block merge. Re-run with `/review`. ...*
<!-- pr-review-bot {"head":"<full sha>","verdict":"pass|needs-changes"} -->
```

- Verdict keywords, structural labels, and the final marker line stay
  English regardless of the configured prose language.
- `needs-changes` = a concrete defect the diff should fix before merge;
  `note` = real but minor. Any `critical`/`high` lane-B finding forces
  `NEEDS_CHANGES`; otherwise `NEEDS_CHANGES` appears only for lane-A
  `needs-changes` findings.
- The final marker line is a workflow contract (dedupe + daily-cap counting
  key off it).

## Re-running a review

- Comment `/review` as the **exact first line** of the comment (requires
  write access on the repository). Manual reruns bypass the head-SHA dedupe
  but still count toward the daily cap.
- Dispatch: `gh workflow run pr-review.yml -f pr_number=<N>` (requires write
  access).

## Skip behavior (a skip is not a failure)

| Situation | Behavior |
| --- | --- |
| Fork PR / secret missing | run succeeds with a notice; no comment (read-only token) |
| Draft PR | skipped |
| Commenter without write access comments `/review` | silently ignored |
| PR touches `.github/workflows/`, `.github/scripts/`, `.opencode/`, `AGENTS.md`, `CONTRIBUTING.md`, `.github/review-bot.yml`, `.github/dependabot.yml`, or the PR template | skipped with an explanation comment — a human must review policy changes |
| Head already reviewed (same SHA) | skipped (dedupe); `/review` bypasses |
| Daily cap reached | automatic events skip silently; manual gets a one-line notice |

## Visible failures

If a review attempt ultimately fails, the PR receives one short line —
`Review unavailable (<class>) — see the Actions run.` — and the run exits
non-zero. Classes: **API error** (invalid key, provider 4xx/5xx after
bounded retries, insufficient balance), **timeout** (inner 25-minute limit;
never retried), **config** (invalid `review-bot.yml`, unknown model string,
malformed agent output), **infra** (checkout or GitHub API faults; retried
once). Failure comments carry no marker and never count toward the cap.

## Per-repository configuration (`.github/review-bot.yml`)

Flat `key: value` YAML; scalars only; list values comma-separated.

| Field | Allowed | Default | Meaning |
| --- | --- | --- | --- |
| `language` | `en` \| `zh-CN` | `en` (public) / `zh-CN` (private) | Prose language; verdict keywords and marker stay English |
| `daily_cap` | 0–100 | `15` | Max posted review comments per repo per UTC day |
| `hygiene_lane` | `on` \| `off` | `on` | Enables lane B |
| `hygiene_severity_floor` | `critical`/`high`/`medium`/`low` | `high` | Below-floor lane-B findings go to the Actions log only |
| `skip_dependabot` | `true` \| `false` | `false` | Skip Dependabot PRs (default reviews them) |
| `guidance_paths` | comma-separated paths | `AGENTS.md` | Guidance files fetched from the base ref |
| `model` | `provider/model` | `deepseek/deepseek-flash` | Governs the review model; switching = this one line + the matching secret |
| `timeout_minutes` | 10–28 | `25` | Inner review timeout; job-level hard cap stays 30 |

## Governance of this central repository

The central repository is intentionally **not** reviewed by the bot: any PR
touching `.github/workflows/` hits the sensitive-path self-skip, so the bot
never adjudicates changes to itself. Its protection is the
`pr-first-main-protection` ruleset, the static gates in `ci.yml`
(actionlint + zizmor + agent-template sync-check), and human review by the
foreman before any merge. All changes to this repository go through pull
requests.
