#!/usr/bin/env bash
# [AWS, untested] Deletes the cluster (default) or everything (--all).
#   teardown.sh --yes          delete the cluster, its volumes and IRSA roles. Keeps S3, ECR, Budget, reaper.
#   teardown.sh --all --yes    also empty and delete the bucket and the ECR repo, and delete the guard stack.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh" || exit 1
. "$HERE/stack-lib.sh"
all=0; yes=0
for a in "$@"; do
  case "$a" in --all) all=1;; --yes) yes=1;; *) echo "unknown option $a" >&2; exit 2;; esac
done
export ASSUME_YES="$yes"
if [ "$yes" != 1 ]; then
  [ "$all" = 1 ] && what="the cluster, ALL data in s3://$BUCKET, the ECR images and the cost guard" || what="the cluster $CLUSTER_NAME"
  printf 'Delete %s in account %s? Type yes: ' "$what" "$ACCOUNT_ID"
  read -r answer
  [ "$answer" = "yes" ] || { echo "cancelled"; exit 1; }
fi

no_reaper_reminder
echo "0. back up the MLflow database to S3 (skipped when MLflow is not running)"
if [ -x "$HERE/mlflow-backup.sh" ] && kubectl -n mlflow get sts postgres >/dev/null 2>&1; then
  if ! "$HERE/mlflow-backup.sh"; then
    [ "${SKIP_BACKUP:-0}" = 1 ] || { echo "STOP: MLflow backup failed. Fix it, or run again with SKIP_BACKUP=1 to delete anyway." >&2; exit 1; }
  fi
fi

echo "1. delete workloads that own cloud volumes (PVCs) and any load balancer Service"
if kubectl get ns >/dev/null 2>&1; then
  kubectl delete workflows --all -n argo --wait=false >/dev/null 2>&1 || true
  kubectl delete svc --all-namespaces --field-selector spec.type=LoadBalancer >/dev/null 2>&1 || true
  kubectl delete ns serve mlflow argo --wait=true --timeout=300s >/dev/null 2>&1 || true
fi

echo "2. scale GPU nodes to 0"
aws eks update-nodegroup-config --cluster-name "$CLUSTER_NAME" --nodegroup-name gpu-a10g \
  --scaling-config "minSize=0,maxSize=$GPU_MAX_NODES,desiredSize=0" >/dev/null 2>&1 || true

echo "3. delete the cluster (15 to 20 minutes)"
# eksctl cannot delete a stack that has TerminationProtection on. Our stacks only: offer to switch it off first.
for st in $(aws cloudformation list-stacks --output json 2>/dev/null | python3 -c 'import json, sys
for s in json.load(sys.stdin).get("StackSummaries", []):
    if s["StackName"].startswith(sys.argv[1]) and s["StackStatus"] != "DELETE_COMPLETE":
        print(s["StackName"])' "eksctl-${CLUSTER_NAME}-"); do
  unprotect_our_stack "$st" || exit 1
done
eksctl delete cluster --name "$CLUSTER_NAME" --region "$AWS_REGION" --wait --disable-nodegroup-eviction

if [ "$all" = 1 ]; then
  echo "4. empty the bucket and delete the storage and guard stacks"
  aws s3 rm "s3://$BUCKET" --recursive --only-show-errors || true
  delete_our_stack aligntune-guard || true
  delete_our_stack aligntune-storage || true
fi

echo "5. leftovers (all lists should be empty):"
"$HERE/status.sh" || true
no_reaper_reminder
echo "TEARDOWN_DONE. Check the AWS Billing console tomorrow: it must show no new compute cost."
