#!/usr/bin/env bash
# Point git at the repo's versioned hooks. Idempotent; run once per checkout.
#
# Hooks in .git/hooks are per-clone and invisible to review, which is how a
# rule ends up existing only in prose. core.hooksPath makes them part of the
# tree instead.
set -euo pipefail
cd "$(dirname "$0")/.."
git config core.hooksPath tools/githooks
echo "git hooks -> tools/githooks (commit-msg: selfmod commits need Authorized-By)"
