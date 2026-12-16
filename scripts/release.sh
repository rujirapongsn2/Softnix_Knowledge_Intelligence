#!/usr/bin/env bash
# Tag a release and push the tag; the push starts .github/workflows/release.yml.
#   scripts/release.sh [patch|minor|major|vX.Y.Z] [--yes] [--dry-run]
set -euo pipefail

bump=patch yes=0 dry=0
for arg in "$@"; do
  case $arg in
    patch|minor|major|v[0-9]*) bump=$arg ;;
    -y|--yes) yes=1 ;;
    -n|--dry-run) dry=1 ;;
    -h|--help) sed -n '2,3s/^# //p' "$0"; exit 0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

die() { echo "release: $*" >&2; exit 1; }

cd "$(git rev-parse --show-toplevel)"
[ "$(git branch --show-current)" = main ] || die "switch to main first"
[ -z "$(git status --porcelain)" ] || die "working tree is not clean"
git fetch --quiet --tags origin main
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] || die "main differs from origin/main (push or pull first)"

latest=$(git tag --list 'v[0-9]*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -1 || true)
latest=${latest:-v0.0.0}
IFS=. read -r major minor patch <<<"${latest#v}"
case $bump in
  patch) next="v$major.$minor.$((patch + 1))" ;;
  minor) next="v$major.$((minor + 1)).0" ;;
  major) next="v$((major + 1)).0.0" ;;
  *) next=$bump ;;
esac
[[ $next =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "not a vX.Y.Z version: $next"
git rev-parse -q --verify "refs/tags/$next" >/dev/null && die "$next already exists"
[ "$(printf '%s\n' "$latest" "$next" | sort -V | tail -1)" = "$next" ] || die "$next is not newer than $latest"

if [ "$latest" = v0.0.0 ]; then range=HEAD; else range="$latest..HEAD"; fi
changes=$(git log --no-merges --format='- %s' "$range")
[ -n "$changes" ] || die "no commits since $latest"

echo "$latest -> $next ($(git rev-parse --short HEAD))"
echo "$changes"
[ "$dry" = 1 ] && exit 0
if [ "$yes" != 1 ]; then
  read -r -p "Tag $next and push it to origin (starts the release build)? [y/N] " answer
  [[ $answer =~ ^[Yy]$ ]] || die "cancelled"
fi

git tag -a "$next" -m "$next" -m "$changes"
git push origin "$next"
echo "pushed $next"
