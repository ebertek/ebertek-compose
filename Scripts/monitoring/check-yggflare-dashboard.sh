#!/bin/bash
set -euo pipefail

provisioning="$PWD/ygg-mon/grafana"
dashboard="$provisioning/dashboards/yggflare.json"
revision=$(cat "$provisioning/yggflare-source.txt")
[[ $revision =~ ^[0-9a-f]{40}$ ]]
scratch=$(mktemp -d)
container=""
cleanup() {
	if [[ -n $container ]]; then
		docker rm -f "$container" >/dev/null
	fi
	rm -rf -- "$scratch"
}
trap cleanup EXIT

docker compose -f ygg-mon/compose.yaml config --format json >"$scratch/compose.json"
image=$(jq -er '.services.grafana.image' "$scratch/compose.json")
command=$(jq -er '.services.grafana.entrypoint[2]' "$scratch/compose.json")
prometheus_uid=$(sed -n 's/^ *uid: \([A-Za-z0-9_-]*\)$/\1/p' <<<"$command")
[[ $prometheus_uid =~ ^[A-Za-z0-9_-]+$ ]]

curl --fail --silent --show-error --retry 2 --max-time 30 --max-filesize 1048576 \
	"https://raw.githubusercontent.com/ebertek/yggflare/$revision/dashboards/yggflare.json" \
	--output "$scratch/upstream.json"
jq -e --arg prometheus_uid "$prometheus_uid" -f Scripts/monitoring/render-yggflare-dashboard.jq \
	"$scratch/upstream.json" >"$scratch/expected.json"
diff -u "$scratch/expected.json" "$dashboard"

container=$(docker run --detach --rm --publish 127.0.0.1::3000 \
	--env GF_AUTH_ANONYMOUS_ENABLED=true --env GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer \
	--mount "type=bind,source=$provisioning/provider.yaml,target=/etc/grafana/provisioning/dashboards/yggflare.yaml,readonly" \
	--mount "type=bind,source=$provisioning/dashboards,target=/etc/grafana/yggflare-dashboards,readonly" \
	--entrypoint sh "$image" -euc "$command")
address=$(docker port "$container" 3000/tcp)
if ! curl --fail --silent --show-error --retry 25 --retry-all-errors --retry-delay 2 \
	--max-time 5 "http://$address/api/dashboards/uid/yggflare-monitoring" \
	--output "$scratch/live.json"; then
	docker logs "$container"
	exit 1
fi
jq -e --slurpfile expected "$dashboard" '
  .meta.provisioned == true
  and .dashboard.uid == $expected[0].uid
  and [.dashboard.panels[].id] == [$expected[0].panels[].id]
  and [.dashboard.panels[].fieldConfig] == [$expected[0].panels[].fieldConfig]
  and [.dashboard.panels[].datasource.uid] == [$expected[0].panels[].datasource.uid]
' "$scratch/live.json"
curl --fail --silent --show-error --max-time 5 "http://$address/api/datasources/uid/$prometheus_uid" \
	| jq -e --arg uid "$prometheus_uid" '.uid == $uid and .type == "prometheus"'
