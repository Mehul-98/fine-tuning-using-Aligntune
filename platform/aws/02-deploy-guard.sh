#!/usr/bin/env bash
# [AWS, untested] Creates the Budget, the billing alarms, the SNS topic and the hourly reaper Lambda.
# Needs 01-deploy-storage.sh first (the Lambda zip goes to the bucket). Cost: about $0.
# Options: --yes  delete a failed earlier stack without asking
# This account's SCP denies lambda:CreateFunction, so the documented path is:  GUARD_REAPER=no aws/02-deploy-guard.sh
# Environment: REAPER_DRY_RUN=true, GUARD_REAPER=no (skip the Lambda, role and schedule), GUARD_ALARMS=no (skip the three alarms), GUARD_BUDGET=no (skip the Budget)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
. "$HERE/stack-lib.sh"
export ASSUME_YES=0
for a in "$@"; do [ "$a" = --yes ] && ASSUME_YES=1; done
[ -n "$ALERT_EMAIL" ] || { echo "STOP: set ALERT_EMAIL in aws/local.env" >&2; exit 1; }

if [ "${GUARD_REAPER:-yes}" = no ] && [ "${GUARD_ALARMS:-yes}" = no ] && [ "${GUARD_BUDGET:-yes}" = no ]; then
  echo "STOP: reaper, alarms and Budget are all switched off. There is nothing to deploy. Ask the admin which cost alert you may use." >&2
  exit 1
fi
key="unused"
if [ "${GUARD_REAPER:-yes}" != no ]; then
  zip_path="$(mktemp -d)/reaper.zip"
  (cd "$HERE/reaper" && python3 -m zipfile -c "$zip_path" reaper.py)
  sha="$(python3 -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest()[:12])" "$HERE/reaper/reaper.py")"
  key="code/reaper-${sha}.zip"
  aws s3 cp "$zip_path" "s3://${BUCKET}/${key}" --no-progress
fi

deploy_stack aligntune-guard \
  --template-file "$HERE/cfn/guard.cfn.yaml" \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides \
      AlertEmail="$ALERT_EMAIL" BudgetUsd="$BUDGET_USD" CodeBucket="$BUCKET" CodeKey="$key" \
      GpuTtlHours="$GPU_TTL_HOURS" DryRun="${REAPER_DRY_RUN:-false}" \
      DeployReaper="$([ "${GUARD_REAPER:-yes}" = no ] && echo false || echo true)" \
      DeployBudget="$([ "${GUARD_BUDGET:-yes}" = no ] && echo false || echo true)" \
      DeployAlarms="$([ "${GUARD_ALARMS:-yes}" = no ] && echo false || echo true)" \
  --tags project=aligntune owner=mehul \
  --no-fail-on-empty-changeset || exit 1
if [ "${GUARD_REAPER:-yes}" = no ]; then
  if ! grep -qs '^export GUARD_REAPER=no' "$HERE/local.env"; then
    echo 'export GUARD_REAPER=no' >> "$HERE/local.env"
    echo "Added 'export GUARD_REAPER=no' to aws/local.env. Remove that line when the admin allows the Lambda."
  fi
  echo "NO REAPER LAMBDA. Nothing stops a forgotten GPU node for you. Use aws/session-end.sh at the end of every session"
  echo "and aws/reaper-local.sh (the laptop version of the rules). The Budget, the alarms and the SNS topic are deployed."
fi
echo "GUARD_OK. Open the e-mail from AWS Notifications and click 'Confirm subscription', or no alarm mail will arrive."
