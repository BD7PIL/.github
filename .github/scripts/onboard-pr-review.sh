#!/usr/bin/env bash
# Onboard one repository onto the PR review bot.
#
# Usage:
#   onboard-pr-review.sh --repo BD7PIL/<name> [--language en|zh-CN]
#                        [--daily-cap N] [--ref <40-char-sha>]
#                        [--allow-branch-ref] [--skip-ruleset]
#                        [--skip-settings] [--dry-run]
#
# Idempotent: safe to re-run; completed steps are detected and skipped.
# Applies, in order:
#   1. caller workflow (.github/workflows/pr-review.yml) + review config
#      (.github/review-bot.yml) via the contents API (bootstrap writes bypass
#      the PR flow on purpose: the ruleset lands later in the same run);
#   2. DEEPSEEK_API_KEY secret in BOTH scopes (Actions + Dependabot) — the
#      value is read from the environment (or a hidden prompt) and piped to
#      stdin; it is never placed in argv or written to disk;
#   3. branch ruleset `pr-first-main-protection` (require PR, squash-only,
#      no force-push/deletion, admin bypass retained);
#   4. repo merge settings (squash only, delete branch on merge);
#   5. Actions enabled check;
#   6. one-time repo-settings checklist (9 items, per-item fault tolerance:
#      one failure never blocks the rest; 403/404 -> skip notice with the web
#      fallback path).
#
# Requires: gh (authenticated with repo+workflow scopes), jq, base64.

set -euo pipefail

REPO=""
LANGUAGE_OPT=""
DAILY_CAP_OPT=""
REF_OPT=""
ALLOW_BRANCH_REF=false
SKIP_RULESET=false
SKIP_SETTINGS=false
DRY_RUN=false

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CENTRAL_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
CALLER_SRC="$CENTRAL_ROOT/templates/caller-pr-review.yml"
DEFAULTS_SRC="$CENTRAL_ROOT/.github/review-bot.defaults.yml"
SCORECARD_PIN="23f22cd43608bae7a1f1fa2603d7314dee9538a5" # ossf/scorecard-action v2.6.0
TMPDIR_LOCAL="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_LOCAL"' EXIT

SUMMARY=""
record() { SUMMARY+="  $1"$'\n'; }

usage() {
  sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

fail() { printf 'error: %s\n' "$1" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="${2:-}"; shift 2 ;;
    --language) LANGUAGE_OPT="${2:-}"; shift 2 ;;
    --daily-cap) DAILY_CAP_OPT="${2:-}"; shift 2 ;;
    --ref) REF_OPT="${2:-}"; shift 2 ;;
    --allow-branch-ref) ALLOW_BRANCH_REF=true; shift ;;
    --skip-ruleset) SKIP_RULESET=true; shift ;;
    --skip-settings) SKIP_SETTINGS=true; shift ;;
    --dry-run) DRY_RUN=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage; fail "unknown argument: $1" ;;
  esac
done

[ -n "$REPO" ] || { usage; fail "--repo is required"; }
[ -z "$LANGUAGE_OPT" ] || case "$LANGUAGE_OPT" in en|zh-CN) ;; *) fail "--language must be en or zh-CN" ;; esac
[ -z "$DAILY_CAP_OPT" ] || case "$DAILY_CAP_OPT" in ''|*[!0-9]*) fail "--daily-cap must be an integer" ;; esac
[ -f "$CALLER_SRC" ] || fail "caller template not found: $CALLER_SRC (run from a BD7PIL/.github checkout)"

CALLER_TMP="$TMPDIR_LOCAL/caller-pr-review.yml"
if [ -n "$REF_OPT" ]; then
  if [ "$ALLOW_BRANCH_REF" = "false" ]; then
    printf '%s' "$REF_OPT" | grep -Eq '^[0-9a-f]{40}$' || fail "--ref must be a 40-char lowercase hex SHA (or pass --allow-branch-ref)"
  else
    printf '%s' "$REF_OPT" | grep -Eq '^[A-Za-z0-9._/-]+$' || fail "--ref contains invalid characters"
  fi
  TARGET_REF="$REF_OPT"
else
  TARGET_REF="$(tr -d '\r' < "$CALLER_SRC" | sed -nE 's|^[[:space:]]*uses:[[:space:]]*BD7PIL/\.github/\.github/workflows/pr-review\.yml@([0-9a-f]{40})([[:space:]].*)?$|\1|p' | head -n 1)"
  [ -n "$TARGET_REF" ] || fail "caller template $CALLER_SRC is not pinned to a 40-char SHA (pass --ref <sha> to override)"
fi
sed -E "s|(uses:[[:space:]]*BD7PIL/\.github/\.github/workflows/pr-review\.yml)@[^[:space:]]+.*|\1@${TARGET_REF} # BD7PIL/.github main|" \
  "$CALLER_SRC" | tr -d '\r' > "$CALLER_TMP"

command -v gh >/dev/null 2>&1 || fail "gh CLI not found"
command -v jq >/dev/null 2>&1 || fail "jq not found"
command -v base64 >/dev/null 2>&1 || fail "base64 not found"
gh auth status >/dev/null 2>&1 || fail "gh is not authenticated"

DEFAULT_BRANCH="$(gh repo view "$REPO" --json defaultBranchRef --jq '.defaultBranchRef.name')"
VISIBILITY="$(gh repo view "$REPO" --json visibility --jq '.visibility' | tr '[:upper:]' '[:lower:]')"

printf 'Onboarding %s (default branch: %s, visibility: %s)%s\n' \
  "$REPO" "$DEFAULT_BRANCH" "$VISIBILITY" "$($DRY_RUN && printf ' [dry-run]' || printf '')"

# ---------------------------------------------------------------------------
# contents-API helper (idempotent create/update/skip)
# ---------------------------------------------------------------------------
put_file() { # $1=path  $2=source-file  $3=commit-message
  local path="$1" src="$2" msg="$3"
  local api="repos/$REPO/contents/$path"
  local existing="$TMPDIR_LOCAL/existing.json"
  if gh api "$api" > "$existing" 2>/dev/null; then
    gh api "$api" --jq '.content' 2>/dev/null | tr -d '\n' | base64 -d > "$TMPDIR_LOCAL/existing-content" 2>/dev/null || : > "$TMPDIR_LOCAL/existing-content"
    if cmp -s "$TMPDIR_LOCAL/existing-content" "$src"; then
      record "ok: $path already up to date"
      return 0
    fi
    local sha
    sha="$(jq -r '.sha' "$existing")"
    if $DRY_RUN; then
      record "plan: update $path"
    else
      gh api -X PUT "$api" -f message="$msg" -f content="$(base64 -w0 "$src")" -f sha="$sha" >/dev/null
      record "ok: updated $path"
    fi
  else
    if $DRY_RUN; then
      record "plan: create $path"
    else
      gh api -X PUT "$api" -f message="$msg" -f content="$(base64 -w0 "$src")" >/dev/null
      record "ok: created $path"
    fi
  fi
}

echo "== caller workflow + review config =="
put_file ".github/workflows/pr-review.yml" "$CALLER_TMP" "chore: sync PR review caller workflow from BD7PIL/.github@${TARGET_REF:0:7}"

CFG="$TMPDIR_LOCAL/review-bot.yml"
if [ -f "$DEFAULTS_SRC" ]; then
  cp "$DEFAULTS_SRC" "$CFG"
else
  printf 'language: en\ndaily_cap: 15\nhygiene_lane: on\nhygiene_severity_floor: high\nsecurity_lane: review\npolicy_lane: review\nskip_dependabot: false\nguidance_paths: AGENTS.md\nmodel: deepseek/deepseek-flash\ntimeout_minutes: 25\n' > "$CFG"
fi
CFG_LANG="$LANGUAGE_OPT"
if [ -z "$CFG_LANG" ]; then
  if [ "$VISIBILITY" = "private" ]; then CFG_LANG="zh-CN"; else CFG_LANG="en"; fi
fi
sed -i "s/^language: .*/language: $CFG_LANG/" "$CFG"
if [ -n "$DAILY_CAP_OPT" ]; then
  sed -i "s/^daily_cap: .*/daily_cap: $DAILY_CAP_OPT/" "$CFG"
fi
put_file ".github/review-bot.yml" "$CFG" "chore: set PR review bot config (language: $CFG_LANG)"

echo "== DEEPSEEK_API_KEY secret (Actions + Dependabot scopes) =="
if [ -z "${DEEPSEEK_API_KEY:-}" ]; then
  printf 'DEEPSEEK_API_KEY not exported; enter it (hidden input): '
  read -rs DEEPSEEK_API_KEY
  printf '\n'
fi
if [ -z "$DEEPSEEK_API_KEY" ]; then
  fail "DEEPSEEK_API_KEY is empty"
fi
if $DRY_RUN; then
  record "plan: set secret DEEPSEEK_API_KEY (Actions scope) + (Dependabot scope)"
else
  printf '%s' "$DEEPSEEK_API_KEY" | gh secret set DEEPSEEK_API_KEY --repo "$REPO" >/dev/null
  record "ok: secret set (Actions scope)"
  printf '%s' "$DEEPSEEK_API_KEY" | gh secret set DEEPSEEK_API_KEY --repo "$REPO" --app dependabot >/dev/null
  record "ok: secret set (Dependabot scope)"
  gh secret list --repo "$REPO" | grep -q '^DEEPSEEK_API_KEY' && record "ok: secret visible in Actions scope (name check)"
  gh secret list --repo "$REPO" --app dependabot | grep -q '^DEEPSEEK_API_KEY' && record "ok: secret visible in Dependabot scope (name check)"
fi
unset DEEPSEEK_API_KEY

echo "== branch ruleset pr-first-main-protection =="
RULESET_BODY="$(jq -n '
  {name: "pr-first-main-protection",
   target: "branch",
   enforcement: "active",
   conditions: {ref_name: {include: ["~DEFAULT_BRANCH"], exclude: []}},
   bypass_actors: [{actor_id: 5, actor_type: "RepositoryRole", bypass_mode: "always"}],
   rules: [
     {type: "deletion"},
     {type: "non_fast_forward"},
     {type: "pull_request",
      parameters: {required_approving_review_count: 0,
                   dismiss_stale_reviews_on_push: false,
                   require_code_owner_review: false,
                   require_last_push_approval: false,
                   required_review_thread_resolution: false,
                   allowed_merge_methods: ["squash"]}}
   ]}')"
if $SKIP_RULESET; then
  record "skipped: ruleset (--skip-ruleset)"
elif gh api "repos/$REPO/rulesets" --jq '.[].name' 2>/dev/null | grep -qx 'pr-first-main-protection'; then
  record "ok: ruleset pr-first-main-protection already exists"
else
  if $DRY_RUN; then
    record "plan: create ruleset pr-first-main-protection"
  else
    gh api -X POST "repos/$REPO/rulesets" -H "Accept: application/vnd.github+json" --input - <<< "$RULESET_BODY" >/dev/null
    record "ok: ruleset created (require PR, squash-only, no force-push/deletion, admin bypass retained)"
  fi
fi

echo "== repo merge settings =="
if $DRY_RUN; then
  record "plan: squash-only merges, delete branch on merge"
else
  gh api -X PATCH "repos/$REPO" \
    -F allow_squash_merge=true \
    -F allow_merge_commit=false \
    -F allow_rebase_merge=false \
    -F allow_update_branch=false \
    -F delete_branch_on_merge=true >/dev/null
  record "ok: squash-only merges, delete branch on merge"
fi

echo "== Actions enabled check =="
if gh api "repos/$REPO/actions/permissions" 2>/dev/null | jq -e '.enabled == true' >/dev/null 2>&1; then
  record "ok: Actions already enabled"
else
  if $DRY_RUN; then
    record "plan: enable Actions"
  else
    gh api -X PUT "repos/$REPO/actions/permissions" -F enabled=true >/dev/null
    record "ok: Actions enabled (was off)"
  fi
fi

# ---------------------------------------------------------------------------
# one-time repo-settings checklist (9 items, per-item fault tolerance)
# ---------------------------------------------------------------------------
echo "== one-time repo-settings checklist =="
if $SKIP_SETTINGS; then
  record "skipped: settings checklist (--skip-settings)"
else
  # 1. secret scanning + push protection
  sa="$(gh api "repos/$REPO" --jq '.security_and_analysis' 2>/dev/null || echo 'null')"
  ss="$(printf '%s' "$sa" | jq -r '.secret_scanning.status // "off"' 2>/dev/null || echo 'off')"
  pp="$(printf '%s' "$sa" | jq -r '.secret_scanning_push_protection.status // "off"' 2>/dev/null || echo 'off')"
  if [ "$ss" = "enabled" ] && [ "$pp" = "enabled" ]; then
    record "ok [1/9]: secret scanning + push protection already enabled"
  elif $DRY_RUN; then
    record "plan [1/9]: enable secret scanning + push protection"
  elif gh api -X PATCH "repos/$REPO" \
      -f 'security_and_analysis[secret_scanning][status]=enabled' \
      -f 'security_and_analysis[secret_scanning_push_protection][status]=enabled' >/dev/null 2>&1; then
    record "ok [1/9]: secret scanning + push protection enabled"
  else
    record "skip [1/9]: not API-accessible on this plan; web: Settings -> Code security and analysis"
  fi

  # 2. Dependabot alerts + security updates + version updates file
  if $DRY_RUN; then
    record "plan [2/9]: enable Dependabot alerts + automated security fixes"
  else
    if gh api -X PUT "repos/$REPO/vulnerability-alerts" >/dev/null 2>&1; then
      record "ok [2/9]: Dependabot alerts enabled"
    else
      record "skip [2/9]: Dependabot alerts not API-accessible; web: Settings -> Code security and analysis"
    fi
    if gh api -X PUT "repos/$REPO/automated-security-fixes" >/dev/null 2>&1; then
      record "ok [2/9]: automated security fixes enabled"
    else
      record "skip [2/9]: automated security fixes not API-accessible"
    fi
  fi
  DEPENDABOT_CFG="$TMPDIR_LOCAL/dependabot.yml"
  printf 'version: 2\nupdates:\n  - package-ecosystem: "github-actions"\n    directory: "/"\n    schedule:\n      interval: "weekly"\n' > "$DEPENDABOT_CFG"
  if gh api "repos/$REPO/contents/.github/dependabot.yml" >/dev/null 2>&1; then
    record "ok [2/9]: .github/dependabot.yml already present"
  else
    put_file ".github/dependabot.yml" "$DEPENDABOT_CFG" "chore: enable weekly github-actions version updates"
  fi

  # 3. CodeQL default setup
  cs_state="$(gh api "repos/$REPO/code-scanning/default-setup" --jq '.state' 2>/dev/null || echo 'unknown')"
  if [ "$cs_state" = "configured" ] || [ "$cs_state" = "configured-with-setup" ]; then
    record "ok [3/9]: CodeQL default setup already configured"
  elif $DRY_RUN; then
    record "plan [3/9]: configure CodeQL default setup"
  elif gh api -X PATCH "repos/$REPO/code-scanning/default-setup" -F state=configured -F query_suite=default >/dev/null 2>&1; then
    record "ok [3/9]: CodeQL default setup configured"
  else
    record "skip [3/9]: CodeQL default setup not API-accessible; web: Settings -> Advanced Security -> Default setup"
  fi

  # 4. branch protection (delivered by the ruleset above)
  record "ok [4/9]: branch protection delivered by the ruleset (require PR, squash-only, no force-push/deletion)"

  # 5. workflow permissions default read-only
  wf_perm="$(gh api "repos/$REPO/actions/permissions/workflow" --jq '.default_workflow_permissions' 2>/dev/null || echo 'unknown')"
  if [ "$wf_perm" = "read" ]; then
    record "ok [5/9]: default workflow permissions already read"
  elif $DRY_RUN; then
    record "plan [5/9]: set default workflow permissions to read"
  elif gh api -X PUT "repos/$REPO/actions/permissions/workflow" -F default_workflow_permissions=read >/dev/null 2>&1; then
    record "ok [5/9]: default workflow permissions set to read"
  else
    record "skip [5/9]: workflow permissions not API-accessible; web: Settings -> Actions -> General -> Workflow permissions"
  fi

  # 6. SECURITY.md + private vulnerability reporting
  SECURITY_MD="$TMPDIR_LOCAL/SECURITY.md"
  cat > "$SECURITY_MD" <<'SECMD'
# Security Policy

## Reporting a vulnerability

Use GitHub's private vulnerability reporting on this repository to disclose
security issues. Please do not open a public issue for an unfixed security
problem.

## Supported versions

Security fixes land on the default branch.
SECMD
  if gh api "repos/$REPO/contents/.github/SECURITY.md" >/dev/null 2>&1; then
    record "ok [6/9]: SECURITY.md already present"
  else
    put_file ".github/SECURITY.md" "$SECURITY_MD" "docs: add SECURITY.md (vulnerability reporting policy)"
  fi
  if gh api -X PUT "repos/$REPO/private-vulnerability-reporting" >/dev/null 2>&1; then
    record "ok [6/9]: private vulnerability reporting enabled"
  else
    record "skip [6/9]: private vulnerability reporting not available; web: Settings -> Code security -> Private vulnerability reporting"
  fi

  # 7. LICENSE + valid SPDX license in manifests
  if gh api "repos/$REPO/contents/LICENSE" >/dev/null 2>&1; then
    record "ok [7/9]: LICENSE already present"
  else
    LICENSE_TXT="$TMPDIR_LOCAL/LICENSE"
    cat > "$LICENSE_TXT" <<'MITTXT'
MIT License

Copyright (c) 2026 BD7PIL

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
MITTXT
    put_file "LICENSE" "$LICENSE_TXT" "docs: add MIT LICENSE"
  fi
  for m in package.json Cargo.toml pyproject.toml; do
    if gh api "repos/$REPO/contents/$m" > "$TMPDIR_LOCAL/manifest.json" 2>/dev/null; then
      lic="$(tr -d '\n' < "$TMPDIR_LOCAL/manifest.json" | jq -r '.content // ""' 2>/dev/null | base64 -d 2>/dev/null \
        | grep -iE '^\s*"license"\s*:|^\s*license\s*=' | head -n 1 || true)"
      if [ -n "$lic" ]; then
        record "ok [7/9]: $m declares: $(printf '%s' "$lic" | tr -d '\t' | cut -c1-60)"
      else
        record "note [7/9]: $m present but no obvious license field (advisory only)"
      fi
    fi
  done

  # 8. npm trusted publishing (guidance only; not API-drivable)
  if gh api "repos/$REPO/contents/package.json" >/dev/null 2>&1; then
    record "note [8/9]: npm publishing detected; configure Trusted Publisher on npmjs.com and add --provenance + id-token: write to the release workflow"
  else
    record "skip [8/9]: no npm publishing in this repo"
  fi

  # 9. weekly OpenSSF Scorecard (public repos only)
  if [ "$VISIBILITY" != "public" ]; then
    record "skip [9/9]: Scorecard requires a public repo"
  elif gh api "repos/$REPO/contents/.github/workflows/scorecard.yml" >/dev/null 2>&1; then
    record "ok [9/9]: scorecard workflow already present"
  else
    SCORECARD_YML="$TMPDIR_LOCAL/scorecard.yml"
    cat > "$SCORECARD_YML" <<SCOREYML
name: Scorecard supply-chain security
on:
  branch_protection_rule:
  schedule:
    - cron: '39 5 * * 4'
  push:
    branches: [$DEFAULT_BRANCH]
permissions: read-all
jobs:
  analyze:
    name: Scorecard analysis
    runs-on: ubuntu-latest
    permissions:
      security-events: write
      id-token: write
      contents: read
      actions: read
    steps:
      - name: Checkout code
        uses: actions/checkout@08c6903cd8c0fde910a37f88322edcfb5dd907a8 # v5.0.0
        with:
          persist-credentials: false
      - name: Run analysis
        uses: ossf/scorecard-action@$SCORECARD_PIN # v2.6.0
        with:
          results_file: results.sarif
          results_format: sarif
          publish_results: true
SCOREYML
    put_file ".github/workflows/scorecard.yml" "$SCORECARD_YML" "ci: add weekly OpenSSF Scorecard analysis"
  fi
fi

echo
echo "Onboarding summary for $REPO"
printf '%s' "$SUMMARY"
echo
echo "Next: open a real pull request; the bot posts one advisory review comment."
echo "Rerun a review with a '/review' comment (write access) or:"
echo "  gh workflow run pr-review.yml -f pr_number=<N>"
