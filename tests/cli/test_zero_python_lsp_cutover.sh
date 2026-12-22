#!/bin/sh
# Smoke-test every built-in command while a deliberately unusable python3 is
# first on PATH. This catches accidental fallback to tools/lsp/*.py or Python
# command wrappers during CLI startup and a broken real stdio LSP session.
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
kova=${KOVA_BIN:-"$root/build/kova"}
test -x "$kova"

tmp=$(mktemp -d "${TMPDIR:-/tmp}/kova-zero-python.XXXXXX")
trap 'rm -rf "$tmp"' EXIT HUP INT TERM
mkdir "$tmp/bin"
cat > "$tmp/bin/python3" <<'EOF'
#!/bin/sh
echo "python3 fallback invoked" >&2
exit 97
EOF
chmod +x "$tmp/bin/python3"

for command in init check build test fmt lint doc; do
    PATH="$tmp/bin:$PATH" "$kova" "$command" --help >"$tmp/$command.log" 2>&1
done

initialize='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"capabilities":{}}}'
shutdown='{"jsonrpc":"2.0","id":2,"method":"shutdown","params":null}'
exit_request='{"jsonrpc":"2.0","method":"exit"}'
{
    printf 'Content-Length: %s\r\n\r\n%s' "${#initialize}" "$initialize"
    printf 'Content-Length: %s\r\n\r\n%s' "${#shutdown}" "$shutdown"
    printf 'Content-Length: %s\r\n\r\n%s' "${#exit_request}" "$exit_request"
} | PATH="$tmp/bin:$PATH" "$kova" lsp >"$tmp/lsp.log" 2>&1

grep -Eq 'Content-Length: [0-9]+' "$tmp/lsp.log"
grep -Eq '\{"jsonrpc":"2\.0","id":1,"result":' "$tmp/lsp.log"
grep -Eq '\{"jsonrpc":"2\.0","id":2,"result":null\}' "$tmp/lsp.log"

grep -q 'lsp: driver_lsp_run_stdio' "$root/compiler/kova_s1.kova"
if grep -R -nE 'tools/lsp/.*\.py|lsp.*python3|python3.*lsp' "$root/compiler" --include='*.kova'; then
    echo "compiler contains a Python LSP fallback" >&2
    exit 1
fi
