"""Zero-touch Git snapshot freeze, submodule recursion & Gitea push (M2-13)."""

from __future__ import annotations

import base64
import os
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from lite_actions_cli.formatting import format_bytes

DEFAULT_GITEA_URL = "https://10.200.0.209:3000"
DEFAULT_CA_CANDIDATES = (
    Path("/etc/lite-actions/ca.crt"),
    Path("/etc/docker/certs.d/10.200.0.209:5000/ca.crt"),
)
DEFAULT_MAX_UNTRACKED_FILE_MB = 50
DEFAULT_MAX_UNTRACKED_TOTAL_MB = 200
DEFAULT_GIT_PUSH_TIMEOUT_SEC = 120
_SAFE_REPO_RE = re.compile(r"[^A-Za-z0-9._-]+")


class GitSnapshotError(RuntimeError):
    """Raised when snapshotting or pushing a repository fails."""


@dataclass(frozen=True)
class RepoSnapshot:
    repo_root: Path
    rel_path: str
    commit_sha: str
    is_dirty: bool
    needs_push: bool
    repo_name: str
    submodules: Tuple["RepoSnapshot", ...] = field(default_factory=tuple)


def get_config_dir() -> Path:
    return Path.home() / ".config" / "lite-actions"


def get_gitea_token_path() -> Path:
    return get_config_dir() / "gitea.token"


def get_gitea_url() -> str:
    return (os.environ.get("LITE_ACTIONS_GITEA_URL") or DEFAULT_GITEA_URL).rstrip("/")


def get_current_username() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER", str(os.getuid()))


def find_ca_bundle() -> Optional[Path]:
    return next(
        (
            p
            for p in (get_config_dir() / "ca.crt", *DEFAULT_CA_CANDIDATES)
            if p.is_file()
        ),
        None,
    )


def load_gitea_token() -> Tuple[str, Optional[str]]:
    path = get_gitea_token_path()
    if not path.is_file():
        raise GitSnapshotError(
            f"Gitea token 未找到（{path}）；请先运行 `lite-actions login` 开通账号并保存 token"
        )
    mode = stat.S_IMODE(path.stat().st_mode)
    warn = (
        f"Gitea token 文件权限过宽（{oct(mode)}），建议执行: chmod 600 {path}"
        if mode & 0o077
        else None
    )
    token = path.read_text(encoding="utf-8").strip()
    if not token:
        raise GitSnapshotError(
            f"Gitea token 文件为空（{path}）；请重新运行 `lite-actions login`"
        )
    return token, warn


def _safe_name(name: str) -> str:
    return (
        re.sub(r"\.{2,}", "-", _SAFE_REPO_RE.sub("-", name.strip())).strip("._-")[:128]
        or "repo"
    )


def derive_repo_slug(repo_root: Path, username: str) -> str:
    return f"{username}/{_safe_name(repo_root.name)}"


def _git(
    repo_dir: Path,
    args: Sequence[str],
    *,
    env: Optional[Dict[str, str]] = None,
    unset_env: Sequence[str] = (),
    input_text: Optional[str] = None,
    check: bool = True,
    timeout: Optional[float] = None,
) -> subprocess.CompletedProcess:
    full_env = {**os.environ, **(env or {})}
    for k in unset_env:
        full_env.pop(k, None)
    full_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        input=input_text,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=full_env,
        check=False,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise GitSnapshotError(
            f"git {' '.join(args)} failed in {repo_dir}: {(proc.stderr or proc.stdout).strip()}"
        )
    return proc


def _resolve_repo_root(repo_path: Path) -> Path:
    resolved = repo_path.expanduser().resolve()
    if not resolved.is_dir():
        raise GitSnapshotError(f"--repo-path 不是有效目录: {repo_path}")
    proc = _git(resolved, ["rev-parse", "--show-toplevel"], check=False)
    if proc.returncode != 0:
        raise GitSnapshotError(
            f"--repo-path 不是有效的 git 仓库（{resolved}）: {proc.stderr.strip()}"
        )
    return Path(proc.stdout.strip()).resolve()


def _discover_submodules(repo_root: Path) -> List[str]:
    proc = _git(repo_root, ["ls-files", "--stage"], check=False)
    if proc.returncode != 0:
        return []
    return sorted(
        {
            rel
            for line in proc.stdout.splitlines()
            if line.startswith("160000 ")
            for rel in (line.partition("\t")[2].strip().rstrip("/"),)
            if rel and (repo_root / rel / ".git").exists()
        }
    )


def _read_gitmodules_urls(repo_root: Path) -> Dict[str, str]:
    """Read submodule path -> url mapping from workspace `.gitmodules` if present."""
    gm_path = repo_root / ".gitmodules"
    if not gm_path.is_file():
        return {}
    cfg = _git(
        repo_root,
        [
            "config",
            "--file",
            str(gm_path),
            "--null",
            "--get-regexp",
            r"^submodule\..*\.(path|url)$",
        ],
        check=False,
    )
    if cfg.returncode != 0 or not cfg.stdout:
        return {}
    paths: Dict[str, str] = {}
    urls: Dict[str, str] = {}
    for entry in cfg.stdout.split("\0"):
        key, sep, val = entry.partition("\n")
        if not sep or not key.startswith("submodule."):
            continue
        if key.endswith(".path"):
            paths[key[len("submodule.") : -len(".path")]] = val.strip().rstrip("/")
        elif key.endswith(".url"):
            urls[key[len("submodule.") : -len(".url")]] = val.strip()
    return {path: urls[name] for name, path in paths.items() if path and name in urls}


def _is_nonlocal_submodule_url(url: str) -> bool:
    """Return True when `.gitmodules` URL is not an absolute local filesystem path or `file://` URL."""
    cleaned = url.strip()
    return bool(cleaned) and not cleaned.startswith(("/", "file://"))


def _rewrite_gitmodules_in_temp_index(
    repo_root: Path,
    tmp_dir: Path,
    idx_env: Dict[str, str],
    dirty_sub_urls: Dict[str, str],
) -> None:
    """Rewrite dirty submodule URLs in `.gitmodules` inside the temporary index ONLY."""
    if not dirty_sub_urls:
        return
    ls_proc = _git(
        repo_root,
        ["ls-files", "--stage", "--", ".gitmodules"],
        env=idx_env,
        check=False,
    )
    parts = (
        ls_proc.stdout.splitlines()[0].partition("\t")[0].split()
        if ls_proc.returncode == 0 and ls_proc.stdout.strip()
        else []
    )
    if len(parts) < 2:
        return
    mode, blob_sha = parts[0], parts[1]
    cat_proc = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "blob", blob_sha],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if cat_proc.returncode != 0:
        raise GitSnapshotError(
            f"git cat-file blob {blob_sha} failed: {cat_proc.stderr.decode('utf-8', errors='replace').strip()}"
        )
    tmp_gm = tmp_dir / ".gitmodules"
    tmp_gm.write_bytes(cat_proc.stdout)
    cfg = _git(
        repo_root,
        [
            "config",
            "--file",
            str(tmp_gm),
            "--null",
            "--get-regexp",
            r"^submodule\..*\.path$",
        ],
        check=False,
    )
    if cfg.returncode != 0 or not cfg.stdout:
        return
    updated = False
    for entry in cfg.stdout.split("\0"):
        key, sep, val = entry.partition("\n")
        if (
            sep
            and key.startswith("submodule.")
            and key.endswith(".path")
            and val.strip().rstrip("/") in dirty_sub_urls
        ):
            sub_name = key[len("submodule.") : -len(".path")]
            _git(
                repo_root,
                [
                    "config",
                    "--file",
                    str(tmp_gm),
                    f"submodule.{sub_name}.url",
                    dirty_sub_urls[val.strip().rstrip("/")],
                ],
            )
            updated = True
    if updated:
        new_blob = _git(
            repo_root, ["hash-object", "-w", "--", str(tmp_gm)]
        ).stdout.strip()
        _git(
            repo_root,
            ["update-index", "--cacheinfo", f"{mode},{new_blob},.gitmodules"],
            env=idx_env,
        )


def _env_positive_int(env_var: str, default: int) -> int:
    raw = os.environ.get(env_var, "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return default


def _commit_has_lfs_attrs(repo_root: Path, commit_sha: str) -> bool:
    """Return True iff `commit_sha` contains any regular `.gitattributes` (root or nested) mentioning `filter=lfs`."""
    ls = _git(repo_root, ["ls-tree", "-r", "-z", commit_sha], check=False)
    if ls.returncode != 0 or not ls.stdout:
        return False
    attr_paths: List[str] = []
    for rec in ls.stdout.split("\0"):
        meta, sep, rel = rec.partition("\t")
        if not sep:
            continue
        hdr = meta.split()
        if (
            len(hdr) >= 2
            and hdr[0] in ("100644", "100755")
            and (rel == ".gitattributes" or rel.endswith("/.gitattributes"))
        ):
            attr_paths.append(rel)
    if not attr_paths:
        return False
    grep = _git(
        repo_root,
        ["grep", "-q", "filter=lfs", commit_sha, "--", *attr_paths],
        check=False,
    )
    return grep.returncode == 0


def _commit_has_lfs_pointers(repo_root: Path, commit_sha: str) -> bool:
    """Return True iff `commit_sha` contains any Git LFS pointer blob."""
    proc = _git(
        repo_root,
        [
            "grep",
            "-I",
            "-q",
            "^version https://git-lfs.github.com/spec/v1$",
            commit_sha,
        ],
        check=False,
    )
    return proc.returncode == 0


def _lfs_filtered_paths(repo_root: Path, rel_paths: Sequence[str]) -> Set[str]:
    """Return subset of `rel_paths` tracked by Git LFS when an LFS clean/process filter is active."""
    if not rel_paths:
        return set()
    has_filter = any(
        _git(repo_root, ["config", "--get", key], check=False).stdout.strip()
        for key in ("filter.lfs.clean", "filter.lfs.process")
    )
    if not has_filter:
        return set()
    proc = _git(
        repo_root,
        ["check-attr", "-z", "filter", "--stdin"],
        input_text="\0".join(rel_paths) + "\0",
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return set()
    parts = proc.stdout.split("\0")
    return {
        parts[i]
        for i in range(0, len(parts) - 2, 3)
        if parts[i + 1] == "filter" and parts[i + 2] == "lfs"
    }


def _check_untracked_size_limits(repo_root: Path, *, rel_prefix: str = ".") -> None:
    """Fail fast before `git add -A` when non-LFS untracked files (e.g. NPU dumps) exceed snapshot thresholds."""
    proc = _git(
        repo_root, ["ls-files", "--others", "--exclude-standard", "-z"], check=False
    )
    if proc.returncode != 0 or not proc.stdout:
        return
    max_file = (
        _env_positive_int(
            "LITE_ACTIONS_MAX_UNTRACKED_FILE_MB", DEFAULT_MAX_UNTRACKED_FILE_MB
        )
        * 1024
        * 1024
    )
    max_total = (
        _env_positive_int(
            "LITE_ACTIONS_MAX_UNTRACKED_TOTAL_MB", DEFAULT_MAX_UNTRACKED_TOTAL_MB
        )
        * 1024
        * 1024
    )
    prefix = "" if rel_prefix in ("", ".") else f"{rel_prefix.rstrip('/')}/"
    raw_files: List[Tuple[int, str]] = []
    total = 0
    for rel in proc.stdout.split("\0"):
        if not rel:
            continue
        try:
            st = (repo_root / rel).lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        total += st.st_size
        raw_files.append((st.st_size, rel))
    if not raw_files:
        return
    if max(sz for sz, _ in raw_files) <= max_file and total <= max_total:
        return
    # Exclude files whose Git LFS clean filter is active (staged as ~130B pointers, uploaded via LFS).
    lfs_set = _lfs_filtered_paths(repo_root, [rel for _, rel in raw_files])
    files = [(sz, f"{prefix}{rel}") for sz, rel in raw_files if rel not in lfs_set]
    total = sum(sz for sz, _ in files)
    if not files:
        return
    files.sort(reverse=True)
    largest_size, _ = files[0]
    if largest_size <= max_file and total <= max_total:
        return
    top = ", ".join(f"{rel} ({format_bytes(sz)})" for sz, rel in files[:5])
    raise GitSnapshotError(
        f"检测到未跟踪大文件（共 {len(files)} 个文件 / {format_bytes(total)}，"
        f"单文件上限 {format_bytes(max_file)}，总上限 {format_bytes(max_total)}），"
        f"已拒绝打包入代码快照（最大文件: {top}）。"
        f"请将运行期日志/dump（如 extra-info/）加入 .gitignore 或清理，数据集/权重请放 /mnt/share/users/<工号>/；"
        f'如确需随代码仓库携带大文件，请先使用 Git LFS 跟踪（git lfs install && git lfs track "<pattern>"）后再提交'
    )


def freeze_git_snapshot(
    repo_path: str | Path,
    user: Optional[str] = None,
    *,
    _rel_path: str = ".",
    _force_push: bool = True,
) -> RepoSnapshot:
    """Freeze `repo_path` into a Git commit via a temporary `GIT_INDEX_FILE` without touching workspace."""
    repo_root = _resolve_repo_root(Path(repo_path))
    _check_untracked_size_limits(repo_root, rel_prefix=_rel_path)
    git_dir_raw = Path(_git(repo_root, ["rev-parse", "--git-dir"]).stdout.strip())
    git_dir = (
        git_dir_raw.resolve()
        if git_dir_raw.is_absolute()
        else (repo_root / git_dir_raw).resolve()
    )
    head_p = _git(repo_root, ["rev-parse", "--verify", "HEAD"], check=False)
    head_commit = head_p.stdout.strip() or None if head_p.returncode == 0 else None
    tree_p = _git(repo_root, ["rev-parse", "--verify", "HEAD^{tree}"], check=False)
    head_tree = tree_p.stdout.strip() or None if tree_p.returncode == 0 else None
    gitea_url = get_gitea_url()
    eff_user = user or get_current_username()

    sub_snaps: List[RepoSnapshot] = []
    dirty_sub_urls: Dict[str, str] = {}
    any_sub_dirty = False
    gitmodules_urls = _read_gitmodules_urls(repo_root)
    for sub_rel in _discover_submodules(repo_root):
        raw_sub = freeze_git_snapshot(
            repo_root / sub_rel, eff_user, _rel_path=sub_rel, _force_push=False
        )
        recorded = None
        if head_commit:
            ls = _git(repo_root, ["ls-tree", head_commit, "--", sub_rel], check=False)
            hdr = (
                ls.stdout.splitlines()[0].split("\t", 1)[0].split()
                if ls.returncode == 0 and ls.stdout.strip()
                else []
            )
            if len(hdr) >= 3 and hdr[0] == "160000":
                recorded = hdr[2]
        cur_url = gitmodules_urls.get(sub_rel, "")
        needs_push = (
            raw_sub.is_dirty
            or raw_sub.needs_push
            or (recorded != raw_sub.commit_sha)
            or _is_nonlocal_submodule_url(cur_url)
        )
        sub_snap = RepoSnapshot(
            repo_root=raw_sub.repo_root,
            rel_path=raw_sub.rel_path,
            commit_sha=raw_sub.commit_sha,
            is_dirty=raw_sub.is_dirty,
            needs_push=needs_push,
            repo_name=raw_sub.repo_name,
            submodules=raw_sub.submodules,
        )
        target_url = f"{gitea_url}/{derive_repo_slug(sub_snap.repo_root, eff_user)}.git"
        if needs_push and cur_url != target_url:
            dirty_sub_urls[sub_rel] = target_url
        if sub_snap.is_dirty or (
            recorded is not None and recorded != sub_snap.commit_sha
        ):
            any_sub_dirty = True
        sub_snaps.append(sub_snap)

    with tempfile.TemporaryDirectory(prefix="lite-actions-index-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        temp_index = tmp_path / "index"
        if (git_dir / "index").is_file():
            shutil.copy2(git_dir / "index", temp_index)
        idx_env = {"GIT_INDEX_FILE": str(temp_index)}
        _git(repo_root, ["-c", "core.looseCompression=1", "add", "-A"], env=idx_env)
        for s in sub_snaps:
            _git(
                repo_root,
                ["update-index", "--cacheinfo", f"160000,{s.commit_sha},{s.rel_path}"],
                env=idx_env,
            )
        _rewrite_gitmodules_in_temp_index(repo_root, tmp_path, idx_env, dirty_sub_urls)
        tree_sha = _git(repo_root, ["write-tree"], env=idx_env).stdout.strip()

    if head_commit is not None and head_tree == tree_sha and not any_sub_dirty:
        commit_sha, is_dirty = head_commit, False
    else:
        name = (
            _git(
                repo_root, ["config", "--get", "user.name"], check=False
            ).stdout.strip()
            or eff_user
        )
        email = (
            _git(
                repo_root, ["config", "--get", "user.email"], check=False
            ).stdout.strip()
            or f"{eff_user}@lite-actions.local"
        )
        ts = (
            _git(
                repo_root, ["show", "-s", "--format=%cI", head_commit], check=False
            ).stdout.strip()
            if head_commit
            else ""
        ) or "1970-01-01T00:00:00Z"
        ident = dict(
            GIT_AUTHOR_NAME=name,
            GIT_AUTHOR_EMAIL=email,
            GIT_COMMITTER_NAME=name,
            GIT_COMMITTER_EMAIL=email,
            GIT_AUTHOR_DATE=ts,
            GIT_COMMITTER_DATE=ts,
        )
        commit_sha = _git(
            repo_root,
            ["commit-tree", tree_sha, *(["-p", head_commit] if head_commit else [])],
            env=ident,
            input_text=f"lite-actions snapshot\n\ntree: {tree_sha}\n",
        ).stdout.strip()
        is_dirty = True

    return RepoSnapshot(
        repo_root=repo_root,
        rel_path=_rel_path,
        commit_sha=commit_sha,
        is_dirty=is_dirty,
        needs_push=_force_push or is_dirty or any(s.needs_push for s in sub_snaps),
        repo_name=_safe_name(repo_root.name),
        submodules=tuple(sub_snaps),
    )


def collect_repos_to_push(snapshot: RepoSnapshot) -> List[str]:
    names: List[str] = []
    for sub in snapshot.submodules:
        if sub.needs_push:
            names.extend(collect_repos_to_push(sub))
    if snapshot.needs_push:
        names.append(snapshot.repo_name)
    return list(dict.fromkeys(names))


def _push_single_commit(
    repo_root: Path,
    commit_sha: str,
    git_ref: str,
    remote_url: str,
    token: str,
    user: str = "",
) -> None:
    env: Dict[str, str] = {}
    unset_env: Tuple[str, ...] = ()
    parsed = urllib.parse.urlsplit(remote_url)
    # Over internal 10G+ LAN, skip O(N^2) delta search on >=5MiB blobs and slow single-core zlib-6.
    configs: List[Tuple[str, str]] = [
        ("core.bigFileThreshold", "5m"),
        ("pack.compression", "0"),
    ]
    host = parsed.hostname or ""
    if parsed.scheme in ("http", "https") and host:
        host_bracketed = f"[{host}]" if ":" in host else host
        host_port = f"{host_bracketed}:{parsed.port}" if parsed.port else host_bracketed
        extras = [x for x in (host_port, host) if x]
        for key in ("no_proxy", "NO_PROXY"):
            existing = [
                p.strip() for p in os.environ.get(key, "").split(",") if p.strip()
            ]
            env[key] = ",".join(existing + [x for x in extras if x not in existing])
        scope_base = f"{parsed.scheme}://{host_port}/"
        if token:
            # Gitea LFS batch API requires HTTP Basic auth (`user:token`); Git HTTP accepts it too.
            eff_user = user or get_current_username()
            basic = base64.b64encode(f"{eff_user}:{token}".encode("utf-8")).decode(
                "ascii"
            )
            configs.append(
                (f"http.{scope_base}.extraHeader", f"Authorization: Basic {basic}")
            )
        if ca := find_ca_bundle():
            configs.append((f"http.{scope_base}.sslCAInfo", str(ca)))
            unset_env = ("GIT_SSL_CAINFO",)
    if configs:
        try:
            base_idx = max(0, int(os.environ.get("GIT_CONFIG_COUNT", "0") or 0))
        except ValueError:
            base_idx = 0
        env["GIT_CONFIG_COUNT"] = str(base_idx + len(configs))
        for offset, (cfg_key, cfg_val) in enumerate(configs):
            env[f"GIT_CONFIG_KEY_{base_idx + offset}"] = cfg_key
            env[f"GIT_CONFIG_VALUE_{base_idx + offset}"] = cfg_val

    push_timeout = float(
        _env_positive_int(
            "LITE_ACTIONS_GIT_PUSH_TIMEOUT_SEC", DEFAULT_GIT_PUSH_TIMEOUT_SEC
        )
    )
    deadline = time.monotonic() + push_timeout
    stage = "git"
    try:
        if _commit_has_lfs_attrs(repo_root, commit_sha):
            if shutil.which("git-lfs"):
                stage = "lfs"
                _git(
                    repo_root,
                    ["lfs", "push", remote_url, commit_sha],
                    env=env,
                    unset_env=unset_env,
                    timeout=max(1.0, deadline - time.monotonic()),
                )
            elif _commit_has_lfs_pointers(repo_root, commit_sha):
                raise GitSnapshotError(
                    "检测到代码快照包含 Git LFS 指针文件，但当前环境未安装 git-lfs，无法上传 LFS 实体。"
                    "请先安装并初始化 git-lfs（如 `yum install -y git-lfs && git lfs install`）后重新提交"
                )
        stage = "git"
        _git(
            repo_root,
            ["push", "--no-verify", remote_url, f"{commit_sha}:{git_ref}"],
            env=env,
            unset_env=unset_env,
            timeout=max(1.0, deadline - time.monotonic()),
        )
    except GitSnapshotError as exc:
        if stage == "git" and "pack exceeds maximum allowed size" in str(exc).lower():
            raise GitSnapshotError(
                f"仓库 {repo_root} 的代码快照推送被 Gitea 服务端拒绝（单次 push 超过服务端上限）：{exc}。"
                f"通常是因为仓库内存在未忽略或已提交到历史的大文件/二进制 dump（如 extra-info/）。"
                f"数据集/权重请放 /mnt/share/users/<工号>/；未提交大文件请清理或加入 .gitignore，"
                f'已提交到 Git 历史的大文件请清理历史对象或使用 Git LFS 迁移（git lfs install && git lfs migrate import --include="<pattern>"）后再提交'
            ) from None
        raise
    except subprocess.TimeoutExpired:
        if stage == "lfs":
            raise GitSnapshotError(
                f"Git LFS 对象上传超时（>{push_timeout:g}s）。如确需通过 LFS 传输大文件，"
                f"可调大环境变量 LITE_ACTIONS_GIT_PUSH_TIMEOUT_SEC，或将超大权重/数据集直接放入 /mnt/share/users/<工号>/ 后重新提交"
            ) from None
        raise GitSnapshotError(
            f"代码快照推送超时（>{push_timeout:g}s），通常是因为仓库内包含过大文件或二进制 dump。"
            f"请清理大文件（数据集/权重请放 /mnt/share/users/<工号>/）；"
            f'如确需随代码仓库携带大文件，请使用 Git LFS 跟踪（git lfs install && git lfs track "<pattern>"），'
            f"或按需调大 LITE_ACTIONS_GIT_PUSH_TIMEOUT_SEC 后重新提交"
        ) from None


def push_git_snapshot(
    snapshot: RepoSnapshot, task_id: str, user: str, token: Optional[str] = None
) -> str:
    git_ref = f"refs/runs/{task_id}"
    gitea_url = get_gitea_url()
    eff_token = token if token is not None else load_gitea_token()[0]
    for sub in snapshot.submodules:
        if sub.needs_push:
            push_git_snapshot(sub, task_id, user, eff_token)
    repo_slug = derive_repo_slug(snapshot.repo_root, user)
    _push_single_commit(
        snapshot.repo_root,
        snapshot.commit_sha,
        git_ref,
        f"{gitea_url}/{repo_slug}.git",
        eff_token,
        user=user,
    )
    return repo_slug
