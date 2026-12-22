#!/bin/sh
# Smoke-test every built-in command while a deliberately unusable python3 is
# first on PATH. This catches accidental fallback to tools/lsp/*.py or Python
# command wrappers during CLI startup and help dispatch.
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

for command in init check build test fmt lint doc lsp; do
    PATH="$tmp/bin:$PATH" "$kova" "$command" --help >"$tmp/$command.log" 2>&1
done

grep -q 'lsp: driver_lsp_run_stdio' "$root/compiler/kova_s1.kova"
if grep -R -nE 'tools/lsp/.*\.py|lsp.*python3|python3.*lsp' "$root/compiler" --include='*.kova'; then
    echo "compiler contains a Python LSP fallback" >&2
    exit 1
fi
