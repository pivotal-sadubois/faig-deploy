#!/bin/bash
#===============================================================================
# SCRIPT NAME:    uploadS3.sh
# DESCRIPTION:    Upload FortiAIgate release files to Amazon S3 by build
# AUTHOR:         Sacha Dubois, Fortinet
# CREATED:        2026-12-22
# VERSION:        0.3
#===============================================================================
# CHANGE LOG:
# 0.3 Private, resumable Bash uploads with verified checksum skips
# 2026-12-22 sdubois Adapted uploadECR.sh for S3 release uploads
#===============================================================================
script_dir=$(cd "$(dirname "$0")" && pwd) || exit 1
source "$script_dir/functions" || exit 1

# ----------------------------------------------------------------------------------------
# Read the configured defaults and resolve the requested build directory.
# ----------------------------------------------------------------------------------------
usage() {
  cat <<EOF
Usage: ${0##*/} OPTION [--bucket NAME]

  --upload   Upload or verify the configured release
  --dry-run  Preview local files offline
  --list     List release files under FAIG_BUILD/
  --delete   Confirm deletion of those files only, keeping the bucket
EOF
}

configure_upload() {
  action=${1:---help}
  case "$action" in
    -h|--help) [[ $# -le 1 ]] || { usage >&2; exit 2; }
               usage; exit 0 ;;
    --upload|--dry-run) operation=upload-s3 ;;
    --list|--delete) operation=s3 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
  if [[ $# != 0 && ( $# != 2 || $1 != --bucket || $2 == -* ) ]]; then
    usage >&2
    exit 2
  fi
  checkLocalConfig "$operation" "${1:-}" || exit 1
  bucket=${2-$S3_BUCKET_NAME}
  bucket=${bucket%/}
  region=$S3_REGION
  build=${FAIG_BUILD:-}
  [[ $bucket =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]] || fail "Provide a bucket name or set S3_BUCKET_NAME"
  [[ $build =~ ^build[0-9]+$ ]] || fail "Set FAIG_BUILD in ~/.faig/config (example: build0082)"

  [[ $operation == upload-s3 ]] || return 0
  dir=${FAIG_SOURCE_DIR%/}
  [[ -d $dir ]] || fail "Directory not found: $dir"
}

# ----------------------------------------------------------------------------------------
# Validate the entire local release before making any changes in AWS.
# ----------------------------------------------------------------------------------------
collect_release_files() {
  local file name incomplete=false
  shopt -s nullglob
  files=()
  for file in "$dir"/FAIG_*; do
    name=${file##*/}
    case "$name" in
      *.download|*.part|*.crdownload|*.tmp)
        echo "Incomplete download: $name" >&2
        incomplete=true
        continue ;;
    esac
    [[ -f $file && ! -L $file ]] || continue
    [[ $name == *-"$build"-FORTINET.* ]] || fail "Unexpected release filename: $name"
    [[ -s $file && -r $file ]] || fail "Empty or unreadable file: $file"
    files+=("$file")
  done
  (( ${#files[@]} )) || fail "No FAIG release files in $dir"
  if $incomplete; then
    fail "Finish downloads before uploading"
  fi
}

# ----------------------------------------------------------------------------------------
# Restrict all bucket operations to the authenticated account.
# ----------------------------------------------------------------------------------------
s3_api() {
  aws s3api "$@" --region "$region" --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT"
}

# Remote operations never create a bucket or change its access settings.
delete_release_file() {
  s3_api delete-object --key "$1" >/dev/null
}

manage_release_files() {
  local targets
  # Match only the uploader's flat release filenames. Ignore nested or unrelated keys.
  targets=$(s3_api list-objects-v2 --prefix "$build/" --output json |
    jq -r --arg build "$build" '.Contents[]?.Key |
      select(test("^" + $build + "/FAIG_[^/]*-" + $build + "-FORTINET[.][^/]*$")) |
      select(test("[[:cntrl:]]") | not)' | sort)
  manageReleaseTargets "$1" "S3 release files in s3://$bucket/$build/" "$targets" delete_release_file
}

ensure_private_bucket() {
  local result settings
  local options=()
  if ! result=$(s3_api head-bucket 2>&1); then
    case "$result" in
      *"(404)"*|*"(NoSuchBucket)"*)
        echo "Creating private bucket $bucket in $region"
        if [[ $region != us-east-1 ]]; then
          options+=(--create-bucket-configuration "LocationConstraint=$region")
        fi
        aws s3api create-bucket --bucket "$bucket" --region "$region" "${options[@]}" >/dev/null
        s3_api wait bucket-exists
        ;;
      *) fail "$result" ;;
    esac
  elif [[ -n $result ]]; then
    jq -e --arg region "$region" '(.BucketRegion // $region) == $region' <<< "$result" >/dev/null ||
      fail "Bucket region does not match $region"
  fi

  if ! settings=$(s3_api get-public-access-block 2>&1); then
    [[ $settings == *"(NoSuchPublicAccessBlockConfiguration)"* ]] || fail "$settings"
    settings='{}'
  fi
  if ! private_settings <<< "$settings"; then
    s3_api put-public-access-block --public-access-block-configuration \
      BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
    s3_api get-public-access-block | private_settings || fail "Could not verify private bucket"
  fi
  messageTitle "AWS S3 Bucket Settings"
  echo " ▪ S3 Bucket Name .....: s3://$bucket"
  echo " ▪ S3 Bucket Access ...: private"
}

private_settings() {
  jq -e '.PublicAccessBlockConfiguration |
    .BlockPublicAcls and .IgnorePublicAcls and .BlockPublicPolicy and .RestrictPublicBuckets' >/dev/null
}

# ----------------------------------------------------------------------------------------
# Reproduce the original AWS CLI multipart ETag for legacy SSE-S3 releases.
# New multipart objects use the same digest-of-digests layout with SHA-256.
# ----------------------------------------------------------------------------------------
multipart_digest() {
  local algorithm=$1 chunk=$2 offset=0
  : > "$work/digests" || return 2
  # Keep the file open across reads. Each dd consumes exactly one original part.
  while (( offset < size )); do
    dd <&3 bs="$chunk" count=1 2>"$work/dd.log" |
      openssl dgst "-$algorithm" -binary >> "$work/digests" || return 2
    offset=$((offset + chunk))
  done 3< "$file" || return 2
  if [[ $algorithm == md5 ]]; then
    openssl dgst -md5 -binary "$work/digests" | xxd -p
  else
    openssl dgst -sha256 -binary "$work/digests" | openssl base64 -A
  fi
}

# Return success for a match, 1 for absent/different, 2 for an AWS or checksum error.
matches_remote() {
  local head digest chunk count algorithm expected actual
  if ! head=$(s3_api head-object --key "$key" --checksum-mode ENABLED 2>&1); then
    case "$head" in
      *"(404)"*|*"(NoSuchKey)"*) return 1 ;;
      *) echo "$head" >&2; return 2 ;;
    esac
  fi
  jq -e '.ContentLength != null and .ETag != null' <<< "$head" >/dev/null || return 2
  [[ $(jq -r '.ContentLength' <<< "$head") == "$size" ]] || return 1
  expected=$(jq -r '.ChecksumSHA256 // empty' <<< "$head") || return 2
  algorithm=sha256
  if [[ -z $expected ]]; then
    [[ $(jq -r '.ServerSideEncryption' <<< "$head") == AES256 ]] || return 1
    algorithm=md5
    expected=$(jq -r '.ETag | fromjson' <<< "$head") || return 2
  fi

  if [[ $expected =~ -([0-9]+)$ ]]; then
    count=${BASH_REMATCH[1]}
    chunk=$(s3_api head-object --key "$key" --part-number 1 --query ContentLength --output text) || return 2
    [[ $chunk =~ ^[1-9][0-9]*$ ]] || return 2
    (( (size + chunk - 1) / chunk == count )) || return 1
    digest=$(multipart_digest "$algorithm" "$chunk") || return 2
    actual="$digest-$count"
  elif [[ $algorithm == md5 ]]; then
    actual=$(openssl dgst -md5 -binary "$file" | xxd -p) || return 2
  else
    actual=$(sha256_base64 "$file") || return 2
  fi
  [[ $actual == "$expected" ]]
}

sha256_base64() {
  openssl dgst -sha256 -binary "$1" | openssl base64 -A
}

# ----------------------------------------------------------------------------------------
# Keep an upload ID per account, bucket and key. Only reuse parts verified by S3.
# ----------------------------------------------------------------------------------------
prepare_multipart() {
  local previous
  checkpoint="$state/${file##*/}.id"
  upload_id=""
  echo '{}' > "$work/previous.json"
  if [[ -s $checkpoint ]]; then
    upload_id=$(cat "$checkpoint")
    if previous=$(s3_api list-parts --key "$key" --upload-id "$upload_id" 2>&1); then
      printf '%s\n' "$previous" > "$work/previous.json"
      return
    fi
    [[ $previous == *"(NoSuchUpload)"* ]] || fail "$previous"
  fi

  upload_id=$(s3_api create-multipart-upload --key "$key" --checksum-algorithm SHA256 \
    --query UploadId --output text)
  printf '%s\n' "$upload_id" > "$checkpoint.tmp"
  mv "$checkpoint.tmp" "$checkpoint"
}

upload_multipart() {
  local checkpoint upload_id number checksum etag
  local total=$(( (size + part_size - 1) / part_size ))
  (( total <= 10000 )) || fail "File exceeds 10,000 parts"
  prepare_multipart
  : > "$work/parts.json"

  for ((number=1; number<=total; number++)); do
    dd if="$file" of="$work/part" bs="$part_size" skip="$((number - 1))" count=1 2>"$work/dd.log" ||
      fail "$(cat "$work/dd.log")"
    checksum=$(sha256_base64 "$work/part")
    etag=$(jq -r --argjson n "$number" --arg sum "$checksum" \
      '.Parts[]? | select(.PartNumber == $n and .ChecksumSHA256 == $sum) | .ETag' "$work/previous.json")
    if [[ -z $etag ]]; then
      etag=$(s3_api upload-part --key "$key" --upload-id "$upload_id" --part-number "$number" \
        --body "$work/part" --checksum-sha256 "$checksum" --query ETag --output text)
    fi
    jq -nc --argjson n "$number" --arg tag "$etag" --arg sum "$checksum" \
      '{PartNumber:$n, ETag:$tag, ChecksumSHA256:$sum}' >> "$work/parts.json"
  done

  jq -s '{Parts:.}' "$work/parts.json" > "$work/manifest.json"
  s3_api complete-multipart-upload --key "$key" --upload-id "$upload_id" \
    --multipart-upload "file://$work/manifest.json" >/dev/null
  rm -f "$checkpoint"
}

# ----------------------------------------------------------------------------------------
# Run each transfer in isolation. A failed file must not prevent later files from running.
# ----------------------------------------------------------------------------------------
transfer_file() {
  local file=$1 key="$build/${1##*/}" size checksum
  local part_size=$((64 * 1024 * 1024))
  size=$(wc -c < "$file" | tr -d ' ')
  if matches_remote; then
    return 10
  elif [[ $? != 1 ]]; then
    fail "Could not check $key"
  fi

  if (( size <= part_size )); then
    checksum=$(sha256_base64 "$file")
    s3_api put-object --key "$key" --body "$file" --checksum-sha256 "$checksum" >/dev/null
  else
    upload_multipart
  fi
  matches_remote || fail "Verification failed for $key"
}
# ----------------------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------------------
echo ""
echo "uploadS3.sh - Upload FortiAIgate Release Files to S3"
echo "by Sacha Dubois, Fortinet"
messageLine

configure_upload "$@"
if [[ $operation == upload-s3 ]]; then
  collect_release_files
fi
if [[ $action == --dry-run ]]; then
  echo "${#files[@]} files from $dir -> s3://$bucket/$build/ ($region)"
  printf '  %s\n' "${files[@]##*/}"
  exit 0
fi

if [[ $operation == upload-s3 ]]; then
  verifyCLIutils s3
else
  verifyCLIutils remote
fi
verifyOrLoginSSO
verifyAWScredentials
[[ $AWS_ACCOUNT =~ ^[0-9]{12}$ ]] || fail "Could not verify AWS account"

set -eo pipefail
umask 077
export AWS_PROFILE AWS_DEFAULT_OUTPUT=json AWS_PAGER=""
if [[ $operation == s3 ]]; then
  manage_release_files "$action"
  exit 0
fi

ensure_private_bucket
state="$HOME/.faig/s3-uploads/$AWS_ACCOUNT/$bucket/$build"
mkdir -p "$state"
run_uploads transfer_file "Uploading FAIG ($build) Files from $dir" "${files[@]}"
