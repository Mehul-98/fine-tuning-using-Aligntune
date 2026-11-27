#!/usr/bin/env bash
# [AWS, untested] Existing-VPC mode: checks EXISTING_VPC_ID and EXISTING_PRIVATE_SUBNET_IDS with READ-ONLY describe calls.
# It creates, changes and tags NOTHING. Costs $0. 03-create-cluster.sh runs it before the question.
# Checks: the VPC exists, every subnet is in that VPC, two different zones, the first subnet is your zone AZ1,
# each subnet has a default route to a NAT gateway that is available, no public IP on launch, enough free IPs.
# On success it writes aws/.rendered/vpc.env (AZ1 and a stamp) and aws/.rendered/subnets.yaml (lines for the cluster file).
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh" || exit 1
if [ -z "$EXISTING_VPC_ID" ]; then
  echo "VPC mode: new VPC. EXISTING_VPC_ID is empty, so eksctl will create a VPC, subnets and an internet gateway."
  echo "          In the shared sandbox an SCP may deny that. Then use aws/vpc-discover.sh and existing-VPC mode (Day 6, section 6)."
  exit 0
fi
[ -n "$EXISTING_PRIVATE_SUBNET_IDS" ] || { echo "FAIL  EXISTING_PRIVATE_SUBNET_IDS is empty. Run aws/vpc-discover.sh, then set it in aws/local.env (AZ1 subnet first)." >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "STOP: python3 not found. On macOS: brew install python" >&2; exit 1; }

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
ids="${EXISTING_PRIVATE_SUBNET_IDS//,/ }"
aws ec2 describe-vpcs --vpc-ids "$EXISTING_VPC_ID" --output json >"$tmp/vpcs.json" 2>"$tmp/err" || { echo "FAIL  cannot read $EXISTING_VPC_ID: $(tail -1 "$tmp/err")" >&2; exit 1; }
# shellcheck disable=SC2086
aws ec2 describe-subnets --subnet-ids $ids --output json >"$tmp/subnets.json" 2>"$tmp/err" || { echo "FAIL  cannot read the subnets: $(tail -1 "$tmp/err")" >&2; exit 1; }
aws ec2 describe-route-tables --filters "Name=vpc-id,Values=$EXISTING_VPC_ID" --output json >"$tmp/rtb.json" 2>"$tmp/err" || { echo "FAIL  cannot read the route tables: $(tail -1 "$tmp/err")" >&2; exit 1; }
aws ec2 describe-nat-gateways --filter "Name=vpc-id,Values=$EXISTING_VPC_ID" --output json >"$tmp/nat.json" 2>"$tmp/err" || echo '{"NatGateways": []}' >"$tmp/nat.json"
mkdir -p "$HERE/.rendered"

VPC="$EXISTING_VPC_ID" IDS="$ids" AZ_WANTED="${AZ1_WANTED:-}" OUTDIR="$HERE/.rendered" TMP="$tmp" python3 - <<'PY'
import json, os, sys
tmp = os.environ["TMP"]
vpc_id = os.environ["VPC"]
want = os.environ["IDS"].split()
load = lambda n: json.load(open(os.path.join(tmp, n)))
tags = lambda o: {t["Key"]: t["Value"] for t in o.get("Tags", [])}
bad = 0
def say(level, msg):
    global bad
    print("%-6s %s" % (level, msg))
    if level == "FAIL":
        bad += 1

vpcs = [v for v in load("vpcs.json")["Vpcs"] if v["VpcId"] == vpc_id]
if not vpcs:
    say("FAIL", "VPC %s not found" % vpc_id); sys.exit(1)
vt = tags(vpcs[0])
say("ok", "VPC %s  name=%s  cidr=%s  tags: %s" % (vpc_id, vt.get("Name", "-"), vpcs[0].get("CidrBlock"), ", ".join("%s=%s" % kv for kv in sorted(vt.items())) or "-"))
say("ok", "read only: nothing in this VPC is created, changed or tagged by us (it belongs to the sandbox)")
subs = {s["SubnetId"]: s for s in load("subnets.json")["Subnets"]}
for sid in want:
    if sid not in subs:
        say("FAIL", "subnet %s not found" % sid)
rtbs = [r for r in load("rtb.json")["RouteTables"] if r["VpcId"] == vpc_id]
main = next((r for r in rtbs if any(a.get("Main") for a in r.get("Associations", []))), None)
nats = {n["NatGatewayId"]: n for n in load("nat.json").get("NatGateways", [])}
azs = []
for sid in want:
    s = subs.get(sid)
    if not s:
        continue
    st = tags(s)
    label = "%s %s %s %s" % (sid, s["AvailabilityZone"], s["CidrBlock"], st.get("Name", "-"))
    if s["VpcId"] != vpc_id:
        say("FAIL", "%s is in %s, not in %s" % (label, s["VpcId"], vpc_id)); continue
    azs.append(s["AvailabilityZone"])
    rt = next((r for r in rtbs if any(a.get("SubnetId") == sid for a in r.get("Associations", []))), main)
    route = next((r for r in (rt or {}).get("Routes", []) if r.get("DestinationCidrBlock") == "0.0.0.0/0"), None)
    free = s.get("AvailableIpAddressCount", 0)
    if route is None or route.get("State", "active") != "active":
        say("FAIL", "%s has no active default route (0.0.0.0/0): nodes could not reach ECR, STS or the EKS endpoint. Ask the admin" % label)
    elif route.get("NatGatewayId"):
        n = nats.get(route["NatGatewayId"])
        if n and n.get("State") != "available":
            say("FAIL", "%s: the NAT gateway %s is %s" % (label, route["NatGatewayId"], n.get("State")))
        else:
            say("ok", "%s: default route to NAT gateway %s (route table %s)" % (label, route["NatGatewayId"], rt["RouteTableId"]))
    elif str(route.get("GatewayId", "")).startswith("igw-"):
        say("FAIL", "%s is a PUBLIC subnet (default route to %s). This mode uses private subnets with a NAT route. Pick private subnets (aws/vpc-discover.sh)" % (label, route["GatewayId"]))
    else:
        say("WARN", "%s: the default route goes to %s, not to a NAT gateway. I cannot tell if nodes get internet" % (label, next(v for k, v in route.items() if k.endswith("Id") and v)))
    if s.get("MapPublicIpOnLaunch"):
        say("WARN", "%s gives public IPs on launch. Our nodes set privateNetworking and get none" % label)
    need = 100
    if free < need:
        say("FAIL", "%s has %d free IPs, the cluster needs at least %d (each node reserves up to 35 to 59 pod addresses)" % (label, free, need))
    else:
        say("ok", "%s: %d free IPs" % (label, free))
if len(azs) != len(set(azs)):
    say("FAIL", "two of the subnets are in the same zone. Give one subnet per zone, the first one in AZ1")
if len(set(azs)) < 2:
    say("FAIL", "the subnets cover %d zone(s). EKS needs subnets in at least two zones" % len(set(azs)))
if azs and bad == 0:
    az1 = azs[0]
    wanted = os.environ.get("AZ_WANTED")
    if wanted and wanted != az1:
        say("WARN", "AZ1_WANTED=%s ignored: the first subnet decides AZ1" % wanted)
    say("ok", "AZ1 = %s (the first subnet; node groups and volumes stay in this zone)" % az1)
if bad:
    print("VPC_FAILED: %d problem(s). Nothing was written. Fix aws/local.env or ask the admin; run aws/vpc-discover.sh to see the options." % bad)
    sys.exit(1)
out = os.environ["OUTDIR"]
with open(os.path.join(out, "vpc.env"), "w") as f:
    f.write("export AZ1=%s\n" % azs[0])
    f.write('export VPC_CHECKED_FOR="%s|%s"\n' % (vpc_id, ",".join(want)))
with open(os.path.join(out, "subnets.yaml"), "w") as f:
    for sid in want:
        f.write('      %s: { id: "%s" }\n' % (subs[sid]["AvailabilityZone"], sid))
print("VPC_OK %s az1=%s subnets=%s" % (vpc_id, azs[0], ",".join(want)))
PY
