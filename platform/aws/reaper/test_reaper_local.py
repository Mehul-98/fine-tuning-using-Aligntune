"""Offline test for reaper_local.py. Needs only python3 (no boto3, no moto, no AWS).
It replaces the command runner with a fake AWS account, and it runs the two shell wrappers against stub `aws` and `eksctl`
commands. It cannot prove that real eksctl accepts the scale flags: that is the first real dry run."""
import datetime as dt
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile

import reaper_local as R

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
CFG = {"project": "aligntune", "cluster": "aligntune", "region": "us-east-1", "gpu_ttl_hours": 6.0, "stray_ttl_hours": 8.0,
       "info_limit": 10, "dry_run": False}


def ago(hours):
    return (NOW - dt.timedelta(hours=hours)).isoformat()


class FakeAccount:
    def __init__(self):
        self.clusters = {}
        self.instances = []
        self.volumes, self.addresses, self.nats, self.lbs = [], [], [], []
        self.lb_tags = {}
        self.calls = []
        self.fail = {}

    def cluster(self, name, expires, project="aligntune"):
        tags = {"project": project}
        if expires:
            tags["expires"] = expires
        self.clusters[name] = {"tags": tags, "groups": {}}

    def group(self, cluster, name, gpu, desired, tags=None, maxsize=2):
        self.clusters[cluster]["groups"][name] = {
            "nodegroupName": name, "labels": {"role": "gpu" if gpu else "cpu"}, "tags": tags or {},
            "instanceTypes": ["g5.2xlarge" if gpu else "t3.large"],
            "scalingConfig": {"minSize": 0, "maxSize": maxsize, "desiredSize": desired}}

    def node(self, cluster, group, hours, itype="g5.2xlarge"):
        self.instances.append({"InstanceId": "i-%04d" % len(self.instances), "InstanceType": itype, "LaunchTime": ago(hours),
                               "State": {"Name": "running"},
                               "Tags": [{"Key": "eks:cluster-name", "Value": cluster}, {"Key": "eks:nodegroup-name", "Value": group}]})

    def loose(self, hours, tags):
        self.instances.append({"InstanceId": "i-%04d" % len(self.instances), "InstanceType": "t3.large", "LaunchTime": ago(hours),
                               "State": {"Name": "running"}, "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]})

    @staticmethod
    def tags(**kw):
        return [{"Key": k, "Value": v} for k, v in kw.items()]

    def volume(self, vid, size=10, **tags):
        self.volumes.append({"VolumeId": vid, "Size": size, "State": "available", "AvailabilityZone": "us-east-1a", "Tags": self.tags(**tags)})

    def eip(self, ip, associated=False, **tags):
        a = {"PublicIp": ip, "AllocationId": "eipalloc-" + ip, "Tags": self.tags(**tags)}
        if associated:
            a["AssociationId"] = "eipassoc-1"
        self.addresses.append(a)

    def nat(self, nid, vpc="vpc-aaa", state="available", **tags):
        self.nats.append({"NatGatewayId": nid, "VpcId": vpc, "State": state, "Tags": self.tags(**tags)})

    def lb(self, name, vpc="vpc-aaa", **tags):
        arn = "arn:aws:elasticloadbalancing:us-east-1:1:loadbalancer/app/%s/1" % name
        self.lbs.append({"LoadBalancerName": name, "LoadBalancerArn": arn, "VpcId": vpc})
        self.lb_tags[arn] = self.tags(**tags)

    def desired(self, cluster, group):
        return self.clusters[cluster]["groups"][group]["scalingConfig"]["desiredSize"]

    def __call__(self, args):
        self.calls.append(list(args))
        key = " ".join(args[:3])
        for needle, msg in self.fail.items():
            if needle in " ".join(args):
                raise R.CliError("%s: %s" % (key, msg))
        if args[0] == "eksctl":
            a = args
            cluster, group = a[a.index("--cluster") + 1], a[a.index("--name") + 1]
            assert a[a.index("--nodes") + 1] == "0" and a[a.index("--nodes-min") + 1] == "0"
            assert int(a[a.index("--nodes-max") + 1]) >= 1
            self.clusters[cluster]["groups"][group]["scalingConfig"]["desiredSize"] = 0
            return ""
        svc, op = args[1], args[2]
        if (svc, op) == ("eks", "list-clusters"):
            out = {"clusters": sorted(self.clusters)}
        elif (svc, op) == ("eks", "describe-cluster"):
            out = {"cluster": {"name": args[4], "tags": self.clusters[args[4]]["tags"]}}
        elif (svc, op) == ("eks", "list-nodegroups"):
            out = {"nodegroups": sorted(self.clusters[args[4]]["groups"])}
        elif (svc, op) == ("eks", "describe-nodegroup"):
            out = {"nodegroup": self.clusters[args[4]]["groups"][args[6]]}
        elif (svc, op) == ("ec2", "describe-instances"):
            out = {"Reservations": [{"Instances": [i]} for i in self.instances]}
        elif (svc, op) == ("ec2", "terminate-instances"):
            ids = args[args.index("--instance-ids") + 1:args.index("--instance-ids") + 2]
            self.instances = [i for i in self.instances if i["InstanceId"] not in ids]
            out = {}
        elif (svc, op) == ("ec2", "describe-volumes"):
            out = {"Volumes": self.volumes}
        elif (svc, op) == ("ec2", "describe-addresses"):
            out = {"Addresses": self.addresses}
        elif (svc, op) == ("ec2", "describe-nat-gateways"):
            out = {"NatGateways": self.nats}
        elif (svc, op) == ("elbv2", "describe-load-balancers"):
            out = {"LoadBalancers": self.lbs}
        elif (svc, op) == ("elbv2", "describe-tags"):
            arns = args[args.index("--resource-arns") + 1:args.index("--output")]
            assert len(arns) <= 20
            out = {"TagDescriptions": [{"ResourceArn": a, "Tags": self.lb_tags.get(a, [])} for a in arns]}
        else:
            raise AssertionError("unexpected call " + " ".join(args))
        return json.dumps(out)


def run(acct, dry=False, **cfg):
    R.cli = acct
    return R.run(NOW, dict(CFG, dry_run=dry, **cfg))


def base():
    a = FakeAccount()
    a.cluster("aligntune", "2026-12-12")
    a.group("aligntune", "gpu-a10g", True, 1)
    a.group("aligntune", "cpu", False, 2)
    return a


def test_gpu_ttl_scales_old_gpu_group_only():
    a = base(); a.node("aligntune", "gpu-a10g", 7); a.node("aligntune", "cpu", 30, "t3.large")
    r = run(a)
    assert a.desired("aligntune", "gpu-a10g") == 0 and a.desired("aligntune", "cpu") == 2
    assert len(r["actions"]) == 1 and "7.0 h old, TTL 6 h" in r["actions"][0], r


def test_young_gpu_node_is_left_alone():
    a = base(); a.node("aligntune", "gpu-a10g", 5.9)
    r = run(a)
    assert a.desired("aligntune", "gpu-a10g") == 1 and r["actions"] == []


def test_ttl_tag_extends_the_limit():
    a = base(); a.group("aligntune", "gpu-a10g", True, 1, tags={"ttl-hours": "12"}); a.node("aligntune", "gpu-a10g", 8)
    assert run(a)["actions"] == [] and a.desired("aligntune", "gpu-a10g") == 1
    a.instances[0]["LaunchTime"] = ago(13)
    assert len(run(a)["actions"]) == 1


def test_expired_cluster_scales_everything_and_says_teardown():
    a = base(); a.cluster("aligntune", "2026-11-21"); a.group("aligntune", "gpu-a10g", True, 1); a.group("aligntune", "cpu", False, 2)
    r = run(a)
    assert a.desired("aligntune", "gpu-a10g") == 0 and a.desired("aligntune", "cpu") == 0
    assert len(r["actions"]) == 2 and any("EXPIRED" in f and "aws/teardown.sh" in f for f in r["findings"])


def test_expiry_day_itself_is_still_valid():
    a = base(); a.cluster("aligntune", "2026-11-22"); a.group("aligntune", "cpu", False, 2)
    r = run(a)
    assert a.desired("aligntune", "cpu") == 2 and r["actions"] == []


def test_missing_expires_tag_is_reported_not_acted_on():
    a = base(); a.cluster("aligntune", None); a.group("aligntune", "cpu", False, 2)
    r = run(a)
    assert a.desired("aligntune", "cpu") == 2 and any("never expire" in f for f in r["findings"])


def test_other_clusters_are_ignored():
    a = base(); a.cluster("other", "2020-01-01", project="someone-else"); a.group("other", "g", True, 3)
    run(a)
    assert a.desired("other", "g") == 3


def test_stray_instances():
    a = FakeAccount()
    a.loose(9, {"project": "aligntune"})
    a.loose(9, {"Name": "no-project-tag"})
    a.loose(9, {"project": "aligntune", "eks:cluster-name": "x"})
    a.loose(3, {"project": "aligntune"})
    a.loose(10, {"project": "aligntune", "ttl-hours": "12"})
    r = run(a)
    assert len(r["actions"]) == 1 and "i-0000" in r["actions"][0]
    assert r["findings"] == [] and len(r["info"]) == 1 and "i-0001" in r["info"][0]["text"] and "name=no-project-tag" in r["info"][0]["text"]
    assert sorted(i["InstanceId"] for i in a.instances) == ["i-0001", "i-0002", "i-0003", "i-0004"]


def test_dry_run_changes_nothing_but_reports():
    a = base(); a.node("aligntune", "gpu-a10g", 7); a.loose(9, {"project": "aligntune"})
    r = run(a, dry=True)
    assert len(r["actions"]) == 2 and a.desired("aligntune", "gpu-a10g") == 1 and len(a.instances) == 2
    assert not [c for c in a.calls if c[0] == "eksctl" or "terminate-instances" in c]
    assert "DRY RUN" in R.render(r)


def test_billables_are_split_ours_and_not_ours():
    a = FakeAccount()
    a.volume("vol-ours", 150, project="aligntune", owner="mehul")
    a.volume("vol-theirs", 8, Name="scratch", project="other-team", owner="amy")
    a.eip("1.1.1.1", project="aligntune")
    a.eip("2.2.2.2", owner="amy")
    a.eip("3.3.3.3", associated=True)
    a.nat("nat-ours", "vpc-ours", Name="aligntune-nat", project="aligntune", owner="mehul")
    a.nat("nat-theirs", "vpc-shared", Name="shared-nat", owner="bob")
    a.nat("nat-gone", "vpc-shared", state="deleted")
    a.lb("aligntune-lb", "vpc-ours", project="aligntune")
    a.lb("their-lb", "vpc-shared", Name="their", owner="joe")
    r = run(a)
    ours = "\n".join(r["findings"])
    assert len(r["findings"]) == 4 and all(f.startswith("OURS (project=aligntune)") for f in r["findings"]), r["findings"]
    for x in ("vol-ours", "1.1.1.1", "nat-ours", "aligntune-lb"):
        assert x in ours
    assert "name=aligntune-nat project=aligntune owner=mehul vpc=vpc-ours" in ours
    info = "\n".join(i["text"] for i in r["info"])
    for x in ("vol-theirs", "2.2.2.2", "nat-theirs", "their-lb"):
        assert x in info and x not in ours
    for x in ("3.3.3.3", "nat-gone"):
        assert x not in info and x not in ours
    assert "name=shared-nat project=- owner=bob vpc=vpc-shared" in info
    assert "name=scratch project=other-team owner=amy" in info
    assert "name=their project=- owner=joe vpc=vpc-shared" in info
    assert r["actions"] == [] and r["errors"] == []
    assert not [c for c in a.calls if any(w.startswith(("delete", "release", "terminate")) for w in c)]


def test_the_real_case_four_foreign_nat_gateways_and_no_cluster():
    a = FakeAccount()
    for i in range(4):
        a.nat("nat-%d" % i, "vpc-%d" % i, **({"Name": "team-nat-%d" % i, "owner": "someone"} if i % 2 else {}))
    r = run(a)
    assert r["actions"] == [] and r["findings"] == [] and r["errors"] == [] and len(r["info"]) == 4
    text = R.render(r)
    assert "NOT TAGGED project=aligntune: probably not ours, never touched, informational (4)" in text
    assert "Nothing of ours needs attention." in text and "REAPER_LOCAL_DONE actions=0 findings=0 info=4 errors=0" in text
    for word in ("OURS", "$", "costs", "WARN", "STOP", "delete", "FINDINGS"):
        assert word not in text, word
    assert "vpc-1" in text and "name=team-nat-1" in text and "owner=someone" in text


def with_sandbox_vpc(fn):
    def wrapper():
        os.environ["EXISTING_VPC_ID"] = "vpc-sandbox"
        try:
            fn()
        finally:
            os.environ.pop("EXISTING_VPC_ID", None)
    wrapper.__name__ = fn.__name__
    return wrapper


@with_sandbox_vpc
def test_nat_gateways_of_the_sandbox_vpc_are_named_as_its_infrastructure():
    a = FakeAccount()
    a.nat("nat-a", "vpc-sandbox", Name="aisandbox-nat")
    a.nat("nat-b", "vpc-other")
    r = run(a)
    assert r["findings"] == [] and r["actions"] == [] and len(r["info"]) == 2
    text = R.render(r)
    sandbox = [line for line in text.splitlines() if "nat-a" in line][0]
    other = [line for line in text.splitlines() if "nat-b" in line][0]
    assert "sandbox VPC infrastructure" in sandbox and "not ours" in sandbox
    assert "sandbox VPC infrastructure" not in other
    for word in ("OURS", "$", "WARN", "STOP", "FINDINGS"):
        assert word not in text, word


@with_sandbox_vpc
def test_a_nat_gateway_of_ours_in_the_sandbox_vpc_is_still_a_finding():
    a = FakeAccount()
    a.nat("nat-ours", "vpc-sandbox", project="aligntune")
    r = run(a)
    assert len(r["findings"]) == 1 and "OURS" in r["findings"][0] and "sandbox VPC infrastructure" not in r["findings"][0]


def test_a_long_foreign_list_is_cut_and_show_all_lists_it():
    a = FakeAccount()
    for i in range(15):
        a.volume("vol-%02d" % i, 1)
    r = run(a)
    short = R.render(r, limit=10)
    assert "vol-09" in short and "vol-10" not in short and "and 5 more EBS volume(s)" in short
    assert "vol-14" in R.render(r, limit=0)


def test_unreadable_load_balancer_tags_count_as_not_ours():
    a = FakeAccount()
    a.lb("mystery-lb", project="aligntune")
    a.fail["describe-tags"] = "AccessDenied: elasticloadbalancing:DescribeTags"
    r = run(a)
    assert r["findings"] == [] and len(r["info"]) == 1 and len(r["errors"]) == 1 and "count as not ours" in r["errors"][0]


def test_report_mode_splits_instances_and_billables():
    a = FakeAccount()
    a.node("aligntune", "gpu-a10g", 1)
    a.loose(5, {"project": "aligntune"})
    a.loose(5, {"Name": "bobs-box", "owner": "bob"})
    a.volume("vol-theirs", 5, owner="amy")
    a.nat("nat-ours", project="aligntune")
    R.cli = a
    out = R.render_report(R.running_instances(), dict(CFG))
    inst, bill = out.split("--- billables", 1)
    inst_ours, inst_theirs = inst.split("NOT TAGGED project=aligntune", 1)
    bill_ours, bill_theirs = bill.split("NOT TAGGED project=aligntune", 1)
    assert "g5.2xlarge" in inst_ours and "bobs-box" not in inst_ours and "bobs-box" in inst_theirs and "name=bobs-box project=- owner=bob" in inst_theirs
    assert "nat-ours" in bill_ours and "vol-theirs" not in bill_ours and "vol-theirs" in bill_theirs
    assert "OURS" in out and not [c for c in a.calls if any(w.startswith(("delete", "terminate")) or w == "eksctl" for w in c)]


def test_main_exit_code_is_zero_for_foreign_items_only():
    a = FakeAccount()
    a.nat("nat-1")
    R.cli = a
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = R.main(["--dry-run"])
    assert code == 0 and "info=1" in buf.getvalue()


def test_quiet_account_says_so():
    r = run(FakeAccount())
    assert r["actions"] == r["findings"] == r["errors"] == [] and "Nothing to do" in R.render(r)


def test_never_deletes_a_cluster():
    a = base(); a.cluster("aligntune", "2020-01-01"); a.group("aligntune", "gpu-a10g", True, 2); a.node("aligntune", "gpu-a10g", 99)
    run(a)
    assert not [c for c in a.calls if any("delete" in w for w in c)]


def test_access_denied_is_reported_and_the_rest_goes_on():
    a = base(); a.node("aligntune", "gpu-a10g", 7)
    a.lbs = [{"LoadBalancerName": "lb-1"}]; a.fail["elbv2"] = "AccessDenied: not authorized to perform elasticloadbalancing:DescribeLoadBalancers"
    r = run(a)
    assert a.desired("aligntune", "gpu-a10g") == 0 and len(r["errors"]) == 1 and "AccessDenied" in r["errors"][0]


def test_failed_scale_is_an_error_not_an_action():
    a = base(); a.node("aligntune", "gpu-a10g", 7); a.fail["eksctl"] = "AccessDenied"
    r = run(a)
    assert r["actions"] == [] and len(r["errors"]) == 1 and "could not scale" in r["errors"][0]
    assert a.desired("aligntune", "gpu-a10g") == 1


def test_time_formats_of_the_cli():
    assert R.parse_time("2026-11-22T10:00:00+00:00") == R.parse_time("2026-11-22T10:00:00Z") == R.parse_time("2026-11-22T10:00:00.123000+00:00")


# ---- the shell wrappers, against stub commands -------------------------------------------------------------
STUB_AWS = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
state = json.load(open(os.environ["STUB_STATE"]))
def save(): json.dump(state, open(os.environ["STUB_STATE"], "w"))
open(os.environ["STUB_LOG"], "a").write("aws " + " ".join(a) + "\n")
if a[:2] == ["sts", "get-caller-identity"]:
    print("123456789012")
elif a[:2] == ["eks", "update-nodegroup-config"]:
    if not state["stuck"]:
        state["gpu_running"] = state["gpu_running"] and 1
    save()
elif a[:2] == ["ec2", "describe-instances"]:
    n = state["gpu_running"]
    if n:
        state["polls_left"] -= 1
        if state["polls_left"] <= 0 and not state["stuck"]: state["gpu_running"] = 0
        save()
    inst = [{"InstanceId": "i-gpu", "InstanceType": "g5.2xlarge", "LaunchTime": "2026-11-22T10:00:00+00:00", "State": {"Name": "running"},
             "Tags": [{"Key": "eks:cluster-name", "Value": "aligntune"}, {"Key": "eks:nodegroup-name", "Value": "gpu-a10g"}]}] if n else []
    inst.append({"InstanceId": "i-theirs", "InstanceType": "p4d.24xlarge", "LaunchTime": "2026-11-20T10:00:00+00:00", "State": {"Name": "running"},
                 "Tags": [{"Key": "Name", "Value": "training-box"}, {"Key": "owner", "Value": "amy"}]})
    print(json.dumps({"Reservations": [{"Instances": inst}]}))
elif a[:2] == ["eks", "list-clusters"]:
    print(json.dumps({"clusters": []}))
elif a[:2] == ["ec2", "describe-nat-gateways"]:
    print(json.dumps({"NatGateways": [{"NatGatewayId": "nat-9", "VpcId": "vpc-9", "State": "available", "Tags": [{"Key": "owner", "Value": "bob"}]}]}))
elif a[:1] == ["ec2"] or a[:1] == ["elbv2"]:
    print(json.dumps({}))
else:
    sys.stderr.write("stub aws: unsupported " + " ".join(a) + "\n"); sys.exit(1)
'''
STUB_EKSCTL = "#!/bin/sh\necho \"eksctl $*\" >> \"$STUB_LOG\"\n"


def wrapper_env(tmp, gpu_running, polls_left, stuck=False, guard="no"):
    bindir = pathlib.Path(tmp, "bin"); bindir.mkdir()
    for name, body in (("aws", STUB_AWS), ("eksctl", STUB_EKSCTL)):
        p = bindir / name; p.write_text(body); p.chmod(p.stat().st_mode | stat.S_IEXEC)
    state = pathlib.Path(tmp, "state.json")
    state.write_text(json.dumps({"gpu_running": gpu_running, "polls_left": polls_left, "stuck": stuck}))
    env = dict(os.environ, PATH="%s:%s" % (bindir, os.environ["PATH"]), STUB_STATE=str(state), STUB_LOG=str(pathlib.Path(tmp, "log")),
               GUARD_REAPER=guard, SESSION_END_POLL_SECONDS="1", SESSION_END_MAX_WAIT_SECONDS="3", EXPECTED_ACCOUNT_ID="", ALERT_EMAIL="x@y.z")
    for k in ("AWS_ENDPOINT_URL", "AWS_PROFILE"):
        env.pop(k, None)
    return env


def sh(script, env, *args):
    here = pathlib.Path(__file__).resolve().parent.parent
    return subprocess.run(["bash", str(here / script), *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)


def test_session_end_waits_for_the_gpu_to_stop():
    with tempfile.TemporaryDirectory() as tmp:
        p = sh("session-end.sh", wrapper_env(tmp, 1, 2))
        assert p.returncode == 0 and "SESSION_END_OK" in p.stdout and "NO REAPER LAMBDA" in p.stdout, p.stdout
        assert "i-gpu" in p.stdout and "GPU_INSTANCES=0 TOTAL=0" in p.stdout
        assert "i-theirs" in p.stdout and "not tagged project=aligntune" in p.stdout and "name=training-box  owner=amy" in p.stdout


def test_session_end_is_loud_when_a_gpu_stays():
    with tempfile.TemporaryDirectory() as tmp:
        p = sh("session-end.sh", wrapper_env(tmp, 1, 1, stuck=True))
        assert p.returncode == 1 and "A GPU INSTANCE IS STILL RUNNING" in p.stdout, p.stdout


def test_session_end_without_wait_stops_at_once():
    with tempfile.TemporaryDirectory() as tmp:
        env = wrapper_env(tmp, 1, 99, stuck=True); env["SESSION_END_WAIT"] = "0"
        assert sh("session-end.sh", env).returncode == 1


def test_reaper_local_wrapper_dry_run():
    with tempfile.TemporaryDirectory() as tmp:
        p = sh("reaper-local.sh", wrapper_env(tmp, 0, 1), "--dry-run")
        assert p.returncode == 0 and "DRY RUN" in p.stdout and "REAPER_LOCAL_DONE actions=0" in p.stdout, p.stdout


def test_status_and_reminder_only_without_reaper():
    with tempfile.TemporaryDirectory() as tmp:
        p = sh("status.sh", wrapper_env(tmp, 0, 1, guard="no"))
        assert p.stdout.count("NO REAPER LAMBDA") == 2, p.stdout
        assert "NOT TAGGED project=aligntune: probably not ours, never touched, informational (1)" in p.stdout, p.stdout
        assert "NAT gateway nat-9 name=- project=- owner=bob vpc=vpc-9" in p.stdout and "OURS" not in p.stdout
    with tempfile.TemporaryDirectory() as tmp:
        assert "NO REAPER LAMBDA" not in sh("status.sh", wrapper_env(tmp, 0, 1, guard="yes")).stdout


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print("PASS", name)
    print("REAPER_LOCAL_TESTS_OK %d passed" % len(tests))
