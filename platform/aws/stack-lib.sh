#!/usr/bin/env bash
# [AWS, untested] Sourced by 01-deploy-storage.sh, 02-deploy-guard.sh, 03-create-cluster.sh and teardown.sh. Needs env.sh first.
# deploy_stack handles a stack that an earlier attempt left in a failed state, and prints the reason for any
# failure, so you never paste the whole events JSON. delete_our_stack deletes a stack and copes with
# TerminationProtection. It touches only stacks named aligntune* or eksctl-aligntune-*.

stack_status() {
  aws cloudformation describe-stacks --stack-name "$1" --query 'Stacks[0].StackStatus' --output text 2>/dev/null || true
}

# stack_failures <stack>: the *_FAILED events of the newest create/update, oldest first, and the denied actions.
stack_failures() {
  local ev
  ev="$(aws cloudformation describe-stack-events --stack-name "$1" --output json 2>/dev/null)" || ev=""
  if [ -z "$ev" ]; then echo "  (could not read the stack events: $(aws cloudformation describe-stacks --stack-name "$1" --query 'Stacks[0].StackStatusReason' --output text 2>&1 | head -1))"; return 0; fi
  STACK_EVENTS="$ev" python3 - "$1" <<'PY'
import json, os, re, subprocess, sys
name = sys.argv[1]
events = sorted(json.loads(os.environ["STACK_EVENTS"])["StackEvents"], key=lambda e: e["Timestamp"])
start = 0
for i, e in enumerate(events):
    if e["LogicalResourceId"] == name and e["ResourceStatus"] in ("CREATE_IN_PROGRESS", "UPDATE_IN_PROGRESS"):
        start = i
seen, reasons = set(), []
for e in events[start:]:
    r = e.get("ResourceStatusReason") or ""
    if e["ResourceStatus"].endswith("_FAILED") and r and r not in seen:
        seen.add(r)
        reasons.append((e["LogicalResourceId"], e["ResourceType"], e["ResourceStatus"], r))
real = [x for x in reasons if "cancelled" not in x[3].lower() and "following resource(s) failed" not in x[3].lower()]
for logical, rtype, status, reason in (real or reasons):
    print("  %s (%s) %s:\n    %s" % (logical, rtype, status, reason))
if not reasons:
    print("  (no *_FAILED event with a reason found)")
SWITCH = (
    (("lambda:", "events:", "logs:", "iam:CreateRole", "iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:PassRole", "iam:TagRole"), "GUARD_REAPER=no aws/02-deploy-guard.sh   (then use aws/reaper-local.sh and aws/session-end.sh)"),
    (("cloudwatch:",), "GUARD_ALARMS=no aws/02-deploy-guard.sh"),
    (("sns:",), "GUARD_ALARMS=no aws/02-deploy-guard.sh"),
    (("budgets:",), "GUARD_BUDGET=no aws/02-deploy-guard.sh"),
    (("s3:PutLifecycleConfiguration",), "BUCKET_LIFECYCLE=no aws/01-deploy-storage.sh"),
    (("s3:PutBucketPolicy",), "aws/01-deploy-storage.sh   (without BUCKET_POLICY=yes)"),
    (("ec2:CreateVpc", "ec2:CreateSubnet", "ec2:CreateInternetGateway", "ec2:CreateRouteTable", "ec2:CreateRoute", "ec2:AssociateRouteTable", "ec2:AttachInternetGateway", "ec2:AllocateAddress", "ec2:CreateNatGateway"), "existing-VPC mode: set EXISTING_VPC_ID and EXISTING_PRIVATE_SUBNET_IDS in aws/local.env (Day 6, section 6; aws/vpc-discover.sh lists the choices)"),
)
denied, cut = [], False
for logical, _, _, r in reasons:
    m = re.search(r"not authorized to perform: ([A-Za-z0-9-]+:[A-Za-z0-9*]+)", r)
    blob = re.search(r"Encoded authorization failure message: (\S+)", r)
    if not m and blob:
        try:
            out = subprocess.run(["aws", "sts", "decode-authorization-message", "--encoded-message", blob.group(1), "--query", "DecodedMessage", "--output", "text"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            m = re.search(r'"action"\s*:\s*"([A-Za-z0-9-]+:[A-Za-z0-9*]+)"', out.stdout)
            if m:
                print("  >> Decoded the authorization message of %s (sts:DecodeAuthorizationMessage)." % logical)
        except OSError:
            pass
    if m:
        denied.append((m.group(1), "service control policy" in r or '"explicitDeny":true' in r.replace(" ", "")))
    elif "not authorized" in r.lower() and ("Encoded" not in r) and (len(r) >= 1900 or r.rstrip().endswith("...") or "perform:" not in r):
        print("  >> %s: the message was cut (CloudFormation keeps about 2048 characters), so the denied action is not in it." % logical)
        print("     Run aws/01b-scp-probe.sh. It tests the VPC calls with DryRun (nothing is created) and names the denied action.")
for action, scp in sorted(set(denied)):
    if scp:
        print("  >> An organization SCP denies %s. Do not work around it. Ask the admin to allow it (aws/01b-scp-probe.sh lists every action)." % action)
    else:
        print("  >> Your role is not allowed to do %s. Ask the admin for it." % action)
    for prefixes, command in SWITCH:
        if action.startswith(prefixes):
            print("     This part is optional or has a documented path. To go on: %s" % command)
            break
PY
}

# ---- TerminationProtection --------------------------------------------------------------------------------
is_our_stack() {
  case "$1" in
    aligntune|aligntune-*|eksctl-aligntune-*|"eksctl-${CLUSTER_NAME:-aligntune}"-*) return 0 ;;
    *) return 1 ;;
  esac
}

stack_protected() {
  aws cloudformation describe-stacks --stack-name "$1" --query 'Stacks[0].EnableTerminationProtection' --output text 2>/dev/null || true
}

# protection_reason <stack>: what is known about who turns TerminationProtection on. It guesses nothing.
protection_reason() {
  case "$1" in
    eksctl-*) echo "eksctl 0.232.0 turns it on by default (eksctl create cluster --help says so). The account may do it too. I cannot tell which one did it for this stack." ;;
    *) echo "Our templates and scripts do not set it, so the account or somebody else did. I cannot tell who." ;;
  esac
}

termination_admin_ask() {
  cat <<MSG
Ask the admin (plain words you can send):
  The CloudFormation stack "$1" in account ${ACCOUNT_ID:-?} (us-east-1) failed to create and holds nothing.
  It has TerminationProtection on, and my role may not switch it off.
  Please either delete the stack "$1" for me, or allow cloudformation:UpdateTerminationProtection
  for stacks named aligntune* and eksctl-aligntune-* so that I can delete my own stacks.
MSG
}

# stack_origin <stack>: facts that show who or what made the stack. It prints facts only. It guesses nothing.
stack_origin() {
  aws cloudformation describe-stacks --stack-name "$1" --output json 2>/dev/null | python3 -c 'import json, sys
try:
    s = json.load(sys.stdin)["Stacks"][0]
except Exception:
    sys.exit(0)
tags = ", ".join("%s=%s" % (t["Key"], t["Value"]) for t in s.get("Tags", [])) or "-"
print("  created %s, role %s, parent %s" % (s.get("CreationTime", "?"), s.get("RoleARN", "(your own session)"), s.get("ParentId", "-")))
print("  tags: %s" % tags)'
}

# unprotect_our_stack <stack>: when TerminationProtection is on and the stack is ours, offer to switch it off.
# Returns 0 when the stack can be deleted now. ASSUME_YES=1 skips the question. If AWS denies the call, it prints the
# denied line and the admin text, nothing else.
unprotect_our_stack() {
  local name="$1" out line ans=""
  is_our_stack "$name" || { echo "Not touching $name: it is not an aligntune stack." >&2; return 1; }
  [ "$(stack_protected "$name")" = True ] || return 0
  echo "Stack $name has TerminationProtection ON, so it cannot be deleted. $(protection_reason "$name")"
  if [ "${ASSUME_YES:-0}" = 1 ]; then ans=yes; else
    printf 'Turn TerminationProtection off for %s, then delete it? Type yes: ' "$name"
    read -r ans || ans=""
  fi
  [ "$ans" = yes ] || { echo "cancelled"; return 1; }
  if ! out="$(aws cloudformation update-termination-protection --stack-name "$name" --no-enable-termination-protection 2>&1)"; then
    line="$(printf '%s\n' "$out" | grep -iE 'not authorized|denied' | head -1)"
    [ -n "$line" ] || line="$(printf '%s\n' "$out" | tail -1)"
    printf '%s\n' "$line"
    termination_admin_ask "$name"
    return 1
  fi
  echo "TerminationProtection is off for $name. Facts about the stack, if you want to ask who set it:"
  stack_origin "$name"
}

# delete_our_stack <stack>: delete it and wait, after unprotect_our_stack. A stack that is not ours is never touched.
delete_our_stack() {
  local name="$1" rc=0
  unprotect_our_stack "$name" || return 1
  aws cloudformation delete-stack --stack-name "$name" || return 1
  aws cloudformation wait stack-delete-complete --stack-name "$name" || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "Delete of $name failed (state $(stack_status "$name")). Reasons:"
    stack_failures "$name"
    return 1
  fi
  echo "Deleted $name."
}

# our_failed_stacks <prefix>: names of our stacks (name starts with prefix) that are in a failed state, one per line.
our_failed_stacks() {
  aws cloudformation list-stacks --stack-status-filter ROLLBACK_COMPLETE CREATE_FAILED ROLLBACK_FAILED DELETE_FAILED --output json 2>/dev/null |
    python3 -c 'import json, sys
for s in json.load(sys.stdin).get("StackSummaries", []):
    if s["StackName"].startswith(sys.argv[1]):
        print(s["StackName"])' "$1" | sort
}

# deploy_stack <stack> <args for 'aws cloudformation deploy'...>   (set ASSUME_YES=1 to skip the question)
deploy_stack() {
  local name="$1" st ans=""
  shift
  st="$(stack_status "$name")"
  case "$st" in
    ROLLBACK_COMPLETE|CREATE_FAILED|ROLLBACK_FAILED|DELETE_FAILED)
      echo "Stack $name is in state $st: an earlier attempt failed, and CloudFormation cannot update a stack in this state."
      echo "Why it failed:"
      stack_failures "$name"
      if [ "$(stack_protected "$name")" != True ]; then
        if [ "${ASSUME_YES:-0}" = 1 ]; then
          ans=yes
        else
          printf 'Delete the failed stack %s and deploy again with the current template? It holds nothing of value. Type yes: ' "$name"
          read -r ans || ans=""
        fi
        [ "$ans" = yes ] || { echo "cancelled"; return 1; }
      fi
      delete_our_stack "$name" || return 1
      ;;
    *_IN_PROGRESS)
      echo "Stack $name is busy ($st). Wait a few minutes and run this script again." >&2
      return 1
      ;;
  esac
  if aws cloudformation deploy --stack-name "$name" "$@"; then
    return 0
  fi
  echo
  echo "STACK FAILED: $name is now in state $(stack_status "$name"). What CloudFormation said:"
  stack_failures "$name"
  echo "Fix the cause, then run this script again. It offers to delete the failed stack."
  return 1
}
