#!/usr/bin/env bash
# Prepare the runtime files the v0.2 containers mount (D-176). Run before
# `docker compose -f deploy/v02/compose.yaml up`. Safe to re-run: it resets every
# config to its normal variant.
#
#   scripts/setup-runtime-v02.sh
#
# Creates runtime/v02/{gateway,checker,retriever}/ owned by the current user and
# copies the normal gateway config, checker policy and retriever index into them.
# The containers mount those directories read-only; the injector replaces the
# files for faults G09 and G15. Also creates out/loadgen/ (D-105).
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
src="$repo_root/deploy/v02"
rt="$repo_root/runtime/v02"

owned_or_fail() {
    local path="$1"
    if [[ -e "$path" && ! -O "$path" ]]; then
        echo "error: $path exists but is not owned by $(id -un). Fix once with:" >&2
        echo "       sudo chown -R $(id -un):$(id -gn) $path" >&2
        exit 1
    fi
}

for path in "$repo_root/runtime" "$rt" "$repo_root/out" "$repo_root/out/loadgen"; do
    owned_or_fail "$path"
done

install_atomic() {
    local from="$1" dir="$2" name="$3"
    owned_or_fail "$dir"
    mkdir -p "$dir"
    chmod 755 "$dir"
    local tmp
    tmp="$(mktemp "$dir/.cfg-XXXXXX")"
    cp "$from" "$tmp"
    chmod 644 "$tmp"
    mv -f "$tmp" "$dir/$name"
    echo "  $dir/$name"
}

mkdir -p "$rt"
chmod 755 "$repo_root/runtime" "$rt"
echo "runtime ready:"
install_atomic "$src/gateway/gateway.yaml" "$rt/gateway" gateway.yaml
install_atomic "$src/checker/policy.yaml" "$rt/checker" policy.yaml
install_atomic "$src/retriever/index.yaml" "$rt/retriever" index.yaml

mkdir -p "$repo_root/out/loadgen"
chmod 1777 "$repo_root/out/loadgen"
