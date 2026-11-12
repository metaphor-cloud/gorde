#!/usr/bin/env bash
# One gorde command on a throwaway EC2 instance, with a staging volume sized from `gorde plan`.
#
# Launched per run (EventBridge Scheduler -> ec2:RunInstances on a launch template whose
# shutdown behaviour is `terminate`). The instance needs instance-metadata tags enabled and:
#   tag gorde:job      the job name
#   tag gorde:command  run | prune | check | init   (default run)
# Settings come from the environment (the launch template's user data exports them):
#   GORDE_IMAGE                 image to run (an ECR image is logged into with the instance role)
#   GORDE_CONFIG_PARAMETER      SSM parameter holding gorde.yaml (SecureString or String)
#   GORDE_SECRETS               space-separated VAR=secret-id[:json-key]; each becomes an env var
#                               in the container, for `env:VAR` references in the config
#   GORDE_LOG_GROUP             CloudWatch log group for gorde's and this script's logs
#   GORDE_VOLUME_FACTOR_PCT     staging size as a percentage of the plan estimate (default 150)
#   GORDE_VOLUME_HEADROOM_GIB   added on top, for restic's cache and the manifest (default 20)
#   GORDE_VOLUME_DEFAULT_GIB    size when there is nothing to estimate: prune, check, init, streamed
#                               jobs, or an engine without an estimate (default 50)
#   GORDE_VOLUME_MAX_GIB        refuse to run above this (default 4096)
#   GORDE_VOLUME_THROUGHPUT     gp3 MiB/s (default 250)
#   GORDE_VOLUME_IOPS           gp3 IOPS (default 3000)
#   GORDE_MAX_LIFETIME_MIN      hard stop: the instance powers off after this (default 720)
# Every exit path powers the instance off, which terminates it and deletes the volume.
set -Eeuo pipefail

: "${GORDE_IMAGE:?}" "${GORDE_CONFIG_PARAMETER:?}" "${GORDE_LOG_GROUP:?}"
GORDE_SECRETS="${GORDE_SECRETS:-}"
FACTOR_PCT="${GORDE_VOLUME_FACTOR_PCT:-150}"
HEADROOM_GIB="${GORDE_VOLUME_HEADROOM_GIB:-20}"
DEFAULT_GIB="${GORDE_VOLUME_DEFAULT_GIB:-50}"
MAX_GIB="${GORDE_VOLUME_MAX_GIB:-4096}"
THROUGHPUT="${GORDE_VOLUME_THROUGHPUT:-250}"
IOPS="${GORDE_VOLUME_IOPS:-3000}"
MAX_LIFETIME_MIN="${GORDE_MAX_LIFETIME_MIN:-720}"
# Overridable for the test suite only.
IMDS="${GORDE_IMDS_URL:-http://169.254.169.254}"
DEVICE_DIR="${GORDE_DEVICE_DIR:-/dev/disk/by-id}"
WORK="${GORDE_WORK_DIR:-/mnt/gorde}"
RUNTIME_DIR="${GORDE_RUNTIME_DIR:-/run/gorde}"
DEVICE_NAME=/dev/sdf
GIB=$((1024 * 1024 * 1024))

INSTANCE_ID=""
JOB=""
COMMAND=""
STREAM=""

# One JSON object per line on stdout (the console log), and to CloudWatch once the stream exists.
log() {
  local level="$1" message="$2" data="${3:-"{}"}"
  local line
  line="$(python3 -c 'import json,sys
level, message, data, job, command, instance = sys.argv[1:]
print(json.dumps({"level": level, "message": message, "component": "gorde-ephemeral",
                  "job": job, "command": command, "instance_id": instance, "data": json.loads(data)}))' \
    "$level" "$message" "$data" "$JOB" "$COMMAND" "$INSTANCE_ID")"
  printf '%s\n' "$line"
  if [[ -n "$STREAM" ]]; then
    local events
    events="$(python3 -c 'import json,sys,time; print(json.dumps([{"timestamp": int(time.time() * 1000), "message": sys.argv[1]}]))' "$line")"
    aws logs put-log-events --log-group-name "$GORDE_LOG_GROUP" --log-stream-name "$STREAM/runner" \
      --log-events "$events" >/dev/null 2>&1 \
      || printf '%s\n' '{"level":"warn","message":"cloudwatch put failed","component":"gorde-ephemeral","data":{"reason":"log_put_failed"}}'
  fi
}

finish() {
  local rc=$?
  if ((rc == 0)); then
    log info "runner finished" "{\"exit_code\":0}"
  else
    log error "runner failed" "{\"exit_code\":$rc,\"reason\":\"${FAIL_REASON:-runner_error}\"}"
  fi
  rm -rf "$RUNTIME_DIR"
  poweroff_instance
}

poweroff_instance() {
  shutdown -h now
}

fail() {
  FAIL_REASON="$1"
  log error "$2" "${3:-"{}"}"
  exit 1
}

imds() {
  local token
  token="$(curl -fsS -X PUT "$IMDS/latest/api/token" -H 'X-aws-ec2-metadata-token-ttl-seconds: 300')"
  curl -fsS -H "X-aws-ec2-metadata-token: $token" "$IMDS/latest/$1"
}

# gib_for_estimate <bytes|empty> -> GiB to request
gib_for_estimate() {
  local bytes="$1"
  if [[ -z "$bytes" || "$bytes" == none || "$bytes" == 0 ]]; then
    echo "$DEFAULT_GIB"
    return
  fi
  local scaled=$(((bytes * FACTOR_PCT + 99) / 100))
  echo $(((scaled + GIB - 1) / GIB + HEADROOM_GIB))
}

# Plan JSON on stdin -> "<estimated_bytes or none> <staging mode>"
read_plan() {
  python3 -c 'import json,sys
p = json.load(sys.stdin)
e = p.get("estimated_bytes")
print("none" if e is None else int(e), p.get("staging") or "always")'
}

write_env_file() {
  local env_file="$1" pair var ref secret_id key value
  install -m 0600 /dev/null "$env_file"
  for pair in $GORDE_SECRETS; do
    var="${pair%%=*}"
    ref="${pair#*=}"
    secret_id="$ref"
    key=""
    # An ARN contains colons; a JSON key is the part after the ARN's seventh field.
    if [[ "$ref" == arn:* ]]; then
      secret_id="$(cut -d: -f1-7 <<<"$ref")"
      key="$(cut -d: -f8- -s <<<"$ref")"
    elif [[ "$ref" == *:* ]]; then
      secret_id="${ref%%:*}"
      key="${ref#*:}"
    fi
    if ! value="$(aws secretsmanager get-secret-value --secret-id "$secret_id" --query SecretString --output text)"; then
      fail secret_unreadable "cannot read secret" "{\"variable\":\"$var\"}"
    fi
    if [[ -n "$key" ]]; then
      if ! value="$(KEY="$key" python3 -c 'import json,os,sys; print(json.load(sys.stdin)[os.environ["KEY"]])' <<<"$value")"; then
        fail secret_key_missing "secret has no such key" "{\"variable\":\"$var\",\"key\":\"$key\"}"
      fi
    fi
    if [[ "$value" == *$'\n'* ]]; then
      fail secret_multiline "secret value spans lines; docker env files cannot carry it" "{\"variable\":\"$var\"}"
    fi
    printf '%s=%s\n' "$var" "$value" >>"$env_file"
  done
}

docker_login_if_ecr() {
  local registry="${GORDE_IMAGE%%/*}"
  if [[ "$registry" =~ ^[0-9]+\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com$ ]]; then
    aws ecr get-login-password --region "${BASH_REMATCH[1]}" | docker login --username AWS --password-stdin "$registry" >/dev/null \
      || fail ecr_login_failed "ecr login failed" "{\"registry\":\"$registry\"}"
  fi
}

gorde() {
  local mode="$1"
  shift
  local args=(--rm --env-file "$RUNTIME_DIR/env" -e GORDE_CONFIG=/etc/gorde/gorde.yaml
    -v "$RUNTIME_DIR/gorde.yaml:/etc/gorde/gorde.yaml:ro")
  if [[ "$mode" == work ]]; then
    # gorde stages, locks and fetches under the temp dir; restic caches under XDG_CACHE_HOME.
    args+=(-v "$WORK:/work" -e TMPDIR=/work -e XDG_CACHE_HOME=/work/cache
      --log-driver awslogs --log-opt "awslogs-group=$GORDE_LOG_GROUP" --log-opt "awslogs-stream=$STREAM/gorde")
  fi
  docker run "${args[@]}" "$GORDE_IMAGE" --log-format json "$@"
}

create_volume() {
  local gib="$1" az volume_id device
  az="$(imds meta-data/placement/availability-zone)"
  volume_id="$(aws ec2 create-volume --availability-zone "$az" --size "$gib" --volume-type gp3 \
    --throughput "$THROUGHPUT" --iops "$IOPS" --encrypted \
    --tag-specifications "ResourceType=volume,Tags=[{Key=gorde:job,Value=$JOB},{Key=gorde:instance,Value=$INSTANCE_ID},{Key=gorde:ephemeral,Value=true}]" \
    --query VolumeId --output text)" || fail volume_create_failed "cannot create staging volume" "{\"size_gib\":$gib}"
  aws ec2 wait volume-available --volume-ids "$volume_id" \
    || fail volume_not_available "staging volume never became available" "{\"volume_id\":\"$volume_id\"}"
  aws ec2 attach-volume --volume-id "$volume_id" --instance-id "$INSTANCE_ID" --device "$DEVICE_NAME" >/dev/null \
    || fail volume_attach_failed "cannot attach staging volume" "{\"volume_id\":\"$volume_id\"}"
  # From here termination deletes it; before this line a crash leaves a volume tagged gorde:ephemeral.
  aws ec2 modify-instance-attribute --instance-id "$INSTANCE_ID" \
    --block-device-mappings "[{\"DeviceName\":\"$DEVICE_NAME\",\"Ebs\":{\"DeleteOnTermination\":true}}]" \
    || fail volume_delete_on_termination_failed "cannot mark staging volume delete-on-termination" "{\"volume_id\":\"$volume_id\"}"
  # Nitro exposes EBS as NVMe; the serial is the volume id without its dash.
  device="$DEVICE_DIR/nvme-Amazon_Elastic_Block_Store_${volume_id/-/}"
  local i
  for ((i = 0; i < 60; i++)); do
    [[ -e "$device" ]] && break
    sleep 2
  done
  [[ -e "$device" ]] || fail volume_device_missing "staging volume attached but no device appeared" "{\"volume_id\":\"$volume_id\"}"
  mkfs.xfs -q "$device"
  mkdir -p "$WORK"
  mount "$device" "$WORK"
  # The image runs as uid 10500.
  mkdir -p "$WORK/cache"
  chown -R 10500:10500 "$WORK"
  log info "staging volume ready" "{\"volume_id\":\"$volume_id\",\"size_gib\":$gib}"
}

main() {
  trap finish EXIT
  shutdown -h "+$MAX_LIFETIME_MIN" >/dev/null 2>&1 || true

  INSTANCE_ID="$(imds meta-data/instance-id)"
  JOB="$(imds meta-data/tags/instance/gorde:job)" || fail job_tag_missing "instance has no gorde:job tag"
  COMMAND="$(imds meta-data/tags/instance/gorde:command 2>/dev/null || echo run)"
  case "$COMMAND" in
    run | prune | check | init) ;;
    *) fail command_unsupported "unsupported gorde:command tag" "{\"value\":\"$COMMAND\"}" ;;
  esac
  STREAM="$JOB/$INSTANCE_ID"
  aws logs create-log-stream --log-group-name "$GORDE_LOG_GROUP" --log-stream-name "$STREAM/runner" >/dev/null 2>&1 || true
  log info "runner started" "{\"image\":\"$GORDE_IMAGE\",\"max_lifetime_min\":$MAX_LIFETIME_MIN}"

  mkdir -p "$RUNTIME_DIR"
  chmod 0700 "$RUNTIME_DIR"
  aws ssm get-parameter --name "$GORDE_CONFIG_PARAMETER" --with-decryption --query Parameter.Value --output text \
    >"$RUNTIME_DIR/gorde.yaml" || fail config_unreadable "cannot read config parameter" "{\"parameter\":\"$GORDE_CONFIG_PARAMETER\"}"
  chmod 0644 "$RUNTIME_DIR/gorde.yaml"
  write_env_file "$RUNTIME_DIR/env"

  docker_login_if_ecr
  docker pull -q "$GORDE_IMAGE" >/dev/null || fail image_pull_failed "cannot pull image" "{\"image\":\"$GORDE_IMAGE\"}"

  local gib="$DEFAULT_GIB" estimate="" staging=""
  if [[ "$COMMAND" == run ]]; then
    local plan_json
    plan_json="$(gorde plain --json plan "$JOB")" || fail plan_failed "gorde plan failed"
    read -r estimate staging < <(read_plan <<<"$plan_json")
    [[ "$estimate" == none ]] && estimate=""
    if [[ "$staging" != never ]]; then
      gib="$(gib_for_estimate "$estimate")"
    fi
  fi
  if ((gib > MAX_GIB)); then
    fail volume_too_large "staging volume would exceed the cap" "{\"size_gib\":$gib,\"max_gib\":$MAX_GIB,\"estimated_bytes\":${estimate:-null}}"
  fi
  log info "staging volume sized" "{\"size_gib\":$gib,\"estimated_bytes\":${estimate:-null},\"staging\":\"${staging:-n/a}\"}"
  create_volume "$gib"

  local rc=0
  case "$COMMAND" in
    run) gorde work run "$JOB" || rc=$? ;;
    prune) gorde work prune "$JOB" || rc=$? ;;
    check) gorde work check "$JOB" --read-data-subset 5% || rc=$? ;;
    init) gorde work init "$JOB" || rc=$? ;;
  esac
  if ((rc != 0)); then
    FAIL_REASON="gorde_exit_$rc"
    return "$rc"
  fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
