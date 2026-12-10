#!/usr/bin/env bash
# Builds the runtime base from base/apko.lock.json into an OCI layout in <dir> and prints the Dockerfile build context.
#
#   scripts/build-base.sh <dir>
#   docker buildx build --build-context "runtime=$(scripts/build-base.sh <dir>)" .

set -euo pipefail

dir="$(cd "$(dirname "${1:?usage: $0 <dir>}")" && pwd)/$(basename "$1")"
root="$(cd "$(dirname "$0")/.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

apko build --vcs=false --sbom=false --lockfile "$root/base/apko.lock.json" \
  "$root/base/apko.yaml" automation-runner-base:build "$work/base.tar" >"$work/build.log" 2>&1 || {
  cat "$work/build.log" >&2
  exit 1
}

mkdir -p "$work/raw" "$dir/blobs/sha256"
tar -xf "$work/base.tar" -C "$work/raw"
for file in "$work"/raw/sha256:*; do
  cp "$file" "$dir/blobs/sha256/$(basename "${file#*:}")"
done
for file in "$work"/raw/*.tar.gz; do
  cp "$file" "$dir/blobs/sha256/$(basename "$file" .tar.gz)"
done

index="$(sha256sum "$work/raw/index.json" | cut -d' ' -f1)"
size="$(wc -c < "$work/raw/index.json" | tr -d ' ')"
cp "$work/raw/index.json" "$dir/blobs/sha256/$index"
printf '{"imageLayoutVersion":"1.0.0"}' > "$dir/oci-layout"
printf '{"schemaVersion":2,"manifests":[{"mediaType":"application/vnd.oci.image.index.v1+json","digest":"sha256:%s","size":%s}]}' \
  "$index" "$size" > "$dir/index.json"

echo "oci-layout://$dir@sha256:$index"
