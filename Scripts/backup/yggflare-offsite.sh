#!/usr/bin/env bash
set -euo pipefail
umask 077

backup_dir=/volume2/docker/yggflare/backup
status_dir=/var/lib/yggflare-offsite
password=/root/.config/restic/yggflare-offsite/password
repository_id=/root/.config/restic/yggflare-offsite/repository-id
known_hosts=/root/.config/restic/komodo-offsite/storagebox-known-hosts
rclone=/usr/local/bin/rclone
repo=rclone:storagebox:restic/yggflare
script_dir=$(cd "$(dirname "$0")" && pwd)
scratch=
stage=prerequisites
started=$(date +%s)
archive_at=null

exec 9>/run/lock/yggflare-offsite.lock
flock -w 15 9
install -d -m 0750 "$status_dir"

write_status() {
	local name=$1 status=$2 temporary
	temporary=$(mktemp "$status_dir/.status.XXXXXX")
	printf '{"version":1,"started_at":%s,"finished_at":%s,"archive_at":%s,"status":"%s","stage":"%s"}\n' \
		"$started" "$(date +%s)" "$archive_at" "$status" "$stage" >"$temporary"
	mv -Tf -- "$temporary" "$status_dir/$name.json"
}

finish() {
	local result=$?
	trap - EXIT
	if [[ -n $scratch ]]; then rm -rf -- "$scratch"; fi
	if ((result != 0)); then
		write_status attempt failed
		printf 'Yggflare offsite backup failed at %s.\n' "$stage" >&2
	else
		write_status attempt succeeded
		printf 'Yggflare offsite backup, retrieval and isolated restore succeeded.\n'
	fi
	exit "$result"
}
trap finish EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

test -x "$rclone"
[[ -s $password && -f $password && ! -L $password ]]
[[ $(stat -c '%u:%a' -- "$password") =~ ^0:(400|600)$ ]]
[[ -s $known_hosts && -r $script_dir/rclone.conf && -r $repository_id ]]
expected_id=$(<"$repository_id")
[[ $expected_id =~ ^[a-f0-9]{64}$ ]]
unset RESTIC_PASSWORD RESTIC_PASSWORD_COMMAND RESTIC_REPOSITORY RESTIC_REPOSITORY_FILE
export RCLONE_CONFIG="$script_dir/rclone.conf"
export RCLONE_CONFIG_STORAGEBOX_KNOWN_HOSTS_FILE="$known_hosts"
export RCLONE_BWLIMIT=4M
scratch=$(mktemp -d)
restic=(restic --no-cache --repo "$repo" --password-file "$password" -o "rclone.program=$rclone")

stage=archive
archive=$(find "$backup_dir" -maxdepth 1 -type f -name 'yggflare-????????T??????Z.tar.gz' -printf '%f\n' | sort | tail -1)
[[ $archive =~ ^yggflare-[0-9]{8}T[0-9]{6}Z\.tar\.gz$ ]]
source_file="$backup_dir/$archive"
# Verify freshness, type, and identity before invoking either verifier.
mtime=$(stat -c '%Y' -- "$source_file")
((mtime <= started && started - mtime <= 36 * 3600))
archive_at=$mtime
before=$(stat -c '%d:%i:%s:%y' -- "$source_file")
digest=$(sha256sum -- "$source_file" | cut -d' ' -f1)
timeout 45s docker exec yggflare yggflare backup verify "$archive" >"$scratch/source.log" 2>&1

retry() {
	if "$@"; then return; fi
	sleep 5
	"$@"
}

stage=repository
# The scheduled job never initializes a repository.
read_repository() {
	timeout 30s "${restic[@]}" cat config >"$scratch/repository.json" 2>"$scratch/repository.log"
}
retry read_repository
test "$(jq -er .id "$scratch/repository.json")" = "$expected_id"

stage=backup
# A reported error can follow snapshot creation. Publish at most once per attempt.
timeout 70s "${restic[@]}" backup --host yggflare --tag yggflare --json -- "$source_file" \
	>"$scratch/backup.json" 2>"$scratch/backup.log"
test "$before" = "$(stat -c '%d:%i:%s:%y' -- "$source_file")"
test "$digest" = "$(sha256sum -- "$source_file" | cut -d' ' -f1)"
snapshot=$(jq -er 'select(.message_type=="summary") | .snapshot_id | select(test("^[a-f0-9]{8,64}$"))' "$scratch/backup.json")
[[ $snapshot =~ ^[a-f0-9]{8,64}$ ]]

stage=retrieval
retrieve_archive() {
	timeout 70s "${restic[@]}" dump "$snapshot" "$source_file" >"$scratch/retrieved.archive" 2>"$scratch/retrieval.log"
}
retry retrieve_archive
test "$digest" = "$(sha256sum -- "$scratch/retrieved.archive" | cut -d' ' -f1)"

stage=restore
timeout 60s docker exec -i yggflare python -c '
import shutil
import sys
import tempfile
from pathlib import Path
from backup import restore_test
with tempfile.TemporaryDirectory(prefix="yggflare-offsite-") as directory:
    scratch = Path(directory)
    archive = scratch / "retrieved.tar.gz"
    with archive.open("xb") as output:
        shutil.copyfileobj(sys.stdin.buffer, output)
    restore_test(archive, scratch)
' <"$scratch/retrieved.archive" >"$scratch/restore.log" 2>&1
write_status verified succeeded

stage=retention
# One tag and one dedicated repository. Keep the identical coverage for date-named archives.
timeout 90s "${restic[@]}" forget --tag yggflare --group-by tags \
	--keep-daily 14 --keep-weekly 8 --keep-monthly 6 --prune \
	>"$scratch/retention.log" 2>&1
stage=complete
