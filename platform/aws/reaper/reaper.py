"""aligntune reaper: hourly cost guard (AWS Lambda, python3.12).

Every run it
  1. scales a GPU node group to 0 when its oldest node is older than the TTL (node-group tag ttl-hours, else GPU_TTL_HOURS);
  2. scales every node group of a cluster to 0 once the cluster tag expires (YYYY-MM-DD) has passed;
  3. terminates stray EC2 instances tagged project=aligntune that sit outside any node group for longer than STRAY_TTL_HOURS;
  4. reports (never deletes) unattached volumes, unassociated Elastic IPs, NAT gateways and load balancers.
     Items tagged project=aligntune are FINDINGS (loud). Items without that tag are probably other people's in a
     shared account: they go to "info", with name, owner, project and VPC, and they never cause an action or an alarm;
  5. sends one SNS message when it acted or found something of ours (info alone sends nothing).
It never deletes a cluster. Deleting stays a human decision: aws/teardown.sh.
DRY_RUN=true makes it report only.
"""
import datetime as dt
import json
import os

import boto3

UTC = dt.timezone.utc
MANAGED_TAG_PREFIXES = ("eks:", "aws:", "karpenter.sh/", "kubernetes.io/cluster/")
OWNER_KEYS = ("owner", "Owner", "created-by", "CreatedBy", "creator", "Creator")


def paginate(client, op, key, **kw):
    for page in client.get_paginator(op).paginate(**kw):
        yield from page[key]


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


def expiry_of(value):
    """'2026-12-12' -> the first instant after that day (UTC). None when missing or malformed."""
    try:
        day = dt.datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None
    return day + dt.timedelta(days=1)


def is_gpu_group(ng):
    if ng.get("labels", {}).get("role") == "gpu":
        return True
    if any(t.get("key") == "nvidia.com/gpu" for t in ng.get("taints", [])):
        return True
    return any(it.split(".")[0][:1] in ("g", "p") for it in ng.get("instanceTypes", []))


def group_instances(ec2, cluster, group):
    flt = [
        {"Name": "tag:eks:cluster-name", "Values": [cluster]},
        {"Name": "tag:eks:nodegroup-name", "Values": [group]},
        {"Name": "instance-state-name", "Values": ["pending", "running"]},
    ]
    return [i for r in paginate(ec2, "describe_instances", "Reservations", Filters=flt) for i in r["Instances"]]


def scale_to_zero(eks, cluster, ng, dry_run):
    sc = ng["scalingConfig"]
    if not dry_run:
        eks.update_nodegroup_config(
            clusterName=cluster,
            nodegroupName=ng["nodegroupName"],
            scalingConfig={"minSize": 0, "maxSize": max(sc.get("maxSize", 1), 1), "desiredSize": 0},
        )


def reap_clusters(eks, ec2, now, cfg, actions, findings):
    for name in paginate(eks, "list_clusters", "clusters"):
        cluster = eks.describe_cluster(name=name)["cluster"]
        ctags = cluster.get("tags", {})
        if ctags.get("project") != cfg["project"]:
            continue
        expiry = expiry_of(ctags.get("expires"))
        expired = expiry is not None and now >= expiry
        if expiry is None:
            findings.append(f"cluster {name}: tag 'expires' is missing or not YYYY-MM-DD, so it can never expire")
        elif expired:
            findings.append(f"cluster {name}: EXPIRED on {ctags['expires']}. Nodes are scaled to 0. The control plane still costs $2.40/day: run aws/teardown.sh")
        for gname in paginate(eks, "list_nodegroups", "nodegroups", clusterName=name):
            ng = eks.describe_nodegroup(clusterName=name, nodegroupName=gname)["nodegroup"]
            sc = ng["scalingConfig"]
            running = sc.get("desiredSize", 0) > 0 or sc.get("minSize", 0) > 0
            if not running:
                continue
            if expired:
                scale_to_zero(eks, name, ng, cfg["dry_run"])
                actions.append(f"{name}/{gname}: scaled to 0 (cluster expired)")
                continue
            if not is_gpu_group(ng):
                continue
            ttl = float(ng.get("tags", {}).get("ttl-hours", cfg["gpu_ttl_hours"]))
            launches = [i["LaunchTime"] for i in group_instances(ec2, name, gname)]
            if not launches:
                continue
            age_h = (now - min(launches)).total_seconds() / 3600
            if age_h > ttl:
                scale_to_zero(eks, name, ng, cfg["dry_run"])
                actions.append(f"{name}/{gname}: GPU nodes scaled to 0 (oldest node {age_h:.1f} h old, TTL {ttl:g} h)")


def reap_strays(ec2, now, cfg, actions, info):
    flt = [{"Name": "instance-state-name", "Values": ["pending", "running"]}]
    for inst in paginate(ec2, "describe_instances", "Reservations", Filters=flt):
        for i in inst["Instances"]:
            tags = tags_of(i)
            if any(k.startswith(MANAGED_TAG_PREFIXES) for k in tags):
                continue
            age_h = (now - i["LaunchTime"]).total_seconds() / 3600
            ttl = float(tags.get("ttl-hours", cfg["stray_ttl_hours"]))
            if age_h <= ttl:
                continue
            label = f"{i['InstanceId']} ({i.get('InstanceType', '?')}, {age_h:.1f} h old)"
            if tags.get("project") == cfg["project"]:
                if not cfg["dry_run"]:
                    ec2.terminate_instances(InstanceIds=[i["InstanceId"]])
                actions.append(f"terminated stray instance {label}")
            else:
                info.append({"kind": "EC2 instance", "text": f"EC2 instance {label} {identity(tags)} (no project=aligntune tag, left alone)"})


def report_billables(ec2, elbv2, cfg, findings, info):
    for v in paginate(ec2, "describe_volumes", "Volumes", Filters=[{"Name": "status", "Values": ["available"]}]):
        tags = tags_of(v)
        text = f"EBS volume {v['VolumeId']} {v['Size']} GB az={v.get('AvailabilityZone', '-')} not attached {identity(tags)}"
        classify(cfg, "EBS volume", text, tags, "A volume costs money while it exists", findings, info)
    for a in ec2.describe_addresses()["Addresses"]:
        if "AssociationId" not in a:
            tags = tags_of(a)
            text = f"Elastic IP {a.get('PublicIp')} not associated {identity(tags)}"
            classify(cfg, "Elastic IP", text, tags, "An address costs $3.60/month", findings, info)
    for n in paginate(ec2, "describe_nat_gateways", "NatGateways", Filter=[{"Name": "state", "Values": ["available", "pending"]}]):
        tags = tags_of(n)
        text = f"NAT gateway {n['NatGatewayId']} {identity(tags, n.get('VpcId'))}"
        classify(cfg, "NAT gateway", text, tags, "A NAT gateway costs $1.08/day plus data", findings, info)
    lbs = list(paginate(elbv2, "describe_load_balancers", "LoadBalancers"))
    lb_tags = {}
    for i in range(0, len(lbs), 20):
        try:
            for d in elbv2.describe_tags(ResourceArns=[lb["LoadBalancerArn"] for lb in lbs[i:i + 20]])["TagDescriptions"]:
                lb_tags[d["ResourceArn"]] = tags_of(d)
        except Exception:
            pass  # tags unreadable: the load balancer counts as not ours
    for lb in lbs:
        tags = lb_tags.get(lb["LoadBalancerArn"], {})
        text = f"load balancer {lb['LoadBalancerName']} {identity(tags, lb.get('VpcId'))}"
        classify(cfg, "load balancer", text, tags, "A load balancer costs about $0.60/day", findings, info)


def run(eks, ec2, elbv2, sns, now, cfg):
    actions, findings, info = [], [], []
    reap_clusters(eks, ec2, now, cfg, actions, findings)
    reap_strays(ec2, now, cfg, actions, info)
    report_billables(ec2, elbv2, cfg, findings, info)
    result = {"dry_run": cfg["dry_run"], "actions": actions, "findings": findings, "info": info, "at": now.isoformat()}
    print(json.dumps(result))
    if (actions or findings) and cfg.get("topic_arn"):
        prefix = "[DRY RUN] " if cfg["dry_run"] else ""
        body = "ACTIONS\n" + ("\n".join(actions) or "(none)") + "\n\nFINDINGS (tagged project=" + cfg["project"] + ")\n" + ("\n".join(findings) or "(none)")
        if info:
            body += f"\n\nNOT OURS: {len(info)} item(s) without the project tag were seen and left alone (details in the Lambda log)."
        sns.publish(TopicArn=cfg["topic_arn"], Subject=f"{prefix}[aligntune reaper] {len(actions)} action(s), {len(findings)} finding(s)"[:100], Message=body)
    return result


def config_from_env():
    return {
        "project": os.environ.get("PROJECT_TAG", "aligntune"),
        "topic_arn": os.environ.get("TOPIC_ARN", ""),
        "gpu_ttl_hours": float(os.environ.get("GPU_TTL_HOURS", "6")),
        "stray_ttl_hours": float(os.environ.get("STRAY_TTL_HOURS", "8")),
        "dry_run": os.environ.get("DRY_RUN", "false").lower() == "true",
    }


def handler(event, context):
    return run(boto3.client("eks"), boto3.client("ec2"), boto3.client("elbv2"), boto3.client("sns"),
               dt.datetime.now(UTC), config_from_env())
