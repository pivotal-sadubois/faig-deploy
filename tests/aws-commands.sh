#!/bin/bash
# Offline CLI checks. The stub rejects every unexpected AWS operation.
set -eo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export HOME="$work" PATH="$work:$PATH"
cat > "$work/aws" <<'AWS'
#!/bin/bash
echo "$*" >> "$HOME/calls"
case "$1 $2" in
  --version*) echo aws-cli/2 ;;
  'sso login') exit 0 ;;
  'sts get-caller-identity') echo '{"UserId":"demo","Account":"123456789012","Arn":"test"}' ;;
  'ecr describe-repositories')
    echo '{"repositories":[{"repositoryName":"fortiaigate/api"},{"repositoryName":"other/api"}]}' ;;
  's3api list-objects-v2')
    [[ "$*" == *"--prefix build0082/"* && "$*" == *"--expected-bucket-owner 123456789012"* ]] || exit 95
    echo '{"Contents":[{"Key":"build0082/FAIG_api-build0082-FORTINET.tar"},{"Key":"build0082/note"},{"Key":"build0082/FAIG_nested/file-build0082-FORTINET.tar"},{"Key":"build0083/FAIG_api-build0083-FORTINET.tar"}]}' ;;
  'ecr delete-repository'|'s3api delete-object') echo "$*" >> "$HOME/deleted" ;;
  *) exit 90 ;;
esac
AWS
chmod +x "$work/aws"

for script in deployFAIG_AWS_{DockerCompose,EKS}.sh upload{S3,ECR}.sh; do
  bash "$script" > "$work/out"
  grep -q 'Usage:' "$work/out"
  if bash "$script" --invalid >/dev/null 2>&1; then exit 1; fi
  if bash "$script" --destroy --deploy >/dev/null 2>&1; then exit 1; fi
done
[[ ! -e "$HOME/.faig" && ! -e "$HOME/calls" ]]

mkdir "$HOME/.faig"
printf '%s\n' AWS_PROFILE=test ECR_REGION=eu-west-1 S3_REGION=eu-north-1 \
  S3_BUCKET_NAME=demo FAIG_BUILD=build0082 > "$HOME/.faig/config"
touch "$HOME/.faig/ecr-upload.stat"
for script in uploadECR.sh uploadS3.sh; do
  bash "$script" --list > "$work/out"
  if grep -Eq 'other/api|build0083|nested|/note' "$work/out"; then exit 1; fi
  bash "$script" --delete <<< n >/dev/null
  [[ ! -e "$HOME/deleted" ]]
  bash "$script" --delete <<< y >/dev/null
  [[ $(wc -l < "$HOME/deleted") -eq 1 ]]
  case "$script" in
    uploadECR.sh) grep -F 'ecr delete-repository --repository-name fortiaigate/api --force --region eu-west-1' "$HOME/deleted" ;;
    uploadS3.sh) grep -F 's3api delete-object --key build0082/FAIG_api-build0082-FORTINET.tar --region eu-north-1 --bucket demo' "$HOME/deleted" ;;
  esac
  mv "$HOME/deleted" "$HOME/last"
done
echo 'Verified usage, argument errors, filtered listing, cancellation and scoped deletion'
