#!/usr/bin/env bash
# [AWS, untested] End of session, one command: scale the GPU group to 0, wait until no GPU instance runs,
# list every running instance, and show what the local reaper would do. Run it before you close the laptop.
# Options: SESSION_END_WAIT=0 skips the wait. SESSION_END_POLL_SECONDS (20) is the pause between checks.
# SESSION_END_MAX_WAIT_SECONDS (360) is how long it waits for the GPU instance to stop.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh" || exit 1

echo "1. scale the GPU node group to 0"
"$HERE/gpu-down.sh" || echo "WARN: gpu-down failed (no cluster? then there is no GPU node group). Read the list below."

list_running() {
  aws ec2 describe-instances --filters Name=instance-state-name,Values=pending,running --output json |
    python3 -c 'import json, os, sys
project, cluster = os.environ["PROJECT_TAG"], os.environ["CLUSTER_NAME"]
ours, other = [], []
for r in json.load(sys.stdin).get("Reservations", []):
    for i in r.get("Instances", []):
        tags = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
        row = (i["InstanceId"], i.get("InstanceType", "?"), i.get("LaunchTime", "?"), tags.get("eks:nodegroup-name", "-"), tags.get("Name", "-"), tags.get("owner", "-"))
        mine = tags.get("project") == project or tags.get("eks:cluster-name") == cluster
        (ours if mine else other).append(row)
print("tagged project=%s (ours):" % project)
for r in ours:
    print("  %s  %-12s  %s  group=%s  name=%s  owner=%s" % r)
if not ours:
    print("  (none)")
if other:
    print("not tagged project=%s: probably not ours, never touched, informational (%d):" % (project, len(other)))
    for r in other[:10]:
        print("  %s  %-12s  %s  group=%s  name=%s  owner=%s" % r)
    if len(other) > 10:
        print("  ... and %d more. All of them: aws/status.sh" % (len(other) - 10))
gpu = [r for r in ours if r[1][:1] in ("g", "p")]
print("GPU_INSTANCES=%d TOTAL=%d" % (len(gpu), len(ours)))'
}

echo "2. running instances (a GPU node needs 2 to 5 minutes to stop). Only the GPU instances of this project count."
polls=0
max_polls=$(( ${SESSION_END_MAX_WAIT_SECONDS:-360} / ${SESSION_END_POLL_SECONDS:-20} ))
[ "${SESSION_END_WAIT:-1}" = 0 ] && max_polls=0
while :; do
  out="$(list_running)" || { echo "STOP: could not list the instances. Run aws/status.sh." >&2; exit 1; }
  printf '%s\n' "$out"
  case "$out" in *"GPU_INSTANCES=0 "*) break;; esac
  polls=$((polls + 1))
  if [ "$polls" -gt "$max_polls" ]; then
    echo "##############################################################################"
    echo "# A GPU INSTANCE IS STILL RUNNING. About \$1.23 per hour. Do not leave."
    echo "# Run aws/session-end.sh again in 5 minutes. If it stays: aws/status.sh, then aws/teardown.sh --yes."
    echo "##############################################################################"
    exit 1
  fi
  sleep "${SESSION_END_POLL_SECONDS:-20}"
done

echo "3. what the local reaper would do (report only)"
"$HERE/reaper-local.sh" --dry-run || true
no_reaper_reminder
echo "SESSION_END_OK: no GPU instance is running."
