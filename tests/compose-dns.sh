#!/bin/bash
# Offline Route 53 tests for the shared EKS and Compose DNS functions.
set -eo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
source "$root/functions"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
AWS_PROFILE=demo
ROUTE53_REGION=eu-west-1

names=(admin.example.org webui.example.org mcp.example.org)
address=192.0.2.80

aws() {
  [[ " $* " == *" --region $ROUTE53_REGION "* ]] || return 1
  case "$*" in
    *list-resource-record-sets*) cat "$work/zone" ;;
    *change-resource-record-sets*)
      while [[ "$1" != --change-batch ]]; do shift; done
      printf '%s\n' "$2" > "$work/batch"
      echo write >> "$work/log"
      jq --argjson batch "$2" '
        reduce $batch.Changes[] as $c (.;
          if $c.Action == "DELETE" then
            if (.ResourceRecordSets | index($c.ResourceRecordSet)) == null then error("record changed")
            else .ResourceRecordSets -= [$c.ResourceRecordSet] end
          elif $c.Action == "CREATE" then .ResourceRecordSets += [$c.ResourceRecordSet]
          else error("unexpected action") end)
      ' "$work/zone" > "$work/changed" || return 1
      mv "$work/changed" "$work/zone"
      echo /change/test ;;
    *'wait resource-record-sets-changed'*) echo wait >> "$work/log" ;;
    *) echo "Unexpected call $*" >&2; return 2 ;;
  esac
}

cat > "$work/zone" <<'JSON'
{"ResourceRecordSets":[
  {"Name":"admin.example.org.","Type":"CNAME","TTL":300,"ResourceRecords":[{"Value":"k8s-old.elb.amazonaws.com."}]},
  {"Name":"webui.example.org.","Type":"CNAME","TTL":300,"ResourceRecords":[{"Value":"k8s-web.elb.amazonaws.com"}]},
  {"Name":"unrelated.example.org.","Type":"A","TTL":300,"ResourceRecords":[{"Value":"192.0.2.50"}]}
]}
JSON
updateRoute53Records ZTEST A "$address" "$work" "${names[@]}"
jq -e '.Changes | length == 5' "$work/batch" >/dev/null
jq -e 'length == 2' "$work"/route53-before-compose.* >/dev/null
jq -e --arg ip "$address" '[.ResourceRecordSets[] | select(.Type=="A" and .ResourceRecords[0].Value==$ip)] | length==3' "$work/zone" >/dev/null
updateRoute53Records ZTEST A "$address" "$work" "${names[@]}"
[[ $(cat "$work/log") == $'write\nwait' ]]

# A later EKS deployment takes one name back. Teardown must leave it alone.
updateRoute53Records ZTEST CNAME new.elb.amazonaws.com "" admin.example.org
updateRoute53Records ZTEST A 192.0.2.81 "" mcp.example.org
updateRoute53Records ZTEST REMOVE "$address" "$work" "${names[@]}"
jq -e '.Changes | length==1 and .[0].ResourceRecordSet.Name=="webui.example.org."' "$work/batch" >/dev/null
jq -e '.ResourceRecordSets | length==3 and any(.[]; .Name=="unrelated.example.org.")' "$work/zone" >/dev/null

# Reject a complex name before changing any of the other endpoints.
for record in '{"Type":"AAAA"}' '{"Type":"A","AliasTarget":{}}' '{"Type":"A","Weight":1}' \
  '{"Type":"A","ResourceRecords":[{"Value":"192.0.2.1"},{"Value":"192.0.2.2"}]}'; do
  jq -n --argjson r "$record" '{ResourceRecordSets:[$r + {Name:"admin.example.org."}]}' > "$work/zone"
  : > "$work/log"
  if updateRoute53Records ZTEST A "$address" "$work" "${names[@]}" 2>"$work/error"; then exit 1; fi
  [[ ! -s "$work/log" ]]
done
echo "Verified migration, creation, repeat deployment, EKS switch, teardown and protected records"

# Run just the endpoint orchestration with fake SSH, HTTPS and DNS calls.
sed -n '/^start_endpoints() {/,/^}/p' "$root/deployFAIG_AWS_DockerCompose.sh" > "$work/endpoints.sh"
source "$work/endpoints.sh"
configureFAIGAdmins() { echo admins >> "$work/order"; return "${admin_status:-0}"; }
mode=deploy domain=example.org operator=192.0.2.1/32 ip=$address state=$work ROUTE53_HOSTED_ZONE_ID=ZTEST
remote() {
  if [[ $1 == test ]]; then return "${published_status:-1}"; fi
  if [[ "$3" == services ]]; then
    echo "Container noisy Creating" >&2
    echo "$6" >> "$work/order"
    return "$ready"
  fi
}
updateRoute53Records() { echo dns >> "$work/order"; echo "DELETE old record"; }
curl() {
  echo https >> "$work/order"
  echo "curl: (35) TLS connect error" >&2
  echo "${code:-401}"
  return "${tls_status:-0}"
}
ready=1
if start_endpoints > /dev/null 2>"$work/errors"; then exit 1; fi
grep -q 'Container noisy' "$work/errors"
[[ $(cat "$work/order") == deploy ]]
: > "$work/order"
ready=0
start_endpoints >"$work/summary" 2>&1
if grep -Eq 'Container noisy|DELETE old|TLS connect error' "$work/summary"; then exit 1; fi
grep -Fq "https://admin.$domain [verified]" "$work/summary"
tail -n 5 "$work/summary" | grep -Fq 'FortiAIgate Installation Successfully Completed'
grep -Fxq "=> Management Interface...: https://admin.$domain/ui" "$work/summary"
grep -Fxq "=> User Web UI ...........: https://webui.$domain" "$work/summary"
if grep -Fq -- "--publish" "$work/summary"; then exit 1; fi
[[ $(paste -sd, "$work/order") == deploy,dns,https,https,admins,publish,https,https,https ]]
: > "$work/order"
if admin_status=1 start_endpoints >"$work/failure" 2>&1; then exit 1; fi
[[ $(paste -sd, "$work/order") == deploy,dns,https,https,admins ]]
: > "$work/order"
published_status=0 start_endpoints >"$work/public" 2>&1
grep -Fq "Both login pages are public" "$work/public"
if grep -Fq -- '--publish' "$work/public"; then exit 1; fi
[[ $(paste -sd, "$work/order") == deploy,dns,https,https,https ]]
result=0
tls_status=35 start_endpoints >"$work/failure" 2>&1 || result=$?
[[ $result == 35 ]]
grep -q 'TLS connect error' "$work/failure"
if code=200 start_endpoints >"$work/failure" 2>&1; then exit 1; fi
grep -q 'Expected HTTP 401' "$work/failure"
echo "Verified service startup precedes DNS and HTTPS checks"
