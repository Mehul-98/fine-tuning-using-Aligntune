#!/usr/bin/env bash
# [AWS, untested] READ-ONLY. Lists the VPCs of the account, their subnets, route tables and gateways, and says for each subnet
# whether nodes there can reach the internet (needed to join the cluster, pull images from ECR, reach S3, STS and the EKS endpoint).
# It creates, changes and tags NOTHING. Send the output to the admin if you need to ask which VPC to use.
#   aws/vpc-discover.sh                 all VPCs in us-east-1
#   aws/vpc-discover.sh vpc-0abc...     one VPC
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh" || exit 1
command -v python3 >/dev/null 2>&1 || { echo "STOP: python3 not found. On macOS: brew install python" >&2; exit 1; }
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
fetch() { # fetch <file> <aws args...>; a denied call leaves an empty answer and a note
  local out="$1"; shift
  aws "$@" --output json >"$tmp/$out" 2>"$tmp/err" || { echo "NOTE: could not read $out ($(tail -1 "$tmp/err"))" >&2; echo '{}' >"$tmp/$out"; }
}
fetch vpcs.json ec2 describe-vpcs
fetch subnets.json ec2 describe-subnets
fetch rtb.json ec2 describe-route-tables
fetch igw.json ec2 describe-internet-gateways
fetch nat.json ec2 describe-nat-gateways
fetch vpce.json ec2 describe-vpc-endpoints

TMP="$tmp" WANT_VPC="${1:-}" PROJECT="$PROJECT_TAG" python3 - <<'PY'
import json, os
tmp, want, project = os.environ["TMP"], os.environ["WANT_VPC"], os.environ["PROJECT"]
load = lambda n: json.load(open(os.path.join(tmp, n)))
tags = lambda o: {t["Key"]: t["Value"] for t in o.get("Tags", [])}
vpcs = load("vpcs.json").get("Vpcs", [])
subnets = load("subnets.json").get("Subnets", [])
rtbs = load("rtb.json").get("RouteTables", [])
igws = load("igw.json").get("InternetGateways", [])
nats = load("nat.json").get("NatGateways", [])
vpces = load("vpce.json").get("VpcEndpoints", [])
if want:
    vpcs = [v for v in vpcs if v["VpcId"] == want]
if not vpcs:
    print("No VPC found (or the account may not read them). Ask the admin which VPC the sandbox expects.")
NEED_IPS = 100
for v in vpcs:
    vid, vt = v["VpcId"], tags(v)
    print("=" * 78)
    print("VPC %s  name=%s  cidr=%s  default=%s" % (vid, vt.get("Name", "-"), v.get("CidrBlock"), v.get("IsDefault", False)))
    print("  tags: %s" % (", ".join("%s=%s" % kv for kv in sorted(vt.items())) or "-"))
    others = {k: val for k, val in vt.items() if k in ("ManagedBy", "Module", "Owner", "owner", "project", "Project") and val != project}
    if vt.get("project") == project:
        print("  owner: tagged project=%s: ours" % project)
    else:
        print("  owner: NOT tagged project=%s%s. READ ONLY for us: we never create, change or tag anything in it." %
              (project, " (" + ", ".join("%s=%s" % kv for kv in sorted(others.items())) + ")" if others else ""))
    my_igw = [g for g in igws if any(a.get("VpcId") == vid for a in g.get("Attachments", []))]
    my_nat = [n for n in nats if n.get("VpcId") == vid and n.get("State") in ("available", "pending")]
    ends = [e for e in vpces if e.get("VpcId") == vid]
    print("  internet gateways: %s" % (", ".join(g["InternetGatewayId"] for g in my_igw) or "none"))
    print("  NAT gateways (the sandbox's own, not ours): %s" % (", ".join("%s in %s" % (n["NatGatewayId"], n.get("SubnetId", "?")) for n in my_nat) or "none"))
    print("  VPC endpoints: %s" % (", ".join("%s (%s)" % (e.get("ServiceName", "?").split(".", 3)[-1], e.get("VpcEndpointType", "?")) for e in ends) or "none"))
    vr = [r for r in rtbs if r["VpcId"] == vid]
    main = next((r for r in vr if any(a.get("Main") for a in r.get("Associations", []))), None)
    print("  subnets:")
    cands = {}
    for s in sorted([s for s in subnets if s["VpcId"] == vid], key=lambda s: (s["AvailabilityZone"], s["CidrBlock"])):
        sid, st = s["SubnetId"], tags(s)
        rt = next((r for r in vr if any(a.get("SubnetId") == sid for a in r.get("Associations", []))), main)
        route = next((r for r in (rt or {}).get("Routes", []) if r.get("DestinationCidrBlock") == "0.0.0.0/0" and r.get("State", "active") == "active"), None)
        extra = [r for r in (rt or {}).get("Routes", []) if str(r.get("GatewayId", "")).startswith("vpce-")]
        free, public_ip = s.get("AvailableIpAddressCount", 0), bool(s.get("MapPublicIpOnLaunch"))
        kind, verdict = "isolated", "NO default route: nodes cannot join, pull from ECR or reach STS. Only VPC endpoints could help"
        if route and route.get("NatGatewayId"):
            n = next((n for n in nats if n["NatGatewayId"] == route["NatGatewayId"]), None)
            ok = n is None or n.get("State") == "available"
            kind = "private+NAT"
            verdict = "YES, through NAT gateway %s%s (no public IP needed; NAT data processing $0.045/GB)" % (route["NatGatewayId"], "" if ok else " (state %s: NOT usable)" % n.get("State"))
        elif route and str(route.get("GatewayId", "")).startswith("igw-"):
            kind = "public"
            verdict = "YES, through %s, but only with a public IP (MapPublicIpOnLaunch=%s)" % (route["GatewayId"], public_ip)
        elif route:
            kind = "other"
            tgt = next((val for k, val in route.items() if k.endswith("Id") and val), "?")
            verdict = "unknown: the default route goes to %s" % tgt
        print("    %s  %s  %-15s free IPs %-5d public-IP-on-launch=%-5s kind=%s" % (sid, s["AvailabilityZone"], s["CidrBlock"], free, public_ip, kind))
        print("        name=%s  route table %s%s" % (st.get("Name", "-"), (rt or {}).get("RouteTableId", "-"), "" if any(a.get("SubnetId") == sid for a in (rt or {}).get("Associations", [])) else " (the main table)"))
        print("        tags: %s" % (", ".join("%s=%s" % kv for kv in sorted(st.items())) or "-"))
        if extra:
            print("        also routes to: %s (gateway endpoint)" % ", ".join(r["GatewayId"] for r in extra))
        print("        internet from here: %s" % verdict)
        if kind == "private+NAT" and free >= NEED_IPS and not public_ip:
            best = cands.get(s["AvailabilityZone"])
            if best is None or free > best[1]:
                cands[s["AvailabilityZone"]] = (sid, free)
    azs = sorted(cands)
    print("  suggestion for aligntune (private subnets with a NAT route, at least %d free IPs, two zones):" % NEED_IPS)
    if len(azs) >= 2:
        pick = [cands[a][0] for a in azs[:2]]
        print("    export EXISTING_VPC_ID=%s" % vid)
        print("    export EXISTING_PRIVATE_SUBNET_IDS=%s   # first = AZ1 (%s), where node groups and volumes live" % (",".join(pick), azs[0]))
        print("    then run aws/vpc-check.sh")
    else:
        print("    none: this VPC has no two private subnets in different zones with a NAT route and enough free IPs.")
        print("    Ask the admin: which VPC and subnets should sandbox users use? (Day 6, section 11)")
print("=" * 78)
print("This list is read only. Nothing in any VPC was created, changed or tagged.")
PY
