#!/bin/sh
# Image build step: gitleaks at a pinned version, checksum verified
# (docs/specs/native-worker.spec.md 3.2, docs/specs/task-helpers.spec.md 3.6).
# Hashes come from the official gitleaks_8.30.1_checksums.txt release asset; bump
# version and both architecture hashes together.
set -eu

VERSION="${GITLEAKS_VERSION:-8.30.1}"
SHA256_AMD64="${GITLEAKS_SHA256_AMD64:-551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb}"
SHA256_ARM64="${GITLEAKS_SHA256_ARM64:-e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080}"
DEST="${GITLEAKS_DEST:-/usr/local/bin/gitleaks}"

case "$(uname -m)" in
  x86_64|amd64) arch=x64; sha="$SHA256_AMD64" ;;
  aarch64|arm64) arch=arm64; sha="$SHA256_ARM64" ;;
  *) echo "gitleaks: no pinned checksum for $(uname -m); add one before building here" >&2; exit 1 ;;
esac

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl -fSL --retry 3 -o "$tmp/gitleaks.tgz" \
  "https://github.com/gitleaks/gitleaks/releases/download/v${VERSION}/gitleaks_${VERSION}_linux_${arch}.tar.gz"
echo "${sha}  $tmp/gitleaks.tgz" | sha256sum -c -
tar -xzf "$tmp/gitleaks.tgz" -C "$tmp" gitleaks
install -m 0755 "$tmp/gitleaks" "$DEST"
got="$("$DEST" version)"
test "$got" = "$VERSION" || { echo "gitleaks: expected version $VERSION, got $got" >&2; exit 1; }
