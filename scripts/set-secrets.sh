#!/usr/bin/env bash
# Set PAPERS_HUB_TOKEN on every paper repo in papers.yml that has the notify stub.
# Usage: scripts/set-secrets.sh [owner/repo ...]   (no args = all such papers)
# Needs gh (signed in with admin rights on the paper repos) and python3 with
# PyYAML. Run from the hub's root.
set -euo pipefail

if [ "$#" -gt 0 ]; then
  repos=("$@")
else
  repos=()
  while read -r repo; do
    # only repos that have the notification stub
    if gh api "repos/$repo/contents/.github/workflows/notify-hub.yml" --silent 2>/dev/null; then
      repos+=("$repo")
    else
      echo "- $repo (no notification stub, skipped)"
    fi
  done < <(python3 -c '
import yaml
for p in (yaml.safe_load(open("papers.yml")) or {}).get("papers") or []:
    if p.get("mode", "render") != "link" and p.get("repo"):
        print(p["repo"])
')
fi

if [ "${#repos[@]}" -eq 0 ]; then
  echo "No paper repos to update." >&2
  exit 0
fi

if [ ! -t 0 ]; then
  echo "set-secrets.sh asks for the token, so run it in an interactive terminal." >&2
  exit 1
fi
read -rsp "PAPERS_HUB_TOKEN: " token; echo
if [ -z "$token" ]; then
  echo "No token entered; nothing set." >&2
  exit 1
fi

failed=0
for repo in "${repos[@]}"; do
  if printf '%s' "$token" | gh secret set PAPERS_HUB_TOKEN --repo "$repo"; then
    echo "✓ $repo"
  else
    echo "✗ $repo" >&2; failed=1
  fi
done
exit "$failed"
