#!/usr/bin/env bash
# [AWS, untested] Creates the S3 bucket and the ECR repository. Cost: $0 until data is stored.
# Options: --yes  delete a failed earlier stack without asking
# Environment: BUCKET_POLICY=yes (add the TLS-only bucket policy), BUCKET_LIFECYCLE=no (skip the lifecycle rules)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
. "$HERE/stack-lib.sh"
export ASSUME_YES=0
for a in "$@"; do [ "$a" = --yes ] && ASSUME_YES=1; done

deploy_stack aligntune-storage \
  --template-file "$HERE/cfn/storage.cfn.yaml" \
  --parameter-overrides \
      TlsOnlyBucketPolicy="$([ "${BUCKET_POLICY:-no}" = yes ] && echo true || echo false)" \
      LifecycleRules="$([ "${BUCKET_LIFECYCLE:-yes}" = no ] && echo false || echo true)" \
  --tags project=aligntune owner=mehul \
  --no-fail-on-empty-changeset || exit 1
aws cloudformation describe-stacks --stack-name aligntune-storage \
  --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output text
echo "STORAGE_OK bucket=$BUCKET"
