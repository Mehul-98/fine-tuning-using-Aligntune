#!/usr/bin/env bash
# [AWS, untested] The laptop version of the reaper. For an account where the Lambda cannot be deployed.
# Run it by hand at the end of a session and any time you step away. It does not run by itself.
#   aws/reaper-local.sh --dry-run     show what it would do (do this first)
#   aws/reaper-local.sh               do it
#   DRY_RUN=true aws/reaper-local.sh  same as --dry-run
# Environment: GPU_TTL_HOURS (6), STRAY_TTL_HOURS (8). It never deletes a cluster.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh" || exit 1
command -v python3 >/dev/null 2>&1 || { echo "STOP: python3 not found. On macOS: brew install python" >&2; exit 1; }
command -v eksctl >/dev/null 2>&1 || echo "WARN: eksctl not found. It can report, but it cannot scale a node group. On macOS: brew install eksctl" >&2
exec python3 "$HERE/reaper/reaper_local.py" "$@"
