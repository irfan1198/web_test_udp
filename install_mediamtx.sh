#!/usr/bin/env bash

set -euo pipefail

repository="bluenviron/mediamtx"
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
install_dir="${MEDIAMTX_INSTALL_DIR:-$script_dir}"
requested_version="${MEDIAMTX_VERSION:-}"
force_install=false
temporary_dir=""

usage() {
  cat <<'EOF'
Install the MediaMTX binary into this repository.

Usage:
  ./install_mediamtx.sh [--version vX.Y.Z] [--force]

Options:
  --version VERSION  Install a specific release instead of the latest release.
  --force            Replace an existing mediamtx binary.
  -h, --help         Show this help.

Environment:
  MEDIAMTX_VERSION      Alternative way to select a version.
  MEDIAMTX_INSTALL_DIR  Alternative existing installation directory.
EOF
}

fail() {
  printf 'Error: %s\n' "$*" >&2
  exit 1
}

download_file() {
  local source_url="$1"
  local destination="$2"

  if command -v curl >/dev/null 2>&1; then
    curl --fail --location --retry 3 --connect-timeout 15 \
      --output "$destination" "$source_url"
  elif command -v wget >/dev/null 2>&1; then
    wget --quiet --tries=3 --timeout=15 --output-document="$destination" "$source_url"
  else
    fail "curl atau wget diperlukan untuk mengunduh MediaMTX"
  fi
}

cleanup() {
  if [[ -n "$temporary_dir" && -d "$temporary_dir" ]]; then
    rm -rf -- "$temporary_dir"
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version)
      [[ $# -ge 2 ]] || fail "--version membutuhkan nilai, misalnya v1.18.2"
      requested_version="$2"
      shift 2
      ;;
    --force)
      force_install=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      fail "opsi tidak dikenal: $1"
      ;;
  esac
done

[[ -d "$install_dir" ]] || fail "direktori instalasi tidak ditemukan: $install_dir"
command -v tar >/dev/null 2>&1 || fail "tar diperlukan untuk mengekstrak MediaMTX"

case "$(uname -s)" in
  Linux) platform="linux" ;;
  Darwin) platform="darwin" ;;
  *) fail "sistem operasi tidak didukung: $(uname -s). Gunakan Linux atau macOS" ;;
esac

case "$(uname -m)" in
  x86_64|amd64) architecture="amd64" ;;
  arm64|aarch64) architecture="arm64" ;;
  armv7l|armv7) architecture="armv7" ;;
  armv6l|armv6) architecture="armv6" ;;
  i386|i686) architecture="386" ;;
  *) fail "arsitektur tidak didukung: $(uname -m)" ;;
esac

target="$install_dir/mediamtx"
if [[ -e "$target" && "$force_install" != true ]]; then
  fail "$target sudah ada. Gunakan --force untuk menggantinya"
fi

temporary_dir="$(mktemp -d "/tmp/mavdeck-mediamtx.XXXXXX")"
trap cleanup EXIT

if [[ -z "$requested_version" ]]; then
  release_metadata="$temporary_dir/latest.json"
  download_file \
    "https://api.github.com/repos/$repository/releases/latest" \
    "$release_metadata"
  requested_version="$(
    sed -n 's/^[[:space:]]*"tag_name":[[:space:]]*"\([^"]*\)".*/\1/p' \
      "$release_metadata" | head -n 1
  )"
  [[ -n "$requested_version" ]] || fail "versi rilis terbaru tidak ditemukan"
fi

if [[ ! "$requested_version" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  fail "format versi tidak valid: $requested_version (contoh: v1.18.2)"
fi

archive_name="mediamtx_${requested_version}_${platform}_${architecture}.tar.gz"
release_base="https://github.com/$repository/releases/download/$requested_version"
archive_path="$temporary_dir/$archive_name"
checksums_path="$temporary_dir/checksums.sha256"

printf 'Mengunduh MediaMTX %s untuk %s/%s...\n' \
  "$requested_version" "$platform" "$architecture"
download_file "$release_base/$archive_name" "$archive_path"
download_file "$release_base/checksums.sha256" "$checksums_path"

expected_checksum="$(
  awk -v archive="$archive_name" '
    {
      filename = $2
      sub(/^\*/, "", filename)
      if (filename == archive) {
        print $1
        exit
      }
    }
  ' "$checksums_path"
)"
[[ -n "$expected_checksum" ]] || fail "checksum $archive_name tidak ditemukan"

if command -v sha256sum >/dev/null 2>&1; then
  actual_checksum="$(sha256sum "$archive_path" | awk '{print $1}')"
elif command -v shasum >/dev/null 2>&1; then
  actual_checksum="$(shasum -a 256 "$archive_path" | awk '{print $1}')"
else
  fail "sha256sum atau shasum diperlukan untuk memverifikasi unduhan"
fi

[[ "$actual_checksum" == "$expected_checksum" ]] || fail "checksum unduhan tidak cocok"

tar -xzf "$archive_path" -C "$temporary_dir" mediamtx
[[ -f "$temporary_dir/mediamtx" ]] || fail "binary mediamtx tidak ditemukan di arsip"
install -m 0755 "$temporary_dir/mediamtx" "$target"

printf 'MediaMTX berhasil dipasang: %s\n' "$target"
"$target" --version
printf '\nJalankan dashboard dengan:\n'
printf "  python3 server.py --rtsp-url 'rtsp://user:password@IP-KAMERA/stream'\n"
