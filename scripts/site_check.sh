#!/usr/bin/env bash
# May the commit in PUBLISHED (.github/workflows/site.yml) be the public site?
# See "The website" in build/README.md. Needs GH_TOKEN and the whole history.
set -euo pipefail

stop() { echo "::error::$1 See \"The website\" in build/README.md."; exit 1; }

published=$(sed -n 's/^  PUBLISHED: \([0-9a-f]\{40\}\)$/\1/p' .github/workflows/site.yml)
[[ $published ]] || stop "PUBLISHED isn't a full commit."

# By version, not by date: a later patch for an older version isn't the newest release.
release=$(gh release list --exclude-drafts --limit 100 --json tagName --jq '.[].tagName' |
  grep -xE 'v[0-9]+\.[0-9]+\.[0-9]+' | sort -V | tail -n 1)

git merge-base --is-ancestor "$published" HEAD ||
  stop "PUBLISHED isn't part of this branch. Was it merged with a squash or rebase?"
git merge-base --is-ancestor "$release" "$published" ||
  stop "$release is published, but the site is still that of an older version."
git diff --quiet "$release" "$published" -- \
  . ':!site' ':!docs' ':!examples' ':!README.md' ':!CHANGELOG.md' ||
  stop "PUBLISHED differs from $release in more than its texts, so its pages can, too."
if git grep -nE 'workflow_sha: "?0{40}|sha256: "?0{64}' "$published" -- site README.md docs examples; then
  stop "PUBLISHED still holds placeholders instead of the release's commit and digests."
fi

echo "The site of $release, at $published. Read what differs from the release:" |
  tee -a "$GITHUB_STEP_SUMMARY"
echo "$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/compare/$release...$published" |
  tee -a "$GITHUB_STEP_SUMMARY"
