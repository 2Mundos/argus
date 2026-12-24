#!/bin/sh
# Image build step: uv and uvx at a pinned version, checksum verified
# (docs/specs/native-worker.spec.md 3.2). The hashes are the ones the release publishes
# beside each archive (`.tar.gz.sha256`); bump version and both architecture hashes
# together, and keep the version equal to the uv image in deploy/Dockerfile.api.
set -eu

VERSION="${UV_VERSION:-0.11.33}"
SHA256_AMD64="${UV_SHA256_AMD64:-aa9fca823c03289fb6e3460b3dc864f3ea895cafaf9b99247701a67b17d1b018}"
SHA256_ARM64="${UV_SHA256_ARM64:-9ed88a9a42de3102f9704d021ab186fdf8a69a7ad9a1d3f3486ac6b1e55d6141}"
DEST_DIR="${UV_DEST_DIR:-/usr/local/bin}"

case "$(uname -m)" in
  x86_64|amd64) arch=x86_64; sha="$SHA256_AMD64" ;;
  aarch64|arm64) arch=aarch64; sha="$SHA256_ARM64" ;;
  *) echo "uv: no pinned checksum for $(uname -m); add one before building here" >&2; exit 1 ;;
esac

name="uv-${arch}-unknown-linux-gnu"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl -fSL --retry 3 -o "$tmp/uv.tgz" \
  "https://github.com/astral-sh/uv/releases/download/${VERSION}/${name}.tar.gz"
echo "${sha}  $tmp/uv.tgz" | sha256sum -c -
tar -xzf "$tmp/uv.tgz" -C "$tmp" "$name/uv" "$name/uvx"
install -m 0755 "$tmp/$name/uv" "$tmp/$name/uvx" "$DEST_DIR"
got="$("$DEST_DIR/uv" --version | cut -d' ' -f2)"
test "$got" = "$VERSION" || { echo "uv: expected version $VERSION, got $got" >&2; exit 1; }
