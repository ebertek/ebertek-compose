#!/usr/bin/env bash
set -euo pipefail

probe=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/ygg-ingress-probe.sh
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export PATH="$work:$PATH"
export CREDENTIALS_DIRECTORY="$work"
export MOCK_STATE="$work/state"
export MOCK_HEARTBEAT="$work/heartbeat"
printf '%s\n' 'http://127.0.0.1:18000/ping/00000000-0000-0000-0000-000000000001' >"$work/heartbeat-url"

cat >"$work/curl" <<'MOCK'
#!/usr/bin/env bash
set -euo pipefail
response='' headers='' url=''
while (($#)); do
	case "$1" in
	--output)
		response=$2
		shift
		;;
	--dump-header)
		headers=$2
		shift
		;;
	--config)
		cat >/dev/null
		touch "$MOCK_HEARTBEAT"
		printf '%s' "${MOCK_HEARTBEAT_STATUS:-200}"
		exit 0
		;;
	https://*) url=$1 ;;
	esac
	shift
done
printf 'cf-ray: abcdef-HEL\r\n' >"$headers"
case "$url" in
https://hass.ebi.nu/)
	printf '%s' '<title>Home Assistant</title><home-assistant>' >"$response"
	;;
https://keycloak.ebi.nu/*)
	printf '%s' '{"issuer":"https://keycloak.ebi.nu/realms/ygg"}' >"$response"
	;;
https://hass.ebi.nu/cdn-cgi/trace)
	printf 'colo=HEL\n' >"$response"
	;;
*) exit 2 ;;
esac
code=0 status=200
if [[ "${SCENARIO:-}" == fail && "$url" == https://keycloak.ebi.nu/* ]]; then
	code=28
	status=0
elif [[ "${SCENARIO:-}" == retry && "$url" == https://hass.ebi.nu/ && ! -f "$MOCK_STATE" ]]; then
	touch "$MOCK_STATE"
	code=28
	status=0
elif [[ "${SCENARIO:-}" == portal && "$url" == https://hass.ebi.nu/ ]]; then
	echo 'unexpected portal' >"$response"
elif [[ "${SCENARIO:-}" == edge_fail && "$url" == https://hass.ebi.nu/cdn-cgi/trace ]]; then
	status=503
elif [[ "${SCENARIO:-}" == issuer && "$url" == https://keycloak.ebi.nu/* ]]; then
	printf '%s' '{"issuer":"https://example.invalid"}' >"$response"
fi
printf '{"http_code":%s,"time_total":4,"remote_ip":"192.0.2.1"}\n' "$status"
exit "$code"
MOCK
chmod +x "$work/curl"
printf '#!/bin/sh\nexit 0\n' >"$work/sleep"
chmod +x "$work/sleep"

bash "$probe" --probe-only >"$work/log"
[[ ! -e "$MOCK_HEARTBEAT" ]]
grep -q '"severity":"slow"' "$work/log"
SCENARIO=retry bash "$probe" >"$work/log"
grep -q '"recovered":true' "$work/log"
[[ -e "$MOCK_HEARTBEAT" ]]
rm "$MOCK_HEARTBEAT"
for scenario in fail portal issuer; do
	if SCENARIO=$scenario bash "$probe" >"$work/log"; then
		echo "Expected $scenario to fail" >&2
		exit 1
	fi
	[[ ! -e "$MOCK_HEARTBEAT" ]]
done
SCENARIO=edge_fail bash "$probe" --probe-only >"$work/log"
if SCENARIO=edge_fail bash "$probe" --edge-heartbeat >"$work/log"; then
	echo 'Expected edge failure to prevent heartbeat' >&2
	exit 1
fi
[[ ! -e "$MOCK_HEARTBEAT" ]]
bash "$probe" --edge-only >"$work/log"
[[ ! -e "$MOCK_HEARTBEAT" ]]
grep -q '"endpoint":"cloudflare_edge"' "$work/log"
bash "$probe" --edge-heartbeat >"$work/log"
[[ -e "$MOCK_HEARTBEAT" ]]
rm "$MOCK_HEARTBEAT"
if MOCK_HEARTBEAT_STATUS=302 bash "$probe" >"$work/log"; then
	echo 'Expected heartbeat redirect to fail' >&2
	exit 1
fi
echo 'Ingress probe synthetic checks passed'
