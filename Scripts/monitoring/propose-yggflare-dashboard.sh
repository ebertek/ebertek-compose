#!/bin/bash
set -euo pipefail

repo=ebertek/ebertek-compose
upstream=ebertek/yggflare
output=ygg-mon/grafana/dashboards/yggflare.json
provenance=ygg-mon/grafana/yggflare-source.txt
renderer=Scripts/monitoring/render-yggflare-dashboard.jq

revision=$(gh api --method GET "repos/$upstream/commits" -f sha=main \
	-f path=dashboards/yggflare.json -F per_page=1 --jq '.[0].sha')
if [[ ! $revision =~ ^[0-9a-f]{40}$ ]]; then
	echo "Yggflare dashboard source revision is unavailable." >&2
	exit 1
fi

scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
curl --fail --silent --show-error --retry 2 --max-time 30 --max-filesize 1048576 \
	"https://raw.githubusercontent.com/$upstream/$revision/dashboards/yggflare.json" \
	--output "$scratch/upstream.json"
prometheus_uid=$(jq -er '[.. | objects | select(.type == "prometheus" and has("uid")) | .uid] | unique | if length == 1 then .[0] else error("Expected one Prometheus UID") end' "$output")
jq -e --arg prometheus_uid "$prometheus_uid" -f "$renderer" "$scratch/upstream.json" \
	>"$scratch/dashboard.json"

if cmp -s "$output" "$scratch/dashboard.json"; then
	echo "Yggflare dashboard is current."
	exit 0
fi

open_updates=$(gh pr list --repo "$repo" --base main --state open --limit 100 --json headRefName \
	--jq 'any(.[]; .headRefName | startswith("automation/yggflare-dashboard-"))')
if [[ $open_updates == true ]]; then
	echo "A Yggflare dashboard pull request is already open."
	exit 0
fi

branch="automation/yggflare-dashboard-$revision"
remote_ref=$(git ls-remote --heads origin "refs/heads/$branch")
if [[ -z $remote_ref ]]; then
	cp "$scratch/dashboard.json" "$output"
	printf '%s\n' "$revision" >"$provenance"
	git config user.name "github-actions[bot]"
	git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
	git add -- "$output" "$provenance"
	git commit -m "Sync Yggflare dashboard from ${revision:0:12}"
	git push origin "HEAD:refs/heads/$branch"
else
	# Recover a pushed branch if PR creation was interrupted.
	git fetch --no-tags origin "refs/heads/$branch"
	git show "FETCH_HEAD:$output" >"$scratch/remote.json"
	cmp "$scratch/dashboard.json" "$scratch/remote.json"
	[[ $(git show "FETCH_HEAD:$provenance") == "$revision" ]]
	git diff --quiet "$(git merge-base HEAD FETCH_HEAD)" FETCH_HEAD -- . \
		":(exclude)$output" ":(exclude)$provenance"
fi

cat >"$scratch/pr.md" <<BODY
Updates the provisioned Yggflare dashboard from [upstream commit \`${revision:0:12}\`](https://github.com/$upstream/commit/$revision).

Review the Grafana provisioning check and coordinate the rollout with any required Yggflare metrics changes. Merging this pull request enters the normal Compose GitOps rollout.
BODY
gh pr create --repo "$repo" --base main --head "$branch" \
	--title "Sync Yggflare Grafana dashboard" --body-file "$scratch/pr.md"
