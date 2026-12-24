#!/bin/bash
#===============================================================================
# SCRIPT NAME:    uploadInvoices.sh
# DESCRIPTION:    Stage the seven synthetic invoices on the existing MCP volume
#===============================================================================
script_dir=$(cd "$(dirname "$0")" && pwd) || exit 1
source "$script_dir/../functions" || exit 1
set -euo pipefail
cd "$script_dir"

echo ""
echo "uploadInvoices.sh - Upload FortiAIGate Demo Invoices"
messageLine
[[ $# == 1 ]] || fail "Usage: $0 kubernetes|compose"
uploadA2AInvoices "$1"
