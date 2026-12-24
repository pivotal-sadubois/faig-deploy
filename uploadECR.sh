#!/bin/bash
#===============================================================================
# SCRIPT NAME:    uploadECR.sh
# DESCRIPTION:    Upload and verify FortiAIgate images with build and native tags
# AUTHOR:         Adrian Sameli / Sacha Dubois, Fortinet
# CREATED:        2026-03-11
# VERSION:        0.4
#===============================================================================
# CHANGE LOG:
# 2026-03-11 sdubois Initial version
# 0.4 Discover release images and verify ECR tags before copying
# 2026-10-17 sdubois Added universal dual-tagging support for all components
#===============================================================================
script_dir=$(cd "$(dirname "$0")" && pwd) || exit 1
source "$script_dir/functions" || exit 1

# ----------------------------------------------------------------------------------------
# Collect Docker archives for the configured build. Older releases include Helm .tar files.
# ----------------------------------------------------------------------------------------
collect_images() {
  local file name
  build=$FAIG_BUILD
  dir=$FAIG_SOURCE_DIR
  [[ $build =~ ^build[0-9]+$ ]] || fail "Invalid FAIG_BUILD: $build"
  [[ -d $dir ]] || fail "Directory not found: $dir"

  shopt -s nullglob
  files=()
  for file in "$dir"/FAIG_*.tar; do
    name=${file##*/}
    [[ -f $file && ! -L $file && -s $file && -r $file ]] || fail "Invalid archive: $name"
    [[ $name == *-"$build"-FORTINET.tar ]] || fail "Unexpected build: $name"
    if tar -tf "$file" | grep -E '(^|/)Chart\.yaml$' >/dev/null; then
      continue
    fi
    files+=("$file")
  done
  (( ${#files[@]} )) || fail "No FAIG image archives in $dir"
}

# Keep the image basename and tag from RepoTags. Archive component names can
# omit product prefixes that Helm requires. Discard only the source registry/path.
read_image() {
  local file=$1 name=${1##*/} manifest config reference image

  manifest=$(tar -xOf "$file" manifest.json)
  reference=$(jq -er '
    if length == 1 and (.[0].RepoTags | length) == 1 then
      .[0].RepoTags[0] | split("/") | last
    else error("Expected one image with one native tag") end' <<< "$manifest")
  image=${reference%:*}
  native=${reference##*:}
  [[ $reference == *:* && $image =~ ^[a-z0-9]+([._-][a-z0-9]+)*$ &&
     $native =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] || fail "Invalid image reference in $name"
  repo="fortiaigate/$image"
  config=$(jq -er '.[0].Config' <<< "$manifest")
  [[ $config =~ ^(blobs/sha256/)?([a-f0-9]{64})(\.json)?$ ]] || fail "Invalid image config in $name"
  digest="sha256:${BASH_REMATCH[2]}"
  [[ $(tar -xOf "$file" "$config" | shasum -a 256 | awk '{print "sha256:" $1}') == "$digest" ]] ||
    fail "Image configuration checksum mismatch in $name"
}

# ----------------------------------------------------------------------------------------
# ECR operations. Create only missing repositories and leave unrelated tags untouched.
# ----------------------------------------------------------------------------------------
ecr() {
  aws ecr "$@" --region "$ECR_REGION"
}

ensure_repository() {
  local result
  if ! result=$(ecr describe-repositories --repository-names "$repo" 2>&1); then
    [[ $result == *"(RepositoryNotFoundException)"* ]] || fail "$result"
    ecr create-repository --repository-name "$repo" >/dev/null
  fi
}

# The image config digest identifies the image and its ordered uncompressed layers.
# ECR's manifest digest can change when skopeo recompresses the archived layers.
fetch_tags() {
  local ids=("imageTag=$build")
  if [[ $native != "$build" ]]; then
    ids+=("imageTag=$native")
  fi
  response=$(ecr batch-get-image --repository-name "$repo" --image-ids "${ids[@]}")
  jq -e 'all(.failures[]?; .failureCode == "ImageNotFound")' <<< "$response" >/dev/null ||
    fail "$(jq -c '.failures' <<< "$response")"
}

matching_manifest() {
  jq -r --arg tag "$1" --arg digest "$digest" '
    .images[] | select(.imageId.imageTag == $tag)
    | select((.imageManifest | fromjson).config.digest == $digest)
    | .imageManifest' <<< "$response"
}

# Reuse a matching manifest in ECR to repair a missing or stale alias without copying layers.
apply_tag() {
  printf '%s' "$2" > "$work/manifest.json"
  ecr put-image --repository-name "$repo" --image-tag "$1" \
    --image-manifest "file://$work/manifest.json" >/dev/null
}

transfer_image() {
  local file=$1 repo native digest response primary alias
  read_image "$file"
  ensure_repository
  fetch_tags
  primary=$(matching_manifest "$build")
  alias=$(matching_manifest "$native")
  if [[ -n $primary && -n $alias ]]; then
    return 10
  fi

  if [[ -z $primary && -n $alias ]]; then
    apply_tag "$build" "$alias"
  elif [[ -z $primary ]]; then
    skopeo copy --quiet "docker-archive:$file" "docker://$registry/$repo:$build"
    fetch_tags
    primary=$(matching_manifest "$build")
    [[ -n $primary ]] || fail "Build tag verification failed for $repo:$build"
  fi
  if [[ $native != "$build" && -z $alias ]]; then
    apply_tag "$native" "$primary"
  fi

  fetch_tags
  primary=$(matching_manifest "$build")
  alias=$(matching_manifest "$native")
  [[ -n $primary && -n $alias ]] || fail "Tag verification failed for $repo ($build, $native)"
}

# Replace deployment state only after the full release has been verified.
save_ecr_state() {
  local tmp
  tmp=$(mktemp "$HOME/.faig/ecr-upload.stat.XXXXXX")
  {
    printf 'export ECR_FORTIAIGATE_REPOSITORY=%q\n' "$registry"
    printf 'export FAIG_BUILD=%q\n' "$build"
    printf 'export FAIG_SOURCE_DIR=%q\n' "$dir"
    printf 'export ECR_REGION=%q\n' "$ECR_REGION"
  } > "$tmp"
  mv "$tmp" "$HOME/.faig/ecr-upload.stat"
}

# ----------------------------------------------------------------------------------------
# Manage the same FortiAIGate repository namespace used by the uploader.
# ----------------------------------------------------------------------------------------
usage() {
  cat <<EOF
Usage: ${0##*/} OPTION

  --upload   Upload or verify the configured release
  --dry-run  Preview local images and tags offline
  --list     List fortiaigate/ repositories in ECR_REGION
  --delete   Confirm deletion of the listed repositories and all their tags
EOF
}

delete_repository() {
  ecr delete-repository --repository-name "$1" --force >/dev/null
}

manage_repositories() {
  local targets
  targets=$(ecr describe-repositories --output json |
    jq -r '.repositories[].repositoryName | select(startswith("fortiaigate/"))' | sort)
  manageReleaseTargets "$1" "ECR repositories in $ECR_REGION (all builds)" "$targets" delete_repository
}

# ------------------------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------------------
echo ""
echo "uploadECR.sh - Upload FortiAIgate Images to ECR"
echo "by Adrian Sameli / Sacha Dubois, Fortinet"
messageLine

[[ $# -le 1 ]] || { usage >&2; exit 2; }
action=${1:---help}
set -o pipefail
case "$action" in
  -h|--help) usage; exit 0 ;;
  --upload|--dry-run)
    checkLocalConfig upload-ecr || exit 1
    collect_images ;;
  --list|--delete)
    checkLocalConfig ecr || exit 1
    if [[ $action == --delete && ! -f "$HOME/.faig/ecr-upload.stat" ]]; then
      fail "Missing ~/.faig/ecr-upload.stat. Run ./uploadECR.sh --upload first."
    fi ;;
  *) usage >&2; exit 2 ;;
esac

if [[ $action == --dry-run ]]; then
  set -e
  messageTitle "FAIG ($build) Images from $dir"
  for file in "${files[@]}"; do
    read_image "$file"
    printf ' ▪ %-36s %s  %s\n' "$repo" "$build" "$native"
  done
  exit 0
fi

verifyOrLoginSSO
if [[ $action == --upload ]]; then
  verifyCLIutils registry
else
  verifyCLIutils remote
fi
verifyAWScredentials
[[ $AWS_ACCOUNT =~ ^[0-9]{12}$ ]] || fail "Could not verify AWS account"

set -e
umask 077
export AWS_PROFILE AWS_DEFAULT_OUTPUT=json AWS_PAGER=""
if [[ $action != --upload ]]; then
  manage_repositories "$action"
  exit 0
fi

registry="$AWS_ACCOUNT.dkr.ecr.$ECR_REGION.amazonaws.com"
ecr get-login-password | skopeo login --username AWS --password-stdin "$registry" >/dev/null

messageTitle "AWS ECR Registry Settings"
echo " ▪ ECR Registry .......: $registry"
echo " ▪ ECR Region .........: $ECR_REGION"
echo " ▪ ECR Build Tag ......: $build"
run_uploads transfer_image "Uploading FAIG ($build) Images from $dir" "${files[@]}"
save_ecr_state
