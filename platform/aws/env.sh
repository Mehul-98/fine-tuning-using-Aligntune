# Source this file. Do not run it. Every script in aws/ sources it first.
# zsh arrays are 1-indexed, so BASH_SOURCE[0] is empty in zsh; fall back to $0, which zsh sets
# to the sourced file's path when invoked with `.` or `source`. Bash fills BASH_SOURCE[0] either way.
_here="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# The AWS CLI v2 pager waits for a key press ("(END)") and hangs scripts. Switch it off for everything below.
export AWS_PAGER=""
[ -f "$_here/local.env" ] && . "$_here/local.env"

export AWS_REGION=us-east-1
export AWS_DEFAULT_REGION=us-east-1
export CLUSTER_NAME=aligntune
export PROJECT_TAG=aligntune
export AZ1="${AZ1:-us-east-1a}"
export AZ2="${AZ2:-us-east-1b}"
export EXPIRES_DAYS="${EXPIRES_DAYS:-21}"

# Existing-VPC mode (the default path for the shared sandbox account, where eksctl may not create a VPC).
# Example values from Mehul's account (put YOUR values in aws/local.env; run aws/vpc-discover.sh to find them):
#   export EXISTING_VPC_ID=vpc-01dce3203678b4e27
#   export EXISTING_PRIVATE_SUBNET_IDS=subnet-0f09c297200173499,subnet-092dc1ebbe25d7bb1   # AZ1 subnet FIRST
# Empty EXISTING_VPC_ID means: eksctl creates its own VPC (needs ec2:CreateVpc and more; an SCP may deny that).
# aws/vpc-check.sh validates the two values (read only) and writes aws/.rendered/vpc.env, which is read below.
export EXISTING_VPC_ID="${EXISTING_VPC_ID:-}"
export EXISTING_PRIVATE_SUBNET_IDS="${EXISTING_PRIVATE_SUBNET_IDS:-}"
if [ -n "$EXISTING_VPC_ID" ] && [ -f "$_here/.rendered/vpc.env" ]; then . "$_here/.rendered/vpc.env"; fi
export GPU_TTL_HOURS="${GPU_TTL_HOURS:-6}"
export ALERT_EMAIL="${ALERT_EMAIL:-}"
export BUDGET_USD="${BUDGET_USD:-1000}"

# GPU node settings. 00-preflight.sh reads your quota and writes aws/quota.env (it overwrites GPU_MAX_NODES,
# the pod sizes and CPU_MAX_NODES). Change the type or the wanted maximum in aws/local.env, then run the preflight again.
# Default maximum is 2 GPU nodes. 3 or 4 also needs GPU_COST_GUARD_OK=yes in aws/local.env (see quota-check.sh).
export GPU_INSTANCE_TYPE="${GPU_INSTANCE_TYPE:-g5.2xlarge}"
export GPU_MAX_WANTED="${GPU_MAX_WANTED:-2}"
[ -f "$_here/quota.env" ] && . "$_here/quota.env"
export GPU_MAX_NODES="${GPU_MAX_NODES:-2}"
export CPU_MAX_NODES="${CPU_MAX_NODES:-2}"
export GPU_POD_CPU="${GPU_POD_CPU:-7}"
export GPU_POD_MEM_REQ="${GPU_POD_MEM_REQ:-25Gi}"
export GPU_POD_MEM_LIM="${GPU_POD_MEM_LIM:-28Gi}"
# GUARD_REAPER=no (set by 02-deploy-guard.sh in aws/local.env) means the reaper Lambda does not exist on this account.
export GUARD_REAPER="${GUARD_REAPER:-yes}"
no_reaper_reminder() {
  [ "$GUARD_REAPER" = no ] || return 0
  cat <<'MSG'
##############################################################################
# NO REAPER LAMBDA ON THIS ACCOUNT. NOTHING STOPS A GPU NODE FOR YOU.
# One forgotten g5.2xlarge costs about $30 per day.
# Before you close the laptop:   aws/session-end.sh
##############################################################################
MSG
}
require_vpc_env() {
  [ -n "$EXISTING_VPC_ID" ] || return 0
  if [ "${VPC_CHECKED_FOR:-}" != "$EXISTING_VPC_ID|$EXISTING_PRIVATE_SUBNET_IDS" ]; then
    echo "STOP: the VPC settings were not checked yet, or they changed. Run aws/vpc-check.sh first." >&2
    return 1
  fi
}
require_quota_env() {
  if [ "${QUOTA_FOR_TYPE:-}" != "$GPU_INSTANCE_TYPE" ]; then
    echo "STOP: aws/quota.env is missing or was made for another GPU type. Run aws/00-preflight.sh first." >&2
    return 1
  fi
}

if ! command -v aws >/dev/null 2>&1; then
  echo "STOP: the aws CLI is not installed. On macOS: brew install awscli" >&2
  return 1
fi
ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)" || return 1
export ACCOUNT_ID
if [ -n "${EXPECTED_ACCOUNT_ID:-}" ] && [ "$EXPECTED_ACCOUNT_ID" != "$ACCOUNT_ID" ]; then
  echo "STOP: logged in to account $ACCOUNT_ID, expected $EXPECTED_ACCOUNT_ID" >&2
  return 1
fi
export BUCKET="aligntune-${ACCOUNT_ID}-${AWS_REGION}"
export ECR_REGISTRY="${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"
export TRAIN_IMAGE="${TRAIN_IMAGE:-${ECR_REGISTRY}/aligntune/train:v1}"
export AWS_DIR="$_here"
