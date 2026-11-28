#!/usr/bin/env bash
# Prepare runtime files the containers mount. Run before `docker compose up`.
# Safe to re-run: it resets the checker policy to the default (normal) policy.
#
#   scripts/setup-runtime.sh
#
# Also creates out/loadgen/ for the load generator log (D-105).
#
# Creates runtime/checker/ owned by the current user and copies
# deploy/checker/policy.yaml into it. The checker container mounts that
# directory read-only; the injector replaces the file in it for fault F6.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
src="$repo_root/deploy/checker/policy.yaml"
dir="$repo_root/runtime/checker"
dst="$dir/policy.yaml"

if [[ ! -f "$src" ]]; then
    echo "error: default policy not found: $src" >&2
    exit 1
fi

# If Docker started before this script ran, it created the mount source as
# root. Refuse to continue rather than leave a directory the injector cannot
# write to.
for path in "$repo_root/runtime" "$dir"; do
    if [[ -e "$path" && ! -O "$path" ]]; then
        echo "error: $path exists but is owned by $(stat -c %U "$path" 2>/dev/null || stat -f %Su "$path")," >&2
        echo "       not by $(id -un). Fix once with:" >&2
        echo "       sudo chown -R $(id -un):$(id -gn) $repo_root/runtime" >&2
        exit 1
    fi
done

mkdir -p "$dir"
chmod 755 "$repo_root/runtime" "$dir"

# Load generator output, mounted at /out in the loadgen container. The container
# runs as uid 10001, so the directory is world-writable with the sticky bit (D-105).
for path in "$repo_root/out" "$repo_root/out/loadgen"; do
    if [[ -e "$path" && ! -O "$path" ]]; then
        echo "error: $path exists but is owned by $(stat -c %U "$path" 2>/dev/null || stat -f %Su "$path")," >&2
        echo "       not by $(id -un). Fix once with:" >&2
        echo "       sudo chown -R $(id -un):$(id -gn) $repo_root/out" >&2
        exit 1
    fi
done
mkdir -p "$repo_root/out/loadgen"
chmod 1777 "$repo_root/out/loadgen"

# Atomic replace, the same way the injector swaps the policy.
tmp="$(mktemp "$dir/.policy-XXXXXX")"
cp "$src" "$tmp"
chmod 644 "$tmp"
mv -f "$tmp" "$dst"

echo "runtime ready: $dst ($(sha256sum "$dst" 2>/dev/null | cut -c1-12 || shasum -a 256 "$dst" | cut -c1-12))"
