#!/bin/bash
# Exercise the installer messages without touching the user's Python or network.
set -eo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
source "$root/functions"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
export HOME="$work"
mkdir bin
export PATH="$work/bin:$PATH"

# Missing Python must stop before making any changes.
if PATH="$work/bin" prepareRestoreEnvironment >output 2>&1; then exit 1; fi
grep -q 'python3 -m venv .venv' output

# Simulate creation and a missing dependency. Fail the first pip call.
cat > bin/python3 <<'STUB'
#!/bin/bash
if [[ $1 == -m && $2 == venv ]]; then
  mkdir -p .venv/bin
  cp "$0" .venv/bin/python
elif [[ $1 == -m && $2 == pip ]]; then
  [[ -f allow-install ]] || exit 1
  touch installed
elif [[ $2 == "import yaml"* ]]; then
  test -f installed
fi
STUB
chmod +x bin/python3
if prepareRestoreEnvironment >output 2>&1; then exit 1; fi
grep -q 'Creating Python environment' output
grep -q 'pip install -r requirements.txt' output
touch allow-install
prepareRestoreEnvironment >output
grep -q 'Installing restore dependencies' output
prepareRestoreEnvironment >output
test ! -s output
echo "Verified missing Python, failed dependency install, retry and reuse"
