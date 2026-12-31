#!/usr/bin/env bash
# Give a self-modification its own checkout, so the DEPLOYED tree never moves.
#
# WHY THIS EXISTS. CLAUDE.md used to say `git checkout -b
# selfmod/...`, which Neo ran INSIDE the live deployed tree. The deployed tree
# could then serve a stale branch many commits behind (say
# selfmod/sample-branch), or a half-finished one, while the
# boot guard would have REFUSED to restart it.
# Neo was following instructions exactly. The instructions were wrong: they
# told it to edit its own running checkout. A worktree is a second working
# directory on the same repo, so the branch switch happens THERE and the
# deployed tree stays pinned to the deploy branch.
#
# Usage:  bash tools/selfmod_worktree.sh <what-changed>
# Prints the directory to work in. Run tests and commit from there.
set -euo pipefail

# The deployed tree: NEO_REPO_DIR (selfmod_ship.py passes it), else NEO_HOME,
# else the install's .neo-layout, else the checkout this script lives in.
_HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
_LAYOUT_HOME="$(sed -n 's/^[[:space:]]*NEO_HOME[[:space:]]*=[[:space:]]*//p' "$_HERE/.neo-layout" 2>/dev/null | tail -n1 | tr -d "\"'" || true)"
REPO="${NEO_REPO_DIR:-${NEO_HOME:-${_LAYOUT_HOME:-$_HERE}}}"
DEPLOY_BRANCH="${NEO_DEPLOY_BRANCH:-${ECHO_DEPLOY_BRANCH:-$(head -n1 "$REPO/deploy/DEPLOY_BRANCH" 2>/dev/null | tr -cd 'A-Za-z0-9._/-' || true)}}"
DEPLOY_BRANCH="${DEPLOY_BRANCH:-main}"   # env, deploy/DEPLOY_BRANCH, else main
WHAT="${1:-}"

if [ -z "$WHAT" ]; then
    echo "usage: bash tools/selfmod_worktree.sh <what-changed>" >&2
    exit 2
fi

# Date in the name, every time: a reused selfmod branch is what rolled the
# tree back to August. NEO_SELFMOD_DATE lets tools/selfmod_ship.py
# pass the Pacific date it named the branch with (UTC otherwise).
STAMP="${NEO_SELFMOD_DATE:-$(date -u +%Y-%m-%d)}"
case "$STAMP" in
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;;
    *) echo "NEO_SELFMOD_DATE must be YYYY-MM-DD, got: $STAMP" >&2; exit 2 ;;
esac
# The script adds the date, so a dated name doubles it
# ("my-fix-2026-01-01-2026-01-01" on the Settings card).
# Refuse, the same rule selfmod_ship.py applies to --name.
case "$WHAT" in
    *[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9])
        echo "<what-changed> must not carry a date; this script adds today's: ${WHAT}" >&2
        exit 2 ;;
esac
BRANCH="selfmod/${WHAT}-${STAMP}"
ROOT="${NEO_SELFMOD_ROOT:-${ECHO_SELFMOD_ROOT:-}}"

# An INSTALLED Neo has no checkout: its source repo lives in the state
# directory (tools/neo_packaged.py), and the work happens in a clone of it.
if [ ! -e "$REPO/.git" ] && [ -f "$REPO/MANIFEST.json" ]; then
    _LAYOUT_DATA="$(sed -n 's/^[[:space:]]*NEO_DATA[[:space:]]*=[[:space:]]*//p' "$REPO/.neo-layout" 2>/dev/null | tail -n1 | tr -d "\"'" || true)"
    ROOT="${ROOT:-${NEO_DATA:-$_LAYOUT_DATA}/selfmod}"
    exec python3 "$REPO/tools/neo_packaged.py" new --branch "$BRANCH" --dir "$ROOT/${WHAT}-${STAMP}"
fi
if [ -z "$ROOT" ]; then
    # <repo>-selfmod, the name guard_rules protects; else
    # <service home>/<repo name>-selfmod.
    ROOT="${REPO}-selfmod"
    # On a box where the repo's parent is not ours (the checkout's parent
    # owned by another user) that mkdir fails. The worktree only needs to be
    # somewhere WE can write — where does not matter — so fall back to $HOME
    # (first run on the staging box).
    if [ ! -d "$ROOT" ] && [ ! -w "$(dirname "$REPO")" ]; then
        ROOT="${HOME}/$(basename "$REPO")-selfmod"
    fi
fi
DIR="${ROOT}/${WHAT}-${STAMP}"

cd "$REPO"
git fetch -q origin "$DEPLOY_BRANCH" 2>/dev/null || true

if git show-ref --verify --quiet "refs/heads/${BRANCH}"; then
    echo "refusing: branch ${BRANCH} already exists — it may already be" >&2
    echo "reviewed/merged. Pick a different name." >&2
    exit 3
fi

# Cut from the REMOTE deploy branch when we have it, so the worktree is never
# behind the way a stale local checkout would be.
BASE="origin/${DEPLOY_BRANCH}"
git rev-parse --verify -q "$BASE" >/dev/null || BASE="$DEPLOY_BRANCH"

mkdir -p "$ROOT"
git worktree add -q -b "$BRANCH" "$DIR" "$BASE"

# Hooks are per-clone; a worktree shares .git so core.hooksPath carries over,
# but install anyway in case this checkout never had it.
bash "${REPO}/tools/install_git_hooks.sh" >/dev/null 2>&1 || true

echo "$DIR"
echo "branch: $BRANCH (from $BASE)" >&2
echo "the deployed tree at $REPO is UNTOUCHED and stays on its deploy branch" >&2
