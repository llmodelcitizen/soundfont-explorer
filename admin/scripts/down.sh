#!/usr/bin/env bash
# Verify journal uploads before termination (admin/README.md). The uploader gets a
# final flush during normal shutdown, but cannot recover from a network outage then.
#
#   admin/scripts/down.sh
set -euo pipefail
cd "$(dirname "$0")/../.."

# Terraform uses the admin launch template name as the instance project tag.
LT=$(python3 -c 'import json; print(json.load(open("infra/live/outputs.json"))["admin"]["value"]["launch_template"])')
[[ "$LT" =~ ^[a-z][a-z0-9-]*-admin$ ]] || { echo "invalid admin project tag" >&2; exit 1; }

IDS=$(aws ec2 describe-instances \
  --filters "Name=tag:project,Values=$LT" "Name=instance-state-name,Values=pending,running,stopping,stopped" \
  --query 'Reservations[].Instances[].InstanceId' --output text)
if [[ -z "$IDS" ]]; then
  echo "nothing to terminate"
  exit 0
fi
# shellcheck disable=SC2086
aws ec2 terminate-instances --instance-ids $IDS --query 'TerminatingInstances[].[InstanceId,CurrentState.Name]' --output text
# shellcheck disable=SC2086
aws ec2 wait instance-terminated --instance-ids $IDS
echo "terminated: $IDS"
