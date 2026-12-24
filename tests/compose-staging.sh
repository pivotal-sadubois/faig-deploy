#!/bin/bash
# Offline test of the local installer, remote dispatcher and Terraform logging.
set -eo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
source "$root/functions"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export HOME="$work"
state=$work
bucket=demo
S3_REGION=eu-north-1
build=build0082
domain=example.org
mkdir -p "$HOME/faig" "$work/bin"
export PATH="$work/bin:$PATH"

cat > "$work/bin/aws" <<'AWS'
#!/bin/bash
set -e
[[ "$1 $2 $3" == "s3 sync s3://demo/build0082/" && "$5 $6" == "--region eu-north-1" ]]
cp "$HOME/assistant.tar.gz" "$4/FAIG_deploy-docker-compose-cli-V8.0.3-build0082-FORTINET.tar.gz"
printf demo > "$4/FAIG_api-V8.0.3-build0082-FORTINET.tar"
AWS
chmod +x "$work/bin/aws"
if ! command -v sha256sum >/dev/null; then
  printf '%s\n' '#!/bin/bash' 'exec shasum -a 256 "$@"' > "$work/bin/sha256sum"
  chmod +x "$work/bin/sha256sum"
fi

cat > "$work/deploy-docker-compose.sh" <<'ASSISTANT'
readonly TOOL_VERSION="0.7.2"
[[ $1 == --self-test ]] && echo tested >> "$HOME/result"
ASSISTANT
touch "$work/USER-GUIDE.md"
tar -czf "$state/assistant.tar.gz" -C "$work" deploy-docker-compose.sh USER-GUIDE.md
sed -n '/^install_stack() {/,/^}/p' "$root/deployFAIG_AWS_DockerCompose.sh" > "$work/installer"
source "$work/installer"
host="$root/config/aws-compose/host.sh"
remote() {
  if [[ $3 == stage ]]; then
    bash "$host" "${@:3}"
  fi
}
echo "4 FAIG_api-V8.0.3-build0082-FORTINET.tar" > "$state/images.list"
install_stack
[[ $(cat "$work/result") == tested ]]
if bash "$host" stage "$bucket" "$S3_REGION" "$build" >"$work/missing" 2>&1; then exit 1; fi
grep -q 'stage requires' "$work/missing"
if bash "$host" stage "$bucket" "$S3_REGION" "$build" "$(printf '%064d' 0)" >"$work/bad" 2>&1; then exit 1; fi
grep -q FAILED "$work/bad"
[[ $(cat "$work/result") == tested ]]

# Reproduce the assistant's pipefail checks with more than a pipe buffer
# after the match. A missing service or a failing producer must still fail.
sed -n '/^test_assistant() (/,/^)/p' "$host" > "$work/self-test"
source "$work/self-test"
cat > "$HOME/faig/assistant/deploy-docker-compose.sh" <<'ASSISTANT'
set -euo pipefail
services() {
  echo "${service:-fabric}"
  awk 'BEGIN {for(i=0;i<50000;i++) print "another-service"}'
  return "${producer_status:-0}"
}
services | grep -qx fabric || exit 41
{ echo 'com.docker.network.driver.mtu: "1460"'; services; } |
  grep -Fq 'com.docker.network.driver.mtu: "1460"' || exit 42
ASSISTANT
(
  cd "$HOME/faig"
  test_assistant
  if service=absent test_assistant; then exit 1; fi
  if producer_status=255 test_assistant; then exit 1; fi
)

# Isolate the shared log from any in-progress deployment.
sed -n '/^runComposeTerraform() {/,/^}/p' "$root/functions" |
  sed 's|log=/tmp/error.log|log=$work/error.log|' > "$work/logger"
source "$work/logger"
terraform() {
  echo "$2 result"
  echo "$2 diagnostic" >&2
  return "${mock_status:-0}"
}
runComposeTerraform "$state" plan > "$work/output" 2>&1
[[ ! -s $work/output ]]
grep -q 'plan result' "$work/error.log"
grep -q 'plan diagnostic' "$work/error.log"
[[ $(runComposeTerraform "$state" output 2>&1) == 'output result' ]]
for action in apply show; do
  status=0
  mock_status=23 runComposeTerraform "$state" "$action" > "$work/out" 2>"$work/err" || status=$?
  [[ $status == 23 ]]
  grep -q "$action diagnostic" "$work/err"
done
[[ $(cat "$work/err") != *'show result'* ]]
echo "Compose staging and logging tests passed"

# Simulate an interrupted first apply, a healthy rerun and a stopped service.
project="$HOME/faig/state/deployment"
mkdir -p "$project"
cat > "$project/.env" <<'ENV'
FAIG_DEPLOY_BUILD_NUMBER=0082
FAIG_DEPLOY_BUILD_VERSION=8.0.3
HTTPS_PORT=9443
FAIG_DEPLOY_GPU=true
FORTIAIGATE_EXTERNAL_URL=https://admin.example.org
ENV
echo 'CREATED_AT=test' > "$project/.faig-deploy.meta"
cat > "$work/bin/expect" <<'MOCK'
#!/bin/bash
if [[ $2 == preflight ]]; then
  printf 'Server preflight\r\nINFO  OS: Ubuntu 22.04\r\nINFO  Docker disk: 222 GB free\r\n'
  printf 'INFO  Existing FortiAIGate containers:\r\n      faig-api\tUp\tapi\r\nPreflight result: 0 failures\r\n'
  exit 0
fi
[[ $2 == apply ]] || exit 1
echo "APPLIED_TAG=$4" >> state/deployment/.faig-deploy.meta
echo apply >> "$HOME/actions"
MOCK
cat > "$project/compose.sh" <<'MOCK'
#!/bin/bash
case "$1" in
  config) printf 'loader\napi\n' ;;
  ps) echo "$3" ;;
  up) echo up >> "$HOME/actions"; rm -f "$HOME/stopped" ;;
  *) exit 1 ;;
esac
MOCK
cat > "$work/bin/docker" <<'MOCK'
#!/bin/bash
if [[ $4 == loader ]]; then
  echo 'exited 0 no none'
elif [[ -e $HOME/stopped ]]; then
  echo 'exited 1 unless-stopped none'
else
  echo 'running 0 unless-stopped healthy'
fi
MOCK
printf '#!/bin/bash\nexit 0\n' > "$work/bin/curl"
printf '#!/bin/bash\necho GPU-test\n' > "$work/bin/nvidia-smi"
printf '#!/bin/bash\nexit 1\n' > "$work/bin/sleep"
chmod +x "$project/compose.sh" "$work/bin/"*
bash "$host" install "$build" "$domain"
bash "$host" install "$build" "$domain"
[[ $(cat "$HOME/actions") == apply ]]
touch "$HOME/stopped"
bash "$host" install "$build" "$domain"
[[ $(cat "$HOME/actions") == $'apply\nup' ]]
if bash "$host" install "$build" other.org 2>"$work/conflict"; then exit 1; fi
grep -q 'differs' "$work/conflict"
[[ $(cat "$HOME/actions") == $'apply\nup' ]]
echo "Verified resume, healthy rerun, service recovery and conflict handling"

# Feed real plan parsing with synthetic Terraform output.
sed -n '/^provision_host() {/,/^}/p' "$root/deployFAIG_AWS_DockerCompose.sh" > "$work/provision"
source "$work/provision"
FAIG_OPERATOR_CIDR=192.0.2.1/32
FAIG_DEMO_ADMIN=admin@example.org FAIG_DEMO_PASSWORD='Example!9'
key="$work/key"
touch "$key"
echo test > "$key.pub"
reserve_gpu() { :; }
tf() {
  case "$1" in
    plan) return 0 ;;
    show) echo "$plan" ;;
    apply) echo applied >> "$work/applied" ;;
  esac
}
plan='{"resource_changes":[{"change":{"actions":["no-op"]}}]}'
provision_host
[[ ! -e $work/applied ]]
plan='{"resource_changes":[{"change":{"actions":["update"]}}]}'
provision_host
[[ $(cat "$work/applied") == applied ]]
plan='{"resource_changes":[{"change":{"actions":["delete","create"]}}]}'
if (provision_host) 2>"$work/unsafe"; then exit 1; fi
grep -q 'non-destructive' "$work/unsafe"
[[ $(cat "$work/applied") == applied ]]
echo "Verified no-op, update and replacement plans"

# Feed the real formatter two assistant passes and a sanitized configuration.
sed -n '/^report_settings() {/,/^}/p' "$host" > "$work/settings"
source "$work/settings"
nvidia-smi() { echo GPU-test; }
cat >> "$project/.env" <<'ENV'
POSTGRES_PASSWORD=never-print
HTTP_PORT=127.0.0.1:8081
FAIG_DEPLOY_HTTP_LOOPBACK=true
FAIG_DEPLOY_BUILD_DIR=/home/ubuntu/faig/build0082
FAIG_GPU_DEVICES=GPU-test
FAIG_DEPLOY_GATEWAY_MEMORY_GB=8
FAIG_DEPLOY_LOG_RETENTION_GB=16
FORTIAIGATE_LOG_LEVEL=INFO
NAMESPACE=fortiaigate
ENV
runComposeStep install bash "$host" install "$build" "$domain" > "$work/recap"
grep -q 'Docker disk: 222 GB free' "$work/recap"
grep -q 'Existing FortiAIGate containers: 1' "$work/recap"
grep -q 'Saved setup wizard settings' "$work/recap"
grep -q 'GPU numbers.*: 1' "$work/recap"
grep -q 'already installed' "$work/recap"
if grep -Eq 'never-print|Fresh install|Running the FortiAIGate setup wizard' "$work/recap"; then exit 1; fi
[[ $(cat "$HOME/actions") == $'apply\nup' ]]
mock_assistant() {
  printf 'Server preflight\r\nPASS  Docker command is installed\r\nPreflight result: 0 failures\r\n'
  echo "Fresh install: no deployment configuration was found"
  report_settings "$project/.env"
  printf 'Server preflight\r\nPASS  Docker command is installed\r\nPreflight result: 0 failures\r\n'
  echo "Container noisy Creating" >&2
  echo " ▪ FortiAIGate [verified]"
}
runComposeStep install mock_assistant > "$work/summary" 2>&1
cat "$work/summary"
[[ $(grep -c 'Docker command is installed' "$work/summary") == 1 ]]
grep -q 'HTTP redirect port .*: 8081' "$work/summary"
grep -q 'GPU numbers.*: 1' "$work/summary"
if grep -Eq 'never-print|Container noisy|FAIG_SETTING' "$work/summary"; then exit 1; fi

# Require progress to reach the terminal before the installer can finish.
mock_progress() {
  local attempt
  echo "docker load -i /home/ubuntu/faig/build0082/FAIG_api-V8.0.3-build0082-FORTINET.tar"
  for ((attempt=0; attempt<50; attempt++)); do
    if grep -Fq '[1/1] api (0.04 GB)' "$work/progress"; then
      echo 'Imported 1 image archive(s).'
      echo "Plan: fresh nothing -> 8.0.3-build0082"
      echo 'Writing restricted recovery archive: /private/path'
      echo 'docker compose --project-name example up -d'
      echo 'docker compose --project-name example ps -a'
      return 0
    fi
    /bin/sleep 0.1
  done
  return 7
}
echo '40000000 FAIG_api-V8.0.3-build0082-FORTINET.tar' > "$state/images.list"
runComposeStep install mock_progress > "$work/progress"
grep -q "Load and Verify Docker Images" "$work/progress"
grep -q "Apply Docker Compose Configuration" "$work/progress"
grep -q "Verify FortiAIGate Services" "$work/progress"
grep -q 'Starting FortiAIGate containers' "$work/progress"
grep -q 'Checking service health' "$work/progress"
if grep -q '/private/path' "$work/progress"; then exit 1; fi
mock_error() { echo 'simulated installer error' >&2; return 27; }
status=0
runComposeStep install mock_error >"$work/out" 2>"$work/err" || status=$?
[[ $status == 27 && ! -s $work/out ]]
grep -q 'simulated installer error' "$work/err"
echo "Verified live image progress and installer error propagation"

# Model an in-place edit while the installer is busy. Only the test copy changes.
sed -n '/^main() {/,$p' "$root/deployFAIG_AWS_DockerCompose.sh" > "$work/main.sh"
cat > "$work/stubs" <<'STUBS'
messageLine() { :; }
checkLocalConfig() { ROUTE53_DNS_UPDATES=true; }
verifyDemoCredentials() { :; }
configure_compose() { :; }
terraform() { :; }
aws() { :; }
verifyOrLoginSSO() { :; }
verifyAWScredentials() { AWS_ACCOUNT=123456789012; }
init_terraform() { :; }
check_release() { :; }
provision_host() { :; }
connect_host() { :; }
install_stack() {
  printf 'exit 97\n' >> "$0"
}
start_endpoints() { echo endpoints >> "$HOME/reached"; }
STUBS
cat "$work/stubs" "$work/main.sh" > "$work/replay.sh"
bash "$work/replay.sh" --deploy
[[ $(cat "$HOME/reached") == endpoints ]]
echo "Verified that a mid-install edit cannot change the remaining deployment steps"
