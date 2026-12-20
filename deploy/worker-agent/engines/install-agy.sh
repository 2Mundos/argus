#!/bin/sh
# Image build step: Google Antigravity CLI (`agy`) at a pinned version, SHA-512 verified
# (google accounts spec). Uses the exact tarball URLs and SHA-512 digests published by the
# official release manifests for linux_amd64 and linux_arm64; fails closed before extraction
# on any checksum mismatch or unsupported architecture.
set -eu

VERSION="${AGY_VERSION:-1.6.1}"
BUILD="${AGY_BUILD:-1.6.1-5833254750781440}"
SHA512_X64="${AGY_SHA512_X64:-30b9f46b8d3574f6b264ea4599d98ef026e32b46e0bcb1605221d8e2796968adf7ab5e5fafefde73719bca5fc3cc481fdc2716061d0463c76961533e3ebcf2c0}"
SHA512_ARM64="${AGY_SHA512_ARM64:-285b61051acd1d6ff45caf837e7ec8c967fd19ebaae3f9f497f1e1518d90c7eed0cff59a5d210d59f52488655868e405f4fef4cd3d9c9908cd7288edf75cd474}"
BASE_URL="${AGY_BASE_URL:-https://storage.googleapis.com/antigravity-public/antigravity-cli}"

case "$(uname -m)" in
  x86_64|amd64) subdir="linux-x64"; tarball="cli_linux_x64.tar.gz"; sha="$SHA512_X64" ;;
  aarch64|arm64) subdir="linux-arm"; tarball="cli_linux_arm64.tar.gz"; sha="$SHA512_ARM64" ;;
  *) echo "agy: no pinned checksum for $(uname -m); add one before building here" >&2; exit 1 ;;
esac

dest=/opt/antigravity-cli
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl -fSL --retry 3 -o "$tmp/agy.tar.gz" "${BASE_URL}/${BUILD}/${subdir}/${tarball}"
echo "${sha}  $tmp/agy.tar.gz" | sha512sum -c -
mkdir -p "$dest"
tar -xzf "$tmp/agy.tar.gz" -C "$dest" antigravity
chmod 0755 "$dest/antigravity"
ln -sf "$dest/antigravity" /usr/local/bin/agy
out="$(agy --version 2>&1 | head -1)"
case "$out" in
  *"$VERSION"*) ;;
  *) echo "agy: expected version $VERSION, got: ${out:-nothing}" >&2; exit 1 ;;
esac
