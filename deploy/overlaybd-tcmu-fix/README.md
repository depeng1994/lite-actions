# OverlayBD TCMU ARM64 内存序修复

本目录维护 OverlayBD 在 ARM64（aarch64）执行节点上 TCMU ring 偶发乱序挂死的最小双端补丁、可复现构建脚本与热更新/回滚脚本。仓库仅跟踪纯文本文件，预编译二进制与内核模块发布在 GitHub Releases（不引入 Git LFS）。

## 根因与修复

在弱内存序 CPU（ARM64）上，TCMU 用户态完成写回与内核态回收之间缺少 `release` / `acquire` 配对：

1. **用户态（`photon-libtcmu` `libtcmu.cpp`）**：`open-iscsi/tcmu-runner` `1bdb239` 仅给 `tcmulib_get_next_command()` 补了 `mb->cmd_head` 的 acquire 读；`TCMU_UPDATE_RB_TAIL` 在异步/乱序完成（OOOC）重写 `ent->hdr.cmd_id` 与响应字段后仍以普通 `str` 更新 `mb->cmd_tail`，`tcmulib_command_complete()` 与 `tcmu_dev_flush_ring()` 也存在非原子读。补丁 [01-photon-libtcmu-cmd-tail-release.patch](01-photon-libtcmu-cmd-tail-release.patch) 将 `mb->cmd_tail` 更新改为 `__ATOMIC_RELEASE`（生成 `stlr`），并对相应 `cmd_head`/`cmd_tail` 读补齐 acquire/relaxed 语义。
2. **内核态（`drivers/target/target_core_user.c`）**：`tcmu_handle_completions()` 使用 `READ_ONCE(mb->cmd_tail)`（普通 `ldr`），在 `tcmu_irqcontrol` 与 `find_free_blocks()` 并发回收时可能将 ring entry / 响应读重排到观测 `cmd_tail` 之前。补丁 [02-target-core-user-cmd-tail-acquire.patch](02-target-core-user-cmd-tail-acquire.patch) 将其改为 `smp_load_acquire(&mb->cmd_tail)`（生成 `ldar`）。

## 锁定版本与产物

- **GitHub Release Tag**：`overlaybd-tcmu-v1.0.19-arm64-fix1`（包含 `overlaybd-tcmu`、`target_core_user.ko.xz`、`SHA256SUMS`）
- **用户态基线**：`containerd/overlaybd` `v1.0.19`（`3e4c9e28433f5d8c318016615429b910c2ba6e52`）+ `data-accelerator/photon-libtcmu`（`813fd65361bb2f348726b9c41478a44211847614`），内嵌版本标识 `overlaybd/3e4c9e2-tcmu-arm64-fix`，`RPATH=/opt/overlaybd/lib`（OpenSSL 3、glibc 2.38、静态 `libzstd`）。
- **内核态基线**：openEuler 24.03 LTS-SP4 `6.6.0-159.4.3.154.oe2403sp4.aarch64`（`GCC 12.3.1-110.oe2403sp4`）
  - 原版 `srcversion`：`D4C8B12EACA5106E4DC1405`
  - 补丁版 `srcversion`：`AE688CD14DEB29411B4DB4C`
  - 模块安装至 `/lib/modules/<krel>/updates/target_core_user.ko.xz`，不覆盖 RPM 原文件；因未携带发行版私钥签名（`sig_enforce=N`），加载后 `/proc/sys/kernel/tainted` 会带常规 `O`/`E` 标记（`12288`）。
- **校验和**：见 [SHA256SUMS](SHA256SUMS)（与 Release 资产一致）。

## 节点热更新与回滚

执行前请先在调度侧确认目标节点无运行中/staging 任务。脚本会自动检查 `uname -r`、活跃容器（`docker` 及存在时的 `docker-builder`）、configfs 下 TCMU 设备、`SHA256SUMS` 与 `LD_BIND_NOW=1 ldd -r`。

```bash
# 1. 仅预检（不停止服务、不修改系统文件）
sudo bash deploy/overlaybd-tcmu-fix/apply.sh --dry-run

# 2. 从 GitHub Release 拉取并热更新
sudo bash deploy/overlaybd-tcmu-fix/apply.sh

# 如节点无法直连 GitHub，可先将产物与 SHA256SUMS 同步到本机目录或指定内网镜像 URL
sudo bash deploy/overlaybd-tcmu-fix/apply.sh --from-dir /path/to/overlaybd-tcmu-fix
sudo bash deploy/overlaybd-tcmu-fix/apply.sh --base-url https://mirror.example.com/overlaybd-tcmu-v1.0.19-arm64-fix1

# 3. 回滚到原版（恢复 /opt/overlaybd/bin/overlaybd-tcmu.bak.orig 并移除 updates/ 模块）
sudo bash deploy/overlaybd-tcmu-fix/apply.sh --rollback
```

> 说明：部分节点上 `/lib/modules/<krel>/updates` 初始权限可能为 `0500`，`apply.sh` 会显式 `chmod 0755`；`overlaybd-tcmu` 原文件通过 `cp -an` 首次备份为 `/opt/overlaybd/bin/overlaybd-tcmu.bak.orig`。

## 内核升级后从源码重编

`target_core_user.ko.xz` 与内核版本强绑定，升级内核小版本后需在同架构 openEuler 24.03 LTS-SP4 构建机上重新编译：

```bash
# 默认无 root 模式：自动下载 devel/kernel RPM 解压到临时 sysroot 并编译双端产物
bash deploy/overlaybd-tcmu-fix/build.sh --workdir /tmp/overlaybd-tcmu-work

# 仅针对新内核重编内核模块
bash deploy/overlaybd-tcmu-fix/build.sh --kernel-only --kernel-release <new-krel> --workdir /tmp/overlaybd-tcmu-work

# 若构建机已通过 dnf 安装所需 devel 包与 kernel-devel/kernel-source
bash deploy/overlaybd-tcmu-fix/build.sh --use-system-devel --workdir /tmp/overlaybd-tcmu-work
```
