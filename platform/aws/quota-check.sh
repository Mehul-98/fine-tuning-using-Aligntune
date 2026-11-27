#!/usr/bin/env bash
# [AWS, untested] READS the EC2 vCPU quotas. It never requests an increase and never starts anything. Cost: $0.
# Prints how many GPU nodes fit, and writes aws/quota.env (GPU_MAX_NODES, pod sizes, CPU_MAX_NODES).
# Exit 0 = QUOTA_OK. Exit 1 = QUOTA_REFUSED (no quota.env is left behind).
set -uo pipefail
command -v python3 >/dev/null 2>&1 || { echo "STOP: python3 not found. On macOS: brew install python" >&2; exit 1; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh" || exit 1
rm -f "$HERE/quota.env"
bad=0
note() { printf '%-6s %s\n' "$1" "$2"; }
isnum() { [[ "${1:-}" =~ ^[0-9]+(\.[0-9]+)?$ ]]; }
whole() { awk -v v="$1" 'BEGIN { printf "%d", v }'; }

# jget <python expression over d>: reads JSON on stdin, prints the value, prints nothing when anything is missing.
# The AWS CLI v2 applies --query to every result PAGE on its own, so a query like "...[0]" prints one line per page.
# So the quota lists below are fetched as plain JSON (the CLI joins all pages) and filtered here.
jget() {
  python3 -c 'import json, sys
try:
    d = json.load(sys.stdin)
    v = eval(sys.argv[1])
    print("" if v is None else v)
except Exception:
    pass' "$1" "${2:-}"
}

# read_quota <expected code> <exact quota name>  ->  Q_CODE Q_NAME Q_VALUE (the applied value, else the default)
# 1. get-service-quota by the expected code. 2. get-aws-default-service-quota by the same code. 3. search by name.
read_quota() {
  local want_code="$1" want_name="$2" j applied default level
  Q_CODE=""; Q_NAME=""; Q_VALUE=""; applied=""; default=""; level=""
  j="$(aws service-quotas get-service-quota --service-code ec2 --quota-code "$want_code" --output json 2>/dev/null)"
  if [ "$(printf '%s' "$j" | jget 'd["Quota"]["QuotaName"]')" = "$want_name" ]; then
    Q_CODE="$want_code"; Q_NAME="$want_name"
    applied="$(printf '%s' "$j" | jget 'd["Quota"]["Value"]')"
    level="$(printf '%s' "$j" | jget 'd["Quota"].get("QuotaAppliedAtLevel", "")')"
    note ok "quota code $Q_CODE: \"$Q_NAME\" (found by code)"
  else
    j="$(aws service-quotas get-aws-default-service-quota --service-code ec2 --quota-code "$want_code" --output json 2>/dev/null)"
    if [ "$(printf '%s' "$j" | jget 'd["Quota"]["QuotaName"]')" = "$want_name" ]; then
      Q_CODE="$want_code"; Q_NAME="$want_name"
      note ok "quota code $Q_CODE: \"$Q_NAME\" (found by code; no applied value, only the default)"
    else
      note WARN "code $want_code did not answer as \"$want_name\": searching by name (all pages)"
      j="$(aws service-quotas list-service-quotas --service-code ec2 --output json 2>/dev/null)"
      Q_CODE="$(printf '%s' "$j" | jget '[q["QuotaCode"] for q in d["Quotas"] if q["QuotaName"] == sys.argv[2]][0]' "$want_name")"
      if [ -z "$Q_CODE" ]; then
        j="$(aws service-quotas list-aws-default-service-quotas --service-code ec2 --output json 2>/dev/null)"
        Q_CODE="$(printf '%s' "$j" | jget '[q["QuotaCode"] for q in d["Quotas"] if q["QuotaName"] == sys.argv[2]][0]' "$want_name")"
      fi
      if [ -z "$Q_CODE" ]; then note FAIL "no quota named \"$want_name\" in this account"; return 1; fi
      Q_NAME="$want_name"
      note WARN "quota code is $Q_CODE (the runbook says $want_code). The code found by name is used."
      applied="$(aws service-quotas get-service-quota --service-code ec2 --quota-code "$Q_CODE" --output json 2>/dev/null | jget 'd["Quota"]["Value"]')"
    fi
  fi
  default="$(aws service-quotas get-aws-default-service-quota --service-code ec2 --quota-code "$Q_CODE" --output json 2>/dev/null | jget 'd["Quota"]["Value"]')"
  printf '       applied value (get-service-quota)             : %s %s\n' "${applied:-none}" "${level:+(level $level)}"
  printf '       AWS default (get-aws-default-service-quota)   : %s\n' "${default:-none}"
  if isnum "$applied"; then Q_VALUE="$applied"
  elif isnum "$default"; then Q_VALUE="$default"; note WARN "no applied value could be read: using the AWS default"
  else return 1; fi
}

# used_vcpu gvt|std: vCPUs of the instances that are pending, running, stopping or shutting down now (whole account)
used_vcpu() {
  aws ec2 describe-instances --filters Name=instance-state-name,Values=pending,running,stopping,shutting-down \
    --query 'Reservations[].Instances[].[InstanceType,CpuOptions.CoreCount,CpuOptions.ThreadsPerCore]' --output text 2>/dev/null |
  awk -v want="$1" '
    { f = $1; sub(/\..*/, "", f)
      kind = ""
      if (f ~ /^(g|vt)[0-9]/) kind = "gvt"
      else if (f ~ /^(a|c|d|h|i|m|r|t|z)[0-9]/) kind = "std"
      if (kind == want) sum += $2 * $3 }
    END { printf "%d", sum }'
}

echo "--- GPU instance type: $GPU_INSTANCE_TYPE"
info="$(aws ec2 describe-instance-types --instance-types "$GPU_INSTANCE_TYPE" \
  --query 'InstanceTypes[0].[VCpuInfo.DefaultVCpus,MemoryInfo.SizeInMiB,GpuInfo.Gpus[0].Name,GpuInfo.Gpus[0].Count]' --output text 2>/dev/null)"
read -r GPU_VCPU GPU_MIB GPU_NAME GPU_COUNT <<<"$info"
if ! isnum "${GPU_VCPU:-}" || ! isnum "${GPU_MIB:-}" || [ "${GPU_NAME:-None}" = None ]; then
  note FAIL "$GPU_INSTANCE_TYPE is not a GPU instance type that this account can describe"
  echo "QUOTA_REFUSED"; exit 1
fi
GPU_GIB="$(whole "$(awk -v m="$GPU_MIB" 'BEGIN { print m / 1024 }')")"
note ok "$GPU_INSTANCE_TYPE = $GPU_VCPU vCPU, $GPU_GIB GiB, $GPU_COUNT x $GPU_NAME"
if [ "$GPU_GIB" -lt 16 ]; then note FAIL "less than 16 GiB of memory: the DPO stage does not fit"; bad=1; fi

echo "--- On-Demand G and VT vCPU quota (the GPU instances)"
if read_quota L-DB2E81BA "Running On-Demand G and VT instances"; then
  gvt="$Q_VALUE"
  used="$(used_vcpu gvt)"
  fit="$(whole "$(awk -v q="$gvt" -v v="$GPU_VCPU" 'BEGIN { print q / v }')")"
  printf '       in use now, all G and VT instances in the account: %s vCPU\n' "$used"
  printf '       one %s needs %s vCPU, so the quota fits %s node(s)\n' "$GPU_INSTANCE_TYPE" "$GPU_VCPU" "$fit"
  if [ "$fit" -lt 1 ]; then
    note FAIL "G and VT quota is $gvt vCPU. One $GPU_INSTANCE_TYPE needs $GPU_VCPU."
    echo "       CPU fallback (runbook Day 6, section 1.1): no GPU stage runs on AWS. Run the stages with pipeline/rehearse.sh on a CPU machine."
    bad=1
  elif [ "$((used + GPU_VCPU))" -gt "$(whole "$gvt")" ]; then
    note WARN "other G and VT instances use the quota now: a GPU node may fail with VcpuLimitExceeded until they stop"
  fi
else
  note FAIL "could not read the On-Demand G and VT quota (permission servicequotas:GetServiceQuota, or the quota name changed)"
  fit=0; bad=1
fi

echo "--- On-Demand Standard vCPU quota (the two t3.large CPU nodes need 4)"
cpu_max=0
if read_quota L-1216C47A "Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances"; then
  std="$Q_VALUE"
  used_std="$(used_vcpu std)"
  cpu_fit="$(whole "$(awk -v q="$std" 'BEGIN { print q / 2 }')")"
  cpu_max="$cpu_fit"; [ "$cpu_max" -gt 3 ] && cpu_max=3
  printf '       in use now, all Standard instances in the account: %s vCPU\n' "$used_std"
  printf '       one t3.large needs 2 vCPU, so the quota fits %s node(s)\n' "$cpu_fit"
  if [ "$cpu_max" -lt 2 ]; then
    note FAIL "Standard quota is $std vCPU. The cluster needs 2 x t3.large = 4 vCPU."
    bad=1
  elif [ "$((used_std + 4))" -gt "$(whole "$std")" ]; then
    note WARN "other Standard instances use the quota now: the CPU nodes may fail with VcpuLimitExceeded"
  fi
else
  note FAIL "could not read the On-Demand Standard quota"
  bad=1
fi

if [ "$bad" != 0 ]; then echo "QUOTA_REFUSED"; exit 1; fi

want="$GPU_MAX_WANTED"
max="$fit"
if [ "$want" -lt "$max" ]; then max="$want"; fi
if [ "$want" -gt "$fit" ]; then note WARN "GPU_MAX_WANTED=$want but the quota fits only $fit: using $fit"; fi
if [ "$want" -gt 4 ]; then note FAIL "GPU_MAX_WANTED=$want. The most this runbook allows is 4."; echo "QUOTA_REFUSED"; exit 1; fi
if [ "$max" -gt 2 ] && [ "${GPU_COST_GUARD_OK:-}" != yes ]; then
  note FAIL "$max GPU nodes burn about \$$(awk -v n="$max" 'BEGIN { printf "%.1f", n * 1.23 + 0.28 }') per hour. Add 'export GPU_COST_GUARD_OK=yes' to aws/local.env to allow it."
  echo "QUOTA_REFUSED"; exit 1
fi
pod_cpu="$((GPU_VCPU - 1))"
pod_req="$((GPU_GIB * 8 / 10))"
pod_lim="$((GPU_GIB * 9 / 10))"
cat > "$HERE/quota.env" <<ENV
# Written by quota-check.sh on $(date -u +%Y-%m-%dT%H:%MZ). Do not edit: run aws/00-preflight.sh again.
export QUOTA_FOR_TYPE=$GPU_INSTANCE_TYPE
export GPU_MAX_NODES=$max
export CPU_MAX_NODES=$cpu_max
export GPU_POD_CPU=$pod_cpu
export GPU_POD_MEM_REQ=${pod_req}Gi
export GPU_POD_MEM_LIM=${pod_lim}Gi
ENV
note ok "GPU node group: min 0, max $max ($GPU_INSTANCE_TYPE). CPU node group max $cpu_max."
note ok "GPU pods: $pod_cpu vCPU, ${pod_req}Gi request, ${pod_lim}Gi limit, 1 GPU"
echo "       The quota fits $fit node(s). The real limits are the node group maximum ($max), the reaper TTL (${GPU_TTL_HOURS} h) and the Budget."
echo "QUOTA_OK"
