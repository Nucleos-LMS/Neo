#!/usr/bin/env bash
#
# install_hooks.sh — wire the repo's git hooks into .git/hooks.
#
# Idempotent: re-running just overwrites the installed hook. Run once after
# clone:  ./tools/install_hooks.sh
#
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_DIR="$REPO/tools/hooks"
DST_DIR="$REPO/.git/hooks"

if [ ! -d "$DST_DIR" ]; then
  echo "install_hooks: $DST_DIR not found — is this a git repo?" >&2
  exit 1
fi

for hook in "$SRC_DIR"/*; do
  name="$(basename "$hook")"
  install -m 0755 "$hook" "$DST_DIR/$name"
  echo "installed $name -> $DST_DIR/$name"
done

echo "done. pre-push will run tools/preflight_smoke.sh on prod-path pushes."
