#!/bin/bash
#===============================================================================
# SCRIPT NAME:    runDemo.sh
# DESCRIPTION:    Ask Invoice Assistant to send a synthetic invoice for review
#===============================================================================
script_dir=$(cd "$(dirname "$0")" && pwd) || exit 1
source "$script_dir/../functions" || exit 1
set -euo pipefail

[[ $# -le 1 ]] || fail "Usage: $0 [scenario]"
messageTitle "Invoice Assistant - A2A Payment Review"
sendA2AInvoice "${1:-normal}"
