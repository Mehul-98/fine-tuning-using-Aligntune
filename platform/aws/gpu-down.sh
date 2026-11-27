#!/usr/bin/env bash
# [AWS, untested] Scales the GPU node group to 0. Always run this after a GPU job.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
aws eks update-nodegroup-config --cluster-name "$CLUSTER_NAME" --nodegroup-name gpu-a10g \
  --scaling-config "minSize=0,maxSize=$GPU_MAX_NODES,desiredSize=0" >/dev/null
echo "GPU_DOWN requested. Instances stop within 2 to 5 minutes. Check with aws/status.sh"
