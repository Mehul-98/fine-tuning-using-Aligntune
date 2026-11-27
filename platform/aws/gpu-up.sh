#!/usr/bin/env bash
# [AWS, untested] Starts N GPU nodes (default 1). THE METER RUNS: about $1.23/hour per g5.2xlarge node ($1.212 plus disk and IP).
# N can never be more than GPU_MAX_NODES (the number your vCPU quota fits; written by 00-preflight.sh).
# With the reaper Lambda, the group goes back to 0 after the TTL (6 hours). Without it (GUARD_REAPER=no) only you stop it:
# gpu-down.sh, or aws/session-end.sh at the end of the session.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
require_quota_env
n="${1:-1}"
case "$n" in
  [1-9]) ;;
  *) echo "STOP: N must be a number from 1 to 9" >&2; exit 1;;
esac
if [ "$n" -gt "$GPU_MAX_NODES" ]; then
  echo "STOP: you asked for $n GPU nodes, the quota check allows $GPU_MAX_NODES (aws/quota.env)" >&2
  exit 1
fi
no_reaper_reminder
aws eks update-nodegroup-config --cluster-name "$CLUSTER_NAME" --nodegroup-name gpu-a10g \
  --scaling-config "minSize=0,maxSize=$GPU_MAX_NODES,desiredSize=$n" >/dev/null
echo "waiting for $n GPU node(s) to report nvidia.com/gpu (3 to 8 minutes)"
for _ in $(seq 1 60); do
  got="$(kubectl get nodes -l role=gpu -o jsonpath='{range .items[*]}{.status.allocatable.nvidia\.com/gpu}{"\n"}{end}' 2>/dev/null | grep -c '^[1-9]' || true)"
  [ "$got" -ge "$n" ] && { kubectl get nodes -l role=gpu; echo "GPU_UP $n node(s). Run gpu-down.sh when finished."; exit 0; }
  sleep 15
done
echo "TIMEOUT: GPU node not ready. Check: kubectl get nodes -l role=gpu; kubectl -n kube-system get pods -l name=nvidia-device-plugin-ds" >&2
echo "If the node group shows VcpuLimitExceeded: an earlier GPU node may still be shutting down, or other instances use the G and VT quota. Wait 5 minutes and run again." >&2
exit 1
