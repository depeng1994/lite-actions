#!/usr/bin/env bash
# Reproduce the patched target_core_user.ko.xz and overlaybd-tcmu on openEuler 24.03 LTS-SP4 aarch64.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
OVERLAYBD_REPO="https://github.com/containerd/overlaybd.git"
OVERLAYBD_TAG="v1.0.19"
OVERLAYBD_COMMIT="3e4c9e28433f5d8c318016615429b910c2ba6e52"
PHOTON_TCMU_REPO="https://github.com/data-accelerator/photon-libtcmu.git"
PHOTON_TCMU_COMMIT="813fd65361bb2f348726b9c41478a44211847614"
OBD_VER="overlaybd/3e4c9e2-tcmu-arm64-fix"
KERNEL_RELEASE="6.6.0-159.4.3.154.oe2403sp4.aarch64"
OPENEULER_VERSION="openEuler-24.03-LTS-SP4"
MIRROR_BASE="https://mirrors.aliyun.com/openeuler/${OPENEULER_VERSION}"

DEVEL_PKGS=(
  brotli-devel e2fsprogs-devel elfutils-libelf-devel keyutils-libs-devel
  krb5-devel libaio libaio-devel libcurl-devel libidn2-devel libnghttp2-devel
  libnl3-devel libpsl-devel libselinux-devel libsepol-devel libssh-devel
  libstdc++-static libverto-devel openldap-devel openssl-devel pcre2-devel
  zlib-devel zstd-devel
)

workdir="$PWD/overlaybd-tcmu-work"
outdir=""
kernel_devel_dir=""
kernel_source_dir=""
sysroot_dir=""
use_system_devel=0
kernel_only=0
userspace_only=0
jobs="$(nproc)"

usage() {
  cat <<EOF
Usage: bash deploy/overlaybd-tcmu-fix/build.sh [options]
  --workdir DIR           Scratch workspace (default: ./overlaybd-tcmu-work)
  --outdir DIR            Output directory (default: <workdir>/out)
  --kernel-release REL    Target openEuler kernel release (default: ${KERNEL_RELEASE})
  --mirror-base URL       openEuler repo mirror root (default: ${MIRROR_BASE})
  --obd-ver STR           Version tag embedded in overlaybd-tcmu (default: ${OBD_VER})
  --kernel-devel-dir DIR  Existing kernel-devel directory (skips RPM download)
  --kernel-source-dir DIR Existing kernel-source directory (skips RPM download)
  --sysroot DIR           Reuse an existing non-root RPM sysroot directory
  --use-system-devel      Link overlaybd-tcmu against system-installed devel RPMs
  --kernel-only           Build only target_core_user.ko(.xz)
  --userspace-only        Build only overlaybd-tcmu
  -j, --jobs N            Parallel build jobs (default: ${jobs})
  -h, --help              Show this help
EOF
}

fail() { echo "ERROR: $*" >&2; exit 2; }
need_value() { [[ $# -ge 2 && -n "$2" ]] || fail "Missing value for $1"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --workdir) need_value "$@"; workdir="$2"; shift 2 ;;
    --outdir) need_value "$@"; outdir="$2"; shift 2 ;;
    --kernel-release) need_value "$@"; KERNEL_RELEASE="$2"; shift 2 ;;
    --mirror-base) need_value "$@"; MIRROR_BASE="${2%/}"; shift 2 ;;
    --obd-ver) need_value "$@"; OBD_VER="$2"; shift 2 ;;
    --kernel-devel-dir) need_value "$@"; kernel_devel_dir="$2"; shift 2 ;;
    --kernel-source-dir) need_value "$@"; kernel_source_dir="$2"; shift 2 ;;
    --sysroot) need_value "$@"; sysroot_dir="$2"; shift 2 ;;
    --use-system-devel) use_system_devel=1; shift ;;
    --kernel-only) kernel_only=1; shift ;;
    --userspace-only) userspace_only=1; shift ;;
    -j|--jobs) need_value "$@"; jobs="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; fail "Unknown argument: $1" ;;
  esac
done

[[ "$kernel_only" == 0 || "$userspace_only" == 0 ]] || fail "Cannot set both --kernel-only and --userspace-only"
[[ "$(uname -m)" == "aarch64" ]] || fail "Expected aarch64 build host, got $(uname -m)"

mkdir -p "$workdir"
workdir="$(cd "$workdir" && pwd -P)"
[[ -n "$outdir" ]] || outdir="$workdir/out"
mkdir -p "$outdir" "$workdir/rpms"
outdir="$(cd "$outdir" && pwd -P)"
[[ -n "$sysroot_dir" ]] || sysroot_dir="$workdir/sysroot"
mkdir -p "$sysroot_dir"
sysroot_dir="$(cd "$sysroot_dir" && pwd -P)"

extract_rpm() {
  local rpm_file="$1" dest="$2"
  if command -v rpm2archive >/dev/null 2>&1; then
    rpm2archive -n "$rpm_file"
    tar -xf "${rpm_file}.tar" -C "$dest"
    rm -f "${rpm_file}.tar"
  elif command -v rpm2cpio >/dev/null 2>&1 && command -v cpio >/dev/null 2>&1; then
    (cd "$dest" && rpm2cpio "$rpm_file" | cpio -idmu --quiet)
  else
    fail "Need rpm2archive+tar or rpm2cpio+cpio to extract ${rpm_file}"
  fi
}

download_kernel_rpm() {
  local name="$1" dest="$2" repo_sub url
  [[ -f "$dest" ]] && return 0
  for repo_sub in OS update; do
    url="${MIRROR_BASE}/${repo_sub}/aarch64/Packages/${name}"
    if curl -fsSLI "$url" >/dev/null 2>&1; then
      echo "Downloading ${url} ..."
      curl -fsSL -o "$dest" "$url"
      return 0
    fi
  done
  fail "Could not locate ${name} under ${MIRROR_BASE}/{OS,update}/aarch64/Packages"
}

prepare_sysroot() {
  local marker="$sysroot_dir/.devel-ready"
  if [[ ! -f "$marker" ]]; then
    command -v dnf >/dev/null 2>&1 || fail "dnf is required to resolve devel RPM URLs (or pass --use-system-devel)"
    local cache_dir="$workdir/dnfcache" urls
    mkdir -p "$cache_dir"
    urls="$(
      dnf --disablerepo='*' \
        --repofrompath="oe-os,${MIRROR_BASE}/OS/aarch64" \
        --repofrompath="oe-everything,${MIRROR_BASE}/everything/aarch64" \
        --setopt="cachedir=${cache_dir}" \
        --setopt="keepcache=0" \
        repoquery --quiet --latest-limit=1 --arch=aarch64 --location "${DEVEL_PKGS[@]}" \
        | grep -E '^https?://' \
        | awk -F/ '!seen[$NF]++'
    )"
    [[ -n "$urls" ]] || fail "dnf repoquery returned no devel RPM URLs"
    local url fname rpm_path
    while IFS= read -r url; do
      [[ -n "$url" ]] || continue
      fname="$(basename "$url")"
      rpm_path="$workdir/rpms/$fname"
      [[ -f "$rpm_path" ]] || curl -fsSL -o "$rpm_path" "$url"
      extract_rpm "$rpm_path" "$sysroot_dir"
    done <<< "$urls"

    python3 - "$sysroot_dir/usr/lib64" <<'PY'
import os
import sys

syslib = os.path.abspath(sys.argv[1])
for name in os.listdir(syslib):
    p = os.path.join(syslib, name)
    if os.path.islink(p) and not os.path.exists(p):
        tgt = os.readlink(p)
        if os.path.isabs(tgt):
            continue
        direct = os.path.join("/usr/lib64", tgt)
        if os.path.exists(direct):
            os.unlink(p)
            os.symlink(direct, p)
        elif ".so." in tgt:
            soname = tgt.split(".so.")[0] + ".so." + tgt.split(".so.")[1].split(".")[0]
            fallback = os.path.join("/usr/lib64", soname)
            if os.path.exists(fallback):
                os.unlink(p)
                os.symlink(fallback, p)
PY
    touch "$marker"
  fi

  mkdir -p "$sysroot_dir/pkgconfig"
  local pc
  for pc in "$sysroot_dir"/usr/lib64/pkgconfig/*.pc; do
    [[ -f "$pc" ]] || continue
    sed \
      -e "s|^prefix=/usr$|prefix=${sysroot_dir}/usr|" \
      -e "s|^exec_prefix=/usr$|exec_prefix=${sysroot_dir}/usr|" \
      -e "s|^libdir=/usr/lib64$|libdir=${sysroot_dir}/usr/lib64|" \
      -e "s|^includedir=/usr/include|includedir=${sysroot_dir}/usr/include|" \
      "$pc" > "$sysroot_dir/pkgconfig/$(basename "$pc")"
  done
}

build_kernel() {
  local kdev="$kernel_devel_dir" ksrc="$kernel_source_dir"
  if [[ -z "$kdev" ]]; then
    if [[ -d "/usr/src/kernels/${KERNEL_RELEASE}" ]]; then
      kdev="/usr/src/kernels/${KERNEL_RELEASE}"
    else
      kdev="$sysroot_dir/usr/src/kernels/${KERNEL_RELEASE}"
      if [[ ! -d "$kdev" ]]; then
        local rpm_name="kernel-devel-${KERNEL_RELEASE}.rpm"
        download_kernel_rpm "$rpm_name" "$workdir/rpms/$rpm_name"
        extract_rpm "$workdir/rpms/$rpm_name" "$sysroot_dir"
      fi
    fi
  fi
  if [[ -z "$ksrc" ]]; then
    if [[ -d "/usr/src/linux-${KERNEL_RELEASE}" ]]; then
      ksrc="/usr/src/linux-${KERNEL_RELEASE}"
    else
      ksrc="$sysroot_dir/usr/src/linux-${KERNEL_RELEASE}"
      if [[ ! -d "$ksrc" ]]; then
        local rpm_name="kernel-source-${KERNEL_RELEASE}.rpm"
        download_kernel_rpm "$rpm_name" "$workdir/rpms/$rpm_name"
        extract_rpm "$workdir/rpms/$rpm_name" "$sysroot_dir"
      fi
    fi
  fi

  local kbuild="$workdir/kernel_build_patched"
  rm -rf "$kbuild"
  mkdir -p "$kbuild"
  cp "$ksrc/drivers/target/target_core_user.c" "$ksrc/drivers/target"/*.h "$kbuild/"
  patch -p3 -d "$kbuild" < "$SCRIPT_DIR/02-target-core-user-cmd-tail-acquire.patch"
  cat > "$kbuild/Makefile" <<'EOF'
obj-m += target_core_user.o
ccflags-y += -I$(src)
EOF
  make -C "$kdev" M="$kbuild" -j"$jobs" modules
  cp "$kbuild/target_core_user.ko" "$outdir/target_core_user.ko"
  strip --strip-debug "$outdir/target_core_user.ko"
  xz -kf "$outdir/target_core_user.ko"
  local modinfo_bin
  modinfo_bin="$(command -v modinfo || echo /sbin/modinfo)"
  "$modinfo_bin" "$outdir/target_core_user.ko.xz" | grep -E '^(filename|vermagic|srcversion|depends):'
}

build_userspace() {
  local tcmu_src="$workdir/photon-libtcmu-src"
  local obd_src="$workdir/overlaybd-src"
  if [[ ! -d "$tcmu_src/.git" ]]; then
    git clone "$PHOTON_TCMU_REPO" "$tcmu_src"
    git -C "$tcmu_src" checkout "$PHOTON_TCMU_COMMIT"
    git -C "$tcmu_src" apply "$SCRIPT_DIR/01-photon-libtcmu-cmd-tail-release.patch"
  fi
  if [[ ! -d "$obd_src/.git" ]]; then
    git clone --depth 1 --branch "$OVERLAYBD_TAG" "$OVERLAYBD_REPO" "$obd_src"
  fi
  local got_obd
  got_obd="$(git -C "$obd_src" rev-parse HEAD)"
  [[ "$got_obd" == "$OVERLAYBD_COMMIT" ]] || fail "overlaybd commit mismatch: ${got_obd} != ${OVERLAYBD_COMMIT}"

  rm -rf "$obd_src/build"
  mkdir -p "$obd_src/build"

  local cmake_args=(
    -DCMAKE_BUILD_TYPE=Release
    -DOBD_VER="$OBD_VER"
    -DBUILD_TESTING=0
    -DENABLE_DSA=0
    -DENABLE_ISAL=0
    -DBUILD_UBLK_FRONTEND=OFF
    -DBUILD_CURL_FROM_SOURCE=OFF
    -DORIGIN_EXT2FS=OFF
    -DFETCHCONTENT_SOURCE_DIR_TCMU="$tcmu_src"
    -DCMAKE_INSTALL_RPATH="/opt/overlaybd/lib"
    -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON
  )

  if [[ "$use_system_devel" == 1 ]]; then
    (
      cd "$obd_src/build"
      cmake .. "${cmake_args[@]}"
      make -j"$jobs" overlaybd-tcmu
    )
  else
    prepare_sysroot
    (
      export PKG_CONFIG_PATH="$sysroot_dir/pkgconfig"
      export CMAKE_PREFIX_PATH="$sysroot_dir/usr"
      export CPATH="$sysroot_dir/usr/include:$sysroot_dir/usr/include/libnl3"
      export LIBRARY_PATH="$sysroot_dir/usr/lib64"
      export LDFLAGS="-L${sysroot_dir}/usr/lib64 -Wl,-rpath,/opt/overlaybd/lib -Wl,-rpath-link,${sysroot_dir}/usr/lib64"
      cd "$obd_src/build"
      cmake .. "${cmake_args[@]}" \
        -DCMAKE_PREFIX_PATH="$sysroot_dir/usr" \
        -DCMAKE_INCLUDE_PATH="$sysroot_dir/usr/include;$sysroot_dir/usr/include/libnl3" \
        -DCMAKE_LIBRARY_PATH="$sysroot_dir/usr/lib64" \
        -DOPENSSL_ROOT_DIR="$sysroot_dir/usr"
      # Treat sysroot headers as system includes so OpenSSL 3 SSL_CTX_set_ecdh_auto does not trip -Werror=unused-value.
      find . -name 'flags.make' -exec sed -i "s|-I${sysroot_dir}/usr/include |-isystem ${sysroot_dir}/usr/include |g" {} +
      unset CPATH
      export C_INCLUDE_PATH="$sysroot_dir/usr/include:$sysroot_dir/usr/include/libnl3"
      export CPLUS_INCLUDE_PATH="$sysroot_dir/usr/include:$sysroot_dir/usr/include/libnl3"
      export LD_LIBRARY_PATH="$sysroot_dir/usr/lib64"
      make -j"$jobs" overlaybd-tcmu
    )
  fi

  cp "$obd_src/build/output/overlaybd-tcmu" "$outdir/overlaybd-tcmu"
}

[[ "$userspace_only" == 1 ]] || build_kernel
[[ "$kernel_only" == 1 ]] || build_userspace

cp "$SCRIPT_DIR/01-photon-libtcmu-cmd-tail-release.patch" "$outdir/"
cp "$SCRIPT_DIR/02-target-core-user-cmd-tail-acquire.patch" "$outdir/"
(
  cd "$outdir"
  files=()
  for f in overlaybd-tcmu target_core_user.ko.xz 01-photon-libtcmu-cmd-tail-release.patch 02-target-core-user-cmd-tail-acquire.patch; do
    [[ -f "$f" ]] && files+=("$f")
  done
  sha256sum "${files[@]}" > SHA256SUMS
)
ls -lh "$outdir"
