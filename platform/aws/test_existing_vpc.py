"""Stub tests for existing-VPC mode, the failed-stack handling and TerminationProtection.
No AWS call happens: a fake `aws`, `eksctl`, `curl` and `kubectl` read and write one JSON state file.
Run: python3 -m unittest -v aws/test_existing_vpc.py"""
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
VPC = "vpc-01dce3203678b4e27"
PRIV_A, PRIV_B = "subnet-0f09c297200173499", "subnet-092dc1ebbe25d7bb1"
PUB = ["subnet-0f1111478d1acead6", "subnet-036be1b124f95e535", "subnet-0b0d310952f7053dd", "subnet-0d6c4b918c960a366"]
ACCOUNT = "155777995107"
ARN = "arn:aws:sts::%s:assumed-role/AWSReservedSSO_WbdBoltcloudSandbox144/mehul" % ACCOUNT
FULL_DENY = ("You are not authorized to perform this operation. User: %s is not authorized to perform: ec2:CreateVpc on resource: "
             "arn:aws:ec2:us-east-1:%s:vpc/* with an explicit deny in a service control policy. Encoded authorization failure message: ENC123" % (ARN, ACCOUNT))
CUT_DENY = "You are not authorized to perform this operation. User: arn:aws:sts::%s:assumed-role/AWSRe..." % ACCOUNT

STUB = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    path = os.environ["STUB_STATE"]
    st = json.load(open(path))
    args = sys.argv[1:]
    prog = os.path.basename(sys.argv[0])
    st.setdefault("log", []).append(prog + " " + " ".join(args))
    def save():
        json.dump(st, open(path, "w"))
    def out(obj):
        save(); print(json.dumps(obj)); sys.exit(0)
    def fail(code, op, msg):
        save(); sys.stderr.write("\\nAn error occurred (%s) when calling the %s operation: %s\\n" % (code, op, msg)); sys.exit(254)
    def opt(name, default=None):
        return args[args.index(name) + 1] if name in args else default
    if prog == "curl":
        print("203.0.113.7"); sys.exit(0)
    if prog == "kubectl":
        sys.exit(1)
    if prog == "eksctl":
        if args[:2] == ["create", "cluster"]:
            st["eksctl_config"] = open(args[args.index("-f") + 1]).read()
            st["eksctl_created"] = st.get("eksctl_created", 0) + 1
            save(); sys.stderr.write("Error: failed to create cluster\\n"); sys.exit(1)
        save(); sys.exit(0)
    svc, op = args[0], args[1] if len(args) > 1 else ""
    if svc == "sts" and op == "get-caller-identity":
        q = opt("--query")
        if q == "Account": print(st["account"])
        elif q == "Arn": print(st["arn"])
        else: print(json.dumps({"Account": st["account"], "Arn": st["arn"]}))
        save(); sys.exit(0)
    if svc == "sts" and op == "decode-authorization-message":
        print(st.get("decoded", "")); save(); sys.exit(0)
    if svc == "ec2" and "--dry-run" in args:
        action = st["dryrun_ops"].get(op, "ok")
        name = "".join(p.title() for p in op.split("-"))
        if action == "ok": fail("DryRunOperation", name, "Request would have succeeded, but DryRun flag is set.")
        if action == "scp": fail("UnauthorizedOperation", name, st["deny_text"])
        if action == "identity": fail("UnauthorizedOperation", name, "You are not authorized to perform this operation. User: x is not authorized to perform: ec2:" + name)
        fail("InvalidParameterValue", name, "weird")
    if svc == "ec2":
        key = {"describe-vpcs": "Vpcs", "describe-subnets": "Subnets", "describe-route-tables": "RouteTables",
               "describe-internet-gateways": "InternetGateways", "describe-nat-gateways": "NatGateways",
               "describe-vpc-endpoints": "VpcEndpoints"}.get(op)
        if key is None:
            out({})
        items = st["ec2"][key]
        if op == "describe-vpcs" and "--vpc-ids" in args:
            items = [v for v in items if v["VpcId"] == opt("--vpc-ids")]
            if not items: fail("InvalidVpcID.NotFound", "DescribeVpcs", "not found")
        if op == "describe-subnets" and "--subnet-ids" in args:
            ids = args[args.index("--subnet-ids") + 1:]
            ids = [i for i in ids if not i.startswith("--")]
            items = [s for s in items if s["SubnetId"] in ids]
        out({key: items})
    if svc == "eks":
        if op == "describe-cluster": fail("ResourceNotFoundException", "DescribeCluster", "No cluster found")
        if op == "describe-cluster-versions":
            out({"clusterVersions": [{"clusterVersion": "1.34", "status": "STANDARD_SUPPORT"}]})
        out({})
    if svc == "cloudformation":
        stacks = st["stacks"]
        name = opt("--stack-name")
        if op == "describe-stacks":
            if name not in stacks: fail("ValidationError", "DescribeStacks", "Stack with id %s does not exist" % name)
            s = stacks[name]
            q = opt("--query")
            if q == "Stacks[0].StackStatus": print(s["status"]); save(); sys.exit(0)
            if q == "Stacks[0].EnableTerminationProtection": print("True" if s.get("protected") else "False"); save(); sys.exit(0)
            if q and "StackStatusReason" in q: print("None"); save(); sys.exit(0)
            out({"Stacks": [{"StackName": name, "StackStatus": s["status"], "EnableTerminationProtection": bool(s.get("protected")),
                              "CreationTime": "2026-11-21T10:00:00Z", "Tags": s.get("tags", [])}]})
        if op == "describe-stack-events":
            if name not in stacks: fail("ValidationError", "DescribeStackEvents", "does not exist")
            out({"StackEvents": stacks[name].get("events", [])})
        if op == "list-stacks":
            out({"StackSummaries": [{"StackName": n, "StackStatus": s["status"]} for n, s in stacks.items()]})
        if op == "update-termination-protection":
            if st.get("update_tp") == "deny":
                fail("AccessDenied", "UpdateTerminationProtection", "User: %s is not authorized to perform: cloudformation:UpdateTerminationProtection on resource: %s with an explicit deny in a service control policy" % (st["arn"], name))
            stacks[name]["protected"] = False
            out({"StackId": name})
        if op == "delete-stack":
            if stacks[name].get("protected"):
                fail("ValidationError", "DeleteStack", "Stack [%s] cannot be deleted while TerminationProtection is enabled" % name)
            del stacks[name]
            out({})
        if op == "wait": out({})
        if op == "deploy":
            stacks[name] = {"status": "CREATE_COMPLETE"}
            out({})
        out({})
    out({})
''')


def subnet(sid, az, cidr, name, free=4091, public=False):
    return {"SubnetId": sid, "VpcId": VPC, "AvailabilityZone": az, "CidrBlock": cidr, "AvailableIpAddressCount": free,
            "MapPublicIpOnLaunch": public, "Tags": [{"Key": "Name", "Value": name}]}


def real_ec2():
    subs = [subnet(PRIV_A, "us-east-1a", "10.59.64.0/20", "aisandbox-PrivateSubnet1AZ1"),
            subnet(PRIV_B, "us-east-1b", "10.59.80.0/20", "aisandbox-PrivateSubnet2AZ2"),
            subnet(PUB[0], "us-east-1a", "10.59.104.0/21", "aisandbox-PublicSubnet1AZ1b", 2043, True),
            subnet(PUB[1], "us-east-1a", "10.59.96.0/21", "aisandbox-PublicSubnet1AZ1", 2040, True),
            subnet(PUB[2], "us-east-1b", "10.59.120.0/21", "aisandbox-PublicSubnet2AZ2b", 2043, True),
            subnet(PUB[3], "us-east-1b", "10.59.112.0/21", "aisandbox-PublicSubnet2AZ2", 2040, True)]
    local = {"DestinationCidrBlock": "10.59.0.0/16", "GatewayId": "local", "State": "active"}
    vpce = {"DestinationPrefixListId": "pl-63a5400a", "GatewayId": "vpce-0s3gateway", "State": "active"}
    rtbs = [
        {"RouteTableId": "rtb-0d6ed00c356f63bab", "VpcId": VPC, "Associations": [{"SubnetId": PRIV_A}],
         "Routes": [local, vpce, {"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-a1", "State": "active"}]},
        {"RouteTableId": "rtb-04c890f33425a5284", "VpcId": VPC, "Associations": [{"SubnetId": PRIV_B}],
         "Routes": [local, vpce, {"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-b1", "State": "active"}]},
        {"RouteTableId": "rtb-public", "VpcId": VPC, "Associations": [{"SubnetId": s} for s in PUB],
         "Routes": [local, {"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-09619974dec3c3367", "State": "active"}]},
        {"RouteTableId": "rtb-main", "VpcId": VPC, "Associations": [{"Main": True}], "Routes": [local]},
    ]
    nats = [{"NatGatewayId": n, "VpcId": VPC, "State": "available", "SubnetId": s, "Tags": [{"Key": "Name", "Value": "aisandbox-nat"}]}
            for n, s in (("nat-a1", PUB[1]), ("nat-a2", PUB[0]), ("nat-b1", PUB[3]), ("nat-b2", PUB[2]))]
    return {"Vpcs": [{"VpcId": VPC, "CidrBlock": "10.59.0.0/16", "IsDefault": False,
                      "Tags": [{"Key": "Name", "Value": "aisandbox-VPC"}, {"Key": "ManagedBy", "Value": "Terraform"}, {"Key": "Module", "Value": "vpc-sandbox"}]}],
            "Subnets": subs, "RouteTables": rtbs, "NatGateways": nats,
            "InternetGateways": [{"InternetGatewayId": "igw-09619974dec3c3367", "Attachments": [{"VpcId": VPC}]}],
            "VpcEndpoints": [{"VpcEndpointId": "vpce-0s3gateway", "VpcId": VPC, "ServiceName": "com.amazonaws.us-east-1.s3", "VpcEndpointType": "Gateway"}]}


def failed_stack(reason, protected=False, name="eksctl-aligntune-cluster"):
    ev = [{"LogicalResourceId": name, "ResourceType": "AWS::CloudFormation::Stack", "ResourceStatus": "CREATE_IN_PROGRESS", "Timestamp": "2026-11-21T10:00:00Z"},
          {"LogicalResourceId": "VPC", "ResourceType": "AWS::EC2::VPC", "ResourceStatus": "CREATE_FAILED", "Timestamp": "2026-11-21T10:00:05Z", "ResourceStatusReason": reason},
          {"LogicalResourceId": "InternetGateway", "ResourceType": "AWS::EC2::InternetGateway", "ResourceStatus": "CREATE_FAILED", "Timestamp": "2026-11-21T10:00:06Z", "ResourceStatusReason": reason}]
    return {"status": "ROLLBACK_COMPLETE", "protected": protected, "events": ev, "tags": [{"Key": "alpha.eksctl.io/cluster-name", "Value": "aligntune"}]}


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "repo")
        shutil.copytree(os.path.join(HERE, ".."), self.root, ignore=shutil.ignore_patterns("__pycache__", ".rendered", "local.env", "quota.env"))
        self.aws = os.path.join(self.root, "aws")
        bindir = os.path.join(self.tmp, "bin")
        os.mkdir(bindir)
        for n in ("aws", "eksctl", "curl", "kubectl"):
            p = os.path.join(bindir, n)
            with open(p, "w") as f:
                f.write(STUB)
            os.chmod(p, 0o755)
        self.state_path = os.path.join(self.tmp, "state.json")
        self.state = {"account": ACCOUNT, "arn": ARN, "ec2": real_ec2(), "stacks": {}, "dryrun_ops": {}, "deny_text": FULL_DENY, "decoded": ""}
        self.bin = bindir
        with open(os.path.join(self.aws, "quota.env"), "w") as f:
            f.write("export QUOTA_FOR_TYPE=g5.2xlarge\n")
        self.extra_env = {}

    def save(self):
        with open(self.state_path, "w") as f:
            json.dump(self.state, f)

    def run_script(self, script, *args, vpc=True, stdin="", env=None):
        self.save()
        e = dict(os.environ)
        e.update({"PATH": self.bin + os.pathsep + e["PATH"], "STUB_STATE": self.state_path, "HOME": self.tmp, "EXPIRES_DAYS": "21", "EKS_VERSION": "1.34"})
        for k in ("EXISTING_VPC_ID", "EXISTING_PRIVATE_SUBNET_IDS", "ALERT_EMAIL"):
            e.pop(k, None)
        if vpc:
            e["EXISTING_VPC_ID"] = VPC
            e["EXISTING_PRIVATE_SUBNET_IDS"] = "%s,%s" % (PRIV_A, PRIV_B)
        e.update(self.extra_env)
        e.update(env or {})
        r = subprocess.run(["bash", os.path.join(self.aws, script), *args], input=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, env=e, cwd=self.root, timeout=120)
        self.state = self.read_state()
        return r.returncode, r.stdout

    def read_state(self):
        with open(self.state_path) as f:
            return json.load(f)

    def calls(self, needle):
        return [c for c in self.state.get("log", []) if needle in c]


class Discover(Env):
    def test_real_vpc_is_described_and_suggested(self):
        rc, out = self.run_script("vpc-discover.sh", vpc=False)
        self.assertEqual(rc, 0, out)
        self.assertIn("name=aisandbox-VPC", out)
        self.assertIn("ManagedBy=Terraform", out)
        self.assertIn("NOT tagged project=aligntune", out)
        self.assertIn("nat-a1", out)
        self.assertIn("the sandbox's own, not ours", out)
        self.assertIn("through NAT gateway nat-a1", out)
        self.assertIn("through igw-09619974dec3c3367, but only with a public IP", out)
        self.assertIn("also routes to: vpce-0s3gateway", out)
        self.assertIn("export EXISTING_VPC_ID=%s" % VPC, out)
        self.assertIn("export EXISTING_PRIVATE_SUBNET_IDS=%s,%s" % (PRIV_A, PRIV_B), out)
        self.assertIn("Nothing in any VPC was created, changed or tagged", out)

    def test_it_only_reads(self):
        self.run_script("vpc-discover.sh", vpc=False)
        for c in self.state["log"]:
            self.assertRegex(c, r"^(aws (sts get-caller-identity|ec2 describe-))", c)

    def test_no_suggestion_when_only_public_subnets_exist(self):
        self.state["ec2"]["Subnets"] = [s for s in self.state["ec2"]["Subnets"] if s["SubnetId"] in PUB]
        rc, out = self.run_script("vpc-discover.sh", vpc=False)
        self.assertIn("none: this VPC has no two private subnets", out)
        self.assertNotIn("export EXISTING_PRIVATE_SUBNET_IDS", out)


class Check(Env):
    def test_ok_writes_stamp_and_subnet_lines(self):
        rc, out = self.run_script("vpc-check.sh")
        self.assertEqual(rc, 0, out)
        self.assertIn("VPC_OK %s az1=us-east-1a" % VPC, out)
        self.assertIn("default route to NAT gateway nat-a1", out)
        with open(os.path.join(self.aws, ".rendered", "vpc.env")) as f:
            env = f.read()
        self.assertIn("export AZ1=us-east-1a", env)
        self.assertIn('VPC_CHECKED_FOR="%s|%s,%s"' % (VPC, PRIV_A, PRIV_B), env)
        with open(os.path.join(self.aws, ".rendered", "subnets.yaml")) as f:
            lines = f.read()
        self.assertIn('      us-east-1a: { id: "%s" }' % PRIV_A, lines)
        self.assertIn('      us-east-1b: { id: "%s" }' % PRIV_B, lines)

    def test_only_describe_calls(self):
        self.run_script("vpc-check.sh")
        for c in self.state["log"]:
            self.assertRegex(c, r"^aws (sts get-caller-identity|ec2 describe-)", c)

    def test_public_subnet_is_refused(self):
        rc, out = self.run_script("vpc-check.sh", env={"EXISTING_PRIVATE_SUBNET_IDS": "%s,%s" % (PUB[1], PRIV_B)})
        self.assertEqual(rc, 1)
        self.assertIn("is a PUBLIC subnet", out)
        self.assertIn("VPC_FAILED", out)
        self.assertFalse(os.path.exists(os.path.join(self.aws, ".rendered", "vpc.env")))

    def test_one_zone_is_refused(self):
        rc, out = self.run_script("vpc-check.sh", env={"EXISTING_PRIVATE_SUBNET_IDS": PRIV_A})
        self.assertEqual(rc, 1)
        self.assertIn("cover 1 zone(s)", out)

    def test_two_subnets_in_one_zone_are_refused(self):
        self.state["ec2"]["Subnets"].append(subnet("subnet-extra", "us-east-1a", "10.59.200.0/24", "x"))
        self.state["ec2"]["RouteTables"][0]["Associations"].append({"SubnetId": "subnet-extra"})
        rc, out = self.run_script("vpc-check.sh", env={"EXISTING_PRIVATE_SUBNET_IDS": "%s,subnet-extra" % PRIV_A})
        self.assertEqual(rc, 1)
        self.assertIn("same zone", out)

    def test_few_free_ips_are_refused(self):
        self.state["ec2"]["Subnets"][0]["AvailableIpAddressCount"] = 40
        rc, out = self.run_script("vpc-check.sh")
        self.assertEqual(rc, 1)
        self.assertIn("40 free IPs", out)

    def test_dead_nat_is_refused(self):
        self.state["ec2"]["NatGateways"][0]["State"] = "failed"
        rc, out = self.run_script("vpc-check.sh")
        self.assertEqual(rc, 1)
        self.assertIn("NAT gateway nat-a1 is failed", out)

    def test_subnet_without_route_is_refused(self):
        self.state["ec2"]["RouteTables"][1]["Routes"] = self.state["ec2"]["RouteTables"][1]["Routes"][:2]
        rc, out = self.run_script("vpc-check.sh")
        self.assertEqual(rc, 1)
        self.assertIn("no active default route", out)

    def test_unknown_vpc_and_empty_subnets(self):
        rc, out = self.run_script("vpc-check.sh", env={"EXISTING_VPC_ID": "vpc-nope"})
        self.assertEqual(rc, 1)
        self.assertIn("cannot read vpc-nope", out)
        rc, out = self.run_script("vpc-check.sh", env={"EXISTING_PRIVATE_SUBNET_IDS": ""})
        self.assertEqual(rc, 1)
        self.assertIn("EXISTING_PRIVATE_SUBNET_IDS is empty", out)

    def test_new_vpc_mode_is_a_note(self):
        rc, out = self.run_script("vpc-check.sh", vpc=False)
        self.assertEqual(rc, 0)
        self.assertIn("VPC mode: new VPC", out)


class Render(Env):
    def test_render_needs_the_check_first(self):
        rc, out = self.run_script("render.sh", "aws/eks/cluster-existing-vpc.yaml.tmpl", "/tmp/x-out.yaml")
        self.assertEqual(rc, 1)
        self.assertIn("Run aws/vpc-check.sh first", out)

    def test_existing_vpc_cluster_file(self):
        import yaml
        self.assertEqual(self.run_script("vpc-check.sh")[0], 0)
        out_file = os.path.join(self.tmp, "cluster.yaml")
        rc, out = self.run_script("render.sh", os.path.join(self.aws, "eks/cluster-existing-vpc.yaml.tmpl"), out_file,
                                  env={"MY_IP": "203.0.113.7", "EXPIRES": "2026-12-12", "EKS_VERSION": "1.34"})
        self.assertEqual(rc, 0, out)
        with open(out_file) as f:
            doc = yaml.safe_load(f)
        self.assertEqual(doc["vpc"]["id"], VPC)
        self.assertEqual(doc["vpc"]["subnets"], {"private": {"us-east-1a": {"id": PRIV_A}, "us-east-1b": {"id": PRIV_B}}})
        self.assertNotIn("public", doc["vpc"]["subnets"])
        self.assertEqual(doc["vpc"]["publicAccessCIDRs"], ["203.0.113.7/32"])
        self.assertTrue(doc["vpc"]["clusterEndpoints"]["privateAccess"])
        self.assertNotIn("nat", doc["vpc"])
        for ng in doc["managedNodeGroups"]:
            self.assertIs(ng["privateNetworking"], True)
            self.assertEqual(ng["availabilityZones"], ["us-east-1a"])
        self.assertEqual(doc["autoModeConfig"], {"enabled": False})
        self.assertIn("metrics-server", [a["name"] for a in doc["addons"]])


class Probe(Env):
    def test_existing_mode_marks_vpc_actions_not_needed(self):
        rc, out = self.run_script("01b-scp-probe.sh")
        self.assertEqual(rc, 0, out)
        self.assertIn("Mode:      existing VPC %s" % VPC, out)
        self.assertIn("NOT NEEDED in existing-VPC mode", out)
        self.assertIn("R ec2 that existing-VPC mode STILL needs", out)
        self.assertIn("CreateSecurityGroup", out)
        self.assertIn("kubernetes.io/role/internal-elb", out)
        self.assertIn("aws-load-balancer-subnets", out)
        self.assertIn("ALLOWED   ec2:CreateSecurityGroup", out)
        self.assertIn("ec2:CreateTags", out)

    def test_new_vpc_mode_requires_vpc_actions(self):
        rc, out = self.run_script("01b-scp-probe.sh", vpc=False)
        self.assertIn("Mode:      new VPC", out)
        self.assertIn("   R ec2: CreateVpc", out)
        self.assertNotIn("NOT NEEDED", out)
        self.assertNotIn("Tags on the shared subnet", out)

    def test_scp_and_identity_and_unknown_are_told_apart(self):
        self.state["dryrun_ops"] = {"create-vpc": "scp", "create-internet-gateway": "scp", "create-subnet": "identity", "create-route-table": "other"}
        rc, out = self.run_script("01b-scp-probe.sh", vpc=False)
        self.assertRegex(out, r"DENIED +ec2:CreateVpc[^\n]*\n +by an SCP \(explicit deny\)")
        self.assertRegex(out, r"DENIED +ec2:CreateInternetGateway[^\n]*\n +by an SCP")
        self.assertRegex(out, r"DENIED +ec2:CreateSubnet[^\n]*\n[^\n]*\n +The text does not say SCP")
        self.assertRegex(out, r"UNKNOWN +ec2:CreateRouteTable")
        self.assertIn("ALLOWED   ec2:CreateSecurityGroup", out)
        self.assertNotIn("Encoded authorization failure message", out)

    def test_probe_only_uses_dry_run_and_no_probe_skips_it(self):
        self.run_script("01b-scp-probe.sh")
        probes = [c for c in self.state["log"] if c.startswith("aws ec2 ")]
        self.assertGreaterEqual(len(probes), 7)
        for c in probes:
            self.assertIn("--dry-run", c)
        self.state["log"] = []
        rc, out = self.run_script("01b-scp-probe.sh", "--no-probe")
        self.assertNotIn("PROBE (EC2 DryRun", out)
        self.assertEqual([c for c in self.state["log"] if c.startswith("aws ec2 ")], [])


class ClusterFailure(Env):
    def create(self, *args, **kw):
        return self.run_script("03-create-cluster.sh", *args, **kw)

    def test_full_denial_names_the_action_and_nothing_is_deleted(self):
        rc, out = self.create("--yes", vpc=False)
        self.assertEqual(rc, 1)
        self.assertEqual(self.state["eksctl_created"], 1)
        self.state["stacks"]["eksctl-aligntune-cluster"] = failed_stack(FULL_DENY)
        rc, out = self.create("--yes", vpc=False)
        self.assertIn("An earlier attempt left failed stack(s): eksctl-aligntune-cluster", out)
        self.assertIn("An organization SCP denies ec2:CreateVpc", out)
        self.assertIn("existing-VPC mode", out)
        self.assertNotIn("eksctl-aligntune-cluster", self.state["stacks"])

    def test_after_a_failed_create_the_failed_stack_is_explained(self):
        rc, out = self.create("--yes")
        self.assertEqual(rc, 1)
        self.assertIn("VPC_OK", out)
        self.assertIn("CLUSTER_FAILED", out)
        self.assertIn("vpc=%s" % VPC, out)
        self.assertIn("aws cloudformation delete-stack --stack-name eksctl-aligntune-cluster", out)
        cfg = self.state["eksctl_config"]
        self.assertIn(PRIV_A, cfg)
        self.assertNotIn("__", cfg)

    def test_a_cut_message_says_so_and_points_to_the_probe(self):
        self.state["stacks"]["eksctl-aligntune-cluster"] = failed_stack(CUT_DENY, protected=False)
        rc, out = self.create("--yes")
        self.assertIn("the message was cut", out)
        self.assertIn("aws/01b-scp-probe.sh", out)

    def test_truncated_text_with_encoded_message_is_decoded(self):
        reason = "You are not authorized to perform this operation. Encoded authorization failure message: ENC999"
        self.state["stacks"]["eksctl-aligntune-cluster"] = failed_stack(reason)
        self.state["decoded"] = '{"allowed":false,"context":{"action":"ec2:CreateInternetGateway"}}'
        self.state["update_tp"] = "allow"
        rc, out = self.create("--yes")
        self.assertIn("Decoded the authorization message", out)
        self.assertIn("not allowed to do ec2:CreateInternetGateway", out)

    def test_question_is_asked_without_yes_and_no_cancels(self):
        self.state["stacks"]["eksctl-aligntune-cluster"] = failed_stack(CUT_DENY)
        rc, out = self.create(stdin="no\n")
        self.assertEqual(rc, 1)
        self.assertIn("cancelled", out)
        self.assertIn("eksctl-aligntune-cluster", self.state["stacks"])
        self.assertEqual(self.calls("delete-stack"), [])
        self.assertEqual(self.state.get("eksctl_created", 0), 0)

    def test_eksctl_stacks_are_made_without_termination_protection(self):
        rc, out = self.create("--yes")
        create = self.calls("eksctl create cluster")
        self.assertEqual(len(create), 1)
        self.assertTrue(create[0].endswith("--cfn-disable-termination-protection"), create)
        with open(os.path.join(self.aws, "03-create-cluster.sh")) as f:
            script = f.read()
        self.assertIn('eksctl create iamserviceaccount -f "$HERE/.rendered/irsa.yaml" --approve $TP_FLAG', script)

    def test_keep_termination_protection_leaves_the_eksctl_default(self):
        rc, out = self.create("--yes", env={"KEEP_TERMINATION_PROTECTION": "yes"})
        create = self.calls("eksctl create cluster")
        self.assertEqual(len(create), 1)
        self.assertNotIn("termination", create[0])

    def test_the_question_comes_after_the_vpc_check(self):
        rc, out = self.create(env={"EXISTING_PRIVATE_SUBNET_IDS": "%s,%s" % (PUB[1], PRIV_B)}, stdin="yes\n")
        self.assertEqual(rc, 1)
        self.assertIn("is a PUBLIC subnet", out)
        self.assertNotIn("Type yes", out)
        self.assertEqual(self.state.get("eksctl_created", 0), 0)

    def test_node_group_stacks_go_before_the_cluster_stack(self):
        for n in ("eksctl-aligntune-cluster", "eksctl-aligntune-nodegroup-cpu", "eksctl-aligntune-addon-iamserviceaccount-x"):
            self.state["stacks"][n] = failed_stack(CUT_DENY, name=n)
        rc, out = self.create("--yes")
        order = [c.split("--stack-name ")[1] for c in self.calls("cloudformation delete-stack")]
        self.assertEqual(order[-1], "eksctl-aligntune-cluster")
        self.assertEqual(len(order), 3)

    def test_a_stack_of_somebody_else_is_never_listed_or_touched(self):
        self.state["stacks"]["eksctl-othercluster-cluster"] = failed_stack(CUT_DENY, protected=True, name="eksctl-othercluster-cluster")
        self.create("--yes")
        self.assertIn("eksctl-othercluster-cluster", self.state["stacks"])
        self.assertEqual([c for c in self.calls("delete-stack") if "othercluster" in c], [])
        self.assertEqual(self.calls("update-termination-protection"), [])


class TerminationProtection(Env):
    def create(self, *args, **kw):
        return self.run_script("03-create-cluster.sh", *args, **kw)

    def test_not_protected_is_deleted_with_no_extra_call(self):
        self.state["stacks"]["eksctl-aligntune-cluster"] = failed_stack(FULL_DENY)
        rc, out = self.create("--yes")
        self.assertNotIn("eksctl-aligntune-cluster", self.state["stacks"])
        self.assertEqual(self.calls("update-termination-protection"), [])

    def test_protected_and_allowed_is_switched_off_then_deleted(self):
        self.state["stacks"]["eksctl-aligntune-cluster"] = failed_stack(FULL_DENY, protected=True)
        rc, out = self.create("--yes")
        self.assertIn("has TerminationProtection ON", out)
        self.assertIn("eksctl 0.232.0 turns it on by default", out)
        self.assertIn("I cannot tell which one did it", out)
        self.assertIn("Facts about the stack", out)
        self.assertIn("TerminationProtection is off for eksctl-aligntune-cluster", out)
        self.assertIn("Deleted eksctl-aligntune-cluster", out)
        log = self.state["log"]
        up = next(i for i, c in enumerate(log) if "update-termination-protection --stack-name eksctl-aligntune-cluster --no-enable-termination-protection" in c)
        dl = next(i for i, c in enumerate(log) if "delete-stack --stack-name eksctl-aligntune-cluster" in c)
        self.assertLess(up, dl)
        self.assertEqual(self.state["eksctl_created"], 1)

    def test_protected_without_yes_asks_a_separate_question(self):
        self.state["stacks"]["eksctl-aligntune-cluster"] = failed_stack(FULL_DENY, protected=True)
        rc, out = self.create(stdin="yes\nno\n")
        self.assertIn("Turn TerminationProtection off for eksctl-aligntune-cluster", out)
        self.assertEqual(rc, 1)
        self.assertEqual(self.calls("update-termination-protection"), [])
        self.assertIn("eksctl-aligntune-cluster", self.state["stacks"])

    def test_protected_and_denied_prints_the_denied_line_and_the_ask_only(self):
        self.state["stacks"]["eksctl-aligntune-cluster"] = failed_stack(FULL_DENY, protected=True)
        self.state["update_tp"] = "deny"
        rc, out = self.create("--yes")
        self.assertEqual(rc, 1)
        self.assertIn("not authorized to perform: cloudformation:UpdateTerminationProtection", out)
        self.assertIn("Ask the admin", out)
        self.assertIn("cloudformation:UpdateTerminationProtection", out.split("Ask the admin")[1])
        self.assertIn("aligntune* and eksctl-aligntune-*", out)
        self.assertIn("STOP: could not delete eksctl-aligntune-cluster", out)
        self.assertNotIn("Facts about the stack", out)
        tail = out.split("has TerminationProtection ON")[1]
        self.assertEqual([l for l in tail.splitlines() if l.startswith(("An error occurred", "Ask the admin"))].__len__(), 2)
        self.assertEqual(self.calls("cloudformation delete-stack"), [])
        self.assertEqual(self.state.get("eksctl_created", 0), 0)
        self.assertIn("eksctl-aligntune-cluster", self.state["stacks"])

    def test_a_stack_that_is_not_ours_is_not_unprotected(self):
        self.state["stacks"]["somebody-else"] = {"status": "ROLLBACK_COMPLETE", "protected": True}
        self.save()
        script = 'cd "%s"; . aws/env.sh; . aws/stack-lib.sh; ASSUME_YES=1; delete_our_stack somebody-else' % self.root
        env = dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"], STUB_STATE=self.state_path)
        r = subprocess.run(["bash", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, env=env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("it is not an aligntune stack", r.stdout)
        log = self.read_state()["log"]
        self.assertEqual([c for c in log if "termination" in c or "delete-stack" in c], [])

    def test_ours_by_name(self):
        script = 'cd "%s"; . aws/env.sh; . aws/stack-lib.sh; for n in aligntune aligntune-guard aligntune-storage eksctl-aligntune-cluster eksctl-aligntune-nodegroup-gpu eksctl-other-cluster aligntuneX-y my-aligntune; do is_our_stack $n && echo "ours $n" || echo "not $n"; done' % self.root
        self.save()
        env = dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"], STUB_STATE=self.state_path)
        out = subprocess.run(["bash", "-c", script], stdout=subprocess.PIPE, universal_newlines=True, env=env).stdout.split("\n")
        self.assertEqual(out[:8], ["ours aligntune", "ours aligntune-guard", "ours aligntune-storage", "ours eksctl-aligntune-cluster",
                                   "ours eksctl-aligntune-nodegroup-gpu", "not eksctl-other-cluster", "not aligntuneX-y", "not my-aligntune"])

    def test_deploy_stack_handles_a_protected_failed_stack(self):
        self.state["stacks"]["aligntune-storage"] = failed_stack("boom", protected=True, name="aligntune-storage")
        self.save()
        script = 'cd "%s"; . aws/env.sh; . aws/stack-lib.sh; ASSUME_YES=1; deploy_stack aligntune-storage --template-file x' % self.root
        env = dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"], STUB_STATE=self.state_path)
        r = subprocess.run(["bash", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, env=env)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("TerminationProtection is off for aligntune-storage", r.stdout)
        self.assertIn("Our templates and scripts do not set it", r.stdout)
        st = self.read_state()
        self.assertEqual(st["stacks"]["aligntune-storage"]["status"], "CREATE_COMPLETE")

    def test_teardown_handles_protected_stack_and_denial(self):
        self.state["stacks"]["eksctl-aligntune-cluster"] = {"status": "CREATE_COMPLETE", "protected": True}
        self.state["update_tp"] = "deny"
        rc, out = self.run_script("teardown.sh", "--yes", env={"SKIP_BACKUP": "1"})
        self.assertEqual(rc, 1)
        self.assertIn("not authorized to perform: cloudformation:UpdateTerminationProtection", out)
        self.assertIn("Ask the admin", out)
        self.assertEqual([c for c in self.state["log"] if c.startswith("eksctl delete")], [])
        self.state["update_tp"] = "allow"
        rc, out = self.run_script("teardown.sh", "--yes", env={"SKIP_BACKUP": "1"})
        self.assertIn("TerminationProtection is off for eksctl-aligntune-cluster", out)
        self.assertEqual(len([c for c in self.state["log"] if c.startswith("eksctl delete cluster")]), 1)


if __name__ == "__main__":
    unittest.main()
