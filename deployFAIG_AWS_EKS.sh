#!/bin/bash
#===============================================================================
# SCRIPT NAME:    deployFAIG_AWS_EKS.sh
# DESCRIPTION:    Deploy or destroy FortiAIGate on Amazon EKS
# AUTHOR:         Sacha Dubois, Fortinet
# CREATED:        2026-03-11
# VERSION:        0.1
#===============================================================================
# CHANGE LOG:
# 2026-03-11 sdubois Initial version
# 2026-10-20 sdubois Added MCP Fileserver Deployment
#===============================================================================

root=$(cd "$(dirname "$0")" && pwd) || exit 1
cd "$root" || exit 1
source "$root/functions" || exit 1

usage() {
  cat <<EOF
Usage: ${0##*/} OPTION

  --deploy               Provision or resume the EKS deployment
  --deploy_payment_demo  Deploy EKS and configure the payment demo
  --destroy              Delete the saved cluster, EFS data and GPU reservation
  --check                Inspect the saved cluster stack without changes
  --repair-only          Retry failed cluster stack cleanup
EOF
}

# Load the saved cluster identity before inspecting or deleting any resource.
destroy_eks() {
  local mode=$1 state endpoint current stack
  state="$HOME/.faig/deploy.stat"
  checkLocalConfig delete-eks || exit 1
  [[ -f "$state" ]] || fail "Missing ~/.faig/deploy.stat"
  # State must win over the configured default region and cluster name.
  unset EKS_CLUSTER_NAME EKS_REGION EFS_SECURITY_GROUP_ID EFS_FILE_SYSTEM_ID RESERVATION_ID
  source "$state" || fail "Unable to load $state"
  [[ -n "$EKS_REGION" && -n "$EKS_CLUSTER_NAME" && -n "$AWS_PROFILE" ]] || fail "Incomplete EKS deployment state"
  export AWS_DEFAULT_REGION="$EKS_REGION" AWS_PROFILE
  echo " ▪ EKS Region .........: $EKS_REGION"
  echo " ▪ EKS Cluster ........: $EKS_CLUSTER_NAME"

  if [[ "$mode" != full ]]; then
    # Use the existing session. Neither path touches Kubernetes, EFS storage or reservations.
    if [[ "$mode" == --repair-only ]]; then
      verifyOrLoginSSO
    fi
    finishClusterStackDeletion "$mode" || exit 1
    return 0
  fi

  verifyOrLoginSSO
  verifyEksctlCredentials || exit 1
  verifyCLIutils
  verifyAWScredentials

  # Never uninstall workloads from another cluster selected in the local kubeconfig.
  if kubectl get ns >/dev/null 2>&1; then
    endpoint=$(eksCleanupAWS eks describe-cluster --name "$EKS_CLUSTER_NAME" \
      --query cluster.endpoint --output text) || exit 1
    current=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}') || exit 1
    [[ -n "$endpoint" && "$current" == "$endpoint" ]] || fail "Current kubectl context is not the saved EKS cluster"
    messageTitle "Uninstall Open WebUI and FortiAIgate"
    deleteHelmChart open-webui open-webui
    deleteNamespace open-webui
    deleteHelmChart fortiaigate fortiaigate
    deleteNamespace fortiaigate
  fi

  messageTitle "Cleaning-up AWS EKS Kubernetes Cluster Deployment ($EKS_CLUSTER_NAME)"
  deleteELBv2LoadBalancer || exit 1
  deleteEKSnodeGroup || exit 1
  deleteEFSstorage || exit 1

  # The separately created EFS group must be removed before CloudFormation deletes its VPC.
  stack=$(getClusterStack) || exit 1
  if [[ -n "$stack" && "$(jq -r .StackStatus <<< "$stack")" != DELETE_* ]]; then
    cleanupEfsSecurityGroup "$(jq -r .StackId <<< "$stack")" before-cluster || exit 1
  fi
  deleteEKScluster || exit 1
  deleteNodeReservation "$EKS_REGION" || exit 1
  finishClusterStackDeletion full || exit 1

  rm -f "$state" || exit 1
  echo " ▪ EKS deployment deletion complete"
}

deploy_eks() {
  local payment_demo=$1
  unset FAIG_DEMO_ADMIN FAIG_DEMO_PASSWORD
  checkLocalConfig eks "$payment_demo" || exit 1
  export -n FAIG_DEMO_PASSWORD
  verifyDemoCredentials || exit 1
  if [[ $payment_demo == true ]]; then
    preparePaymentDemo "$root" || exit 1
  fi
  prepareEKSAccess || exit 1
  verifyOrLoginSSO
  verifyEksctlCredentials || exit 1

  verifyCLIutils deploy
  verifyAWScredentials

  # Verify if an old reservation exists
  if [ -f $HOME/.faig/deploy.stat ]; then
    source $HOME/.faig/deploy.stat

    reservation_id=$(aws ec2 describe-capacity-reservations \
      --region "$EKS_REGION" \
      --profile "$AWS_PROFILE" \
      --filters "Name=capacity-reservation-id,Values=$RESERVATION_ID" \
      --query 'CapacityReservations[0].CapacityReservationId' \
      --output text)

    reservation_id=$(aws ec2 describe-capacity-reservations \
      --region "$EKS_REGION" \
      --profile "$AWS_PROFILE" \
      --filters \
        "Name=capacity-reservation-id,Values=$RESERVATION_ID" \
        "Name=state,Values=active" \
      --query 'CapacityReservations[0].CapacityReservationId' \
      --output text)
    [[ "$reservation_id" == "None" ]] && reservation_id=""

    if [ "$reservation_id" != "" ]; then
      messageTitle "Valid Node Reservation found ($reservation_id) in AWS Region $EKS_REGION"
    else
      multiRegionodeReservation || exit 1
    fi
  else
    messageTitle "Search AWS Regions for available GPU Node and Reservate it"
    multiRegionodeReservation || exit 1
  fi

  # Switch regional CLI defaults to the selected EKS placement.
  source "$HOME/.faig/deploy.stat" || exit 1
  [[ -n $EKS_REGION ]] || fail "Missing EKS_REGION in ~/.faig/deploy.stat"
  export AWS_DEFAULT_REGION="$EKS_REGION"

  requestACMcertificate "$ROUTE53_HOSTED_ZONE_ID" || exit 1
  installEKSCluster || exit 1

  #installEFSstorageClass
  installALBloadBalancer || exit 1

  #deployMCPServerPostgres
  #deployMCPServerKubernetes

  messageTitle "Install Kubernetes Components"

  prepareEFSinfrastructure || exit 1
  installEFSCSIDriver || exit 1
  installEBSCSIDriver || exit 1

  # installFAIGchart selects its own EFS class from the packaged database layout.
  EFS_STORAGE_CLASS=efs-sc EFS_MODE=shared installEFSstorageClass || exit 1

  installNVIDIAdevicePlugin || exit 1
  installStorageClassGP3 || exit 1
  installFAIGchart || exit 1
  installOpenWebUI || exit 1
  configureEKSPortals || exit 1
  installMCPFileServer || exit 1
  if [[ $payment_demo == true ]]; then
    deployPaymentDemo eks "$root" || exit 1
  fi

  showFAIGInstallationSummary "admin.$ROUTE53_DOMAIN" "webui.$ROUTE53_DOMAIN" "$FAIG_BUILD"

}

main() {
  echo ""
  echo "deployFAIG_AWS_EKS.sh - FortiAIGate on Amazon EKS"
  echo "by Adrian Sameli / Sacha Dubois, Fortinet"
  messageLine
  set +x
  [[ $# -le 1 ]] || { usage >&2; return 2; }
  case "${1:---help}" in
    -h|--help) usage ;;
    --deploy) deploy_eks false ;;
    --deploy_payment_demo|--deploy_palyment_demo) deploy_eks true ;;
    --destroy) destroy_eks full ;;
    --check|--repair-only) destroy_eks "$1" ;;
    *) usage >&2; return 2 ;;
  esac
}

main "$@"; exit $?
