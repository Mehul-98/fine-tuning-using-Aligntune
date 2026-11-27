#!/usr/bin/env bash
# [AWS, untested] Read-only: what is running and what it costs. Run it at the end of every session.
# SHOW_ALL=true lists every not-ours item (default: 10 per kind).
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh" || exit 1
no_reaper_reminder
echo "--- clusters"
aws eks list-clusters --query 'clusters' --output text
echo "--- node groups (min/desired/max)"
for ng in $(aws eks list-nodegroups --cluster-name "$CLUSTER_NAME" --query 'nodegroups[]' --output text 2>/dev/null); do
  printf '%s  ' "$ng"
  aws eks describe-nodegroup --cluster-name "$CLUSTER_NAME" --nodegroup-name "$ng" \
    --query 'nodegroup.scalingConfig.[minSize,desiredSize,maxSize]' --output text
done
# Running instances and billables, each split by the project tag: ours (tagged project=aligntune) and
# not ours (probably other people's in a shared account: informational, never touched).
python3 "$HERE/reaper/reaper_local.py" --report || echo "(could not list the instances and billables: see the message above)"
echo "--- month-to-date cost (Cost Explorer: data lags by about a day)"
start="$(python3 -c "import datetime; print(datetime.date.today().replace(day=1).isoformat())")"
end="$(python3 -c "import datetime; print((datetime.date.today()+datetime.timedelta(days=1)).isoformat())")"
aws ce get-cost-and-usage --time-period "Start=$start,End=$end" --granularity MONTHLY \
  --metrics UnblendedCost --query 'ResultsByTime[0].Total.UnblendedCost.[Amount,Unit]' --output text ||
  echo "(Cost Explorer is not readable: ask the admin for ce:GetCostAndUsage, or read the cost in the Billing console)"
no_reaper_reminder
