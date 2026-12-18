#!/usr/bin/env bash
# Hot-apply or roll back the OverlayBD TCMU ARM64 memory-ordering fix on an idle node.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd -P)"
DEFAULT_REPO="depeng1994/lite-actions"
DEFAULT_TAG="overlaybd-tcmu-v1.0.19-arm64-fix1"
DEFAULT_KERNEL="6.6.0-159.4.3.154.oe2403sp4.aarch64"
EXPECTED_SRCVERSION="AE688CD14DEB29411B4DB4C"
EXPECTED_ORIG_SRCVERSION="D4C8B12EACA5106E4DC1405"
EXPECTED_TAG_STR="overlaybd/3e4c9e2-tcmu-arm64-fix"
TARGET_BIN="/opt/overlaybd/bin/overlaybd-tcmu"
BACKUP_BIN="${TARGET_BIN}.bak.orig"

repo="$DEFAULT_REPO"
tag="$DEFAULT_TAG"
base_url=""
from_dir=""
kernel_release="$DEFAULT_KERNEL"
dry_run=0
rollback=0
tmp_dir=""

usage() {
  cat <<EOF
Usage: sudo bash deploy/overlaybd-tcmu-fix/apply.sh [options]
  --from-dir DIR        Use local overlaybd-tcmu and target_core_user.ko.xz instead of downloading
  --base-url URL        Override release asset base URL (default: GitHub Release for --repo/--tag)
  --repo OWNER/NAME     GitHub repository (default: ${DEFAULT_REPO})
  --tag TAG             Release tag (default: ${DEFAULT_TAG})
  --kernel-release REL  Expected kernel release (default: ${DEFAULT_KERNEL})
  --dry-run             Verify kernel, idle state, checksums, and ldd without modifying the node
  --rollback            Restore ${BACKUP_BIN} and remove updates/target_core_user.ko.xz
  -h, --help            Show this help
EOF
}

fail() { echo "ERROR: $*" >&2; exit 2; }
need_value() { [[ $# -ge 2 && -n "$2" ]] || fail "Missing value for $1"; }
cleanup() { if [[ -n "$tmp_dir" ]]; then rm -rf "$tmp_dir"; fi; }
trap cleanup EXIT

while [[ $# -gt 0 ]]; do
  case "$1" in
    --from-dir) need_value "$@"; from_dir="$2"; shift 2 ;;
    --base-url) need_value "$@"; base_url="${2%/}"; shift 2 ;;
    --repo) need_value "$@"; repo="$2"; shift 2 ;;
    --tag) need_value "$@"; tag="$2"; shift 2 ;;
    --kernel-release) need_value "$@"; kernel_release="$2"; shift 2 ;;
    --dry-run) dry_run=1; shift ;;
    --rollback) rollback=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; fail "Unknown argument: $1" ;;
  esac
done

[[ "$dry_run" == 1 || "$EUID" == 0 ]] || fail "Run as root (or pass --dry-run)"
[[ "$(uname -m)" == "aarch64" ]] || fail "Expected aarch64 host, got $(uname -m)"

krel="$(uname -r)"
if [[ "$rollback" == 0 && "$krel" != "$kernel_release" ]]; then
  fail "Kernel release mismatch: running ${krel}, expected ${kernel_release} (rebuild target_core_user.ko.xz for this kernel)"
fi

modinfo_bin="$(command -v modinfo || echo /sbin/modinfo)"
modprobe_bin="$(command -v modprobe || echo /sbin/modprobe)"
depmod_bin="$(command -v depmod || echo /sbin/depmod)"

check_idle() {
  if [[ -S /run/docker.sock ]] && command -v docker >/dev/null 2>&1; then
    if [[ -n "$(docker ps -q 2>/dev/null || true)" ]]; then
      fail "Active containers detected in docker; drain the node before proceeding"
    fi
  fi
  if [[ -S /run/docker-builder.sock ]] && command -v docker >/dev/null 2>&1; then
    if [[ -n "$(docker --host unix:///run/docker-builder.sock ps -q 2>/dev/null || true)" ]]; then
      fail "Active containers detected in docker-builder; drain the node before proceeding"
    fi
  fi
  shopt -s nullglob
  local hba active
  for hba in /sys/kernel/config/target/core/user_*; do
    active="$(ls -A "$hba" 2>/dev/null | grep -vE '^(hba_info|hba_mode)$' || true)"
    if [[ -n "$active" ]]; then
      shopt -u nullglob
      fail "Active TCMU devices under ${hba}: ${active}"
    fi
  done
  shopt -u nullglob
}

stop_order=(docker-builder docker containerd overlaybd-snapshotter overlaybd-tcmu)
start_order=(overlaybd-tcmu overlaybd-snapshotter containerd docker docker-builder)
managed_services=()

detect_services() {
  local svc
  managed_services=()
  for svc in "${stop_order[@]}"; do
    if systemctl is-active --quiet "$svc" 2>/dev/null; then
      managed_services+=("$svc")
    fi
  done
  if [[ "${#managed_services[@]}" == 0 ]]; then
    for svc in docker containerd overlaybd-snapshotter overlaybd-tcmu; do
      if systemctl list-unit-files "${svc}.service" --no-legend 2>/dev/null | grep -q .; then
        managed_services+=("$svc")
      fi
    done
  fi
}

is_managed() {
  local target="$1" svc
  for svc in "${managed_services[@]}"; do
    [[ "$svc" == "$target" ]] && return 0
  done
  return 1
}

stop_services_and_unload() {
  local to_stop=() svc hba
  for svc in "${stop_order[@]}"; do
    if is_managed "$svc"; then
      to_stop+=("$svc")
    fi
  done
  if [[ "${#to_stop[@]}" -gt 0 ]]; then
    echo "Stopping services: ${to_stop[*]}"
    systemctl stop "${to_stop[@]}"
  fi
  shopt -s nullglob
  for hba in /sys/kernel/config/target/core/user_*; do
    rmdir "$hba" 2>/dev/null || true
  done
  shopt -u nullglob
  if [[ -d /sys/module/target_core_user ]]; then
    "$modprobe_bin" -r target_core_user
  fi
}

load_and_start_services() {
  local to_start=() svc
  "$modprobe_bin" target_core_user
  for svc in "${start_order[@]}"; do
    if is_managed "$svc"; then
      to_start+=("$svc")
    fi
  done
  if [[ "${#to_start[@]}" -gt 0 ]]; then
    echo "Starting services: ${to_start[*]}"
    systemctl start "${to_start[@]}"
  fi
}

print_status() {
  echo "modinfo filename : $("$modinfo_bin" -F filename target_core_user)"
  echo "loaded srcversion: $(cat /sys/module/target_core_user/srcversion)"
  echo "kernel tainted   : $(cat /proc/sys/kernel/tainted)"
  echo "bin sha256       : $(sha256sum "$TARGET_BIN" | awk '{print $1}')"
  if command -v strings >/dev/null 2>&1; then
    echo "bin version tag  : $(strings "$TARGET_BIN" | grep -m1 'tcmu-arm64-fix' || echo 'stock/none')"
  fi
  local svc
  for svc in "${start_order[@]}"; do
    if is_managed "$svc"; then
      printf 'service %-22s: %s\n' "$svc" "$(systemctl is-active "$svc" || true)"
    fi
  done
}

check_idle

if [[ "$rollback" == 1 ]]; then
  [[ -f "$BACKUP_BIN" ]] || fail "Backup binary not found: ${BACKUP_BIN}"
  detect_services
  if [[ "$dry_run" == 1 ]]; then
    echo "DRY_RUN_OK: node is idle and ${BACKUP_BIN} exists; ready to roll back."
    exit 0
  fi
  stop_services_and_unload
  rm -f "/lib/modules/${krel}/updates/target_core_user.ko.xz"
  "$depmod_bin" -a "$krel"
  cp -af "$BACKUP_BIN" "$TARGET_BIN"
  load_and_start_services
  print_status
  if [[ "$krel" == "$DEFAULT_KERNEL" ]]; then
    echo "expected orig    : ${EXPECTED_ORIG_SRCVERSION}"
  fi
  exit 0
fi

[[ -f "$TARGET_BIN" ]] || fail "Existing binary not found: ${TARGET_BIN}"

stage_dir=""
sums_file=""
if [[ -n "$from_dir" ]]; then
  stage_dir="$(cd "$from_dir" && pwd -P)"
  if [[ -f "$stage_dir/SHA256SUMS" ]]; then
    sums_file="$stage_dir/SHA256SUMS"
  elif [[ -f "$SCRIPT_DIR/SHA256SUMS" ]]; then
    sums_file="$SCRIPT_DIR/SHA256SUMS"
  fi
else
  command -v curl >/dev/null 2>&1 || fail "curl is required when --from-dir is not set"
  tmp_dir="$(mktemp -d)"
  stage_dir="$tmp_dir"
  [[ -n "$base_url" ]] || base_url="https://github.com/${repo}/releases/download/${tag}"
  echo "Downloading artifacts from ${base_url} ..."
  curl -fsSL -o "$stage_dir/overlaybd-tcmu" "${base_url}/overlaybd-tcmu"
  curl -fsSL -o "$stage_dir/target_core_user.ko.xz" "${base_url}/target_core_user.ko.xz"
  if [[ -f "$SCRIPT_DIR/SHA256SUMS" && "$tag" == "$DEFAULT_TAG" && "$repo" == "$DEFAULT_REPO" ]]; then
    sums_file="$SCRIPT_DIR/SHA256SUMS"
  else
    curl -fsSL -o "$stage_dir/SHA256SUMS" "${base_url}/SHA256SUMS"
    sums_file="$stage_dir/SHA256SUMS"
  fi
fi

for f in overlaybd-tcmu target_core_user.ko.xz; do
  [[ -f "$stage_dir/$f" ]] || fail "Missing artifact: ${stage_dir}/${f}"
done
[[ -n "$sums_file" && -f "$sums_file" ]] || fail "SHA256SUMS not found in ${stage_dir} or ${SCRIPT_DIR}"
for f in overlaybd-tcmu target_core_user.ko.xz; do
  grep -qE "^[0-9a-f]{64}  ${f}$" "$sums_file" || fail "Missing checksum entry for ${f} in ${sums_file}"
done
(cd "$stage_dir" && sha256sum -c --ignore-missing "$sums_file")

chmod 0755 "$stage_dir/overlaybd-tcmu"
if ! LD_BIND_NOW=1 ldd -r "$stage_dir/overlaybd-tcmu" >/dev/null; then
  fail "Dynamic symbol check failed for ${stage_dir}/overlaybd-tcmu"
fi

detect_services
if [[ "$dry_run" == 1 ]]; then
  echo "DRY_RUN_OK: kernel=${krel}, node is idle, checksums and ldd passed; no files or services changed."
  exit 0
fi

stop_services_and_unload
install -d -m 0755 "/lib/modules/${krel}/updates"
chmod 0755 "/lib/modules/${krel}/updates"
install -m 0644 "$stage_dir/target_core_user.ko.xz" "/lib/modules/${krel}/updates/target_core_user.ko.xz"
"$depmod_bin" -a "$krel"

cp -an "$TARGET_BIN" "$BACKUP_BIN"
install -m 0755 "$stage_dir/overlaybd-tcmu" "$TARGET_BIN"

load_and_start_services
print_status
if [[ "$krel" == "$DEFAULT_KERNEL" && "$tag" == "$DEFAULT_TAG" && -z "$from_dir" ]]; then
  echo "expected srcver  : ${EXPECTED_SRCVERSION}"
  echo "expected tag     : ${EXPECTED_TAG_STR}"
fi
