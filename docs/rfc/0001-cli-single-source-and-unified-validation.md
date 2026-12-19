# RFC-0001：Lite Actions CLI 单仓收拢与三端统一参数校验架构

| 元信息 | 内容 |
| :--- | :--- |
| **状态** | Accepted（执行中） |
| **日期** | 2026-12-19 |
| **关联 Issue** | `depeng1994/lite-actions#131` |
| **范围** | `depeng1994/lite-actions`（`lite_actions_cli/`、`ci_core/`、`control-center/worker/`）+ `depeng1994/faster-rsi`（Git Submodule 链接引用、部署与原子热更新）+ `ycy` 控制面 + 16 台 A5 节点（`a5-271`..`a5-286`） |

---

## 1. 背景与问题根因

线上在 `a5-share-blue` 池完全空闲的情况下，出现多起 CLI 任务（如 `20261219-193031-z00841254-4bd0`、`20261219-185529-z00841254-9774`）永久卡死在 `queued` 状态的故障：

1. **三端校验分散在两个仓库、三套手工实现，必然发生漂移**：
   - 此前 CLI 客户端源码（`lite_actions_cli/`）位于 `faster-rsi`，Control Center（`tasks.ts` / `validate.ts`）与 Worker（`ci_core/contract.py`）位于 `lite-actions`。
   - 节点执行代理 `lite-actions-agent` 通过 JSON stdin 接收命令，并以列表参数 `["docker", "create", ..., "bash", "-lc", shell_cmd]` 直接执行，天然支持多行脚本（`\n` / `\t`），Control Center 入口亦放行了多行命令；但 Worker `validate_cli_payload` 拒绝一切 `ord(c) < 32`，每 30 秒抛 `ValueError("invalid cli command")`。
   - 全字段审计还暴露 `env`（键名正则、禁用键 `BASH_ENV/ENV/SHELLOPTS/IFS`、`BASH_FUNC_*`、单 map 128 项、值 `$(` / `` ` `` / 控制字符、总大小 32KB、`nodes` rank 范围）、`pool`、`task_name`、`nnodes` / `ngpus_per_node` / `timeout_minute`、`image_ref`、`submit_ms`、`list` / `devices` 参数等在三端存在多处不一致，导致非法参数在 CLI 阶段放行、浪费 `docker commit` + `git push` 后在服务端报错或入库后在 Worker 卡死。
2. **Worker 侧异常静默吞掉**：`ci_core/router.py` 的 `receive()` 捕获校验 `ValueError` 后仅打不含异常详情的 `WARNING`，未回写 Control Center，导致任何触发契约校验失败的 `queued` 任务永久假死。

---

## 2. 架构目标

1. **单一真源（Single Source of Truth）**：将 `lite_actions_cli/` 完整迁入 `depeng1994/lite-actions` 仓，并在包内定义唯一的机器可读契约文件 `lite_actions_cli/contract.json`，由 **CLI（Python）、Control Center（TypeScript）、Worker（Python）三端直接读取加载**，彻底消除多处硬编码。
2. **命令行入口 100% 前置拦截**：所有参数错误在用户敲下 `lite-actions` 命令时即刻本地拦截（早于 `docker commit`、`git push` 与任何 `agent_rpc` 网络请求）；同时统一允许合法多行命令（`\n`、`\t`）。
3. **Worker 兜底闭环**：即便未来旧版客户端或直连 API 写入了非法 `queued` 任务，Worker 对确定性契约 `ValueError` 立即记录明细并回写 `status="failed"`，杜绝任务假死。
4. **跨仓零源码重复**：`depeng1994/faster-rsi` 删除重复的 `lite_actions_cli/` 源码，通过 Git Submodule（`vendor/lite-actions`）+ 符号链接（`lite_actions_cli -> vendor/lite-actions/lite_actions_cli`）引用 `lite-actions` 真源，并支持宿主机 `/opt/lite-actions/lite_actions_cli` 无感原子热更新。

---

## 3. 详细设计

### 3.1 单一契约真源：`lite_actions_cli/contract.json`

将 `contract.json` 置于 `lite_actions_cli/` 包目录内，兼顾“三端共享”与“节点部署自包含”：
- **CLI（`lite_actions_cli/params.py`）**：通过 `Path(__file__).with_name("contract.json")` 加载，部署到宿主机 `/opt/lite-actions/lite_actions_cli/`（只读 bind mount 进所有 `a-docker` 容器）后零外部路径依赖。
- **Worker（`ci_core/contract.py`）**：通过 `Path(__file__).resolve().parents[1] / "lite_actions_cli" / "contract.json"` 加载。
- **Control Center（`control-center/worker/src/utils/validate.ts` & `services/tasks.ts`）**：通过 TypeScript 原生 JSON 模块导入 `import cliContract from "../../../../lite_actions_cli/contract.json"`，`tsc`、`vitest` 与 `esbuild` 打包直接内联，运行时零路径问题。

#### 统一校验规则矩阵

| 字段 / 规则 | 统一契约（`contract.json`） | 备注 |
| :--- | :--- | :--- |
| `commands[rank]` | 非空（`strip()` 非空），UTF-8 `<= 4096B`，允许 `\n` 与 `\t`，禁止 `[\x00-\x08\x0b-\x1f\x7f]`，rank 严格覆盖 `0..nnodes-1` | 彻底支持多行内联脚本 |
| `env`（`global` / `nodes[rank]`） | 单 map `<= 128` 项；键匹配 `[A-Za-z_][A-Za-z0-9_]{0,127}`，禁 `BASH_FUNC_*` 及 `BASH_ENV`/`ENV`/`SHELLOPTS`/`IFS`；值 UTF-8 `<= 4096B`，允许空串，禁 `[\x00-\x1f\x7f]` 及 `$(` / `` ` ``；`nodes` rank 严格 `0..nnodes-1`；紧凑 UTF-8 JSON `<= 32768B` | 重复 `--env` 保持后项覆盖前项 |
| `task_name` | 必须是字符串；先拦截 `[\x00-\x1f\x7f]` 再 `trim/strip`，非空且 UTF-8 `<= 128B` | `submit` 与 `resubmit` 共用 `parseTaskName` |
| `pool`（submit / resubmit） | `[a-z][a-z0-9_-]{0,63}` | `list` / `devices` 过滤使用 `pool_filter`（允许 `devices --pool ""` 查全池） |
| `nnodes` / `ngpus_per_node` / `timeout_minute` | 严格整数：`1..16` / `1..16` / `1..1440` | 排除 `bool` |
| `image_ref` | UTF-8 `<= 512B`，`(?!.*(?:\.\.|//))[A-Za-z0-9][A-Za-z0-9._:/-]{0,440}@sha256:[0-9a-f]{64}` | 与 `image_digest` 严格一致 |
| `gitea_repo` / `git_ref` / `git_commit` / `version_id` / `task_id` / `user_id` | 正则与段长全从 `contract.json` 统一生成 | Python 使用 `^(?:...)\Z`，JS 使用 `^(?:...)$` |
| `stage_timings.submit_ms` | `0 <= submit_ms <= 3_600_000` | 不限制 `stage_b_ms` 等长时执行阶段 |
| `list` 查询参数 | `--status` 限于 11 个枚举值，`--limit` 限于 `1..500` | CLI 在 `agent_rpc` 前拦截 |
| `--node-cmd` / `--node-env` rank | `0|[1-9][0-9]*`（拒绝 `00`/`01` 前导零） | 与服务端规范 rank 键一致 |

### 3.2 Worker 兜底闭环（`ci_core/router.py`）

- `receive()` 捕获异常时打印具体异常内容：`request unavailable: %s/%s (%s: %s)`。
- 对 `CLI_PROVIDER` 在入队契约校验抛出的确定性 `ValueError`（排除 `json.JSONDecodeError`、`UnicodeError`，且 `getattr(self, "_broker_active", False) is not True`，且仅针对 `isinstance(ci_task, dict) and ci_task.get("status") == "queued"`），复用 `client.send_progress(str(run["id"]), "FAIL")` 主动回写 `failed`（不新增出站上传调用点，不误杀运行中任务）。

### 3.3 `faster-rsi` 跨仓链接与原子热更新

1. **Git Submodule + 符号链接**：
   - `faster-rsi` 新增 `.gitmodules`：`vendor/lite-actions` 指向 `https://github.com/depeng1994/lite-actions.git`，锁定已合入的 `main` commit SHA。
   - 删除 `faster-rsi/lite_actions_cli/` 实体副本，改为相对符号链接 `lite_actions_cli -> vendor/lite-actions/lite_actions_cli`。
   - 完整 CLI 单元测试迁入 `lite-actions/tests/test_lite_actions_cli.py`（增加 CLI <-> Worker 同源契约一致性断言）；`faster-rsi/tests/test_lite_actions_cli.py` 精简为跨仓链接与冒烟验证。
2. **部署脚本兼容符号链接与原子热更新（`deploy/deploy-shared-workspace.sh`）**：
   - `bundle_dir()` 对 `lite_actions_cli` 额外校验 `__init__.py` 与 `contract.json` 存在；若子模块未初始化则明确提示执行 `git submodule update --init --recursive`。
   - 打包与安装全部使用 `cp -aL` / `docker cp -L` 解引用符号链接，确保容器镜像与宿主机落盘的均为自包含实体文件。
   - 宿主机 `/opt/lite-actions/lite_actions_cli` 热更新采用“同目录临时目录 staging -> `chown`/`chmod` -> 原子替换清理旧目录”策略；由于所有 `a-docker` 容器以只读 bind mount 挂载宿主机 `/opt/lite-actions`，宿主机热更新后**所有运行中的用户容器立即生效，无需重启容器或 `lite-actions-agent`**。

---

## 4. 实施、试点验证与全量上线计划

1. **Phase 1（`lite-actions` 单仓收拢 PR）**：
   - 提交 RFC-0001、`lite_actions_cli/contract.json`、迁入 `lite_actions_cli/` 与 `tests/test_lite_actions_cli.py`，改造 `ci_core/contract.py`、`ci_core/router.py`、`control-center/worker` 全部读取 `contract.json`；
   - 运行全量 Python 单元测试、`ruff`、`scripts/lint.py` 与 GitHub Actions `Control Center validation`；
   - 走独立 Fresh Reviewer 精简审查 -> 闭环修复 -> 原 Reviewer 复核 `APPROVED_TO_MERGE` -> 合入 `main`；
   - 验证 `ycy` 控制面（Control Center + `blue` Worker）热更新至最新 `main` commit。
2. **Phase 2（`faster-rsi` 跨仓链接 PR）**：
   - 添加 `vendor/lite-actions` submodule（锁定 Phase 1 合并后的 `main` SHA）、替换为 `lite_actions_cli` 符号链接、改造 `deploy-shared-workspace.sh` 支持 `cp -aL` 与原子热更新、精简 `tests/test_lite_actions_cli.py` 并补充测试；
   - 走独立 Fresh Reviewer 精简审查 -> 闭环修复 -> 原 Reviewer 复核 `APPROVED_TO_MERGE` -> 合入 `main`。
3. **Phase 3（本机 `a5-281` 试点热更新与端到端真实任务验证）**：
   - 在本机宿主机 `a5-281` 原子热更新 `/opt/lite-actions/lite_actions_cli`（含 `contract.json`）；
   - 实际执行 CLI 验证矩阵：
     - **异常命令行即刻拦截用例**（验证秒级本地报错、不触发 `docker commit`/`git push`/入队）：命令含 `\x00`/`\r`、超 4096B 命令、非法 `--pool`、禁用 `--env BASH_ENV=/tmp/x`、命令替换 `--env FOO='$(id)'`、非法 `list --status`/`--limit 501`、非法 `resubmit --pool`；
     - **真实正常提交执行用例**（提交至 `a5-share-blue` 跑完 `passed`）：标准单行任务 + **多行含 `\n`/`\t` 内联脚本任务**（端到端复现原 `4bd0` 场景并验证成功执行与日志落盘）。
4. **Phase 4（16 机全量热更新与 Issue 闭环）**：
   - 试点全部通过后，将新版 `/opt/lite-actions/lite_actions_cli` 原子热更新至全部 16 台 A5 节点（`a5-271`..`a5-286`，严禁触碰非本集群节点），逐机校验关键文件 `sha256` 一致性与本地 CLI 拦截生效；
   - 将全部 PR、commit、试点与 16 机热更新验证用例及实际输出汇总写入 `depeng1994/lite-actions#131`，随后关闭该 Issue。
