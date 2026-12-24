#!/bin/bash
# Offline regression tests. The fake AWS CLI rejects unexpected requests.
set -eo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
export HOME=$(mktemp -d)
trap 'rm -rf "$HOME"' EXIT
mkdir "$HOME/.faig"
export PATH="$HOME:$PATH"
printf '%s\n' AWS_PROFILE=test AWS_REGION=eu-central-1 > "$HOME/.faig/config"
printf '%s\n' EKS_CLUSTER_NAME=demo EKS_REGION=eu-north-1 EFS_SECURITY_GROUP_ID=sg-123 > "$HOME/.faig/deploy.stat"
printf '#!/bin/bash\nexit 0\n' > "$HOME/sleep"
cat > "$HOME/aws" <<'MOCK'
#!/bin/bash
echo "$*" >> "$HOME/calls"
case "$1 $2" in
  'sso login'|'sts get-caller-identity') exit 0 ;;
esac
[[ "$*" == *"--profile test --region eu-north-1"* ]] || exit 80
case "$1 $2" in
  'cloudformation describe-stacks')
    if [[ "$CASE" == denied ]]; then echo AccessDenied >&2; exit 1; fi
    if [[ "$CASE" == absent ]] || { [[ "$CASE" != persistent ]] && grep -q 'cloudformation delete-stack' "$HOME/calls"; }; then
      echo 'ValidationError: Stack does not exist' >&2; exit 1
    fi
    echo '{"StackId":"arn:demo","StackStatus":"DELETE_FAILED"}' ;;
  'eks describe-cluster')
    if [[ "$CASE" == live ]]; then echo ACTIVE; else echo ResourceNotFoundException >&2; exit 1; fi ;;
  'cloudformation list-stack-resources')
    type=VPC
    [[ "$CASE" == other ]] && type=Subnet
    printf '{"StackResourceSummaries":[{"ResourceType":"AWS::EC2::%s","PhysicalResourceId":"vpc-123","ResourceStatus":"DELETE_FAILED"}]}\n' "$type" ;;
  'ec2 describe-security-groups')
    id=sg-123
    [[ "$CASE" == mismatch ]] && id=sg-456
    printf '{"SecurityGroups":[{"GroupId":"%s","GroupName":"efs-demo-sg","VpcId":"vpc-123","Description":"EFS Security Group for demo"}]}\n' "$id" ;;
  'ec2 describe-network-interfaces')
    if [[ "$CASE" == attached ]]; then echo '["eni-1"]'; else echo '[]'; fi ;;
  'ec2 delete-security-group') [[ "$*" == *"--group-id sg-123 "* ]] ;;
  'cloudformation delete-stack') [[ "$*" == *"--stack-name arn:demo "* ]] ;;
  *) echo "Unexpected call $*" >&2; exit 81 ;;
esac
MOCK
chmod +x "$HOME/aws" "$HOME/sleep"

checkCase() {
  export CASE=$1
  local result=0
  : > "$HOME/calls"
  "$root/deployFAIG_AWS_EKS.sh" "$2" > "$HOME/result" 2>&1 || result=$?
  if [[ $result != "$3" || $(grep -c ' delete-security-group ' "$HOME/calls" || true) != "$4" ||
        $(grep -c ' delete-stack ' "$HOME/calls" || true) != "$4" || ! -f "$HOME/.faig/deploy.stat" ]]; then
    cat "$HOME/result" "$HOME/calls"
    exit 1
  fi
  echo "Verified $CASE"
}

checkCase preview --check 0 0
checkCase recovered --repair-only 0 1
checkCase absent --repair-only 0 0
checkCase persistent --repair-only 1 1
for scenario in denied live mismatch attached other; do
  checkCase "$scenario" --repair-only 1 0
done
