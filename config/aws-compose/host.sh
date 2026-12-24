#!/bin/bash
# Runs as ubuntu over SSH on the dedicated GPU VM.
set -euo pipefail
umask 077
cd "$HOME/faig"

prepare_host() {
  source /etc/os-release
  [[ $ID == ubuntu && $VERSION_ID == 22.04 && $(uname -m) == x86_64 ]]
  nvidia-smi -L
  [[ $(nvidia-smi --query-gpu=name --format=csv,noheader) == "NVIDIA L40S" ]]
  if ! command -v expect >/dev/null || ! command -v jq >/dev/null; then
    sudo apt-get update
    sudo apt-get install -y expect jq
  fi
  sudo systemctl is-enabled --quiet docker || sudo systemctl enable docker
  sudo systemctl is-active --quiet docker || sudo systemctl start docker
  if ! sudo docker info --format '{{json .Runtimes}}' | grep -q '"nvidia"'; then
    sudo nvidia-ctk runtime configure --runtime=docker
    sudo systemctl restart docker
  fi
  if ! id -nG | grep -qw docker; then
    sudo usermod -aG docker ubuntu
  fi
  if ! sudo docker compose version >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y docker-compose-v2
  fi
  local version
  version=$(sudo docker compose version --short)
  dpkg --compare-versions "${version#v}" ge 2.23.1
  sudo docker run --rm --gpus all ubuntu:22.04 nvidia-smi -L
  if ! command -v aws >/dev/null; then
    sudo apt-get update
    sudo apt-get install -y awscli
  fi
}

# Assistant 0.7.2 uses pipefail with "docker compose config | grep -q".
# Read the complete stream so Compose can finish writing after a match.
# Scope this to the self-test and leave the verified vendor files unchanged.
test_assistant() (
  grep() {
    case "$#" in
      2)
        case "$1:$2" in
          '-qx:fabric') command grep -x fabric >/dev/null; return $? ;;
          '-Fq:com.docker.network.driver.mtu'*) command grep -F "$2" >/dev/null; return $? ;;
        esac ;;
    esac
    command grep "$@"
  }
  export -f grep
  bash assistant/deploy-docker-compose.sh --self-test
)

# Keep the release archives for the vendor's import, recovery and upgrade tools.
stage_release() {
  if [[ $# != 4 || ! ${4:-} =~ ^[0-9a-f]{64}$ ]]; then
    echo "ERROR: stage requires bucket, region, build and the assistant SHA-256 checksum" >&2
    return 1
  fi
  local bucket=$1 region=$2 build=$3 checksum=$4
  local release="$HOME/faig/$build" size name count=0
  mkdir -p "$release" assistant
  # Save the caller's required image list before any subprocess reads stdin.
  cat > "$release/images.list"
  aws s3 sync "s3://$bucket/$build/" "$release/" --region "$region" --only-show-errors \
    --exclude '*' --include "FAIG_*-$build-FORTINET.tar" \
    --include "FAIG_deploy-docker-compose-cli-*-$build-FORTINET.tar.gz"
  local packages=("$release"/FAIG_deploy-docker-compose-cli-*.tar.gz)
  [[ ${#packages[@]} == 1 && -s ${packages[0]} ]]
  printf '%s  %s\n' "$checksum" "${packages[0]}" | sha256sum --check -
  while read -r size name; do
    [[ $size =~ ^[1-9][0-9]*$ && $name =~ ^FAIG_[a-z0-9_-]+-V8\.0\.3-$build-FORTINET\.tar$ ]] ||
      { echo "Invalid release image list" >&2; return 1; }
    [[ -f "$release/$name" && $(wc -c < "$release/$name") -eq "$size" ]] ||
      { echo "Missing or incomplete image: $name" >&2; return 1; }
    count=$((count + 1))
  done < "$release/images.list"
  [[ $count -gt 0 ]] || { echo "Missing release image list" >&2; return 1; }
  echo " ▪ FortiAIGate stored locally in $release"
  echo " ▪ $count required image sizes [verified]"
  tar -xzf "${packages[0]}" -C assistant deploy-docker-compose.sh USER-GUIDE.md
  grep -qx 'readonly TOOL_VERSION="0.7.2"' assistant/deploy-docker-compose.sh || {
    echo "Unsupported Deployment Assistant. Expected CLI 0.7.2." >&2
    return 1
  }
  test_assistant
}

# The vendor project includes one-shot loaders as well as long-running services.
# Check every active profile against Docker, including containers that exited.
verify_services() {
  local wrapper=state/deployment/compose.sh services service id status
  services=$("$wrapper" config --services) || return 1
  [[ -n $services ]] || return 1
  while read -r service; do
    id=$("$wrapper" ps -aq "$service" </dev/null) || return 1
    [[ -n $id ]] || return 1
    status=$(docker inspect --format '{{.State.Status}} {{.State.ExitCode}} {{.HostConfig.RestartPolicy.Name}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$id") || return 1
    case "$status" in
      "running 0 no "*) return 1 ;; # Wait for the one-shot job to complete.
      "running "*' healthy'|"running "*' none'|"exited 0 no "*) ;;
      *) echo "$service [$status]" >&2; return 1 ;;
    esac
  done <<< "$services"
  curl -kfSs --max-time 10 https://127.0.0.1:9443/ >/dev/null
}

# Only report non-secret values from the configuration written by the wizard.
report_settings() {
  local gpu
  gpu=$(nvidia-smi --query-gpu=uuid --format=csv,noheader)
  awk -F= -v gpu_uuid="$gpu" '
    function row(label, value,   dots) {
      dots=sprintf("%*s", 57-length(label), "")
      gsub(/ /, ".", dots)
      print "FAIG_SETTING " label " " dots ": " value
    }
    /^FAIG_DEPLOY_BUILD_DIR=/ { folder=$2 }
    /^HTTPS_PORT=/ { https=$2 }
    /^HTTP_PORT=/ { http=$2; sub(/^127\.0\.0\.1:/, "", http) }
    /^FAIG_DEPLOY_HTTP_LOOPBACK=/ { loopback=$2 }
    /^FAIG_DEPLOY_GPU=/ { gpu=$2 }
    /^FAIG_GPU_DEVICES=/ { devices=$2 }
    /^FAIG_DEPLOY_GATEWAY_MEMORY_GB=/ { memory=$2 }
    /^FAIG_DEPLOY_LOG_RETENTION_GB=/ { retention=$2 }
    /^FORTIAIGATE_LOG_LEVEL=/ { level=$2 }
    /^NAMESPACE=/ { namespace=$2 }
    END {
      row("Absolute folder containing release image archives", folder)
      row("HTTPS port [443]", https)
      row("HTTP redirect port [8081]", http)
      row("Bind HTTP redirect to 127.0.0.1 only", loopback=="true" ? "Yes" : "No")
      row("Enable GPU content inspection", gpu=="true" ? "Yes" : "No")
      row("Detected GPU", devices)
      if (devices != "" && devices == gpu_uuid) row("GPU numbers, comma separated [1]", 1)
      row("LLM gateway memory in GB (minimum 2) [8]", memory)
      row("Log retention storage budget in GB (minimum 8) [16]", retention)
      row("Service log level", level)
      row("Deployment namespace [fortiaigate]", namespace)
      print "FAIG_END"
    }
  ' "$1"
}

install_faig() {
  local build=$1 domain=$2 definition=state/deployment/.env
  local release="$HOME/faig/$build" meta=state/deployment/.faig-deploy.meta
  local target="8.0.3-$build" url="FORTIAIGATE_EXTERNAL_URL=https://admin.$domain"
  echo " ▪ Checking saved deployment configuration for $target"
  if [[ -f $meta && ! -s $definition ]]; then
    echo "Existing deployment metadata without configuration. Restore .env before continuing." >&2
    return 1
  fi
  if [[ ! -f $definition ]]; then
    echo " ▪ Running the FortiAIGate setup wizard"
    expect assistant.exp configure "$release" "$target"
  else
    expect assistant.exp preflight "$release" "$target"
    echo " ▪ Existing deployment configuration: $HOME/faig/$definition"
    echo " ▪ Saved setup wizard settings"
  fi
  report_settings "$definition"
  if ! grep -Fxq "FAIG_DEPLOY_BUILD_NUMBER=${build#build}" "$definition" ||
     ! grep -Fxq 'FAIG_DEPLOY_BUILD_VERSION=8.0.3' "$definition" ||
     ! grep -Fxq 'HTTPS_PORT=9443' "$definition" ||
     ! grep -Fxq 'FAIG_DEPLOY_GPU=true' "$definition"; then
    echo "Existing configuration does not match $target, port 9443 and GPU mode. Review $definition." >&2
    return 1
  fi
  if [[ -f $meta ]] && grep -q '^APPLIED_TAG=.' "$meta"; then
    if ! grep -Fxq "APPLIED_TAG=$target" "$meta" || ! grep -Fxq "$url" "$definition"; then
      echo "Installed build or portal URL differs. Existing deployment left unchanged." >&2
      return 1
    fi
    echo " ▪ Checking existing containers and local HTTPS"
    if verify_services; then
      echo " ▪ FortiAIGate $target [verified, already installed]"
      return 0
    fi
    echo " ▪ Recovering existing FortiAIGate services"
    state/deployment/compose.sh up -d
  else
    if grep -Fxq 'FORTIAIGATE_EXTERNAL_URL=https://localhost:9443' "$definition"; then
      sed -i "s|^FORTIAIGATE_EXTERNAL_URL=.*|$url|" "$definition"
    fi
    grep -Fxq "$url" "$definition" || { echo "Unexpected portal URL in $definition" >&2; return 1; }
    echo " ▪ Verifying Docker images for $target"
    expect assistant.exp apply "$release" "$target"
    grep -Fxq "APPLIED_TAG=$target" "$meta" || { echo "Assistant did not confirm $target" >&2; return 1; }
  fi
  local attempt
  echo " ▪ Waiting for GPU loaders, application containers and local HTTPS"
  for ((attempt=1; attempt<=30; attempt++)); do
    if (( attempt % 6 == 0 )); then
      echo " ▪ Still waiting for services (check $attempt of 30)"
    fi
    if verify_services; then
      echo " ▪ FortiAIGate $target [verified]"
      return 0
    fi
    sleep 5
  done
  echo "FortiAIGate is not ready. Check ~/faig/state/deployment/compose.sh ps -a on the VM." >&2
  return 1
}

# Check the actual upstreams before Caddy can accept public portal traffic.
verify_publication() {
  local -a probe=(curl -fsS --retry 30 --retry-all-errors --retry-delay 4 --max-time 10)
  "${probe[@]}" -k https://127.0.0.1:9443/api/v1/setup-status |
    jq -e '.needs_setup == false' >/dev/null || {
      echo "FortiAIGate setup is incomplete or unavailable." >&2
      return 1
    }
  "${probe[@]}" http://127.0.0.1:18080/api/config |
    jq -e '.status == true and .onboarding != true and .features.enable_signup == false' >/dev/null || {
      echo "Open WebUI setup is incomplete or signup is still enabled." >&2
      return 1
    }
}

start_services() {
  local domain=$1 clients=$2 mode=$3 signup=true
  local definition="$HOME/faig/state/deployment/.env"
  grep -qx 'HTTPS_PORT=9443' "$definition" && grep -qx 'FAIG_DEPLOY_GPU=true' "$definition" || {
    echo "Configure HTTPS port 9443 and enable GPU inspection in the assistant." >&2
    return 1
  }
  curl -kfSs --retry 15 --retry-connrefused --retry-delay 4 https://127.0.0.1:9443/ >/dev/null
  if [[ $mode == publish || -f .published ]]; then
    clients=0.0.0.0/0
    signup=false
  fi
  if [[ $mode == publish && ! -f .published ]]; then
    state/deployment/compose.sh restart api
  fi
  [[ -s mcp.token ]] || openssl rand -hex 32 > mcp.token
  export DOMAIN="$domain" CLIENTS="$clients" SIGNUP="$signup"
  MCP_TOKEN=$(cat mcp.token)
  export MCP_TOKEN
  if [[ $signup == false ]]; then
    # Finish disabling signup while the gateway still restricts initial access.
    docker compose -p faig-extras up -d --wait open-webui
    verify_publication
  fi
  docker compose -p faig-extras up -d --wait

  # Check all local upstreams before the caller switches public DNS.
  local -a probe=(curl -fsS --retry 30 --retry-all-errors --retry-delay 4 --max-time 10)
  "${probe[@]}" -k https://127.0.0.1:9443/ >/dev/null
  "${probe[@]}" http://127.0.0.1:18080/health >/dev/null
  "${probe[@]}" -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"faig-check","version":"1"}}}' \
    http://127.0.0.1:8123/mcp | grep -q '"serverInfo"'
  if [[ $mode == publish ]]; then
    touch .published
  fi
}

check_mcp() {
  local domain=$1 response
  # Keep the bearer token on this host. Verify that the proxy reaches a working MCP server.
  response=$(printf 'Authorization: Bearer %s\n' "$(cat mcp.token)" |
    curl -fsS --max-time 20 --resolve "mcp.$domain:443:127.0.0.1" --header @- \
      -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
      -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"faig-check","version":"1"}}}' \
      "https://mcp.$domain/mcp")
  grep -q '"serverInfo"' <<< "$response"
}

# Forward the complete argument list to avoid dropping release parameters.
action=${1:?Missing host operation}
shift
case "$action" in
  prepare) prepare_host "$@" ;;
  stage) stage_release "$@" ;;
  install) install_faig "$@" ;;
  services) start_services "$@" ;;
  check-mcp) check_mcp "$@" ;;
  *) exit 2 ;;
esac
