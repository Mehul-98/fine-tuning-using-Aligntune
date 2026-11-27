#!/usr/bin/env python3
"""aligntune local reaper: the laptop version of reaper.py. [AWS, untested]

Use it when the Lambda cannot exist (the org SCP denies lambda:CreateFunction). It runs on YOUR machine,
only when YOU run it (aws/reaper-local.sh), and uses only the AWS CLI and eksctl. It needs no Lambda, IAM role,
SNS topic, EventBridge rule or log group.

Rules (the same as the Lambda):
  1. A GPU node group whose oldest node is older than its TTL (node group tag ttl-hours, else GPU_TTL_HOURS)
     is scaled to 0.
  2. Once the cluster tag expires (YYYY-MM-DD) has passed, every node group of that cluster is scaled to 0.
  3. An EC2 instance tagged project=aligntune, outside any node group, older than STRAY_TTL_HOURS is terminated.
     An instance without that tag is only reported.
  4. Unattached volumes, unassociated Elastic IPs, NAT gateways and load balancers are only reported.
     Each line shows name, project, owner and VPC. Items tagged project=aligntune are FINDINGS (loud).
     Items without that tag are probably other people's in a shared account: they are INFO, never touched,
     and they never cause an action or an alarm. The same split applies to EC2 instances outside any node group.
It never deletes a cluster. Deleting stays your decision: aws/teardown.sh.
DRY_RUN=true (or --dry-run) reports what it would do and changes nothing.
--report prints only the read-only lists (running instances and billables, split by tag), for aws/status.sh.
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys

UTC = dt.timezone.utc
MANAGED_TAG_PREFIXES = ("eks:", "aws:", "karpenter.sh/", "kubernetes.io/cluster/")
OWNER_KEYS = ("owner", "Owner", "created-by", "CreatedBy", "creator", "Creator")
NOT_OURS_TITLE = "NOT TAGGED project=%s: probably not ours, never touched, informational"


class CliError(Exception):
    pass


def cli(args):
    """Run one command. Returns stdout. Raises CliError with the last line of stderr."""
    p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if p.returncode != 0:
        lines = p.stderr.strip().splitlines()
        raise CliError("%s: %s" % (" ".join(args[:3]), lines[-1] if lines else "exit %d" % p.returncode))
    return p.stdout


def aws(*args):
    out = cli(["aws", *args, "--output", "json"])
    return json.loads(out) if out.strip() else {}


def parse_time(value):
    """ISO 8601 as the AWS CLI prints it. The fraction is dropped: Python before 3.11 parses only some fractions."""
    value = re.sub(r"\.\d+", "", value).replace("Z", "+00:00")
    return dt.datetime.fromisoformat(value).astimezone(UTC)


def expiry_of(value):
    """'2026-12-12' -> the first instant after that day (UTC). None when missing or malformed."""
    try:
        day = dt.datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None
    return day + dt.timedelta(days=1)


def tags_of(instance):
    return {t["Key"]: t["Value"] for t in instance.get("Tags", [])}


def identity(tags, vpc=None):
    """name, project, owner (and VPC) of a resource, so you can see whose it is."""
    owner = next((tags[k] for k in OWNER_KEYS if k in tags), "-")
    parts = ["name=%s" % tags.get("Name", "-"), "project=%s" % tags.get("project", "-"), "owner=%s" % owner]
    if vpc:
        parts.append("vpc=%s" % vpc)
    return " ".join(parts)


def classify(cfg, kind, text, tags, cost, findings, info):
    """Ours (tag project=aligntune): a loud finding. Anything else: neutral info, never an action or an alarm."""
    if tags.get("project") == cfg["project"]:
        findings.append("OURS (project=%s): %s. %s. The reaper never deletes it: delete it yourself if you do not need it" % (cfg["project"], text, cost))
    else:
        info.append({"kind": kind, "text": text})


def is_gpu_group(ng):
    if ng.get("labels", {}).get("role") == "gpu":
        return True
    if any(t.get("key") == "nvidia.com/gpu" for t in ng.get("taints", [])):
        return True
    return any(it.split(".")[0][:1] in ("g", "p") for it in ng.get("instanceTypes", []))


def running_instances():
    reservations = aws("ec2", "describe-instances", "--filters", "Name=instance-state-name,Values=pending,running").get("Reservations", [])
    return [i for r in reservations for i in r.get("Instances", [])
            if i.get("State", {}).get("Name", "running") in ("pending", "running")]


def group_launches(instances, cluster, group):
    out = []
    for i in instances:
        t = tags_of(i)
        if t.get("eks:cluster-name") == cluster and t.get("eks:nodegroup-name") == group:
            out.append(parse_time(i["LaunchTime"]))
    return out


def scale_to_zero(cluster, ng, cfg):
    max_size = max(ng["scalingConfig"].get("maxSize", 1), 1)
    if cfg["dry_run"]:
        return
    cli(["eksctl", "scale", "nodegroup", "--cluster", cluster, "--name", ng["nodegroupName"],
         "--nodes", "0", "--nodes-min", "0", "--nodes-max", str(max_size), "--region", cfg["region"]])


def reap_clusters(instances, now, cfg, actions, findings, errors):
    for name in aws("eks", "list-clusters").get("clusters", []):
        cluster = aws("eks", "describe-cluster", "--name", name)["cluster"]
        ctags = cluster.get("tags", {})
        if ctags.get("project") != cfg["project"]:
            continue
        expiry = expiry_of(ctags.get("expires"))
        expired = expiry is not None and now >= expiry
        if expiry is None:
            findings.append("cluster %s: tag 'expires' is missing or not YYYY-MM-DD, so it can never expire" % name)
        elif expired:
            findings.append("cluster %s: EXPIRED on %s. Nodes are scaled to 0. The control plane still costs $2.40/day: run aws/teardown.sh" % (name, ctags["expires"]))
        for gname in aws("eks", "list-nodegroups", "--cluster-name", name).get("nodegroups", []):
            ng = aws("eks", "describe-nodegroup", "--cluster-name", name, "--nodegroup-name", gname)["nodegroup"]
            sc = ng["scalingConfig"]
            if not (sc.get("desiredSize", 0) > 0 or sc.get("minSize", 0) > 0):
                continue
            reason = None
            if expired:
                reason = "cluster expired"
            elif is_gpu_group(ng):
                ttl = float(ng.get("tags", {}).get("ttl-hours", cfg["gpu_ttl_hours"]))
                launches = group_launches(instances, name, gname)
                if launches:
                    age_h = (now - min(launches)).total_seconds() / 3600
                    if age_h > ttl:
                        reason = "oldest node %.1f h old, TTL %g h" % (age_h, ttl)
            if reason is None:
                continue
            try:
                scale_to_zero(name, ng, cfg)
            except CliError as e:
                errors.append("could not scale %s/%s to 0 (%s): %s" % (name, gname, reason, e))
                continue
            actions.append("%s/%s: scaled to 0 (%s)" % (name, gname, reason))


def reap_strays(instances, now, cfg, actions, info, errors):
    for i in instances:
        tags = tags_of(i)
        if any(k.startswith(MANAGED_TAG_PREFIXES) for k in tags):
            continue
        age_h = (now - parse_time(i["LaunchTime"])).total_seconds() / 3600
        ttl = float(tags.get("ttl-hours", cfg["stray_ttl_hours"]))
        if age_h <= ttl:
            continue
        label = "%s (%s, %.1f h old)" % (i["InstanceId"], i.get("InstanceType", "?"), age_h)
        if tags.get("project") == cfg["project"]:
            if not cfg["dry_run"]:
                try:
                    aws("ec2", "terminate-instances", "--instance-ids", i["InstanceId"])
                except CliError as e:
                    errors.append("could not terminate %s: %s" % (label, e))
                    continue
            actions.append("terminated stray instance %s" % label)
        else:
            info.append({"kind": "EC2 instance", "text": "EC2 instance %s %s (no project=%s tag, left alone)" % (label, identity(tags), cfg["project"])})


def report_billables(cfg, findings, info, errors):
    def safe(what, fn):
        try:
            fn()
        except CliError as e:
            errors.append("could not check %s: %s" % (what, e))

    def volumes():
        for v in aws("ec2", "describe-volumes", "--filters", "Name=status,Values=available").get("Volumes", []):
            if v.get("State", "available") == "available":
                tags = tags_of(v)
                text = "EBS volume %s %s GB az=%s not attached %s" % (v["VolumeId"], v.get("Size", "?"), v.get("AvailabilityZone", "-"), identity(tags))
                classify(cfg, "EBS volume", text, tags, "A volume costs money while it exists", findings, info)

    def addresses():
        for a in aws("ec2", "describe-addresses").get("Addresses", []):
            if "AssociationId" not in a:
                tags = tags_of(a)
                text = "Elastic IP %s not associated %s" % (a.get("PublicIp"), identity(tags))
                classify(cfg, "Elastic IP", text, tags, "An address costs $3.60/month", findings, info)

    def nats():
        for n in aws("ec2", "describe-nat-gateways", "--filter", "Name=state,Values=available,pending").get("NatGateways", []):
            if n.get("State", "available") in ("available", "pending"):
                tags = tags_of(n)
                text = "NAT gateway %s %s" % (n["NatGatewayId"], identity(tags, n.get("VpcId")))
                sandbox_vpc = os.environ.get("EXISTING_VPC_ID", "")
                if sandbox_vpc and n.get("VpcId") == sandbox_vpc and tags.get("project") != cfg["project"]:
                    text += " [sandbox VPC infrastructure: the NAT gateways of the sandbox VPC, not ours; our nodes use them and pay only for the data]"
                classify(cfg, "NAT gateway", text, tags, "A NAT gateway costs $1.08/day plus data", findings, info)

    def balancers():
        lbs = aws("elbv2", "describe-load-balancers").get("LoadBalancers", [])
        lb_tags = {}
        for i in range(0, len(lbs), 20):
            try:
                described = aws("elbv2", "describe-tags", "--resource-arns", *[lb["LoadBalancerArn"] for lb in lbs[i:i + 20]])
            except CliError as e:
                errors.append("could not read load balancer tags (they count as not ours): %s" % e)
                continue
            for d in described.get("TagDescriptions", []):
                lb_tags[d["ResourceArn"]] = tags_of(d)
        for lb in lbs:
            tags = lb_tags.get(lb["LoadBalancerArn"], {})
            text = "load balancer %s %s" % (lb["LoadBalancerName"], identity(tags, lb.get("VpcId")))
            classify(cfg, "load balancer", text, tags, "A load balancer costs about $0.60/day", findings, info)

    safe("volumes", volumes)
    safe("Elastic IPs", addresses)
    safe("NAT gateways", nats)
    safe("load balancers", balancers)


def run(now, cfg):
    actions, findings, info, errors = [], [], [], []
    try:
        instances = running_instances()
    except CliError as e:
        instances = []
        errors.append("could not list instances: %s" % e)
    try:
        reap_clusters(instances, now, cfg, actions, findings, errors)
    except CliError as e:
        errors.append("could not read the clusters: %s" % e)
    reap_strays(instances, now, cfg, actions, info, errors)
    report_billables(cfg, findings, info, errors)
    return {"dry_run": cfg["dry_run"], "actions": actions, "findings": findings, "info": info, "errors": errors, "at": now.isoformat()}


KIND_ORDER = ("EC2 instance", "NAT gateway", "EBS volume", "Elastic IP", "load balancer")


def render_info(info, project, limit):
    """The not-ours list, grouped by kind. Neutral words only. limit 0 shows everything."""
    lines = [NOT_OURS_TITLE % project + " (%d)" % len(info)]
    for kind in KIND_ORDER:
        items = [i["text"] for i in info if i["kind"] == kind]
        for text in (items if limit == 0 else items[:limit]):
            lines.append("  - " + text)
        if limit and len(items) > limit:
            lines.append("  ... and %d more %s(s). Show all: SHOW_ALL=true aws/status.sh, or aws/reaper-local.sh --show-all" % (len(items) - limit, kind))
    return lines


def render(result, project="aligntune", limit=10):
    lines = ["aligntune local reaper (%s) at %s" % ("DRY RUN: nothing was changed" if result["dry_run"] else "LIVE", result["at"])]
    for title, key in (("ACTIONS" if not result["dry_run"] else "WOULD DO", "actions"), ("FINDINGS (tagged project=%s: act on these)" % project, "findings")):
        if result[key]:
            lines.append(title)
            lines.extend("  - " + x for x in result[key])
    if result["errors"]:
        lines.append("COULD NOT CHECK (read the message, ask the admin if it says AccessDenied)")
        lines.extend("  - " + x for x in result["errors"])
    if result["info"]:
        lines.extend(render_info(result["info"], project, limit))
    if not (result["actions"] or result["findings"] or result["errors"] or result["info"]):
        lines.append("Nothing to do. Nothing found.")
    elif not (result["actions"] or result["findings"] or result["errors"]):
        lines.append("Nothing of ours needs attention.")
    lines.append("REAPER_LOCAL_DONE actions=%d findings=%d info=%d errors=%d" % (len(result["actions"]), len(result["findings"]), len(result["info"]), len(result["errors"])))
    return "\n".join(lines)


def render_report(instances, cfg):
    """aws/status.sh: running instances and billables, each split by the project tag. Read only."""
    ours_i, other_i = [], []
    for i in instances:
        tags = tags_of(i)
        line = "%s %s launched %s group=%s %s" % (i["InstanceId"], i.get("InstanceType", "?"), i.get("LaunchTime", "?"), tags.get("eks:nodegroup-name", "-"), identity(tags))
        mine = tags.get("project") == cfg["project"] or tags.get("eks:cluster-name") == cfg["cluster"]
        (ours_i if mine else other_i).append({"kind": "EC2 instance", "text": "EC2 instance " + line})
    findings, info, errors = [], [], []
    report_billables(cfg, findings, info, errors)
    out = ["--- running EC2 instances", "tagged project=%s (ours):" % cfg["project"]]
    out.extend("  - " + i["text"] for i in ours_i) if ours_i else out.append("  (none)")
    if other_i:
        out.extend(render_info(other_i, cfg["project"], cfg["info_limit"]))
    out += ["--- billables that outlive a cluster delete", "tagged project=%s (ours):" % cfg["project"]]
    out.extend("  - " + f for f in findings) if findings else out.append("  (none)")
    if info:
        out.extend(render_info(info, cfg["project"], cfg["info_limit"]))
    else:
        out.append(NOT_OURS_TITLE % cfg["project"] + ": (none)")
    out.extend("COULD NOT CHECK: " + e for e in errors)
    return "\n".join(out)


def config(args):
    dry = args.dry_run or os.environ.get("DRY_RUN", "false").lower() == "true"
    return {
        "project": os.environ.get("PROJECT_TAG", "aligntune"),
        "region": os.environ.get("AWS_REGION", "us-east-1"),
        "gpu_ttl_hours": float(os.environ.get("GPU_TTL_HOURS", "6")),
        "stray_ttl_hours": float(os.environ.get("STRAY_TTL_HOURS", "8")),
        "cluster": os.environ.get("CLUSTER_NAME", os.environ.get("PROJECT_TAG", "aligntune")),
        "info_limit": 0 if (args.show_all or os.environ.get("SHOW_ALL", "").lower() == "true") else 10,
        "dry_run": dry,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="aligntune local reaper")
    ap.add_argument("--dry-run", action="store_true", help="report only (same as DRY_RUN=true)")
    ap.add_argument("--show-all", action="store_true", help="list every not-ours item (default: 10 per kind)")
    ap.add_argument("--report", action="store_true", help="only list running instances and billables, split by tag (used by status.sh)")
    ap.add_argument("--now", help="ISO time to use instead of the clock (tests)")
    args = ap.parse_args(argv)
    os.environ.setdefault("AWS_PAGER", "")
    cfg = config(args)
    if args.report:
        try:
            print(render_report(running_instances(), cfg))
        except CliError as e:
            print("COULD NOT CHECK: %s" % e)
            return 3
        return 0
    now = parse_time(args.now) if args.now else dt.datetime.now(UTC)
    result = run(now, cfg)
    print(render(result, cfg["project"], cfg["info_limit"]))
    return 3 if result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
