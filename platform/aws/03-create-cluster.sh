#!/usr/bin/env bash
# [AWS, untested] Creates the EKS cluster. THE CLOCK STARTS: about $0.28/hour (about $6.7/day) until teardown.sh.
# Takes 15 to 25 minutes. Pass --yes to skip the questions.
# Two modes. EXISTING_VPC_ID set (the default path for the shared sandbox): eksctl uses that VPC and your private subnets,
# and creates no VPC, subnet, route table or gateway. EXISTING_VPC_ID empty: eksctl creates its own VPC.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
. "$HERE/stack-lib.sh"
require_quota_env
export ASSUME_YES=0
for a in "$@"; do [ "$a" = --yes ] && ASSUME_YES=1; done

# 1. Read-only checks of the VPC settings, before any question.
"$HERE/vpc-check.sh" || exit 1
. "$HERE/env.sh"
require_vpc_env

# 2. Stacks that an earlier attempt left behind: show why, offer to delete them.
failed_list() { our_failed_stacks "eksctl-${CLUSTER_NAME}-" | tr '\n' ' '; }
leftovers="$(failed_list)"
if [ -n "${leftovers// /}" ]; then
  echo "An earlier attempt left failed stack(s): $leftovers"
  for st in $leftovers; do
    echo "--- why $st failed"
    stack_failures "$st"
  done
  if aws eks describe-cluster --name "$CLUSTER_NAME" >/dev/null 2>&1; then
    echo "STOP: the EKS cluster $CLUSTER_NAME still exists. Run: eksctl delete cluster --name $CLUSTER_NAME --region $AWS_REGION --wait" >&2
    exit 1
  fi
  if [ "$ASSUME_YES" != 1 ]; then
    printf 'Delete the failed stack(s) and try again? They hold nothing of value (a stack that rolled back created nothing). Type yes: '
    read -r answer
    [ "$answer" = "yes" ] || { echo "cancelled"; exit 1; }
  fi
  # Node group and add-on stacks first, the cluster stack last.
  for st in $leftovers; do
    [ "$st" = "eksctl-${CLUSTER_NAME}-cluster" ] && continue
    delete_our_stack "$st" || { echo "STOP: could not delete $st. See the message above." >&2; exit 1; }
  done
  for st in $leftovers; do
    [ "$st" = "eksctl-${CLUSTER_NAME}-cluster" ] || continue
    delete_our_stack "$st" || { echo "STOP: could not delete $st. See the message above." >&2; exit 1; }
  done
fi

if [ "$ASSUME_YES" != 1 ]; then
  printf 'Create cluster "%s" in %s? Idle cost about $6.7/day. Type yes: ' "$CLUSTER_NAME" "$AWS_REGION"
  read -r answer
  [ "$answer" = "yes" ] || { echo "cancelled"; exit 1; }
fi

if [ -z "${EKS_VERSION:-}" ]; then
  read -r EKS_VERSION status <<<"$(aws eks describe-cluster-versions --default-only --output json |
    python3 -c 'import json,sys
v = json.load(sys.stdin)["clusterVersions"][0]
print(v["clusterVersion"], v["status"])')"
  if [ "$status" != "STANDARD_SUPPORT" ]; then
    echo "STOP: default version $EKS_VERSION is in $status (extended support costs more). Set EKS_VERSION to a standard-support version." >&2
    exit 1
  fi
fi
export EKS_VERSION
MY_IP="${MY_IP:-$(curl -fsS https://checkip.amazonaws.com | tr -d '[:space:]')}"
export MY_IP
EXPIRES="$(python3 -c "import datetime,sys; print((datetime.date.today()+datetime.timedelta(days=int(sys.argv[1]))).isoformat())" "$EXPIRES_DAYS")"
export EXPIRES
echo "version=$EKS_VERSION  api-allowed-ip=$MY_IP/32  expires=$EXPIRES  gpu=$GPU_INSTANCE_TYPE max $GPU_MAX_NODES  cpu max $CPU_MAX_NODES  vpc=${EXISTING_VPC_ID:-new}  az1=$AZ1"

mkdir -p "$HERE/.rendered"
template="$HERE/eks/cluster.yaml.tmpl"
[ -n "$EXISTING_VPC_ID" ] && template="$HERE/eks/cluster-existing-vpc.yaml.tmpl"
"$HERE/render.sh" "$template" "$HERE/.rendered/cluster.yaml"
"$HERE/render.sh" "$HERE/eks/irsa.yaml.tmpl" "$HERE/.rendered/irsa.yaml"

# eksctl 0.232.0 creates its stacks with TerminationProtection on (see eksctl create cluster --help), and then
# deleting them needs cloudformation:UpdateTerminationProtection. Our stacks are meant to be deleted by teardown.sh,
# so the flag turns it off. KEEP_TERMINATION_PROTECTION=yes keeps the eksctl default.
TP_FLAG="--cfn-disable-termination-protection"
[ "${KEEP_TERMINATION_PROTECTION:-no}" = yes ] && TP_FLAG=""
# shellcheck disable=SC2086
if ! eksctl create cluster -f "$HERE/.rendered/cluster.yaml" $TP_FLAG; then
  echo
  echo "CLUSTER_FAILED. eksctl stopped. Nothing keeps running and no cost accrued from a stack that rolled back."
  for st in $(our_failed_stacks "eksctl-${CLUSTER_NAME}-" | sort); do
    echo "--- why $st failed"
    stack_failures "$st"
  done
  echo "Delete the failed stack(s) before you try again: run this script again (it offers to), or by hand:"
  echo "  aws cloudformation delete-stack --stack-name eksctl-${CLUSTER_NAME}-cluster"
  echo "  aws cloudformation wait stack-delete-complete --stack-name eksctl-${CLUSTER_NAME}-cluster"
  echo "If it says TerminationProtection is enabled, the script handles that too (Day 6, section 6.5)."
  exit 1
fi
aws eks update-kubeconfig --name "$CLUSTER_NAME" --region "$AWS_REGION"
kubectl get nodes -o wide

"$HERE/kr.sh" "$HERE/../k8s/00-namespaces.yaml" | kubectl apply -f -
# shellcheck disable=SC2086
eksctl create iamserviceaccount -f "$HERE/.rendered/irsa.yaml" --approve $TP_FLAG
kubectl apply -f "$HERE/../k8s/01-storageclass-gp3.yaml"
echo "CLUSTER_OK $CLUSTER_NAME. Next: 04-install-addons.sh"
