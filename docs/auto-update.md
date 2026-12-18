# Automatic Worker Updates — 运维与恢复

设计依据：RFC [#19](https://github.com/depeng1994/lite-actions/issues/19)。自动更新器不识别部署区域，仅通过现有 systemd Worker Unit 名称定位目标。禁止将它用作跨网络 Push 或清理设备隔离的工具。

## 工作原理

- systemd Timer 在上一轮 oneshot 更新结束后约 3 分钟启动下一轮 Service。
- Service 调用固定的 /opt/lite-actions/bootstrap/update.sh；Bootstrap 固定本轮源码目录，执行 Python 模块 auto_update.update。
- check_source.py 按完整 SHA 检测和检出，version_switch.py 通过 systemd 正常停止旧 Worker、原子替换 current、立即启动新进程并检查 Ready。
- 事务保存在 /var/lib/lite-actions/auto-update，管理日志在 /var/log/lite-actions/management/updates.jsonl；Actions 日志及 NPU 状态独立保留。
- 主 Worker 仅在 `pump()` 准入与在途作业（含活跃 Test Worker）期间持有活动锁（`worker-ready.json.activity.lock`），外部轮询与结果刷写不占活动锁。自动更新器就绪后会持有升级排水锁（`worker-ready.json.upgrade.lock`），通知 Worker 冻结新任务准入并清理冻结生产任务的 `production_waiter`（仅放行在途任务与已有 Test Worker 清理），在 `LITE_ACTIONS_UPDATE_DRAIN_TIMEOUT`（默认 900 秒，上限 1200 秒，在 systemd `TimeoutStartSec=25min` 内为构建/切版/就绪留足余量）内等待在途任务完成后立即切换重启；排队中的任务保留在 SQLite 队列中，新版本启动后自动恢复调度。若超时仍未排水完成或更新器异常退出，内核自动释放排水锁，Worker 立即恢复准入并记录 `DEFERRED_BUSY`。首次从不支持活动锁的版本升级时，应选择 Worker 空闲窗口。

## 首次部署前提

1. 获取已经审核的 Lite Actions Git 工作树；本地 HEAD 与设置的远端 ref HEAD 必须一致。
2. 如果工作树属于普通用户、安装器通过 sudo 执行，Preflight 和安装器的 clean 状态检查使用 `git --no-optional-locks status`，避免可选 index 刷新改变 `.git/index` 属主；不需要递归 chown 工作树。
3. 机器必须运行真实 systemd，存在受管理的 Worker Unit；代码位于 /opt/lite-actions/releases/<40位SHA>，current 是指向它的软链接。否则先独立迁移，禁止强行安装。
4. 只读核对现有 Worker Unit、EnvFile、WorkingDirectory、StopTimeout、持久状态目录、资源锁和隔离；记录旧 SHA，不输出 Token。
5. current 的 config/state/logs/cache 若为外部软链接，只能指向现有受控目录。安装器不能覆盖业务状态和资源隔离。
6. 测试分支要使用明确的 --git-ref refs/heads/<branch> 参数，不能悄悄变成生产持续更新来源。
7. 首次安装可能正常停止/重启 Worker，打断在途任务。只有在允许中断任务的窗口进行。

## 一键首次安装

在已审核、干净的 Git 工作树：

~~~bash
sudo bash scripts/install_auto_update.sh --worker-unit EXISTING_WORKER.service

# 仅核对，不写入或重启
bash scripts/install_auto_update.sh --worker-unit EXISTING_WORKER.service --dry-run
~~~

安装器完成本地可信 Seed、Bootstrap、Timer/Service、root-only 环境文件、Ready drop-in、systemd verify、daemon-reload、首次检查和受控升级；同配置重入要幂等。默认不启用定时更新；E2E 合格后再执行：

~~~bash
sudo systemctl enable --now lite-actions-auto-update.timer
~~~

高级选项：--git-url、--git-ref、--install-root、--dry-run 和 --enable-timer。不得使用未审核的 curl | bash。

## 启动时延指标

| 指标 | 待实测验收目标 |
| --- | --- |
| 上次检查退出至下次检查 | 约 3 分钟，另有 10 秒合并唤醒窗口 |
| current 切换至 start 请求 | ≤5 秒 |
| current 切换至新 Worker PID | ≤30 秒 |
| start 请求至有效 Ready | ≤120 秒 |

这些是设计目标，不是生产实测。Git 下载和旧 Worker 清理时间另计。真实 Worker 模板最多可有 900 秒停止宽限，不得把 Ready 时限说成总升级耗时。

## 查看和停用

~~~bash
systemctl list-timers lite-actions-auto-update.timer
journalctl -u lite-actions-auto-update.service -n 100 --no-pager
sudo tail -n 50 /var/log/lite-actions/management/updates.jsonl
readlink -f /opt/lite-actions/current
git -C /opt/lite-actions/current rev-parse HEAD

# 仅停止未来检查，不中断正在进行的更新事务
sudo systemctl disable --now lite-actions-auto-update.timer

# 只恢复中断事务；不下载新代码
sudo /opt/lite-actions/bootstrap/update.sh --recover

# 只检查 SHA；不停止 Worker
sudo /opt/lite-actions/bootstrap/update.sh --check
~~~

结果包括 NO_CHANGE、UPDATED、FAILED_PREPARE、ROLLED_BACK 和 RECOVERY_REQUIRED。最后一种必须保留 transaction.json、SHA/current、MainPID、管理日志以及资源与隔离证据，人工判断恢复；不得清除未知设备隔离或杀外部进程。回滚只切换代码，不回滚业务状态。

## CPU-only E2E

本期验证范围遵循用户的 CPU-only 决定：Dispatch 验证配置暂时注释 8P/16P 用例，只执行 Worker OS Probe。**不能永久删除正式 Dispatch 的 NPU 能力。** 保存真实 Run ID、Case/回写结果、Worker SHA、管理日志和清理记录。未运行的 NPU 用例必须记为 NOT_TESTED。

如果选定远端是没有 systemd 的容器，只能开展 CPU DT，不得把模拟 systemctl 称作真实 E2E。生产部署失败注入要放到隔离环境，不通过向 main 故意合入坏代码实现。

## 安全边界

- 仅 Pull 可信 GitHub/GitCode 源，不自动混合镜像或跨来源切换。
- 候选源码固定完整 SHA、正常祖先关系，拒绝回退/分叉或不可信路径。
- 不读取/输出凭据，不新增日志外传通道，不修改既有 Pool/Router/Lease/隔离协议。
- 正式开启 Timer 前须确认分支审核、CI required checks 和发布治理。

## 可选：Control Center 后端联动自动更新

对于同时运行自托管 Control Center 后端（Node 24 + SQLite）的控制面主机（如 `ycy`），直接复用既有 `releases/<sha>` 与 `current` 原子软链，无需维护第二套目录或状态机：

1. **一次性前提**：
   - `lite-actions-control-center.service` 需与 `lite-actions-auto-update.service` 同属主（默认 `root`，因 `releases/<sha>` 为 `0700`、`dist/app.mjs` 在 `UMask=0077` 下为 `0600`）；
   - 在主机安装 `/usr/local/bin/esbuild`（与 `node` 同路径），对当前 `current/control-center/worker` 预构建一次 `dist/app.mjs`，并将 `lite-actions-control-center.service` 的 `ExecStartPre`/`ExecStart`（或 `/opt/lite-actions/control-center/worker` 软链）指向 `<UPDATE_ROOT>/current/control-center/worker`（SQLite、`control-center.env` 与 `STATIC_DIR=/opt/lite-actions/control-center/web/dist` 均在外部保持不变）；
   - 切换配置后手动重启一次 `lite-actions-control-center.service`，使线上运行进程与当前 `current` SHA 对齐后再启用 `LITE_ACTIONS_UPDATE_CONTROL_CENTER_UNIT`。
2. **启用配置**：在 `/etc/lite-actions/auto-update.env` 中追加：

~~~bash
LITE_ACTIONS_UPDATE_CONTROL_CENTER_UNIT=lite-actions-control-center.service
# 可选，默认 http://127.0.0.1:8788/api/v1/public/cluster（仅允许 http loopback，禁重定向）
LITE_ACTIONS_UPDATE_CONTROL_CENTER_HEALTH_URL=http://127.0.0.1:8788/api/v1/public/cluster
# 可选，默认 30 秒（1~300）
LITE_ACTIONS_UPDATE_CONTROL_CENTER_READY_TIMEOUT=30
~~~

3. **行为与回滚**：
   - `PREPARING` 阶段在隔离环境（`PATH=/usr/local/bin:/usr/bin:/bin`，不透传代理凭据）将新 release 的 `control-center/worker/src/app.ts` 预构建为 `dist/app.mjs` 并执行 `node --check`，同时校验旧 release 已预构建 `dist/app.mjs`；构建失败直接 `FAILED_PREPARE`，零停服。
   - 切换 `current` 并验证 Worker Ready 后，若 `git diff` 显示 `control-center/worker` 有变更（或服务未运行），重启 `LITE_ACTIONS_UPDATE_CONTROL_CENTER_UNIT` 并探活 loopback HTTP 200；仅修改 Python Worker 的提交不重启 Control Center。
   - 若启动或探活失败，复用同一套 `restore_old()` 原子切回旧 `current` 并同时恢复 Worker 与 Control Center，记录 `blocked.json` 与 `ROLLED_BACK`；异常中断由既有 `--recover` 自动恢复。
