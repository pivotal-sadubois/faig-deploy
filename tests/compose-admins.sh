#!/bin/bash
# No network access or real credentials. Exercise onboarding and recovery via fake curl.
set -eo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
source "$root/functions"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export HOME="$work"
state=$work domain=demo.example.org ip=192.0.2.1 mode=deploy
mkdir -p "$HOME/.faig/licenses"
umask 077
FAIG_DEMO_ADMIN=admin@fortidemo.ch
FAIG_DEMO_PASSWORD="Sample!1"
for name in C B A; do echo demo > "$HOME/.faig/licenses/$name.lic"; done
echo '[]' > "$work/licenses"
sleep() { :; }
curl() {
  local url=${!#} serial
  if [[ ${platform:-} == eks ]]; then
    local portal=${url#https://}
    portal=${portal%%.*}
    [[ "$*" == *"--connect-to $portal.$domain:443:$portal.eu-north-1.elb.amazonaws.com:443"* ]] || return 1
    if [[ "$*" == *"-o /dev/null"* ]]; then return 0; fi
  fi
  case "$url" in
    */setup-status)
      if [[ -f $work/admin ]]; then echo '{"needs_setup":false}'; else echo '{"needs_setup":true}'; fi ;;
    */api/config)
      if [[ -f $work/webui ]]; then
        printf '{"status":true,"features":{"enable_signup":%s}}\n' "${signup:-false}"
      else echo '{"status":true,"onboarding":true}'; fi ;;
    */setup|*/signup|*/login)
      echo "${url##*/}" >> "$work/writes"
      case "$url" in
        */setup)
          jq -e '.password=="Sample!1" and .email=="admin@fortidemo.ch" and .organization_name=="Fortidemo" and .externalUrl=="https://admin.demo.example.org"' >/dev/null || return 1
          touch "$work/admin" ;;
        */login) jq -e '.username=="admin@fortidemo.ch"' >/dev/null || return 1 ;;
        */signup)
          jq -e '.password=="Sample!1" and .email=="admin@fortidemo.ch"' >/dev/null || return 1
          touch "$work/webui"
          echo '{"role":"admin","email":"admin@fortidemo.ch"}' ;;
      esac ;;
    */user) echo '{"role":"super_admin"}' ;;
    */csrf-token) echo '{"csrf_token":"private"}' ;;
    */admin/licenses)
      grep -qx 'X-CSRF-Token: private' || return 1
      while [[ $1 != -F ]]; do shift; done
      serial=${2##*/}; serial=${serial%.lic}
      echo "$serial" >> "$work/writes"
      jq --arg id "$serial" '.+[{serialNumber:$id,status:"Active"}]' "$work/licenses" > "$work/next"
      mv "$work/next" "$work/licenses"
      jq '.[-1:]' "$work/licenses" ;;
    */licenses)
      jq --argjson enabled "${enabled:-true}" '{mapping:[{gpu:"one"},{gpu:"two"}],licenses:.,scanningEnabled:($enabled and length>=2)}' "$work/licenses" ;;
    *) return 2 ;;
  esac
}
if FAIG_DEMO_ADMIN= FAIG_DEMO_PASSWORD= verifyDemoCredentials 2>"$work/missing"; then exit 1; fi
grep -q FAIG_DEMO_ADMIN "$work/missing"
grep -q FAIG_DEMO_PASSWORD "$work/missing"
if FAIG_DEMO_PASSWORD= verifyDemoCredentials 2>"$work/missing"; then exit 1; fi
if grep -q FAIG_DEMO_ADMIN "$work/missing"; then exit 1; fi
grep -q FAIG_DEMO_PASSWORD "$work/missing"
if FAIG_DEMO_PASSWORD=Password1 verifyDemoCredentials 2>/dev/null; then exit 1; fi
if FAIG_DEMO_ADMIN= verifyDemoCredentials 2>/dev/null; then exit 1; fi
verifyDemoCredentials
showFAIGLicenseFailure '{"licenseServiceAvailable":true,"scanningEnabled":false,
  "licenses":[{"serialNumber":"PRIVATE0092","status":"Invalid","edition":"standard","endDate":"2027-03-20"}],
  "mapping":[{"gpu":"one","serialNumber":null}]}' "$HOME/.faig/licenses" 2>"$work/invalid"
grep -Fq '...0092 | standard | Invalid | end date 2027-03-20' "$work/invalid"
grep -q '0 of 1' "$work/invalid"
if grep -q PRIVATE "$work/invalid"; then exit 1; fi
if enabled=false configureFAIGAdmins > "$work/out" 2>&1; then exit 1; fi
grep -q 'Scanning enabled .*false' "$work/out"
[[ $(cat "$work/writes") == $'setup\nA\nB' ]]
configureFAIGAdmins >> "$work/out"
[[ $(cat "$work/writes") == $'setup\nA\nB\nlogin\nsignup' ]]
configureFAIGAdmins >> "$work/out"
[[ $(wc -l < "$work/writes") -eq 5 ]]
if grep -Eq 'Sample!1|private' "$work/out"; then exit 1; fi
echo "Verified restricted setup, two GPU licenses, delayed activation, resume and no repeated writes"

# Replace the first license after removing it in the portal. A pending upload
# of the same serial must still block any automatic retry.
(
  pending="$work/replacement.pending"
  FAIG_LICENSE_DIR="$work/replacement"
  mkdir "$FAIG_LICENSE_DIR"
  echo demo > "$FAIG_LICENSE_DIR/NEW3225.lic"
  echo '0 1 OLD0092' > "$pending.upload"
  faigPortalRequest() {
    case "$2" in
      */csrf-token) echo '{"csrf_token":"test"}' ;;
      */admin/licenses)
        [[ ${!#} == "files=@$FAIG_LICENSE_DIR/NEW3225.lic" ]] || return 1
        cat >/dev/null
        echo upload >> "$work/imports"
        echo '[{"serialNumber":"NEW3225"}]' ;;
      */licenses)
        if [[ -f $work/imports ]]; then
          echo '{"licenseServiceAvailable":true,"mapping":[{"gpu":"one"}],"licenses":[{"serialNumber":"NEW3225","status":"Active"}],"scanningEnabled":true}'
        else
          echo '{"licenseServiceAvailable":true,"mapping":[{"gpu":"one"}],"licenses":[],"scanningEnabled":false}'
        fi ;;
    esac
  }
  installFAIGLicenses
  [[ ! -e $pending.upload && $(cat "$work/imports") == upload ]]
  rm "$work/imports"
  echo '0 1 NEW3225' > "$pending.upload"
  if installFAIGLicenses > "$work/retry" 2>&1; then exit 1; fi
  [[ ! -e $work/imports && -e $pending.upload ]]
)
echo "Verified serial replacement and duplicate upload protection"

# Repeat through the two distinct EKS load balancers. No real kubectl calls.
ROUTE53_DOMAIN=$domain FAIG_OPERATOR_CIDR=192.0.2.9/32 FAIG_LICENSE_DIR="$HOME/.faig/licenses"
prepareEKSAccess
mkdir "$work/chart"
echo 'global: {}' > "$work/chart/values.yaml"
prepareEKSChartLicenses "$work/chart" > "$work/values"
[[ $EKS_LICENSE_MODE == api && ! -s $work/values && ! -d $work/chart/files ]]
kubectl() {
  local portal
  case "$*" in
    "get namespace fortiaigate "*) echo abcd-1234 ;;
    *"get ingress "*)
      case "$2" in fortiaigate) portal=admin ;; open-webui) portal=webui ;; *) return 1 ;; esac
      jq -n --arg host "$portal.$domain" --arg cidr "$EKS_SETUP_CIDR" --arg alb "$portal.eu-north-1.elb.amazonaws.com" '
        {spec:{rules:[{host:$host}]},metadata:{annotations:{"alb.ingress.kubernetes.io/inbound-cidrs":$cidr}},
        status:{loadBalancer:{ingress:[{hostname:$alb}]}}}' ;;
    *"annotate ingress "*"inbound-cidrs=0.0.0.0/0"*) echo "$2" >> "$work/public" ;;
    *) return 1 ;;
  esac
}
rm "$work/admin" "$work/webui" "$work/writes"
echo '[]' > "$work/licenses"
if signup=true configureEKSPortals >"$work/out" 2>&1; then exit 1; fi
[[ ! -e $work/public && $(cat "$work/writes") == $'setup\nA\nB\nsignup' ]]
configureEKSPortals
[[ $(cat "$work/public") == $'fortiaigate\nopen-webui' && $(wc -l < "$work/writes") -eq 4 ]]
echo "Verified EKS setup, signup guard, separate ALBs and publication on retry"

# Publication must fail closed even if the local setup check passed earlier.
sed -n '/^verify_publication() {/,/^}/p' "$root/config/aws-compose/host.sh" > "$work/verify"
source "$work/verify"
curl() {
  case "${!#}" in
    */setup-status) printf '{"needs_setup":%s}\n' "${needs_setup:-false}" ;;
    */config) printf '{"status":true,"features":{"enable_signup":%s}}\n' "${signup:-false}" ;;
    *) return 1 ;;
  esac
}
verify_publication
if needs_setup=true verify_publication 2>/dev/null; then exit 1; fi
if signup=true verify_publication 2>/dev/null; then exit 1; fi
echo "Verified both publication checks"
