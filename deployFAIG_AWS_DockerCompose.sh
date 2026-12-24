#!/bin/bash
#===============================================================================
# SCRIPT NAME:    deployFAIG_AWS_DockerCompose.sh
# DESCRIPTION:    Deploy FortiAIGate, Open WebUI and filesystem MCP on EC2
# VERSION:        0.1
#===============================================================================
root=$(cd "$(dirname "$0")" && pwd) || exit 1
source "$root/functions" || exit 1
assets="$root/config/aws-compose"

# ----------------------------------------------------------------------------------------
# Validate local configuration before requesting any billable GPU capacity.
# ----------------------------------------------------------------------------------------
configure_compose() {
  domain=${ROUTE53_DOMAIN%.}
  instance_type=g6e.4xlarge
  [[ $domain =~ ^[a-z0-9][a-z0-9.-]+[a-z0-9]$ ]] || fail "Invalid ROUTE53_DOMAIN"
  # Teardown uses the saved placement and hosted zone instead of the release settings.
  [[ ${mode:-} != destroy ]] || return 0

  build=$FAIG_BUILD
  bucket=${S3_BUCKET_NAME%/}
  key=${FAIG_SSH_KEY:-$HOME/.ssh/id_ed25519}
  regions=$(gpuSearchRegions)
  [[ $bucket =~ ^[a-z0-9][a-z0-9.-]+$ ]] || fail "Invalid S3_BUCKET_NAME"
  [[ $S3_REGION =~ ^[a-z0-9-]+$ && $build =~ ^build[0-9]+$ ]] || fail "Invalid S3 region or build"
  messageTitle "AWS Docker Compose Settings"
  echo " ▪ Instance ...........: $instance_type (Ubuntu 22.04, 128 GiB, 1 x L40S)"
  echo " ▪ Search regions .....: $regions"
  echo " ▪ Release ............: s3://$bucket/$build/"
  echo " ▪ Portal .............: https://admin.$domain"
  echo " ▪ Open WebUI .........: https://webui.$domain"
  echo " ▪ Filesystem MCP .....: https://mcp.$domain/mcp"
}

check_release() {
  local objects archive cli component name size
  messageTitle "Verify Private Release $build"
  archive="FAIG_deploy-docker-compose-cli-V8.0.3-$build-FORTINET.tar.gz"
  objects=$(aws s3api list-objects-v2 --profile "$AWS_PROFILE" --bucket "$bucket" --prefix "$build/" \
    --region "$S3_REGION" --query 'Contents[?Size > `0`].[Key,Size]' --output json)
  aws s3 cp --profile "$AWS_PROFILE" "s3://$bucket/$build/$archive" "$state/assistant.tar.gz" --region "$S3_REGION" --only-show-errors
  cli=$(tar -xzOf "$state/assistant.tar.gz" deploy-docker-compose.sh)
  grep -qx 'readonly TOOL_VERSION="0.7.2"' <<< "$cli" || fail "Expected Deployment Assistant 0.7.2"
  # Read the required image lists without sourcing code from the bucket.
  local components
  components=$(sed -nE 's/^readonly (CORE|GPU|DATABASE)_COMPONENTS="([a-z0-9_ -]+)"$/\2/p' <<< "$cli")
  [[ $(wc -l <<< "$components") -eq 3 ]] || fail "Unexpected assistant image lists"
  # The assistant also adds mandatory images outside the profile lists (e.g. auth).
  components+=" $(sed -nE '/^required_components\(\) \{/,/^}/s/^ +components\+=" ([a-z0-9_ -]+)"$/\1/p' <<< "$cli")"
  for component in $components; do
    name="FAIG_${component}-V8.0.3-$build-FORTINET.tar"
    size=$(jq -er --arg path "$build/$name" '.[] | select(.[0] == $path) | .[1]' <<< "$objects") ||
      fail "Missing release image: $component"
    printf '%s %s\n' "$size" "$name"
  done > "$state/images.list"
  echo " ▪ Required S3 images and assistant version [verified]"
}

# Keep Compose placement and Terraform state independent of EKS deploy.stat.
tf() {
  runComposeTerraform "$state" "$@"
}

init_terraform() {
  state="$HOME/.faig/aws-compose/$AWS_ACCOUNT/$domain"
  mkdir -p "$state"
  cp "$assets/main.tf" "$assets/.terraform.lock.hcl" "$state/"
  messageTitle "Initialize and Validate Terraform"
  tf init -input=false -no-color
  tf validate -no-color
}

write_variables() {
  local region=$1 zone=$2 ami=$3
  jq -n --arg region "$region" --arg zone "$zone" --arg instance_type "$instance_type" \
    --arg account "$AWS_ACCOUNT" --arg ami "$ami" --arg domain "$domain" \
    --arg zone_id "$ROUTE53_HOSTED_ZONE_ID" --arg bucket "$bucket" --arg build "$build" \
    --arg public_key "$(cat "$key.pub")" --arg operator_cidr "$operator" \
    '$ARGS.named' > "$state/placement.tmp" || return 1
  mv "$state/placement.tmp" "$state/terraform.tfvars.json"
}

# Resolve the regional image before making a billable capacity request.
getComposeAMI() {
  local parameter=/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-22.04/latest/ami-id
  local result
  if result=$(aws ssm get-parameter --profile "$AWS_PROFILE" --region "$1" --name "$parameter" \
      --query Parameter.Value --output text 2>&1); then
    [[ $result =~ ^ami-[0-9a-f]+$ ]] || return 1
    echo "$result"
  elif [[ $result == *ParameterNotFound* ]]; then
    echo " ▪ Ubuntu GPU AMI unavailable in $1" >&2
  else
    echo "$result" >&2
    return 1
  fi
}

composeReservationTags() {
  echo "ResourceType=capacity-reservation,Tags=[{Key=Deployment,Value=$domain},{Key=FaigRequest,Value=$1}]"
}

# Reconcile a lost CLI response without creating anything, including during destroy.
recoverComposeReservation() {
  local vars="$state/terraform.tfvars.json" token region zone matches reservation_id
  [[ -f "$state/reservation.pending" ]] || return 0
  token=$(cat "$state/reservation.pending")
  [[ $token =~ ^[a-fA-F0-9-]{36}$ ]] || fail "Invalid pending reservation token"
  region=$(jq -er .region "$vars")
  zone=$(jq -er .zone "$vars")
  matches=$(aws ec2 describe-capacity-reservations --region "$region" --profile "$AWS_PROFILE" \
    --filters "Name=tag:FaigRequest,Values=$token" "Name=tag:Deployment,Values=$domain" \
      "Name=availability-zone,Values=$zone" "Name=instance-type,Values=$instance_type" \
      "Name=state,Values=active,pending" --query 'CapacityReservations[].CapacityReservationId' --output json)
  case $(jq -er 'select(type=="array") | length' <<< "$matches") in
    0) return 0 ;;
    1) reservation_id=$(jq -er '.[0]' <<< "$matches") ;;
    *) fail "Cannot identify a unique pending reservation in $zone" ;;
  esac
  [[ $reservation_id =~ ^cr-[0-9a-f]+$ ]] || fail "Invalid capacity reservation ID"
  echo " ▪ Existing Node Reservation found in AZ: $zone for Instance: $instance_type => Successful ($reservation_id)"
  showNodeReservation "$region" "$reservation_id"
  importComposeReservation
}

# Save the placement and EC2 idempotency token before requesting capacity.
prepareComposeRequest() {
  write_variables "$1" "$2" "$3" || return 1
  composeToken=$(uuidgen) || return 1
  composeTags=$(composeReservationTags "$composeToken") || return 1
  printf '%s\n' "$composeToken" > "$state/reservation.tmp" || return 1
  mv "$state/reservation.tmp" "$state/reservation.pending" || return 1
}

# A successful CLI reservation is imported before the normal Terraform plan.
# A failed import leaves the token in place so reruns cannot reserve a second GPU.
importComposeReservation() {
  echo " ▪ Importing reservation into Terraform ($reservation_id)"
  if ! tf import -input=false -no-color aws_ec2_capacity_reservation.gpu "$reservation_id"; then
    fail "Reservation $reservation_id may be billable. Rerun to resume the import."
  fi
  rm -f "$state/reservation.pending"
}

reserve_gpu() {
  local composeAMI composeToken composeTags reservation_id region zone result
  local pending="$state/reservation.pending" vars="$state/terraform.tfvars.json"
  if [[ -f "$pending" ]]; then
    recoverComposeReservation
    [[ -f "$pending" ]] || return 0
    composeToken=$(cat "$pending")
    composeTags=$(composeReservationTags "$composeToken")
    region=$(jq -er .region "$vars")
    zone=$(jq -er .zone "$vars")
    [[ $(jq -r .instance_type "$vars") == "$instance_type" ]] || fail "Pending reservation type changed"
    echo " ▪ Resuming capacity request in $zone using its saved EC2 token"
    if requestGPUReservation "$region" "$zone" "$instance_type" "$composeToken" "$composeTags"; then
      importComposeReservation
      return
    else
      result=$?
      [[ $result == 2 ]] || fail "Capacity request unresolved. Preserving $pending"
      rm -f "$pending"
    fi
  fi
  searchGPUReservation compose "$instance_type" || fail "GPU reservation failed. Rerun to resume."
  importComposeReservation
}

provision_host() {
  local vars="$state/terraform.tfvars.json" resources="" saved_id changes
  operator=${FAIG_OPERATOR_CIDR:-}
  if [[ -z $operator ]]; then
    operator=$(curl -4fsS --max-time 10 https://checkip.amazonaws.com)
    operator="$operator/32"
  fi
  [[ $operator =~ ^[0-9.]+/32$ ]] || fail "Set FAIG_OPERATOR_CIDR to your public IPv4 /32"
  [[ -r $key && -s $key.pub ]] || fail "Set FAIG_SSH_KEY to the private key with a matching .pub file"
  if [[ -f $state/terraform.tfstate ]]; then
    resources=$(tf state list)
  fi
  if ! grep -q '^aws_instance\.' <<< "$resources"; then
    verifyDemoCredentials || return 1
  fi
  if [[ -n $resources || -f $state/reservation.pending ]]; then
    [[ -s $vars ]] || fail "Missing placement for existing Terraform state"
    [[ $(jq -r .zone_id "$vars") == "$ROUTE53_HOSTED_ZONE_ID" ]] || fail "Hosted zone differs from saved placement"
    [[ $(jq -r .build "$vars") == "$build" ]] || fail "Use the vendor upgrade procedure for build changes"
  fi
  if [[ -n $resources ]]; then
    grep -qx 'aws_ec2_capacity_reservation.gpu' <<< "$resources" || fail "Missing GPU reservation in Terraform state"
    rm -f "$state/reservation.pending"
    echo " ▪ Reusing Terraform GPU placement in $(jq -r .zone "$vars")"
    saved_id=$(tf show -json | jq -er '.values.root_module.resources[] |
      select(.address=="aws_ec2_capacity_reservation.gpu") | .values.id')
    showNodeReservation "$(jq -r .region "$vars")" "$saved_id"
    write_variables "$(jq -r .region "$vars")" "$(jq -r .zone "$vars")" "$(jq -r .ami "$vars")"
  else
    reserve_gpu
  fi
  messageTitle "Provision Ubuntu GPU Host"
  tf plan -input=false -no-color -out=host.plan
  changes=$(tf show -json host.plan | jq -er '
    select(.errored != true and (.resource_changes | type == "array") and all(.resource_changes[];
    (.change.actions | index("delete") == null) and
    (.address != "aws_ec2_capacity_reservation.gpu" or (.change.actions | index("create") == null)))) |
    [.resource_changes[].change, .resource_drift[]?.change, .output_changes[]?] |
    any(.actions != ["no-op"]) | tostring') ||
    fail "Could not verify a non-destructive plan. Review with terraform -chdir=$state show host.plan"
  if [[ $changes == true ]]; then
    tf apply -input=false -no-color host.plan
    echo " ▪ GPU host provisioned successfully"
  else
    echo " ▪ Terraform infrastructure [verified, no changes]"
  fi
}

# ----------------------------------------------------------------------------------------
# Connect as the unprivileged Ubuntu operator. No credentials are copied to the VM.
# ----------------------------------------------------------------------------------------
connect_host() {
  local attempt
  ip=$(tf output -raw ip)
  operator=$(jq -r .operator_cidr "$state/terraform.tfvars.json")
  ssh_options=(-i "$key" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=8
    -o ServerAliveInterval=30 -o StrictHostKeyChecking=accept-new
    -o "UserKnownHostsFile=$state/known_hosts")
  for ((attempt=1; attempt<=60; attempt++)); do
    if remote true 2>"$state/ssh.log"; then
      runComposeStep cloud-init remote 'cloud-init status --wait && mkdir -p ~/faig'
      scp -q "${ssh_options[@]}" "$assets"/{host.sh,assistant.exp,compose.yaml,Caddyfile} "ubuntu@$ip:faig/" || return 1
      printf ' ▪ SSH from your Mac ..: ssh -i %q -o IdentitiesOnly=yes -o %q ubuntu@%s\n' \
        "$key" "UserKnownHostsFile=$state/known_hosts" "$ip"
      return 0
    fi
    sleep 5
  done
  cat "$state/ssh.log" >&2
  fail "SSH unavailable on $ip from $operator"
}

remote() {
  ssh "${ssh_options[@]}" "ubuntu@$ip" "$@"
}

install_stack() {
  local checksum
  checksum=$(shasum -a 256 "$state/assistant.tar.gz" | awk '{print $1}') || return 1
  [[ $checksum =~ ^[0-9a-f]{64}$ ]] || fail "Invalid Deployment Assistant checksum"
  echo " ▪ Verify Docker Compose and NVIDIA GPU Access"
  runComposeStep prepare remote bash faig/host.sh prepare
  messageTitle "Synchronize and Verify Private Release $build"
  echo " ▪ Syncing FAIG images and installation files from s3://$bucket/$build/"
  runComposeStep stage remote bash faig/host.sh stage "$bucket" "$S3_REGION" "$build" "$checksum" < "$state/images.list"
  messageTitle "Verify or Install FortiAIGate with GPU Inspection"
  runComposeStep install remote bash faig/host.sh install "$build" "$domain"
}

# Remove only records that still point to this host, before releasing its Elastic IP.
destroy_host() {
  local address zone resources
  if [[ -f "$state/reservation.pending" ]]; then
    resources=""
    if [[ -f $state/terraform.tfstate ]]; then
      resources=$(tf state list)
    fi
    if grep -qx 'aws_ec2_capacity_reservation.gpu' <<< "$resources"; then
      rm -f "$state/reservation.pending"
    else
      recoverComposeReservation
      [[ ! -f "$state/reservation.pending" ]] || fail "No active reservation visible for the pending request. Verify EC2 before clearing the pending token."
    fi
  fi
  address=$(tf output -json | jq -r '.ip.value // empty')
  tf plan -destroy -input=false -no-color -out=destroy.plan
  messageTitle "Destroy AWS Docker Compose Deployment ($domain)"
  echo " ▪ AWS account ........: $AWS_ACCOUNT"
  echo " ▪ Resources to delete (including any VM data):"
  tf show -json destroy.plan | jq -r '.resource_changes[]? |
    select(.change.actions | index("delete")) | "   - " + .address'
  if [[ -n "$address" ]]; then
    zone=$(jq -er '.zone_id' "$state/terraform.tfvars.json")
    updateRoute53Records "$zone" REMOVE "$address" "$state" "admin.$domain" "webui.$domain" "mcp.$domain" || return 1
  fi
  tf apply -input=false -no-color destroy.plan
}

start_endpoints() {
  local service
  messageTitle "Configure HTTPS, Open WebUI and Filesystem MCP"
  runComposeStep services remote bash faig/host.sh services "$domain" "$operator" "$mode" || return $?
  echo " ▪ FortiAIGate, Open WebUI and filesystem MCP [ready]"
  messageTitle "Update AWS Route 53 Application Records"
  runComposeStep "Route 53" updateRoute53Records "$ROUTE53_HOSTED_ZONE_ID" A "$ip" "$state" \
    "admin.$domain" "webui.$domain" "mcp.$domain" || return $?
  echo " ▪ Route 53 records for $ip [verified]"

  if remote test -f faig/.published; then
    echo " ▪ Portals already published"
  else
    [[ $? == 1 ]] || fail "Could not verify publication status on the VM"
    messageTitle "Initial Administrator Setup"
    for service in admin webui; do
      runComposeStep "$service setup HTTPS" curl -fsS --resolve "$service.$domain:443:$ip" \
        --retry 60 --retry-all-errors --retry-delay 5 --max-time 15 -o /dev/null "https://$service.$domain/" || return $?
    done
    configureFAIGAdmins || { echo "ERROR: Setup incomplete. Publication stopped." >&2; return 1; }
    messageTitle "Publish FortiAIGate and Open WebUI"
    runComposeStep publication remote bash faig/host.sh services "$domain" "$operator" publish || return $?
  fi

  # Probe the new VM even if the operator still has the previous CNAME cached.
  for service in admin webui; do
    runComposeStep "$service HTTPS" curl -fsS --resolve "$service.$domain:443:$ip" --retry 60 --retry-all-errors --retry-delay 5 --max-time 15 \
      -o /dev/null "https://$service.$domain/" || return $?
    echo " ▪ https://$service.$domain [verified]"
  done
  # Certificate issuance can complete independently for each hostname.
  runComposeStep "MCP access check" verifyComposeMCPAccess "$domain" "$ip" || return $?
  runComposeStep "MCP authentication" remote bash faig/host.sh check-mcp "$domain" || return $?
  echo " ▪ https://mcp.$domain/mcp [authentication required]"
  echo " ▪ MCP token on VM ....: /home/ubuntu/faig/mcp.token"
  echo " ▪ Terraform state ....: $state"
  echo " ▪ AWS server IP ......: $ip"
  echo " ▪ Both login pages are public. Open WebUI signup is disabled."
  if [[ ${payment_demo:-false} == true ]]; then
    deployPaymentDemo compose "$root" || return 1
  fi
  showFAIGInstallationSummary "admin.$domain" "webui.$domain" "$build"
}

# ----------------------------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------------------------
usage() {
  cat <<EOF
Usage: ${0##*/} OPTION

  --deploy               Provision or resume the EC2 deployment
  --deploy_payment_demo  Deploy EC2 and configure the payment demo
  --destroy              Delete the VM, its data and managed resources without confirmation
  --dry-run              Preview settings offline
EOF
}

main() {
  echo "deployFAIG_AWS_DockerCompose.sh - Deploy FortiAIGate on Amazon EC2"
  messageLine
  [[ $# -le 1 ]] || { usage >&2; return 2; }
  payment_demo=false
  case "${1:---help}" in
    -h|--help) usage; return 0 ;;
    --deploy) mode=deploy ;;
    --dry-run) mode=--dry-run ;;
    --deploy_payment_demo|--deploy_palyment_demo) mode=deploy; payment_demo=true ;;
    --destroy) mode=destroy ;;
    *) usage >&2; return 2 ;;
  esac
  set +x
  unset FAIG_DEMO_ADMIN FAIG_DEMO_PASSWORD
  if [[ $mode == destroy ]]; then
    checkLocalConfig destroy-compose || exit 1
  else
    checkLocalConfig compose "$payment_demo" || exit 1
  fi
  export -n FAIG_DEMO_PASSWORD
  if [[ $mode != destroy ]]; then
    verifyDemoCredentials settings || exit 1
  fi
  configure_compose
  [[ $mode != --dry-run ]] || exit 0
  if [[ $payment_demo == true ]]; then
    preparePaymentDemo "$root" || exit 1
  fi

  if ! command -v terraform >/dev/null; then
    PATH="$HOME/.faig/bin:$PATH"
  fi
  for tool in terraform aws jq ssh scp curl shasum uuidgen; do
    command -v "$tool" >/dev/null || fail "Missing utility: $tool"
  done
  export AWS_PROFILE
  verifyOrLoginSSO
  verifyAWScredentials
  [[ $AWS_ACCOUNT =~ ^[0-9]{12}$ ]] || fail "Could not verify AWS account"
  set -eo pipefail
  umask 077
  export AWS_PROFILE AWS_DEFAULT_OUTPUT=json AWS_PAGER=""
  init_terraform
  if [[ $mode == destroy ]]; then
    destroy_host
    exit 0
  fi
  check_release
  provision_host
  connect_host
  install_stack
  start_endpoints
}

# Parse the entire deployment sequence before starting long-running operations.
# Exit in the same command list so Bash never resumes reading a modified file.
main "$@"; exit $?
