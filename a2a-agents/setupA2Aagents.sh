#!/bin/bash
#===============================================================================
# SCRIPT NAME:    setupA2Aagents.sh
# DESCRIPTION:    Deploy Invoice Assistant and Payment Approval on an existing host
#===============================================================================
script_dir=$(cd "$(dirname "$0")" && pwd) || exit 1
source "$script_dir/../functions" || exit 1
set -euo pipefail
cd "$script_dir"

echo ""
echo "setupA2Aagents.sh - Deploy FortiAIGate A2A Demo Agents"
messageLine

[[ ( $# == 2 || ( $# == 3 && "$3" == mcp ) ) && ( "$2" == direct || "$2" == bridge || "$2" == gateway ) ]] || \
  fail "Usage: $0 kubernetes|compose|local direct|gateway|bridge [mcp]"

messageTitle "A2A Deployment Settings"
echo " ▪ Platform ...........: $1"
echo " ▪ Route ..............: $2"
echo " ▪ Invoice source .....: ${3:-bundled}"
case "$1" in
  kubernetes) deployA2AKubernetes "$2" "${3:-}" ;;
  compose)    deployA2ACompose "$2" "${3:-}" ;;
  local)      [[ "$2" == direct ]] || fail "Local rehearsal supports direct mode only"
              startA2ALocal "${3:-}"
              exit 0 ;;
  *)          fail "Choose kubernetes, compose or local" ;;
esac
echo " ▪ Demo ...............: ./runDemo.sh normal"
