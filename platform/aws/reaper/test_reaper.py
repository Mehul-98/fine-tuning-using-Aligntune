"""Offline test for reaper.py with moto. Needs: pip install boto3 'moto[all]'. Costs nothing, touches no real AWS."""
import datetime as dt
import json
import os

for _k in ("AWS_ENDPOINT_URL", "AWS_PROFILE", "AWS_SESSION_TOKEN"):
    os.environ.pop(_k, None)
os.environ.update(AWS_DEFAULT_REGION="us-east-1", AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test")

import boto3
from moto import mock_aws

import reaper

UTC = dt.timezone.utc
CFG = {"project": "aligntune", "topic_arn": "", "gpu_ttl_hours": 6.0, "stray_ttl_hours": 8.0, "dry_run": False}


def clients():
    return (boto3.client("eks"), boto3.client("ec2"), boto3.client("elbv2"), boto3.client("sns"))


def make_cluster(eks, name, expires, tags=None):
    eks.create_cluster(
        name=name, version="1.33", roleArn="arn:aws:iam::123456789012:role/eks",
        resourcesVpcConfig={"subnetIds": ["subnet-1", "subnet-2"]},
        tags={"project": "aligntune", "expires": expires, **(tags or {})},
    )


def make_group(eks, cluster, name, gpu, desired, tags=None):
    kw = {"labels": {"role": "gpu"}, "instanceTypes": ["g5.2xlarge"]} if gpu else {"labels": {"role": "cpu"}, "instanceTypes": ["t3.large"]}
    eks.create_nodegroup(
        clusterName=cluster, nodegroupName=name, subnets=["subnet-1"], nodeRole="arn:aws:iam::123456789012:role/node",
        scalingConfig={"minSize": 0, "maxSize": 2, "desiredSize": desired}, tags=tags or {}, **kw,
    )


def make_instance(ec2, tags):
    r = ec2.run_instances(ImageId="ami-12345678", MinCount=1, MaxCount=1, InstanceType="t3.large",
                          TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}])
    return r["Instances"][0]["InstanceId"]


def desired(eks, cluster, group):
    return eks.describe_nodegroup(clusterName=cluster, nodegroupName=group)["nodegroup"]["scalingConfig"]["desiredSize"]


def tomorrow():
    return (dt.datetime.now(UTC) + dt.timedelta(days=1)).strftime("%Y-%m-%d")


@mock_aws
def test_gpu_ttl_scales_old_gpu_group_only():
    eks, ec2, elbv2, sns = clients()
    make_cluster(eks, "aligntune", tomorrow())
    make_group(eks, "aligntune", "gpu-a10g", True, 1)
    make_group(eks, "aligntune", "cpu", False, 2)
    make_instance(ec2, {"eks:cluster-name": "aligntune", "eks:nodegroup-name": "gpu-a10g"})
    now = dt.datetime.now(UTC)
    fresh = reaper.run(eks, ec2, elbv2, sns, now + dt.timedelta(hours=2), CFG)
    assert fresh["actions"] == [] and desired(eks, "aligntune", "gpu-a10g") == 1
    old = reaper.run(eks, ec2, elbv2, sns, now + dt.timedelta(hours=7), CFG)
    assert any("GPU nodes scaled to 0" in a for a in old["actions"]), old
    assert desired(eks, "aligntune", "gpu-a10g") == 0
    assert desired(eks, "aligntune", "cpu") == 2


@mock_aws
def test_ttl_tag_extends_the_limit():
    eks, ec2, elbv2, sns = clients()
    make_cluster(eks, "aligntune", tomorrow())
    make_group(eks, "aligntune", "gpu-a10g", True, 1, tags={"ttl-hours": "12"})
    make_instance(ec2, {"eks:cluster-name": "aligntune", "eks:nodegroup-name": "gpu-a10g"})
    r = reaper.run(eks, ec2, elbv2, sns, dt.datetime.now(UTC) + dt.timedelta(hours=7), CFG)
    assert r["actions"] == [] and desired(eks, "aligntune", "gpu-a10g") == 1


@mock_aws
def test_expired_cluster_scales_everything_and_reports():
    eks, ec2, elbv2, sns = clients()
    make_cluster(eks, "aligntune", "2026-11-01")
    make_group(eks, "aligntune", "gpu-a10g", True, 1)
    make_group(eks, "aligntune", "cpu", False, 2)
    r = reaper.run(eks, ec2, elbv2, sns, dt.datetime(2026, 11, 3, tzinfo=UTC), CFG)
    assert desired(eks, "aligntune", "gpu-a10g") == 0 and desired(eks, "aligntune", "cpu") == 0
    assert sum("cluster expired" in a for a in r["actions"]) == 2
    assert any("EXPIRED" in f for f in r["findings"])


@mock_aws
def test_expiry_day_itself_is_still_valid():
    eks, ec2, elbv2, sns = clients()
    make_cluster(eks, "aligntune", "2026-11-01")
    make_group(eks, "aligntune", "cpu", False, 2)
    r = reaper.run(eks, ec2, elbv2, sns, dt.datetime(2026, 11, 1, 23, 0, tzinfo=UTC), CFG)
    assert r["actions"] == [] and desired(eks, "aligntune", "cpu") == 2


@mock_aws
def test_other_clusters_are_ignored():
    eks, ec2, elbv2, sns = clients()
    eks.create_cluster(name="someone-else", version="1.33", roleArn="arn:aws:iam::123456789012:role/eks",
                       resourcesVpcConfig={"subnetIds": ["subnet-1", "subnet-2"]}, tags={"expires": "2020-01-01"})
    make_group(eks, "someone-else", "g", True, 1)
    r = reaper.run(eks, ec2, elbv2, sns, dt.datetime.now(UTC), CFG)
    assert r["actions"] == [] and desired(eks, "someone-else", "g") == 1


@mock_aws
def test_missing_expires_tag_is_reported_not_acted_on():
    eks, ec2, elbv2, sns = clients()
    make_cluster(eks, "aligntune", "soon")
    make_group(eks, "aligntune", "cpu", False, 2)
    r = reaper.run(eks, ec2, elbv2, sns, dt.datetime.now(UTC), CFG)
    assert r["actions"] == [] and any("never expire" in f for f in r["findings"])


@mock_aws
def test_stray_instances():
    eks, ec2, elbv2, sns = clients()
    mine = make_instance(ec2, {"project": "aligntune"})
    other = make_instance(ec2, {"Name": "forgotten"})
    node = make_instance(ec2, {"project": "aligntune", "eks:cluster-name": "aligntune", "eks:nodegroup-name": "cpu"})
    now = dt.datetime.now(UTC)
    young = reaper.run(eks, ec2, elbv2, sns, now + dt.timedelta(hours=1), CFG)
    assert young["actions"] == [] and young["findings"] == []
    r = reaper.run(eks, ec2, elbv2, sns, now + dt.timedelta(hours=9), CFG)
    assert any(mine in a for a in r["actions"]), r
    assert r["findings"] == [], r
    assert any(other in i["text"] and i["kind"] == "EC2 instance" for i in r["info"]), r
    assert not any(node in x for x in r["actions"] + r["findings"] + [i["text"] for i in r["info"]])
    states = {i["InstanceId"]: i["State"]["Name"] for res in ec2.describe_instances()["Reservations"] for i in res["Instances"]}
    assert states[mine] in ("shutting-down", "terminated") and states[other] == "running" and states[node] == "running"


@mock_aws
def test_dry_run_changes_nothing():
    eks, ec2, elbv2, sns = clients()
    make_cluster(eks, "aligntune", "2026-11-01")
    make_group(eks, "aligntune", "gpu-a10g", True, 1)
    mine = make_instance(ec2, {"project": "aligntune"})
    r = reaper.run(eks, ec2, elbv2, sns, dt.datetime(2026, 11, 3, tzinfo=UTC), {**CFG, "dry_run": True})
    assert r["actions"] and desired(eks, "aligntune", "gpu-a10g") == 1
    state = ec2.describe_instances(InstanceIds=[mine])["Reservations"][0]["Instances"][0]["State"]["Name"]
    assert state == "running"


def tag(**kw):
    return [{"Key": k.replace("_", "-") if k != "Name" else k, "Value": v} for k, v in kw.items()]


def make_network(ec2):
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    subnets = [ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{i}.0/24", AvailabilityZone=f"us-east-1{z}")["Subnet"]["SubnetId"]
               for i, z in ((1, "a"), (2, "b"))]
    return vpc, subnets


def make_nat(ec2, subnet, tags):
    alloc = ec2.allocate_address(Domain="vpc")["AllocationId"]
    return ec2.create_nat_gateway(SubnetId=subnet, AllocationId=alloc, TagSpecifications=[{"ResourceType": "natgateway", "Tags": tags}])["NatGateway"]["NatGatewayId"]


@mock_aws
def test_billables_are_split_into_ours_and_not_ours():
    eks, ec2, elbv2, sns = clients()
    vpc, subnets = make_network(ec2)
    ours = {
        "nat": make_nat(ec2, subnets[0], tag(project="aligntune", owner="mehul", Name="aligntune-nat")),
        "vol": ec2.create_volume(AvailabilityZone="us-east-1a", Size=20, TagSpecifications=[{"ResourceType": "volume", "Tags": tag(project="aligntune")}])["VolumeId"],
        "eip": ec2.allocate_address(Domain="vpc", TagSpecifications=[{"ResourceType": "elastic-ip", "Tags": tag(project="aligntune")}])["PublicIp"],
        "lb": elbv2.create_load_balancer(Name="aligntune-lb", Subnets=subnets, Tags=tag(project="aligntune"))["LoadBalancers"][0]["LoadBalancerName"],
    }
    foreign_nats = [make_nat(ec2, subnets[0], tag(Name=f"shared-nat-{i}", owner="bob") if i else []) for i in range(4)]
    foreign_vol = ec2.create_volume(AvailabilityZone="us-east-1a", Size=8, TagSpecifications=[{"ResourceType": "volume", "Tags": tag(Name="scratch", project="other-team", owner="amy")}])["VolumeId"]
    foreign_eip = ec2.allocate_address(Domain="vpc", TagSpecifications=[{"ResourceType": "elastic-ip", "Tags": tag(owner="amy")}])["PublicIp"]
    elbv2.create_load_balancer(Name="their-lb", Subnets=subnets, Tags=tag(Name="their", owner="joe"))
    r = reaper.run(eks, ec2, elbv2, sns, dt.datetime.now(UTC), CFG)
    text = "\n".join(r["findings"])
    assert len(r["findings"]) == 4 and all(f.startswith("OURS (project=aligntune)") for f in r["findings"]), r["findings"]
    for item in ours.values():
        assert item in text
    assert "name=aligntune-nat project=aligntune owner=mehul vpc=" + vpc in text
    info = "\n".join(i["text"] for i in r["info"])
    assert len([i for i in r["info"] if i["kind"] == "NAT gateway"]) == 4
    for item in foreign_nats + [foreign_vol, foreign_eip, "their-lb"]:
        assert item in info and item not in text
    assert "name=shared-nat-1 project=- owner=bob vpc=" + vpc in info
    assert "name=scratch project=other-team owner=amy" in info
    assert "name=their project=- owner=joe vpc=" + vpc in info
    assert r["actions"] == []
    for i in r["info"]:
        assert "OURS" not in i["text"] and "$" not in i["text"] and "costs" not in i["text"]


@mock_aws
def test_foreign_items_never_cause_an_action_or_an_alarm():
    eks, ec2, elbv2, sns = clients()
    topic = sns.create_topic(Name="aligntune-alerts")["TopicArn"]
    sqs = boto3.client("sqs")
    q = sqs.create_queue(QueueName="q")["QueueUrl"]
    sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint="arn:aws:sqs:us-east-1:123456789012:q")
    _, subnets = make_network(ec2)
    for i in range(4):
        make_nat(ec2, subnets[0], [])
    ec2.create_volume(AvailabilityZone="us-east-1a", Size=20)
    ec2.allocate_address(Domain="vpc")
    r = reaper.run(eks, ec2, elbv2, sns, dt.datetime.now(UTC), {**CFG, "topic_arn": topic})
    assert r["actions"] == [] and r["findings"] == [] and len(r["info"]) == 6
    assert not sqs.receive_message(QueueUrl=q).get("Messages")
    assert len(ec2.describe_nat_gateways()["NatGateways"]) == 4


@mock_aws
def test_sns_message_for_our_items_counts_the_others():
    eks, ec2, elbv2, sns = clients()
    topic = sns.create_topic(Name="aligntune-alerts")["TopicArn"]
    sqs = boto3.client("sqs")
    q = sqs.create_queue(QueueName="q")["QueueUrl"]
    sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint="arn:aws:sqs:us-east-1:123456789012:q")
    ec2.create_volume(AvailabilityZone="us-east-1a", Size=20, TagSpecifications=[{"ResourceType": "volume", "Tags": tag(project="aligntune")}])
    ec2.allocate_address(Domain="vpc")
    r = reaper.run(eks, ec2, elbv2, sns, dt.datetime.now(UTC), {**CFG, "topic_arn": topic})
    assert len(r["findings"]) == 1 and "EBS volume" in r["findings"][0]
    msgs = sqs.receive_message(QueueUrl=q, MaxNumberOfMessages=10).get("Messages", [])
    assert len(msgs) == 1
    body = json.loads(msgs[0]["Body"])["Message"]
    assert "FINDINGS (tagged project=aligntune)" in body and "NOT OURS: 1 item(s)" in body and "Elastic IP" not in body


@mock_aws
def test_quiet_account_sends_nothing():
    eks, ec2, elbv2, sns = clients()
    topic = sns.create_topic(Name="aligntune-alerts")["TopicArn"]
    sqs = boto3.client("sqs")
    q = sqs.create_queue(QueueName="q")["QueueUrl"]
    sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint="arn:aws:sqs:us-east-1:123456789012:q")
    r = reaper.run(eks, ec2, elbv2, sns, dt.datetime.now(UTC), {**CFG, "topic_arn": topic})
    assert r["actions"] == [] and r["findings"] == [] and r["info"] == []
    assert not sqs.receive_message(QueueUrl=q).get("Messages")


if __name__ == "__main__":
    names = sorted(n for n in globals() if n.startswith("test_"))
    for n in names:
        globals()[n]()
        print("PASS", n)
    print(f"REAPER_TESTS_OK {len(names)} passed")
