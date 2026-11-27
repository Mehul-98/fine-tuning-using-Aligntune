#!/usr/bin/env bash
# Usage: render.sh <template> <output>. Replaces the __NAME__ markers. Needs no extra tools.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
require_quota_env
require_vpc_env
: "${EKS_VERSION:?set EKS_VERSION}"
: "${MY_IP:?set MY_IP}"
: "${EXPIRES:?set EXPIRES}"
sed -e "s|__CLUSTER_NAME__|$CLUSTER_NAME|g" \
    -e "s|__EKS_VERSION__|$EKS_VERSION|g" \
    -e "s|__MY_IP__|$MY_IP|g" \
    -e "s|__EXPIRES__|$EXPIRES|g" \
    -e "s|__AZ1__|$AZ1|g" \
    -e "s|__AZ2__|$AZ2|g" \
    -e "s|__BUCKET__|$BUCKET|g" \
    -e "s|__GPU_INSTANCE_TYPE__|$GPU_INSTANCE_TYPE|g" \
    -e "s|__GPU_MAX_NODES__|$GPU_MAX_NODES|g" \
    -e "s|__CPU_MAX_NODES__|$CPU_MAX_NODES|g" \
    -e "s|__VPC_ID__|$EXISTING_VPC_ID|g" \
    -e "s|__SUBNET_KIND__|private|g" \
    -e "s|__PRIVATE_NETWORKING__|true|g" \
    "$1" > "$2.sed"
if grep -q '__SUBNET_LINES__' "$2.sed"; then
  [ -f "$HERE/.rendered/subnets.yaml" ] || { echo "STOP: aws/.rendered/subnets.yaml is missing. Run aws/vpc-check.sh first." >&2; exit 1; }
  awk -v f="$HERE/.rendered/subnets.yaml" '/__SUBNET_LINES__/ { while ((getline line < f) > 0) print line; next } { print }' "$2.sed" > "$2"
else
  cp "$2.sed" "$2"
fi
rm -f "$2.sed"
if grep -n '__[A-Z0-9_]*__' "$2"; then echo "STOP: unreplaced marker in $2" >&2; exit 1; fi
echo "rendered $2"
