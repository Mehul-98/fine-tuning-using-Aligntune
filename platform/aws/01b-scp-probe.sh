#!/usr/bin/env bash
# [AWS, untested] Two jobs. It changes and creates nothing.
#  1. PROBE: tests the EC2 calls that eksctl needs with DryRun (the call is checked by IAM and the SCPs, then stops: nothing is created).
#     DryRunOperation = allowed. UnauthorizedOperation = denied; the text says "service control policy" when an SCP did it.
#  2. LIST: prints every AWS action the runbook needs, grouped by step, for the account admin.
# iam simulate-principal-policy cannot see SCPs, so the DryRun call is the only real test. Calls that have no DryRun
# (CloudFormation, EKS, IAM, Lambda) are listed, not tested.
#   aws/01b-scp-probe.sh               probe and list
#   aws/01b-scp-probe.sh --no-probe    list only
# Mode: with EXISTING_VPC_ID set, the VPC-creation actions are not needed (O). Without it they are required (R).
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh" || exit 1
echo "Account:   $ACCOUNT_ID    Region: $AWS_REGION"
echo "Principal: $(aws sts get-caller-identity --query Arn --output text 2>/dev/null)"
if [ -n "$EXISTING_VPC_ID" ]; then
  echo "Mode:      existing VPC $EXISTING_VPC_ID (nothing in it is created, changed or tagged)"
else
  echo "Mode:      new VPC (eksctl creates its own VPC). Set EXISTING_VPC_ID to use the sandbox VPC instead."
fi

probe() { # probe <label> <ec2 action> <aws args...>
  local label="$1" action="$2" out line
  shift 2
  out="$("$@" --dry-run 2>&1)" && out="DryRunOperation"
  case "$out" in
    *DryRunOperation*) printf '  ALLOWED   %-26s %s\n' "$action" "$label" ;;
    *UnauthorizedOperation*|*"not authorized"*|*AccessDenied*)
      line="$(printf '%s' "$out" | tr '\n' ' ' | sed 's/Encoded authorization failure message:.*//')"
      line="$(printf '%s' "$line" | grep -o 'is not authorized to perform: .*' | cut -c1-230)"
      [ -n "$line" ] || line="$(printf '%s' "$out" | tr '\n' ' ' | cut -c1-230)"
      if printf '%s' "$out" | grep -qi "service control policy"; then
        printf '  DENIED    %-26s %s\n            by an SCP (explicit deny). %s\n' "$action" "$label" "$line"
      else
        printf '  DENIED    %-26s %s\n            %s\n            The text does not say SCP. It can be your role, a permissions boundary or an SCP.\n' "$action" "$label" "$line"
      fi
      ;;
    *) printf '  UNKNOWN   %-26s %s\n            %s\n' "$action" "$label" "$(printf '%s' "$out" | tr '\n' ' ' | cut -c1-200)" ;;
  esac
}

if [ "${1:-}" != "--no-probe" ]; then
  vpc="${EXISTING_VPC_ID:-vpc-00000000000000000}"
  first_subnet="${EXISTING_PRIVATE_SUBNET_IDS%%,*}"
  echo
  echo "PROBE (EC2 DryRun, nothing is created; every call below is only a permission check)"
  echo "  Needed in both modes:"
  probe "security group for the cluster"        ec2:CreateSecurityGroup aws ec2 create-security-group --group-name aligntune-probe --description probe --vpc-id "$vpc"
  probe "launch template for the node groups"   ec2:CreateLaunchTemplate aws ec2 create-launch-template --launch-template-name aligntune-probe --launch-template-data '{"InstanceType":"t3.large"}'
  if [ -n "$EXISTING_VPC_ID" ]; then
    echo "  Not needed in existing-VPC mode (shown only to tell you what the SCP does):"
  else
    echo "  Needed in new-VPC mode (the eksctl stack failed on the first two when an SCP denies them):"
  fi
  probe "the VPC itself"             ec2:CreateVpc             aws ec2 create-vpc --cidr-block 10.254.0.0/16
  probe "internet gateway"           ec2:CreateInternetGateway aws ec2 create-internet-gateway
  probe "subnet"                     ec2:CreateSubnet          aws ec2 create-subnet --vpc-id "$vpc" --cidr-block 10.254.1.0/24
  probe "route table"                ec2:CreateRouteTable      aws ec2 create-route-table --vpc-id "$vpc"
  if [ -n "$first_subnet" ]; then
    echo "  Tags on the shared subnet (we plan NOT to do this; DryRun writes nothing):"
    probe "tag the shared subnet" ec2:CreateTags aws ec2 create-tags --resources "$first_subnet" --tags Key=aligntune-probe,Value=1
  fi
  echo "  Not probed (no DryRun exists): ec2:RunInstances needs an AMI, and CloudFormation, EKS, IAM, Lambda have no DryRun."
  echo "  A denied action here is a fact to give the admin. Do not work around it."
fi
cat <<'LIST'

Actions to allow-list. R = required, O = optional (the fallback is in the runbook, Day 6 section 11, "SCP denials").
Do not ask for "*". These are the exact actions. Resource scope: us-east-1, names starting with aligntune.

1. aws/01-deploy-storage.sh  (CloudFormation stack aligntune-storage)
   R cloudformation:CreateStack DescribeStacks DescribeStackEvents DescribeStackResources GetTemplateSummary
     CreateChangeSet DescribeChangeSet ExecuteChangeSet DeleteStack DeleteChangeSet ListStacks
   R s3:CreateBucket PutBucketOwnershipControls PutEncryptionConfiguration GetEncryptionConfiguration
     GetBucketOwnershipControls DeleteBucket
   O s3:PutLifecycleConfiguration GetLifecycleConfiguration          (BUCKET_LIFECYCLE=no skips it)
   O s3:PutBucketPolicy GetBucketPolicy DeleteBucketPolicy           (BUCKET_POLICY=yes adds it; off by default)
   N s3:PutBucketPublicAccessBlock is NOT used. This org's SCP denies it, so the template does not call it.
   R ecr:CreateRepository DescribeRepositories DeleteRepository PutImageScanningConfiguration
     PutLifecyclePolicy GetLifecyclePolicy TagResource ListTagsForResource

2. aws/02-deploy-guard.sh  (CloudFormation stack aligntune-guard)
   R cloudformation: same list as above
   O budgets:CreateBudget ModifyBudget DescribeBudget ViewBudget DeleteBudget   (the Budget and its e-mail alerts; GUARD_BUDGET=no skips it)
   O sns:CreateTopic Subscribe SetTopicAttributes GetTopicAttributes DeleteTopic TagResource
   O cloudwatch:PutMetricAlarm DescribeAlarms DeleteAlarms             (GUARD_ALARMS=no skips the 3 alarms)
   O iam:CreateRole PutRolePolicy AttachRolePolicy GetRole PassRole DeleteRole DeleteRolePolicy DetachRolePolicy
   O lambda:CreateFunction GetFunction UpdateFunctionCode AddPermission RemovePermission DeleteFunction
     KNOWN DENIED on this account (SCP p-cjfrhuux: lambda:CreateFunction). GUARD_REAPER=no is the documented path.
     Optional ask: lambda:CreateFunction and iam:PassRole for the one reaper role. The request text is in Day 6 section 11.
   O events:PutRule PutTargets DescribeRule RemoveTargets DeleteRule
   O logs:CreateLogGroup PutRetentionPolicy DeleteLogGroup DescribeLogGroups
     (the O items in this group form the reaper: GUARD_REAPER=no skips all of them; then nothing stops a forgotten node)
   R s3:PutObject GetObject on the bucket (the reaper zip), unless GUARD_REAPER=no
LIST

cat <<'LIST'
3. aws/03-create-cluster.sh  (eksctl, in us-east-1)
   R cloudformation: same list as above, for stacks named eksctl-aligntune-*
   O cloudformation:UpdateTerminationProtection   (only if a failed stack has TerminationProtection on; Day 6 section 6.5)
   R eks:CreateCluster DescribeCluster DeleteCluster UpdateClusterConfig CreateNodegroup DescribeNodegroup
     UpdateNodegroupConfig DeleteNodegroup CreateAddon DescribeAddon DescribeAddonVersions ListNodegroups ListClusters
     TagResource AssociateEncryptionConfig DescribeCluster DescribeClusterVersions
LIST
if [ -n "$EXISTING_VPC_ID" ]; then
  cat <<'LIST'
   O ec2:CreateVpc CreateSubnet CreateRouteTable CreateRoute CreateInternetGateway AttachInternetGateway
     AssociateRouteTable ModifyVpcAttribute ModifySubnetAttribute AllocateAddress CreateNatGateway
     NOT NEEDED in existing-VPC mode: eksctl uses the VPC and subnets you name and creates none of these.
   R ec2 that existing-VPC mode STILL needs:
     CreateSecurityGroup AuthorizeSecurityGroupIngress AuthorizeSecurityGroupEgress RevokeSecurityGroupEgress
     CreateLaunchTemplate CreateLaunchTemplateVersion RunInstances CreateTags (on our own instances, volumes, SGs and templates)
     Describe* (Vpcs Subnets RouteTables NatGateways InternetGateways SecurityGroups Instances Volumes Images) and the
     matching DeleteSecurityGroup, DeleteLaunchTemplate, TerminateInstances for our own resources
   N No subnet tags. eksctl does not tag existing subnets, and we do not ask for ec2:CreateTags on the shared subnets.
     What this breaks: a Kubernetes Service of type LoadBalancer cannot find its subnets by the tag
     kubernetes.io/role/internal-elb. The runbook uses kubectl port-forward, so nothing breaks. Workaround if you need a
     load balancer: put the annotation service.beta.kubernetes.io/aws-load-balancer-subnets on the Service, or ask the
     admin to tag the two private subnets.
LIST
else
  cat <<'LIST'
   R ec2: CreateVpc CreateSubnet CreateRouteTable CreateRoute CreateInternetGateway AttachInternetGateway
     AssociateRouteTable CreateSecurityGroup AuthorizeSecurityGroupIngress AuthorizeSecurityGroupEgress
     CreateLaunchTemplate CreateLaunchTemplateVersion RunInstances CreateTags ModifyVpcAttribute ModifySubnetAttribute
     Describe* and the matching Delete* and Detach* actions
     If an SCP denies the VPC actions, use existing-VPC mode instead (set EXISTING_VPC_ID; Day 6 section 6).
LIST
fi
cat <<'LIST'
   R autoscaling:CreateAutoScalingGroup UpdateAutoScalingGroup DeleteAutoScalingGroup Describe*
   R ssm:GetParameter   (eksctl reads the AMI id)
   R iam:CreateRole PassRole AttachRolePolicy PutRolePolicy GetRole TagRole DeleteRole DetachRolePolicy
     CreateInstanceProfile AddRoleToInstanceProfile DeleteInstanceProfile RemoveRoleFromInstanceProfile
     CreateServiceLinkedRole
   R iam:CreateOpenIDConnectProvider GetOpenIDConnectProvider TagOpenIDConnectProvider DeleteOpenIDConnectProvider
     (the IRSA roles for S3 access need the OIDC provider; fallback: EKS Pod Identity, see the runbook)
   R ec2:RunInstances only for on-demand g5.2xlarge and t3.large. NO spot: ec2:RequestSpotInstances stays denied.

LIST

cat <<'LIST'
4. Every day (scripts and the reaper)
   R sts:GetCallerIdentity, service-quotas:GetServiceQuota GetAWSDefaultServiceQuota ListServiceQuotas
   R s3:GetObject PutObject ListBucket DeleteObject on aligntune-<account>-us-east-1 (run data, pods via IRSA)
   R ecr:GetAuthorizationToken BatchCheckLayerAvailability InitiateLayerUpload UploadLayerPart CompleteLayerUpload
     PutImage BatchGetImage GetDownloadUrlForLayer DescribeImages
   O ce:GetCostAndUsage         (aws/status.sh month-to-date cost; the Billing console works instead)
   O s3:GetAccountPublicAccessBlock via s3control:GetPublicAccessBlock   (preflight reads the account-level block)
   O eks:UpdateNodegroupConfig, ec2:TerminateInstances (tag project=aligntune), sns:Publish    (the reaper's own role)
   O ec2:DescribeVolumes DescribeAddresses DescribeNatGateways, elasticloadbalancing:DescribeLoadBalancers DescribeTags
     (read-only: the reaper, aws/reaper-local.sh and aws/status.sh list billables and show whose they are)
LIST
