#!/usr/bin/env bash
# Create the GitHub Release for a tag, with the built sdist and wheel attached.
# Expects GH_TOKEN, PRERELEASE (true|false), IMAGE, and dist/ from the build job.
set -euo pipefail

tag="${1:?usage: create_github_release.sh <tag>}"
image="${IMAGE:-ghcr.io/metaphor-cloud/gorde}"
notes_file="$(mktemp)"

{
  echo "\`\`\`"
  echo "pipx install gorde==${tag#v}"
  echo "docker pull ${image}:${tag}"
  echo "\`\`\`"
} > "$notes_file"

args=(release create "$tag" --title "$tag" --notes-file "$notes_file" --generate-notes)
[ "${PRERELEASE:-false}" = "true" ] && args+=(--prerelease)

gh "${args[@]}" dist/*
