#!/bin/bash
# Exercise the shared GPU search without contacting AWS or running Terraform.
set -eo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
source "$root/functions"
state=$(mktemp -d)
trap 'rm -rf "$state"' EXIT
sed -n '/^write_variables() {/,/^provision_host() {/p' "$root/deployFAIG_AWS_DockerCompose.sh" | sed '$d' > "$state/helpers"
source "$state/helpers"

AWS_PROFILE=demo AWS_ACCOUNT=123456789012 ROUTE53_HOSTED_ZONE_ID=ZTEST
domain=demo.example.org key="$state/key" build=build0082 bucket=demo operator=192.0.2.1/32
instance_type=g6e.4xlarge FAIG_GPU_REGIONS=eu-north-1
echo test > "$key.pub"

tf() {
  [[ "$*" == "import -input=false -no-color aws_ec2_capacity_reservation.gpu cr-abc" ]] || return 1
  echo import >> "$state/calls"
  [[ $testcase != import_error ]]
}

aws() {
  [[ "$*" == *"--profile demo"* ]] || return 1
  case "$1 $2" in
    'account get-region-opt-status') echo ENABLED_BY_DEFAULT ;;
    'ec2 describe-instance-type-offerings') echo 'eu-north-1b eu-north-1c' ;;
    'ssm get-parameter') echo ami-123 ;;
    'ec2 create-capacity-reservation')
      echo "$*" >> "$state/calls"
      [[ $AWS_MAX_ATTEMPTS == 1 && "$*" == *"--cli-read-timeout 60"* ]] || return 1
      if [[ $testcase == timeout ]]; then echo "Read timeout" >&2; return 1; fi
      if [[ $testcase == fallback && "$*" == *"--availability-zone eu-north-1b"* ]]; then
        echo 'An error occurred (InsufficientInstanceCapacity) when calling CreateCapacityReservation' >&2
        return 1
      fi
      echo cr-abc ;;
    'ec2 describe-capacity-reservations')
      case "$*" in
        *"--output table"*) echo 'DescribeCapacityReservations | cr-abc | active' ;;
        *"tag:FaigRequest"*) if [[ $testcase == recovered ]]; then echo '["cr-abc"]'; else echo '[]'; fi ;;
        *) echo '{"CapacityReservations":[]}' ;;
      esac ;;
    *) return 1 ;;
  esac
}

testcase=fallback
reserve_gpu > "$state/log"
cat "$state/log"
grep -q 'eu-north-1c for Instance: g6e.4xlarge => Successful (cr-abc)' "$state/log"
grep -q DescribeCapacityReservations "$state/log"
[[ $(grep -c 'create-capacity-reservation' "$state/calls") == 2 ]]
[[ $(jq -r .zone "$state/terraform.tfvars.json") == eu-north-1c ]]
[[ ! -e "$state/reservation.pending" ]]

: > "$state/calls"
testcase=timeout
if (reserve_gpu) > /dev/null 2>&1; then exit 1; fi
[[ $(wc -l < "$state/calls") == 1 && -s "$state/reservation.pending" ]]
token=$(cat "$state/reservation.pending")
testcase=import_error
if (reserve_gpu) >/dev/null 2>&1; then exit 1; fi
[[ $(grep -c -- "--client-token $token" "$state/calls") == 2 ]]
testcase=recovered
reserve_gpu
[[ $(grep -c 'create-capacity-reservation' "$state/calls") == 2 && ! -e "$state/reservation.pending" ]]
testcase=eks
searchGPUReservation eks g6e.2xlarge g6e.4xlarge
[[ $INSTANCE_TYPE == g6e.2xlarge && $EKS_AZ == eu-north-1b && $reservation_id == cr-abc ]]
echo "Verified zone fallback, timeout, token reuse, interrupted import recovery and EKS selection"
