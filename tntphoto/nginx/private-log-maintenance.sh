#!/bin/sh
set -eu
umask 077

log_dir=/run/nginx-private
active=$log_dir/http-error.log
pending=$active.pending
newest=$active.1
oldest=$active.2
rotate_bytes=2097152
warn_percent=75

# Workers need to traverse the directory to reopen the active log on USR1.
chown root:nginx "$log_dir"
chmod 0710 "$log_dir"

reopen_logs() {
	master=$(cat /var/run/nginx.pid 2>/dev/null) || return 1
	[ "$master" = 1 ] && [ "$(cat /proc/1/comm)" = nginx ] && kill -USR1 "$master"
}

inspect_log_fds=$(
	cat <<'SCAN'
while IFS= read -r pid; do
	active_open=false
	for fd in "/proc/$pid/fd/"*; do
		if ! target=$(readlink "$fd" 2>/dev/null); then
			# A disappearing descriptor is normal. Fail closed if it still exists.
			[ ! -L "$fd" ] || exit 1
			continue
		fi
		case "$target" in
			"$pending_log" | "$pending_log (deleted)") exit 1 ;;
			"$active_log") active_open=true ;;
		esac
	done
	"$active_open" || exit 1
done <<PIDS
$log_processes
PIDS
SCAN
)

workers_reopened() {
	# Check the master first. Workers forked after it switches inherit the new file.
	active_log=$active pending_log=$pending log_processes=1 sh -c "$inspect_log_fds" || return 1
	workers=$(ps -o pid,ppid,comm | awk '$2 == 1 && $3 == "nginx" { print $1 }')
	[ -n "$workers" ] || return 1
	# Linux permits descriptor reads as the worker UID using stock Nginx's
	# dumpable workers. An inaccessible worker keeps the old file pending.
	active_log=$active pending_log=$pending log_processes=$workers \
		su -p -s /bin/sh -c "$inspect_log_fds" nginx
}

rotate_if_needed() {
	if [ -f "$pending" ]; then
		if [ ! -f "$active" ] || ! workers_reopened; then
			state=reopen_pending
			reopen_logs
			return
		fi
		# All current Nginx processes have released the pending inode.
		chown root:root "$pending" && chmod 0600 "$pending" || return 1
		if [ -f "$newest" ]; then
			mv -f "$newest" "$oldest" || return 1
		fi
		mv "$pending" "$newest" || return 1
		state=rotated
		return 0
	fi

	[ -f "$active" ] || return 0
	active_bytes=$(stat -c %s "$active") || return 1
	[ "$active_bytes" -ge "$rotate_bytes" ] || return 0
	# Rename on the same filesystem and let Nginx reopen worker descriptors.
	mv "$active" "$pending" || return 1
	state=rotating
	reopen_logs
}

read_usage() {
	read -r capacity_kib used_kib used_percent <<DATA
$(df -Pk "$log_dir" | awk 'NR == 2 { sub(/%$/, "", $5); print $2, $3, $5 }')
DATA
	case "$capacity_kib:$used_kib:$used_percent" in
	*[!0-9:]* | :* | *::*) return 1 ;;
	esac
	[ -n "$used_percent" ]
}

evict_under_pressure() {
	for archive in "$oldest" "$newest"; do
		[ "$used_percent" -ge "$warn_percent" ] || break
		if [ -f "$archive" ]; then
			rm -f "$archive" || return 1
			evicted=$((evicted + 1))
			read_usage || return 1
		fi
	done
}

maintain_logs() {
	tick=0
	while :; do
		state=ready
		evicted=0
		level=info
		if ! rotate_if_needed; then
			state=rotation_error
		fi
		reopen_pending=0
		if [ -f "$pending" ] && [ "$state" != rotating ]; then
			reopen_pending=1
		fi
		if read_usage; then
			sampled_percent=$used_percent
			if [ "$sampled_percent" -ge "$warn_percent" ]; then
				level=warn
				if ! evict_under_pressure; then
					state=eviction_error
				fi
			fi
			case "$state" in
			reopen_pending | *_error) level=warn ;;
			esac
			if [ "$tick" -eq 0 ] || [ "$state" != ready ] || [ "$level" = warn ]; then
				printf '{"event":"nginx_private_log_usage","level":"%s","state":"%s","used_bytes":%s,"capacity_bytes":%s,"used_percent":%s,"sampled_percent":%s,"archives_evicted":%s,"reopen_pending":%s}\n' \
					"$level" "$state" "$((used_kib * 1024))" "$((capacity_kib * 1024))" \
					"$used_percent" "$sampled_percent" "$evicted" "$reopen_pending"
			fi
		else
			printf '{"event":"nginx_private_log_usage","level":"warn","state":"measurement_error","reopen_pending":%s}\n' \
				"$reopen_pending"
		fi
		tick=$(((tick + 1) % 12))
		sleep 5
	done
}

maintain_logs &
