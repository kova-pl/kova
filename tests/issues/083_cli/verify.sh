#!/usr/bin/env bash
set -euo pipefail

fixtures=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$fixtures/../../.." && pwd)
compiler=$(command -v "${1:-kova}")
scratch=$(mktemp -d "${TMPDIR:-/tmp}/keel-iss83.XXXXXX")
trap 'rm -rf "$scratch"' EXIT

# The compiler searches its installed std first. Use this worktree's sources.
mkdir "$scratch/bin"
cp "$compiler" "$scratch/bin/kova"
for bridge in libkova_llvm_bridge.dylib libkova_llvm_bridge.so kova_llvm_bridge.dll; do
    if [[ -f "$(dirname "$compiler")/$bridge" ]]; then
        cp "$(dirname "$compiler")/$bridge" "$scratch/bin/"
    fi
done
cp -R "$root/core" "$root/runtime" "$root/std" "$scratch/"
kova="$scratch/bin/kova"
export KEEL_INSTALLED_ROOT="$scratch" KEEL_SOURCE_ROOT="$scratch"
export KEEL_STD_DIR="$scratch/std" KOVA_STD_DIR="$scratch/std"
unset KOVA_COMPLETE MYAPP_CONFIG PORT

expect_output() {
    local expected=$1
    shift
    "$@" > "$scratch/actual"
    printf '%s' "$expected" > "$scratch/expected"
    diff -u "$scratch/expected" "$scratch/actual"
}

verify_mode() {
    for fixture in matches tables completion; do
        "$kova" test "$fixtures/$fixture.kova" "$@"
    done
    for fixture in matches tables; do
        "$kova" run "$fixtures/$fixture.kova" "$@"
    done
    expect_output $'application side effect\n' "$kova" run "$fixtures/completion.kova" "$@" -- s --package done
    expect_output $'packages/api v2\npackages/api-tests\n' \
        env KOVA_COMPLETE=bash "$kova" run "$fixtures/completion.kova" "$@" -- s --package packages/api
    expect_output $'--package=packages/api v2\n--package=packages/api-tests\n' \
        env KOVA_COMPLETE=zsh "$kova" run "$fixtures/completion.kova" "$@" -- s --package=packages/api
    expect_output $'packages/api v2\tworkspace package\npackages/api-tests\ttests\n' \
        env KOVA_COMPLETE=fish "$kova" run "$fixtures/completion.kova" "$@" -- s --package packages/api
    expect_output '' env KOVA_COMPLETE=bash "$kova" run "$fixtures/completion.kova" "$@" -- s --package missing
}

for fixture in matches tables completion; do
    "$kova" check "$fixtures/$fixture.kova"
done
verify_mode
verify_mode --sanitize=mem

for fixture in std_cli_pro_demo std_t0_ergo_demo std_ergonomics_demo; do
    "$kova" run "$root/tests/fixtures/$fixture.kova"
    "$kova" run "$root/tests/fixtures/$fixture.kova" --sanitize=mem
done

app="$scratch/bin/issue83-cli"
"$kova" build "$fixtures/completion.kova" -Oz -o "$app"
candidates=$'packages/api v2\npackages/api-tests\n'
"$app" completion bash > "$scratch/completion.bash"
expect_output $'packages/api\\ v2\npackages/api-tests\n' bash --noprofile --norc -c '
    source "$1"
    COMP_WORDS=("$2" s --package packages/api)
    COMP_CWORD=3
    _issue83_cli_completions "$2" packages/api --package
    printf "%s\n" "${COMPREPLY[@]}"
' bash "$scratch/completion.bash" "$app"
expect_output $'\\~/item\n' bash --noprofile --norc -c '
    source "$1"
    COMP_WORDS=("$2" s --dest "~/")
    COMP_CWORD=3
    _issue83_cli_completions "$2" "~/" --dest
    printf "%s\n" "${COMPREPLY[@]}"
' bash "$scratch/completion.bash" "$app"
cat > "$scratch/emit_static_bash.kova" <<'KOVA_EOF'
import std.cli
import std.mem.{ByteSize, ArenaMgr}

fn main() -> void {
    let arena = ArenaMgr.create(ByteSize.b(131072))
    defer arena.destroy()
    with (mem: arena) {
        let cmd = Command.new("demo")
            .subcommand(Command.new("run").alias("two words; *").alias("a[b]c"))
        print_str(cmd.completion_script(Shell.Bash))
    }
}
KOVA_EOF
"$kova" run "$scratch/emit_static_bash.kova" > "$scratch/static_completion.bash"
python3 "$fixtures/verify_bash.py" "$BASH" "$scratch/completion.bash" "$app" "$scratch/static_completion.bash"

if command -v zsh > /dev/null; then
    "$app" completion zsh > "$scratch/completion.zsh"
    zsh_completion() {
        zsh -f -c '
            compdef() { :; }
            compadd() { shift; printf "%s\n" "$@"; }
            source "$1"
            words=("$2" s --package "$3")
            CURRENT=4
            PREFIX="$3"
            _issue83_cli
        ' zsh "$scratch/completion.zsh" "$app" "$1"
    }
    expect_output "$candidates" zsh_completion packages/api
    expect_output '' zsh_completion missing
fi

if command -v fish > /dev/null; then
    "$app" completion fish > "$scratch/completion.fish"
    expect_output $'packages/api v2\tworkspace package\npackages/api-tests\ttests\n' \
        env PATH="$scratch/bin:$PATH" fish --no-config -c '
            source $argv[1]
            complete -C "issue83-cli s --package packages/api"
        ' "$scratch/completion.fish"
fi
