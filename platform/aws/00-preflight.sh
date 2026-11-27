#!/usr/bin/env bash
# Read-only checks. Costs nothing. Safe to run any number of times. Also writes aws/quota.env (see quota-check.sh).
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh" || exit 1
bad=0
note() { printf '%-6s %s\n' "$1" "$2"; }

install_hint() {
  case "$1" in
    aws) echo "brew install awscli" ;;
    eksctl) echo "brew install eksctl   (if brew finds no formula: brew tap weaveworks/tap && brew install weaveworks/tap/eksctl)" ;;
    kubectl) echo "brew install kubectl" ;;
    docker) echo "brew install --cask docker   (then open Docker Desktop once)" ;;
    python3) echo "brew install python" ;;
    argo) echo "brew install argo" ;;
  esac
}
for t in aws eksctl kubectl docker python3; do
  if command -v "$t" >/dev/null 2>&1; then note ok "$t found"; else note FAIL "$t not found. On macOS: $(install_hint "$t")"; bad=1; fi
done
if command -v eksctl >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1; then
  ev="$(eksctl version 2>/dev/null | head -1)"
  if python3 -c 'import re,sys
v = tuple(int(x) for x in re.findall(r"\d+", sys.argv[1])[:3])
sys.exit(0 if v >= (0, 232, 0) else 1)' "$ev"; then note ok "eksctl version $ev"; else note WARN "eksctl version '$ev' is older than 0.232.0 (the version I validated): brew upgrade eksctl"; fi
fi
docker buildx version >/dev/null 2>&1 && note ok "docker buildx found" || { note FAIL "docker buildx not found. On macOS: $(install_hint docker)"; bad=1; }
command -v argo >/dev/null 2>&1 && note ok "argo CLI found" || note WARN "argo CLI not found (Day 7 needs it). On macOS: $(install_hint argo)"

echo "--- identity"
aws sts get-caller-identity --query '[Account,Arn]' --output text || bad=1
[ -n "$ALERT_EMAIL" ] && note ok "ALERT_EMAIL=$ALERT_EMAIL" || { note FAIL "ALERT_EMAIL is empty: echo 'export ALERT_EMAIL=you@example.com' >> aws/local.env"; bad=1; }
[ -n "${EXPECTED_ACCOUNT_ID:-}" ] && note ok "EXPECTED_ACCOUNT_ID is set" || note WARN "EXPECTED_ACCOUNT_ID not set: add it to aws/local.env"

echo "--- S3 public access block at account level (read only, informational)"
pab="$(aws s3control get-public-access-block --account-id "$ACCOUNT_ID" --output json 2>&1)"
if [ $? -eq 0 ]; then
  verdict="$(printf '%s' "$pab" | python3 -c 'import json,sys
c = json.load(sys.stdin)["PublicAccessBlockConfiguration"]
keys = ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")
on = [k for k in keys if c.get(k)]
print("ALL" if len(on) == 4 else "PART " + ",".join(k for k in keys if k not in on))')"
  case "$verdict" in
    ALL) note ok "public access is BLOCKED at account level (all 4 settings). New buckets cannot be made public." ;;
    *) note WARN "account-level block is only partly on (off: ${verdict#PART }). The bucket template sets no block itself: ask the admin." ;;
  esac
elif printf '%s' "$pab" | grep -q NoSuchPublicAccessBlockConfiguration; then
  note WARN "no account-level public access block is configured. Public access is not blocked at account level."
  note WARN "This org's SCP denies s3:PutBucketPublicAccessBlock, so the template does not set it per bucket. Nothing here makes anything public. Ask the admin to set the account-level block."
elif printf '%s' "$pab" | grep -qE 'AccessDenied|not authorized'; then
  note WARN "cannot read the account-level block (AccessDenied). Ask the admin whether it is on. Nothing here depends on it."
else
  note WARN "could not read the account-level block: $(printf '%s' "$pab" | head -1)"
fi

echo "--- VPC mode (read only)"
if "$HERE/vpc-check.sh"; then . "$HERE/env.sh"; else bad=1; fi

echo "--- instance types offered in $AZ1"
offered="$(aws ec2 describe-instance-type-offerings --location-type availability-zone \
  --filters "Name=instance-type,Values=t3.large,$GPU_INSTANCE_TYPE" "Name=location,Values=$AZ1" \
  --query 'InstanceTypeOfferings[].InstanceType' --output text)"
printf '%s\n' "$offered" | tr '\t' '\n' | grep -v '^$' | sort -u | tr '\n' ' '; echo
for t in t3.large "$GPU_INSTANCE_TYPE"; do
  case " $offered " in *"$t"*) ;; *) note FAIL "$t is not offered in $AZ1: set AZ1 in aws/local.env"; bad=1;; esac
done

echo "--- vCPU quotas (read only)"
"$HERE/quota-check.sh" || bad=1

echo "--- EKS default version"
aws eks describe-cluster-versions --default-only --output json |
  python3 -c 'import json,sys
v = json.load(sys.stdin)["clusterVersions"][0]
print(v["clusterVersion"], v["status"], v.get("endOfStandardSupportDate", ""))' || bad=1

echo "--- spot guard (the spot quota should stay at its default)"
aws service-quotas list-service-quotas --service-code ec2 --output json |
  python3 -c 'import json,sys
for q in json.load(sys.stdin)["Quotas"]:
    if "Spot" in q["QuotaName"] and "G and VT" in q["QuotaName"]:
        print(q["QuotaName"], q["Value"])' || true

[ "$bad" = 0 ] && echo "PREFLIGHT_OK" || { echo "PREFLIGHT_FAILED"; exit 1; }
