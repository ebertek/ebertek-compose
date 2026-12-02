#!/usr/bin/env bash
# Run only on Pleiades. All credentials stay under /volume2/docker.
set -euo pipefail
umask 077

readonly root="/volume2/docker/monitoring-extra"
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly here
readonly templates="$here/../../_persistent/prometheus/optional"
readonly user_name="ygg_monitor"
readonly -a dbs=(pg-arr pg-atuin pg-immich pg-keycloak)
readonly -a apps=(bazarr lidarr prowlarr radarr sonarr)

die() {
	printf 'ERROR: %s\n' "$*" >&2
	exit 1
}

usage() {
	printf 'Usage: %s prepare|deploy database|arr|mqtt|kuma|healthchecks [...]\n' "$0" >&2
	exit 2
}

[[ $# -ge 2 ]] || usage
[[ $EUID -eq 0 ]] || die "Run with sudo."
[[ $(hostname -s) == pleiades ]] || die "This script is for Pleiades only."
mode=$1
shift
[[ $mode == prepare || $mode == deploy ]] || usage
for group in "$@"; do
	case "$group" in
	database | arr | mqtt | kuma | healthchecks) ;;
	*) usage ;;
	esac
done

install -d -m 0700 "$root" "$root/collector-secrets" "$root/arr-secrets"
install -d -o 1028 -g 100 -m 0750 "$root/prometheus"
exec 9>"$root/lock"
flock -n 9 || die "Another monitoring rollout is running."
touch "$root/compose.env"
chmod 0600 "$root/compose.env"

# Keep a protected recovery DSN if a role creation fails. Never reset an
# existing database role or overwrite an existing credential automatically.
prepare_pg() {
	local container=$1 password file pending
	file="$root/collector-secrets/$container.dsn"
	if [[ -s $file ]]; then
		printf '%s: credential already present\n' "$container"
		return
	fi
	pending="$file.pending"
	[[ ! -e $pending ]] || die "Review existing protected pending DSN for $container before retrying."
	password=$(openssl rand -hex 32)
	printf 'postgresql://%s:%s@%s.ygg.nu:5432/postgres?sslmode=prefer' "$user_name" "$password" "$container" >"$pending"
	if ! printf "BEGIN;\nCREATE ROLE %s LOGIN PASSWORD '%s';\nGRANT pg_monitor TO %s;\nCOMMIT;\n" "$user_name" "$password" "$user_name" |
		docker exec -i "$container" sh -ec '
			admin=${POSTGRES_USER:-postgres}
			if [ -n "${POSTGRES_USER_FILE:-}" ]; then admin=$(cat "$POSTGRES_USER_FILE"); fi
			if [ -n "${POSTGRES_PASSWORD_FILE:-}" ]; then
				PGPASSWORD=$(cat "$POSTGRES_PASSWORD_FILE")
			else
				PGPASSWORD=${POSTGRES_PASSWORD:-}
			fi
			export PGPASSWORD
			exec psql -X -h 127.0.0.1 -U "$admin" -d postgres -v ON_ERROR_STOP=1 -q
		' >"$root/$container.provision.log" 2>&1; then
		die "$container role provisioning failed. Review the root-only log and pending DSN locally; do not paste them."
	fi
	mv -- "$pending" "$file"
	printf '%s: monitoring role created\n' "$container"
}

prepare_mongo() {
	local file password pending
	file="$root/collector-secrets/mongo.dsn"
	if [[ -s $file ]]; then
		printf 'mongo: credential already present\n'
		return
	fi
	pending="$file.pending"
	[[ ! -e $pending ]] || die "Review existing protected pending MongoDB DSN before retrying."
	password=$(openssl rand -hex 32)
	printf 'mongodb://%s:%s@mongo.ygg.nu:27017/admin?authSource=admin' "$user_name" "$password" >"$pending"
	if ! {
		printf '%s\n' 'const fs = require("fs");'
		printf '%s\n' 'const admin = new Mongo("mongodb://127.0.0.1:27017").getDB("admin");'
		printf '%s\n' 'const rootPassword = fs.readFileSync(process.env.MONGO_INITDB_ROOT_PASSWORD_FILE, "utf8").replace(/[\r\n]+$/, "");'
		printf '%s\n' 'if (!admin.auth(process.env.MONGO_INITDB_ROOT_USERNAME, rootPassword).ok) throw Error("Authentication failed");'
		printf '%s\n' 'if (admin.getUser("ygg_monitor")) throw Error("Monitoring role already exists");'
		printf 'admin.createUser({user:"%s",pwd:"%s",roles:[{role:"clusterMonitor",db:"admin"}]});\n' "$user_name" "$password"
	} | docker exec -i mongo mongosh --nodb --quiet --file /dev/stdin >"$root/mongo.provision.log" 2>&1; then
		die "MongoDB role provisioning failed. Review the root-only log and pending DSN locally; do not paste them."
	fi
	mv -- "$pending" "$file"
	printf 'mongo: monitoring role created\n'
}

prepare_arr() {
	local app file key
	for app in "${apps[@]}"; do
		file="$root/arr-secrets/$app-api-key"
		if [[ -s $file ]]; then
			printf '%s: API key already present\n' "$app"
			continue
		fi
		if [[ $app == bazarr ]]; then
			# Only read auth.apikey, not the Sonarr/Radarr keys in Bazarr.
			key=$(awk '
				/^auth:[[:space:]]*$/ { auth=1; next }
				/^[^[:space:]]/ { auth=0 }
				auth && /^[[:space:]]+apikey:/ { sub(/^[[:space:]]+apikey:[[:space:]]*/, ""); gsub(/["\047[:space:]]/, ""); print; exit }
			' /volume2/docker/bazarr/config/config.yaml 2>/dev/null || true)
		else
			key=$(python3 -c 'import sys; import xml.etree.ElementTree as ET; print(ET.parse(sys.argv[1]).getroot().findtext("ApiKey") or "")' "/volume2/docker/$app/config.xml" 2>/dev/null || true)
		fi
		if [[ ! $key =~ ^[[:alnum:]]{20,64}$ ]]; then
			read -rsp "$app API key (hidden): " key
			printf '\n'
		fi
		[[ $key =~ ^[[:alnum:]]{20,64}$ ]] || die "Invalid or empty API key for $app"
		printf '%s' "$key" >"$file"
		chown 65532:65532 "$file"
		chmod 0400 "$file"
		printf '%s: API key stored locally\n' "$app"
	done
}

prepare_key() {
	local file=$1 label=$2 value
	if [[ -s $file ]]; then
		printf '%s: key already present\n' "$label"
		return
	fi
	read -rsp "$label (hidden): " value
	printf '\n'
	[[ -n $value ]] || die "$label cannot be empty"
	printf '%s' "$value" >"$file"
}

prepare_healthchecks() {
	local host uuid
	if ! grep -q '^HC_PROJECT_UUID=' "$root/compose.env"; then
		read -rp 'Healthchecks hostname (no scheme/path): ' host
		read -rp 'Healthchecks project UUID: ' uuid
		[[ $host =~ ^[A-Za-z0-9.-]+(:[0-9]+)?$ ]] || die "Invalid Healthchecks hostname"
		[[ $uuid =~ ^[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$ ]] || die "Invalid project UUID"
		printf 'HC_METRICS_HOST=%s\nHC_PROJECT_UUID=%s\n' "$host" "$uuid" >>"$root/compose.env"
	fi
	prepare_key "$root/collector-secrets/healthchecks-key" "Healthchecks read-only project API key"
}

prepare_mqtt() {
	local username password image
	if [[ ! -s $root/mosquitto.env ]]; then
		printf '%s\n' "Create a dedicated Mosquitto account allowed to subscribe/read \$SYS/# only before continuing."
		read -rp 'MQTT monitoring username: ' username
		read -rsp 'MQTT monitoring password (hidden): ' password
		printf '\n'
		[[ -n $username && -n $password ]] || die "MQTT credentials cannot be empty"
		printf 'MQTT_USER=%s\nMQTT_PASS=%s\n' "$username" "$password" >"$root/mosquitto.env"
	fi
	if ! grep -q '^MOSQUITTO_EXPORTER_IMAGE=' "$root/compose.env"; then
		docker pull rommelandrea/mosquitto-exporter:latest
		image=$(docker image inspect --format '{{index .RepoDigests 0}}' rommelandrea/mosquitto-exporter:latest)
		[[ $image =~ ^(docker.io/)?rommelandrea/mosquitto-exporter@sha256:[a-f0-9]{64}$ ]] || die "Could not resolve MQTT exporter digest"
		printf 'MOSQUITTO_EXPORTER_IMAGE=%s\n' "$image" >>"$root/compose.env"
	fi
	grep '^MOSQUITTO_EXPORTER_IMAGE=' "$root/compose.env"
}

if [[ $mode == prepare ]]; then
	for group in "$@"; do
		case "$group" in
		database)
			for db in "${dbs[@]}"; do
				prepare_pg "$db"
			done
			prepare_mongo
			;;
		arr) prepare_arr ;;
		mqtt) prepare_mqtt ;;
		kuma)
			printf '%s\n' 'Create a Prometheus API key in Kuma; adding the first key disables legacy account/password metric access.'
			prepare_key "$root/collector-secrets/kuma-key" "Kuma Prometheus API key"
			;;
		healthchecks) prepare_healthchecks ;;
		esac
	done
	printf '%s\n' 'Preparation completed. No exporter containers have been started.'
	exit 0
fi

# Activation is additive. Exporter containers themselves are managed by
# Komodo; this command enables their scrape jobs only after they are running.
groups=("$@")
if [[ -f $root/enabled-groups ]]; then
	mapfile -t previous <"$root/enabled-groups"
	groups+=("${previous[@]}")
fi
mapfile -t groups < <(printf '%s\n' "${groups[@]}" | sort -u)

stage=$(mktemp -d "$root/stage.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
mkdir "$stage/prometheus"
db_enabled=false
for group in "${groups[@]}"; do
	case "$group" in
	database)
		for db in "${dbs[@]}" mongo; do
			[[ -s $root/collector-secrets/$db.dsn ]] || die "Missing $db DSN; prepare database first"
		done
		db_enabled=true
		;;
	arr)
		for app in "${apps[@]}"; do
			[[ -s $root/arr-secrets/$app-api-key ]] || die "Missing $app API key; prepare arr first"
			[[ $(docker inspect --format '{{.State.Running}}' "exportarr-$app" 2>/dev/null) == true ]] || die "Enable monitoring-arr in Komodo and deploy ygg-arr first"
		done
		cp "$templates/arr.yml" "$stage/prometheus/"
		;;
	mqtt)
		[[ -s $root/mosquitto.env ]] || die "Prepare mqtt first"
		[[ $(docker inspect --format '{{.State.Running}}' mosquitto-exporter 2>/dev/null) == true ]] || die "Enable monitoring-mqtt in Komodo and deploy ygg-hass first"
		cp "$templates/mqtt.yml" "$stage/prometheus/"
		;;
	kuma)
		[[ -s $root/collector-secrets/kuma-key ]] || die "Prepare kuma first"
		cp "$templates/kuma.yml" "$stage/prometheus/"
		cp "$root/collector-secrets/kuma-key" "$stage/prometheus/"
		;;
	healthchecks)
		[[ -s $root/collector-secrets/healthchecks-key ]] || die "Prepare healthchecks first"
		host=$(sed -n 's/^HC_METRICS_HOST=//p' "$root/compose.env")
		uuid=$(sed -n 's/^HC_PROJECT_UUID=//p' "$root/compose.env")
		[[ $host =~ ^[A-Za-z0-9.-]+(:[0-9]+)?$ ]] || die "Invalid Healthchecks hostname"
		[[ $uuid =~ ^[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$ ]] || die "Invalid project UUID"
		printf '%s\n' \
			'---' \
			'- job_name: healthchecks' \
			'  scheme: https' \
			"  metrics_path: /projects/$uuid/metrics/" \
			'  authorization:' \
			'    type: Bearer' \
			'    credentials_file: /etc/prometheus-extra/healthchecks-key' \
			'  static_configs:' \
			"    - targets: [\"$host\"]" >"$stage/prometheus/healthchecks.yml"
		cp "$root/collector-secrets/healthchecks-key" "$stage/prometheus/"
		;;
	*) die "Unknown persisted group: $group" ;;
	esac
done

# Check the updated base deployment before touching runtime files.
docker exec alloy test -d /run/alloy-config || die "Deploy the updated ygg-mon first"
docker exec prometheus test -d /etc/prometheus-extra || die "Deploy the updated ygg-mon first"
docker exec alloy test -d "/rootfs$root" || die "Alloy cannot see host monitoring configuration"

if [[ $db_enabled == true ]]; then
	mkdir "$stage/alloy"
	cp "$here/../../_persistent/loki/config.alloy" "$stage/alloy/"
	cp "$templates/database.alloy" "$stage/alloy/"
	docker exec alloy alloy validate "/rootfs$stage/alloy"
fi

# Prometheus runs as UID 1028/GID 100. Only its separately mounted
# directory is readable by that user; the parent and other secrets are root-only.
cp -a "$root/prometheus" "$stage/previous"
for file in "$stage/prometheus/"*; do
	[[ -f $file ]] || continue
	install -o 1028 -g 100 -m 0400 "$file" "$root/prometheus/$(basename "$file")"
done
if ! docker exec prometheus promtool check config /etc/prometheus/prometheus.yml; then
	find "$root/prometheus" -maxdepth 1 -type f -delete
	cp -a "$stage/previous/." "$root/prometheus/"
	die "Prometheus validation failed; previous optional scrape configuration restored"
fi

if [[ $db_enabled == true ]]; then
	if ! cmp -s "$templates/database.alloy" "$root/database.alloy"; then
		install -m 0600 "$templates/database.alloy" "$root/database.alloy"
		docker restart alloy >/dev/null
	fi
fi
docker kill --signal=HUP prometheus >/dev/null

# Nonsecret expected counts are scraped by the primary node exporter.
marker=$(mktemp /volume2/docker/.ygg-optional-monitoring.XXXXXXXX)
{
	printf '# HELP ygg_optional_expected_targets Expected authenticated monitoring targets by job.\n'
	printf '# TYPE ygg_optional_expected_targets gauge\n'
	for group in "${groups[@]}"; do
		case "$group" in
		database)
			printf 'ygg_optional_expected_targets{optional_job="integrations/postgres"} 4\n'
			printf 'ygg_optional_expected_targets{optional_job="integrations/mongodb"} 1\n'
			;;
		arr) printf 'ygg_optional_expected_targets{optional_job="exportarr"} 5\n' ;;
		mqtt) printf 'ygg_optional_expected_targets{optional_job="mosquitto"} 1\n' ;;
		kuma) printf 'ygg_optional_expected_targets{optional_job="kuma"} 1\n' ;;
		healthchecks) printf 'ygg_optional_expected_targets{optional_job="healthchecks"} 1\n' ;;
		esac
	done
} >"$marker"
chmod 0644 "$marker"
mv -- "$marker" /volume2/docker/ygg-optional-monitoring.prom
printf '%s\n' "${groups[@]}" >"$root/enabled-groups"
printf 'Enabled groups: %s\n' "${groups[*]}"
printf '%s\n' 'Verify live metrics in Prometheus after two scrape intervals.'
