#!/usr/bin/env bash
# One Js2 GPU instance running TotalSegmentator over the LNQ Annotate cases (Steve, 2026-12-28).
# Results go to the LNQ-data share and straight into the served payload folder, a case at a time
# (ops/segmentator/ts_runner.py). Reads ./trainer.conf (OS_CLOUD, IMAGE, NETWORK, KEY_NAME, SSH_KEY,
# SSH_USER, SECURITY_GROUPS, MANILA_*, MOUNT_POINT, FLOATING_IP, JUMP_HOST).
#
#   bin/segmentator.sh create [--flavor g3.xl] [--name lnq-segmentator]
#   bin/segmentator.sh ready   [name]        wait for first-boot setup + the GPU driver
#   bin/segmentator.sh deploy  [name] QUEUE [SUFFIX]  copy the runner and the queue (case ids, one per line) and
#                                      (re)start unit lnq-segmentator<SUFFIX> on it (e.g. -b, -c: more runners
#                                      sharing the cases; the runner locks each case)
#   bin/segmentator.sh status  [name]        unit state, GPU, progress
#   bin/segmentator.sh logs    [name]        follow the runner
#   bin/segmentator.sh ssh     [name] [cmd]
#   bin/segmentator.sh destroy [name]        delete the instance (its results stay on the share)
#
# GPU instances bill while they exist (shut off or not): destroy it when ALL-DONE.json appears.
set -euo pipefail
cd "$(dirname "$0")/.."
CONF="${TRAINER_CONF:-./trainer.conf}"
# shellcheck disable=SC1090
source "$CONF"
: "${OS_CLOUD:?}" "${IMAGE:?}" "${NETWORK:?}" "${KEY_NAME:?}" "${SSH_KEY:?}" "${SSH_USER:?}"
: "${MANILA_SHARE_NAME:?}" "${MANILA_SHARE_PATH:?}" "${MANILA_ACCESS_RULE_NAME:?}" "${MANILA_ACCESS_RULE_KEY:?}"
: "${SECURITY_GROUPS:=default,lnq-trainer}" "${MOUNT_POINT:=/media/share/LNQ-data}"
TS_VERSION=2.18.0
OS=(openstack --os-cloud "$OS_CLOUD")
DEFAULT_NAME=lnq-segmentator
OUT="$MOUNT_POINT/derived/totalsegmentator-$TS_VERSION/ct_lymph_nodes"

ssh_to() {   # ssh_to NAME [command...]: by its public address, else through the chronicle box
  local name="$1"; shift
  local addrs host
  addrs=$("${OS[@]}" server show "$name" -f value -c addresses | grep -oE '[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+' || true)
  [ -n "$addrs" ] || { echo "no address for $name" >&2; return 1; }
  host=$(echo "$addrs" | grep -E '^149\.165\.' | head -1 || true)
  local opts=(-i "$SSH_KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30 -o ConnectTimeout=20 -o BatchMode=yes)
  if [ -n "$host" ]; then ssh "${opts[@]}" "$SSH_USER@$host" "$@"
  else
    host=$(echo "$addrs" | grep -vE '^149\.165\.' | head -1)
    ssh "${opts[@]}" -o ProxyCommand="ssh -i $SSH_KEY -o IdentitiesOnly=yes -o BatchMode=yes -W %h:%p ${JUMP_USER:-ubuntu}@$JUMP_HOST" "$SSH_USER@$host" "$@"
  fi
}

cmd_create() {
  local name="$DEFAULT_NAME" flavor="g3.xl"
  while [ $# -gt 0 ]; do case "$1" in --flavor) flavor="$2"; shift 2 ;; --name) name="$2"; shift 2 ;; *) echo "unknown: $1" >&2; exit 1 ;; esac; done
  if "${OS[@]}" server show "$name" >/dev/null 2>&1; then echo "$name exists already"; exit 1; fi
  local used max
  used=$("${OS[@]}" limits show --absolute -f value -c Name -c Value | awk '$1=="totalInstancesUsed"{print $2}')
  max=$("${OS[@]}" limits show --absolute -f value -c Name -c Value | awk '$1=="maxTotalInstances"{print $2}')
  echo "instances: ${used:-?}/${max:-?}"
  local userdata; userdata=$(mktemp)
  MANILA_SHARE_NAME="$MANILA_SHARE_NAME" MANILA_SHARE_PATH="$MANILA_SHARE_PATH" MANILA_ACCESS_RULE_NAME="$MANILA_ACCESS_RULE_NAME" \
  MANILA_ACCESS_RULE_KEY="$MANILA_ACCESS_RULE_KEY" MOUNT_POINT="$MOUNT_POINT" TS_VERSION="$TS_VERSION" \
    envsubst '${MANILA_SHARE_NAME} ${MANILA_SHARE_PATH} ${MANILA_ACCESS_RULE_NAME} ${MANILA_ACCESS_RULE_KEY} ${MOUNT_POINT} ${TS_VERSION}' \
    < ops/cloud-init/segmentator.yml.tmpl > "$userdata"
  local sg=() IFS=','
  for g in $SECURITY_GROUPS; do sg+=(--security-group "$g"); done
  unset IFS
  echo "creating $name ($flavor, $IMAGE)..."
  "${OS[@]}" server create --image "$IMAGE" --flavor "$flavor" --network "$NETWORK" --key-name "$KEY_NAME" "${sg[@]}" \
    --user-data "$userdata" --wait "$name" -f value -c status
  rm -f "$userdata"
  if [ -n "${FLOATING_IP:-}" ]; then
    local st; st=$("${OS[@]}" floating ip show "$FLOATING_IP" -f value -c status 2>/dev/null || true)
    if [ "$st" = "DOWN" ]; then "${OS[@]}" server add floating ip "$name" "$FLOATING_IP" && echo "attached $FLOATING_IP"
    else echo "$FLOATING_IP is in use ($st): reaching $name through the chronicle box"; fi
  fi
  "${OS[@]}" server show "$name" -f value -c status -c addresses
}

cmd_ready() {
  local name="${1:-$DEFAULT_NAME}"
  for i in $(seq 1 90); do
    if ssh_to "$name" 'test -e /opt/lnq/setup-failed && echo FAILED; test -e /opt/lnq/setup-done && nvidia-smi --query-gpu=name,driver_version --format=csv,noheader' 2>/dev/null | grep -qE 'FAILED|[A-Za-z]'; then
      ssh_to "$name" 'test -e /opt/lnq/setup-failed && { echo "setup FAILED"; tail -30 /var/log/lnq-setup.log; exit 1; }; nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader; mountpoint '"$MOUNT_POINT"''
      return
    fi
    sleep 30
  done
  echo "not ready after 45 min" >&2; exit 1
}

cmd_deploy() {
  local name="${1:-$DEFAULT_NAME}" queue="${2:?QUEUE file}" sfx="${3:-}"
  ssh_to "$name" 'sudo install -d -m 0755 /opt/lnq/segmentator && sudo chown '"$SSH_USER"' /opt/lnq/segmentator'
  ssh_to "$name" 'cat > /opt/lnq/segmentator/ts_runner.py.new && mv /opt/lnq/segmentator/ts_runner.py.new /opt/lnq/segmentator/ts_runner.py' < ops/segmentator/ts_runner.py
  ssh_to "$name" "cat > /opt/lnq/segmentator/queue$sfx.txt" < "$queue"
  ssh_to "$name" "sudo tee /etc/systemd/system/lnq-segmentator$sfx.service >/dev/null" <<EOF
[Unit]
Description=LNQ segmentator$sfx (TotalSegmentator $TS_VERSION over the LNQ Annotate cases)
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=root
ExecStartPre=/opt/lnq/mount-share.sh
ExecStart=/opt/lnq/tsenv/bin/python /opt/lnq/segmentator/ts_runner.py /opt/lnq/segmentator/queue$sfx.txt
Restart=on-failure
RestartSec=60
[Install]
WantedBy=multi-user.target
EOF
  ssh_to "$name" "sudo systemctl daemon-reload && sudo systemctl enable lnq-segmentator$sfx.service && sudo systemctl restart lnq-segmentator$sfx.service && sleep 2 && systemctl is-active lnq-segmentator$sfx.service"
}

cmd_status() {
  local name="${1:-$DEFAULT_NAME}"
  "${OS[@]}" server show "$name" -f value -c status -c flavor 2>/dev/null || { echo "$name: no such instance"; return; }
  ssh_to "$name" "systemctl list-units 'lnq-segmentator*' --all --no-legend; nvidia-smi --query-gpu=utilization.gpu,memory.used --format=csv,noheader; \
    ls $OUT 2>/dev/null | grep -c LYMPH | sed 's/^/case folders: /'; ls $OUT/*/done.json 2>/dev/null | wc -l | sed 's/^/done: /'; \
    test -e $OUT/ALL-DONE.json && cat $OUT/ALL-DONE.json; tail -3 $OUT/runner.log.jsonl 2>/dev/null"
}

cmd_logs() { local name="${1:-$DEFAULT_NAME}"; ssh_to "$name" "sudo journalctl -u lnq-segmentator.service -f -n 50"; }

cmd_destroy() {
  local name="${1:-$DEFAULT_NAME}"
  "${OS[@]}" server delete --wait "$name" && echo "deleted $name"
}

c="${1:-}"; shift || true
case "$c" in
  create) cmd_create "$@" ;; ready) cmd_ready "$@" ;; deploy) cmd_deploy "$@" ;; status) cmd_status "$@" ;;
  logs) cmd_logs "$@" ;; ssh) n="${1:-$DEFAULT_NAME}"; shift || true; ssh_to "$n" "$@" ;; destroy) cmd_destroy "$@" ;;
  *) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
