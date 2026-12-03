#!/usr/bin/env bash
set -euo pipefail

mode=${1:-ingress}
if (($# > 1)) || [[ "$mode" != ingress && "$mode" != --probe-only && "$mode" != --edge-only && "$mode" != --edge-heartbeat ]]; then
	echo 'Unexpected argument' >&2
	exit 2
fi
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
response="$work/response"
headers="$work/headers"
issuer=https://keycloak.ebi.nu/realms/ygg
revision=$(sha256sum "$0")
printf 'probe_sha256=%s mode=%s\n' "${revision%% *}" "$mode"

probe() {
	local endpoint=$1 url=$2 attempt limit metrics code status ray result severity
	for attempt in 1 2; do
		limit=20
		if ((attempt == 2)); then
			sleep 2
			limit=18
		fi
		: >"$response"
		: >"$headers"
		code=0
		metrics=$(curl --disable --silent --proto '=https' --noproxy '*' \
			--connect-timeout 8 --max-time "$limit" \
			--output "$response" --dump-header "$headers" \
			--write-out '%{json}' "$url") || code=$?
		if ! status=$(jq -er '.http_code // 0' <<<"$metrics"); then
			echo "Invalid curl diagnostics for $endpoint" >&2
			return 1
		fi
		ray=$(awk 'tolower($1) == "cf-ray:" {gsub(/\r/, "", $2); ray=$2} END {print ray}' "$headers")
		if [[ ! "$ray" =~ ^[[:xdigit:]]+-[[:upper:]]{3}$ ]]; then
			ray=''
		fi
		result=ok
		if ((code != 0)); then
			result=transport_error
		elif [[ "$status" != 200 ]]; then
			result=http_error
		else
			case "$endpoint" in
			home_assistant)
				if ! grep -Fq '<title>Home Assistant</title>' "$response" ||
					! grep -Fq '<home-assistant>' "$response"; then
					result=content_error
				fi
				;;
			keycloak)
				if ! jq -e --arg issuer "$issuer" '.issuer == $issuer' "$response" >/dev/null 2>&1; then
					result=content_error
				fi
				;;
			cloudflare_edge)
				if ! grep -Eq '^colo=[A-Z]{3}$' "$response"; then
					result=content_error
				fi
				;;
			esac
		fi
		severity=normal
		if [[ "$result" != ok ]]; then
			severity=error
		elif jq -e '.time_total >= 10' <<<"$metrics" >/dev/null; then
			severity=very_slow
		elif jq -e '.time_total >= 3' <<<"$metrics" >/dev/null; then
			severity=slow
		fi
		jq -c --arg endpoint "$endpoint" --arg result "$result" \
			--arg severity "$severity" --arg ray "$ray" \
			--argjson attempt "$attempt" --argjson exit_code "$code" \
			'{endpoint:$endpoint,attempt:$attempt,result:$result,severity:$severity,
			recovered:($attempt > 1 and $result == "ok"),exit_code:$exit_code,
			http_code,remote_ip,ip_family:(if (.remote_ip // "") == "" then null
			elif (.remote_ip | contains(":")) then 6 else 4 end),
			http_version,cf_ray:$ray,time_namelookup,time_connect,
			time_appconnect,time_starttransfer,time_total,size_download}' <<<"$metrics" || return 1
		if [[ "$result" == ok ]]; then
			return 0
		fi
	done
	return 1
}

heartbeat() {
	local url='' status
	read -r url <"${CREDENTIALS_DIRECTORY:?}/heartbeat-url" || [[ -n "$url" ]]
	if [[ ! "$url" =~ ^http://127\.0\.0\.1:18000/ping/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
		echo 'Invalid local Healthchecks destination' >&2
		return 2
	fi
	if ! status=$(printf 'url = "%s"\n' "$url" |
		curl --disable --config - --silent --fail --proto '=http' --noproxy '*' --max-time 5 \
			--request POST --output /dev/null --write-out '%{http_code}') ||
		[[ ! "$status" =~ ^2[0-9]{2}$ ]]; then
		echo 'Local Healthchecks did not accept the heartbeat' >&2
		return 1
	fi
	echo 'Local Healthchecks accepted the heartbeat'
}

if [[ "$mode" == --edge-only || "$mode" == --edge-heartbeat ]]; then
	probe cloudflare_edge https://hass.ebi.nu/cdn-cgi/trace || exit 1
	if [[ "$mode" == --edge-heartbeat ]]; then
		heartbeat
	fi
	exit 0
fi

failed=0
probe home_assistant https://hass.ebi.nu/ || failed=1
probe keycloak "$issuer/.well-known/openid-configuration" || failed=1
if ((failed)); then
	exit 1
fi

echo 'Home Assistant frontend and Keycloak discovery responded as expected'
if [[ "$mode" == ingress ]]; then
	heartbeat
fi
