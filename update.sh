#!/usr/bin/env bash
# Update this Blender fork: pull the latest upstream release branch, replay the
# terminal commits on top, update the precompiled libraries and rebuild.
#
# Usage: ./update.sh [--no-build] [--no-push]
#   BLENDER_BASE=blender-v5.3-release   upstream branch to follow (change when moving to a new release)
#   NPROCS=6                            parallel compile jobs
set -euo pipefail

BASE="${BLENDER_BASE:-blender-v5.3-release}"
BRANCH="blender-terminal"
NPROCS="${NPROCS:-6}"
DO_BUILD=1
DO_PUSH=1
for arg in "$@"; do
    case "$arg" in
        --no-build) DO_BUILD=0 ;;
        --no-push) DO_PUSH=0 ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

cd "$(dirname "$(readlink -f "$0")")"

if [[ "$(git rev-parse --abbrev-ref HEAD)" != "$BRANCH" ]]; then
    echo "Not on branch '$BRANCH' (run: git switch $BRANCH)" >&2
    exit 1
fi
if ! git diff --quiet -- . ':!lib' || ! git diff --cached --quiet -- . ':!lib'; then
    echo "You have uncommitted changes, commit or stash them first:" >&2
    git status --short --untracked-files=no >&2
    exit 1
fi

echo "==> Fetching upstream/$BASE"
git fetch upstream "$BASE"

old_head="$(git rev-parse HEAD)"
echo "==> Rebasing $BRANCH onto upstream/$BASE"
if ! git rebase "upstream/$BASE"; then
    cat >&2 <<EOF

!! The terminal changes conflict with upstream changes.
   Fix the conflicted files, then: git add <files> && git rebase --continue
   Or give up and go back to how it was:  git rebase --abort
   Afterwards run ./update.sh again.
EOF
    exit 1
fi

if [[ "$old_head" == "$(git rev-parse HEAD)" ]]; then
    echo "==> Already up to date with upstream/$BASE"
else
    echo "==> New upstream commits:"
    git log --oneline "$old_head..upstream/$BASE" | head -20 || true
fi

echo "==> Updating precompiled libraries"
python3 build_files/utils/make_update.py --no-blender

if [[ "$DO_PUSH" == 1 ]]; then
    echo "==> Backing up $BRANCH to origin"
    # --no-verify skips uploading Git LFS files: GitHub refuses new LFS objects in public forks,
    # and the only LFS files are Blender's own, which stay available from upstream.
    git push --no-verify --force-with-lease origin "$BRANCH" || echo "(push failed, continuing)" >&2
fi

if [[ "$DO_BUILD" == 1 ]]; then
    echo "==> Building"
    make ccache ninja NPROCS="$NPROCS"
fi

echo "==> Done. Launch: ../build_linux/bin/blender (or 'Blender Terminal' in your launcher)"
