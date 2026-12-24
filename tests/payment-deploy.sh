#!/bin/bash
# Offline integration of the two payment deployment paths. No AWS calls or real containers.
set -eo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
source "$root/functions"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export HOME="$work" PATH="$work/bin:$PATH"
mkdir -p "$work/.faig/restore" "$work/bin" "$work/fortiaigate-restore/.venv/bin"
mkdir "$work/entry"
cp "$root/deployFAIG_AWS_DockerCompose.sh" "$root/deployFAIG_AWS_EKS.sh" "$work/entry/"
cat > "$work/entry/functions" <<'STUB'
messageLine() { :; }
messageTitle() { :; }
fail() { exit 1; }
checkLocalConfig() {
  FAIG_DEMO_PASSWORD=placeholder
  ROUTE53_DOMAIN=example.org
  S3_BUCKET_NAME=example
  S3_REGION=us-east-2
  FAIG_BUILD=build0082
}
verifyDemoCredentials() { :; }
gpuSearchRegions() { echo us-east-2; }
preparePaymentDemo() { echo 'Reached payment preflight'; exit 0; }
prepareEKSAccess() { exit 1; }
verifyOrLoginSSO() { exit 1; }
STUB
for installer in "$work/entry/"*.sh; do
  for option in --deploy_palyment_demo --deploy_payment_demo; do
    bash "$installer" "$option" | grep -q 'Reached payment preflight'
  done
done
ln -s "$root/a2a-agents" "$work/a2a-agents"
FAIG_DEMO_PASSWORD='testing ! $ @'
FAIG_DEMO_ADMIN=owner@example.org
ROUTE53_DOMAIN=example.org.
ip=192.0.2.1
key=test
state=$work
EKS_CLUSTER_NAME=test
EKS_REGION=us-east-2
AWS_PROFILE=demo

cat > "$work/fortiaigate-restore/.venv/bin/python" <<'PY'
#!/bin/bash
set -e
[[ -z ${FAIG_DEMO_PASSWORD:-} ]]
if [[ $1 == - && $2 == https://webui.example.org ]]; then grep -q verify_invoice_chat; exit; fi
if [[ $1 == - ]]; then
  [[ "$2 $3 $4" == 'example.org 192.0.2.1 192.0.2.1' || "$2 $3 $4" == 'example.org admin.elb.amazonaws.com webui.elb.amazonaws.com' ]]
  cat >/dev/null
  exit 0
fi
[[ "$*" == "provision_demo.py --apply --provision-owner-access --payment-target $5 example.org owner@example.org" ]]
IFS= read -r token
if [[ $5 == compose ]]; then
  [[ $token == $(printf '%064d' 1) ]]
else
  [[ -z $token ]]
fi
[[ $(cat) == 'testing ! $ @' ]]
echo "$5" >> "$HOME/restored"
echo '{"invoice_chat":{"email":"anna"},"invoice_agent":{"secretKey":"unused"},"users":{"anna":{"id":"a"}},"openwebui":{"users":{"anna":{"id":"b"}}},"invoice_users":{"anna":{"files":{"ownerId":"a","url":"https://admin.example.org/mcp/gateways/files","secretKey":"test-file-key"},"review":{"ownerId":"a","url":"https://admin.example.org/mcp/gateways/test","secretKey":"test-agent-key"}}}}' > "$HOME/.faig/restore/demo-created-credentials.json"
PY
cat > "$work/bin/docker" <<'DOCKER'
#!/bin/bash
set -e
case "$*" in
  'ps --filter label=com.docker.compose.service=mcp-gateway '*) echo fake-gateway ;;
  'ps --filter label=com.docker.compose.project=faig-extras '*) echo webui ;;
  'network connect faig-a2a_frontend webui') echo connected > "$HOME/chat-network" ;;
  'inspect --format '*) echo faig-a2a_approval ;;
  'ps --format {{.Names}} '*) echo stub ;;
  'exec -i stub sh '*) cat > "$HOME/${!#}"; echo uploaded ;;
  'exec -i stub cat '*) name=${!#}; cat "$HOME/${name##*/}" ;;
  'compose version'|*'config --quiet') ;;
  *'up -d --wait --wait-timeout 120 payment') [[ -z ${A2A_TOKEN:-} ]] ;;
  *'up -d --wait --wait-timeout 120')
    [[ -z ${A2A_TOKEN:-} && $A2A_TOKEN_FILE == "$HOME/.faig/a2a-agents/bridge.token" ]]
    [[ $A2A_TOKEN_REVISION =~ ^[0-9a-f]{16}$ && $(ls -l "$A2A_TOKEN_FILE") == -rw-------* ]]
    [[ $(cat "$A2A_TOKEN_FILE") == *test-agent-key* && $(cat "$A2A_TOKEN_FILE") != *unused* ]]
    [[ $* != *compose.mcp.yaml* ]]
    jq -e '.users[0].fileKey=="test-file-key" and .fileUrl=="https://admin.example.org/mcp/gateways/files"' "$A2A_TOKEN_FILE" >/dev/null
    [[ $A2A_GATEWAY_URL == https://admin.example.org/mcp/gateways/test && $* == *compose.bridge.yaml* ]]
    echo 'Container progress' >&2 ;;
  *'exec -T invoice node --input-type=module') tail -n +2 | cmp - "$HOME/a2a-agents/verifyPayment.mjs" && [[ -z ${FAIL_CHECK:-} ]] ;;
  *) exit 1 ;;
esac
DOCKER
cat > "$work/bin/kubectl" <<'KUBE'
#!/bin/bash
set -e
case "$*" in
  'config current-context') echo stub-cluster ;;
  '--context stub-cluster -n filesystem-mcp-server exec -i deployment/filesystem-mcp -- '*) shift 8; docker exec -i stub "$@" ;;
  *'create secret generic invoice-review-agent '*) jq -e '.users[0].key=="test-agent-key" and .users[0].fileKey=="test-file-key"' >/dev/null && echo secret ;;
  *'create configmap invoice-review-route '*) echo config ;;
  *'apply -f -'|*'apply --server-side -f -') cat >/dev/null ;;
  *'apply -k bridge'*|*'patch deployment invoice '*|*'rollout status deployment/'*) ;;
  *'exec -i deployment/invoice -- node --input-type=module') tail -n +2 | cmp - "$HOME/a2a-agents/verifyPayment.mjs" && [[ -z ${FAIL_CHECK:-} ]] ;;
  *'get ingress fortiaigate-ingress '*) echo admin.elb.amazonaws.com ;;
  *'get ingress webui-ingress '*) echo webui.elb.amazonaws.com ;;
  *) exit 1 ;;
esac
KUBE
chmod +x "$work/bin/"* "$work/fortiaigate-restore/.venv/bin/python"
aws() { [[ $1 == eks ]] && echo stub-cluster; }
remote() {
  if [[ $1 == 'cat ~/faig/mcp.token' ]]; then printf '%064d' 1; else bash -c "$1"; fi
}

# Reuse a mounted credential until rotation, and preserve it on an empty input.
secret="$HOME/.faig/a2a-agents/gateway.token"
A2A_TOKEN=first stageA2AComposeSecret "$secret"
ln "$secret" "$work/mounted"
A2A_TOKEN=first stageA2AComposeSecret "$secret"
[[ "$secret" -ef "$work/mounted" ]]
A2A_TOKEN=second stageA2AComposeSecret "$secret"
[[ $(cat "$secret") == second && $(cat "$work/mounted") == first ]]
if A2A_TOKEN='' stageA2AComposeSecret "$secret" 2>/dev/null; then exit 1; fi
[[ $(cat "$secret") == second ]]

for platform in compose eks; do
  deployPaymentDemo "$platform" "$work" > "$work/log" 2>&1
  grep -q 'FAIG Payment Demo Configuration' "$work/log"
  if [[ $platform == compose ]]; then
    [[ -s "$HOME/chat-network" ]]
    grep -Fq 'MCP Invoice Storage (/data/invoices) in Docker Container: stub' "$work/log"
    if grep -Eq 'Container progress|LIBARCHIVE' "$work/log"; then exit 1; fi
  fi
  grep -q 'Payment Demo Ready' "$work/log"
  grep -q 'Submit invoice INV-1001' "$work/log"
  if grep -q 'runDemo.sh' "$work/log"; then exit 1; fi
  if grep -Eq 'test-(agent|file)-key' "$work/log"; then exit 1; fi
  ! grep -Fq "$FAIG_DEMO_PASSWORD" "$work/log" || exit 1
  if FAIL_CHECK=yes deployPaymentDemo "$platform" "$work" > "$work/log"; then
    echo "ERROR: ignored failed $platform invoice check"
    exit 1
  fi
done
[[ $(cat "$work/restored") == $'compose\ncompose\neks\neks' ]]
[[ $(find "$work/faig/a2a-agents" -type f | wc -l) -eq 16 ]]
# Never start the caller with a missing or cross-user file credential.
credentials="$work/.faig/restore/demo-created-credentials.json"
cp "$credentials" "$work/valid.json"
for mutation in 'del(.invoice_users.anna.files)' '.invoice_users.anna.files.ownerId="other"' \
                '.invoice_users.anna.files.url="https://other.example.org/files"' \
                '.invoice_users.anna.files.url=.invoice_users.anna.review.url'; do
  jq "$mutation" "$work/valid.json" > "$credentials"
  if activatePaymentAgent compose "$work" 2>"$work/error"; then exit 1; fi
  grep -q 'mismatched personal file and review credentials' "$work/error"
done
echo "Payment deployments and failure handling passed"
