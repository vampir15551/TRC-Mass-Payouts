#!/usr/bin/env bash
# Export a clean, FRESH-HISTORY copy of the project for public release.
#
# The private repo's git history contains internal URLs, wallet item
# names, and deleted internal docs — it must NEVER be pushed publicly.
# This script copies the current tracked + unignored files (no .git, no
# .env, no data/) into a new directory with a single initial commit.
#
#   ./scripts/export_public.sh [dest]     # default: ../TRC-Mass-Payouts
#
# Then publish it:
#   cd ../TRC-Mass-Payouts
#   gh repo create TRC-Mass-Payouts --public --source=. --push
set -euo pipefail

cd "$(dirname "$0")/.."

DEST="${1:-../TRC-Mass-Payouts}"
if [[ -e "$DEST" ]]; then
    echo "ERROR: $DEST already exists — remove it or pass another destination" >&2
    exit 1
fi

mkdir -p "$DEST"
# Tracked + untracked-but-not-ignored files, NUL-separated for safety.
# The [[ -e ]] filter skips index entries whose deletion isn't staged yet.
git ls-files --cached --others --exclude-standard -z \
    | while IFS= read -r -d '' f; do [[ -e "$f" ]] && printf '%s\0' "$f"; done \
    | tar --null -T - -cf - \
    | tar -xf - -C "$DEST"

cd "$DEST"
git init -q
git add -A
git commit -qm "TRC-Mass-Payouts: initial public release"

echo "Fresh-history copy ready: $DEST"
echo
echo "Sanity checks before pushing:"
echo "  git -C $DEST log --oneline          # must show exactly ONE commit"
echo "  grep -rn 'your-internal-domain' $DEST || true"
echo
echo "Publish:"
echo "  cd $DEST"
echo "  gh repo create TRC-Mass-Payouts --public --source=. --push"
