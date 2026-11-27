#!/usr/bin/env bash
# Usage: kr.sh <manifest>   prints the manifest with the __MARKERS__ replaced. Pipe it to kubectl apply -f -
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
require_quota_env
VLLM_IMAGE="${VLLM_IMAGE:-vllm/vllm-openai:v0.32.0-cu129}"
out="$(sed -e "s|__TRAIN_IMAGE__|$TRAIN_IMAGE|g" \
    -e "s|__VLLM_IMAGE__|$VLLM_IMAGE|g" \
    -e "s|__BUCKET__|$BUCKET|g" \
    -e "s|__RUN_ID__|${RUN_ID:-unset}|g" \
    -e "s|__GPU_MAX_NODES__|$GPU_MAX_NODES|g" \
    -e "s|__GPU_POD_CPU__|$GPU_POD_CPU|g" \
    -e "s|__GPU_POD_MEM_REQ__|$GPU_POD_MEM_REQ|g" \
    -e "s|__GPU_POD_MEM_LIM__|$GPU_POD_MEM_LIM|g" \
    "$1")"
if grep -n '__[A-Z0-9_]*__' <<<"$out" >&2; then echo "STOP: unreplaced marker in $1" >&2; exit 1; fi
printf '%s\n' "$out"
