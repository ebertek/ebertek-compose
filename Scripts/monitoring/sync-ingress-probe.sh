#!/usr/bin/env bash
set -euo pipefail

if ((EUID != 0)); then
	echo 'Run as root on hc' >&2
	exit 2
fi
if (($# > 1)) || [[ "$#" == 1 && "$1" != --enable-edge ]]; then
	echo 'Usage: sync-ingress-probe.sh [--enable-edge]' >&2
	exit 2
fi

src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
dst=/usr/local/libexec/ygg-ingress-probe
if [[ ! -f "$dst" ]]; then
	echo 'Existing ingress probe is not installed; refusing implicit bootstrap' >&2
	exit 1
fi
bash -n "$src/ygg-ingress-probe.sh"
tmp=''
trap 'if [[ -n "$tmp" ]]; then rm -f -- "$tmp"; fi' EXIT

sync_file() {
	local source=$1 target=$2 mode=$3
	if [[ -f "$target" ]] && cmp -s "$source" "$target" &&
		[[ $(stat -c '%u:%g:%a' "$target") == "0:0:$mode" ]]; then
		return 0
	fi
	tmp=$(mktemp "${target}.XXXXXX")
	install -o root -g root -m "$mode" "$source" "$tmp"
	mv -fT -- "$tmp" "$target"
	tmp=''
	echo "Updated $target"
	changed=1
}

changed=0
sync_file "$src/ygg-ingress-probe.sh" "$dst" 755
cmp "$src/ygg-ingress-probe.sh" "$dst"
sha256sum "$dst"

if [[ "${1:-}" == --enable-edge || -f /etc/systemd/system/ygg-edge-probe.service ]]; then
	credential=/etc/ygg-monitoring/edge-heartbeat-url
	if [[ ! -f "$credential" || $(stat -c '%u:%a' "$credential") != 0:600 ]]; then
		echo 'Provision a root-owned mode-600 edge heartbeat credential first' >&2
		exit 1
	fi
	read -r url <"$credential" || [[ -n "$url" ]]
	if [[ ! "$url" =~ ^http://127\.0\.0\.1:18000/ping/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
		echo 'Invalid edge heartbeat destination' >&2
		exit 2
	fi
	ingress_url=''
	read -r ingress_url </etc/ygg-monitoring/ingress-heartbeat-url || [[ -n "$ingress_url" ]]
	if [[ "$url" == "$ingress_url" ]]; then
		echo 'Edge and ingress must use distinct heartbeat credentials' >&2
		exit 2
	fi
	changed=0
	for unit in ygg-edge-probe.service ygg-edge-probe.timer; do
		sync_file "$src/$unit" "/etc/systemd/system/$unit" 644
	done
	if ((changed)); then
		systemctl daemon-reload
	fi
	if [[ "${1:-}" == --enable-edge ]]; then
		systemctl enable --now ygg-edge-probe.timer
	fi
fi
