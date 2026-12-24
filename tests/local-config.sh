#!/bin/bash
# Offline first-run and migration tests. Never read the operator's files.
set -eo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export HOME="$work" PATH="$work:$PATH"
config="$HOME/.faig/config"
source ./functions
printf '%s\n' '#!/bin/bash' 'touch "$HOME/aws-called"' 'exit 90' > "$work/aws"
chmod +x "$work/aws"

# Check missing variables as a group, including strict-mode ECR utilities.
reject() {
  if bash "$@" > "$work/out" 2>&1; then
    echo "Unexpected success: $*"
    exit 1
  fi
  grep -q 'Set or uncomment' "$work/out" || { cat "$work/out"; exit 1; }
  [[ ! -e "$work/aws-called" ]]
}
expectNames() {
  local name
  for name in "$@"; do
    grep -qx " ▪ $name" "$work/out" || { cat "$work/out"; exit 1; }
  done
}

reject deployFAIG_AWS_DockerCompose.sh --deploy_payment_demo
expectNames AWS_PROFILE S3_REGION S3_BUCKET_NAME FAIG_BUILD ROUTE53_REGION ROUTE53_DOMAIN \
  ROUTE53_HOSTED_ZONE_ID FAIG_DEMO_ADMIN FAIG_DEMO_PASSWORD BEDROCK_ACCESS_KEY_ID BEDROCK_SECRET_ACCESS_KEY
[[ -d "$HOME/.faig/licenses" && $(ls -l "$config") == -rw-------* ]]
cp "$config" "$work/template"
reject deployFAIG_AWS_EKS.sh --deploy_payment_demo
expectNames AWS_PROFILE ECR_REGION EKS_CLUSTER_NAME FAIG_DEMO_PASSWORD BEDROCK_SECRET_ACCESS_KEY
reject uploadECR.sh --dry-run
expectNames AWS_PROFILE ECR_REGION FAIG_BUILD
reject uploadS3.sh --dry-run
expectNames AWS_PROFILE S3_REGION S3_BUCKET_NAME
for option in --list --delete; do
  reject uploadECR.sh "$option"
  expectNames AWS_PROFILE ECR_REGION
done
reject deployFAIG_AWS_EKS.sh --check
expectNames AWS_PROFILE
reject deployFAIG_AWS_DockerCompose.sh --destroy
expectNames AWS_PROFILE ROUTE53_DOMAIN ROUTE53_REGION
cmp "$config" "$work/template"

# Neither inherited settings nor an old global default satisfy service requirements.
export AWS_REGION=eu-west-3 AWS_DEFAULT_REGION=eu-west-3 ECR_REGION=us-west-2
printf '%s\n' AWS_PROFILE=test AWS_REGION=us-east-1 '#ECR_REGION=us-east-2' "S3_REGION='   '" > "$config"
reject uploadECR.sh --list
expectNames ECR_REGION
reject uploadS3.sh --dry-run
expectNames S3_REGION FAIG_BUILD FAIG_SOURCE_DIR
echo ECR_REGION=eu-west-1 >> "$config"
( set -u; checkLocalConfig ecr; [[ $AWS_DEFAULT_REGION == eu-west-1 && -z ${AWS_REGION:-} ]] )

mkdir "$work/release"
echo demo > "$work/release/FAIG_api-V8.0.3-build0082-FORTINET.tar"
printf '%s\n' AWS_PROFILE=test S3_REGION=us-west-2 FAIG_BUILD=build0082 \
  "FAIG_SOURCE_DIR=$work/release" > "$config"
bash uploadS3.sh --dry-run --bucket test-bucket | grep 's3://test-bucket/build0082/ (us-west-2)'
cat > "$config" <<'CONFIG'
AWS_PROFILE=test
S3_REGION=us-west-2
S3_BUCKET_NAME=test-bucket
FAIG_BUILD=build0082
ROUTE53_REGION=eu-west-1
ROUTE53_DOMAIN=demo.example.org
ROUTE53_HOSTED_ZONE_ID=ZTEST
FAIG_DEMO_ADMIN=demo@example.org
FAIG_DEMO_PASSWORD='TestOnly!1'
CONFIG
reject deployFAIG_AWS_DockerCompose.sh --dry-run
expectNames ROUTE53_DNS_UPDATES=true
echo ROUTE53_DNS_UPDATES=true >> "$config"
bash deployFAIG_AWS_DockerCompose.sh --dry-run | grep 's3://test-bucket/build0082/'
( checkLocalConfig compose; [[ $AWS_DEFAULT_REGION == us-west-2 ]] )
( checkLocalConfig destroy-compose; [[ $AWS_DEFAULT_REGION == eu-west-1 ]] )
reject deployFAIG_AWS_EKS.sh --deploy_payment_demo
expectNames ECR_REGION FAIG_SOURCE_DIR EKS_CLUSTER_NAME BEDROCK_ACCESS_KEY_ID BEDROCK_SECRET_ACCESS_KEY
! grep -q 'TestOnly' "$work/out" || exit 1
# Exercise the documented settings without credentials or an AWS session.
sed -n '/^# AWS SSO$/,/^BEDROCK_SECRET_ACCESS_KEY=/p' README.md |
  sed "s/^FAIG_DEMO_PASSWORD=.*/FAIG_DEMO_PASSWORD='TestOnly!1'/" > "$config"
( checkLocalConfig eks; [[ $AWS_DEFAULT_REGION == "$ECR_REGION" ]] )
bash deployFAIG_AWS_DockerCompose.sh --dry-run | grep 'admin.faig.example.com'

# A removed release must not prevent the operator from cleaning up the VM.
printf '%s\n' AWS_PROFILE=test ROUTE53_REGION=eu-west-1 ROUTE53_DOMAIN=demo.example.org > "$config"
sed -n '/^configure_compose() {/,/^}/p' deployFAIG_AWS_DockerCompose.sh > "$work/settings.sh"
(
  set -u
  source "$work/settings.sh"
  mode=destroy
  checkLocalConfig destroy-compose
  configure_compose
  [[ $domain == demo.example.org && $instance_type == g6e.4xlarge ]]
)
echo 'Verified private setup, missing settings, regional defaults and offline previews'

# Exercise the normal S3 path with a fake AWS CLI and no EKS or registry tooling.
unset EKS_CLUSTER_NAME ECR_REGION
cat > "$config" <<'CONFIG'
AWS_PROFILE=test
S3_REGION=us-west-2
S3_BUCKET_NAME=test-bucket
FAIG_BUILD=build0082
FAIG_SOURCE_DIR="$HOME/release"
CONFIG
for tool in eksctl skopeo; do
  printf '%s\n' '#!/bin/bash' 'touch "$HOME/unexpected-tool"' 'exit 1' > "$work/$tool"
  chmod +x "$work/$tool"
done
cat > "$work/aws" <<'AWS'
#!/bin/bash
[[ $AWS_DEFAULT_REGION == us-west-2 && $AWS_PROFILE == test ]] || exit 1
case "$1 $2" in
  --version*) echo aws-cli/2 ;;
  'sso login') exit 0 ;;
  'sts get-caller-identity') echo '{"UserId":"test","Account":"123456789012","Arn":"test"}' ;;
  's3api head-bucket') echo '{"BucketRegion":"us-west-2"}' ;;
  's3api get-public-access-block')
    echo '{"PublicAccessBlockConfiguration":{"BlockPublicAcls":true,"IgnorePublicAcls":true,"BlockPublicPolicy":true,"RestrictPublicBuckets":true}}' ;;
  's3api head-object')
    digest=$(openssl dgst -sha256 -binary "$HOME"/release/*.tar | openssl base64 -A)
    printf '{"ContentLength":5,"ETag":"test","ChecksumSHA256":"%s"}\n' "$digest" ;;
  *) exit 1 ;;
esac
AWS
bash uploadS3.sh --upload > "$work/out"
grep -F '[verified]' "$work/out"
[[ ! -e "$work/unexpected-tool" ]]
echo 'Verified S3-only login, bucket and file checks without EKS or ECR'
