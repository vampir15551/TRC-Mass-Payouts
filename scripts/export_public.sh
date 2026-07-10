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

# Fail closed: refuse to export anything that looks like a secret, even if
# .gitignore somehow missed it. This is the last line of defence before a
# public push. (.env.example is intentionally public — the pattern matches
# only a real .env / .env.local / .env.bak, not .env.example.)
DENY_RE='(^|/)(secrets/|\.env$|\.env\.(local|bak)|.*_private_key|.*\.pem$|data/)'
LEAKS="$(git ls-files --cached --others --exclude-standard \
         | grep -nE "$DENY_RE" || true)"
if [[ -n "$LEAKS" ]]; then
    echo "ERROR: refusing to export — these files look like secrets:" >&2
    echo "$LEAKS" >&2
    echo "Add them to .gitignore (or remove them) and re-run." >&2
    rmdir "$DEST" 2>/dev/null || true
    exit 1
fi

# Tracked + untracked-but-not-ignored files, NUL-separated for safety.
# The [[ -e ]] filter skips index entries whose deletion isn't staged yet.
git ls-files --cached --others --exclude-standard -z \
    | while IFS= read -r -d '' f; do [[ -e "$f" ]] && printf '%s\0' "$f"; done \
    | tar --null -T - -cf - \
    | tar -xf - -C "$DEST"

# Belt and braces: scan the copied tree for a bare 64-hex private key.
if grep -rlE '^[0-9a-fA-F]{64}$' "$DEST" 2>/dev/null | grep -q .; then
    echo "ERROR: a file in the export contains a 64-hex key-shaped line — aborting." >&2
    rm -rf "$DEST"
    exit 1
fi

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
