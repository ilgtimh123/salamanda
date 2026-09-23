from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def edit(path: str, old: str, new: str, *, count: int = 1) -> None:
    target = ROOT / path
    text = target.read_text(encoding="utf-8")
    actual = text.count(old)
    if actual != count:
        raise RuntimeError(f"{path}: expected {count} occurrence(s), found {actual}: {old[:120]!r}")
    target.write_text(text.replace(old, new, count), encoding="utf-8")


def append_test(path: str, text: str) -> None:
    target = ROOT / path
    if target.exists():
        raise RuntimeError(f"refusing to overwrite {path}")
    target.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# Task parser safety: never coerce malformed idempotence declarations.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/task.py",
    '''        items.append(\n            StepSpec(\n                id=step_id,\n                argv=argv,\n                cwd=cwd,\n                depends_on=depends_on,\n                resource_group=resource_group,\n                profile=profile,\n                timeout_minutes=timeout,\n                idempotent=bool(item.get("idempotent", False)),\n''',
    '''        idempotent_raw = item.get("idempotent", False)\n        if not isinstance(idempotent_raw, bool):\n            raise ValueError(\n                f"{path}: step {step_id!r} idempotent must be a TOML boolean"\n            )\n\n        items.append(\n            StepSpec(\n                id=step_id,\n                argv=argv,\n                cwd=cwd,\n                depends_on=depends_on,\n                resource_group=resource_group,\n                profile=profile,\n                timeout_minutes=timeout,\n                idempotent=idempotent_raw,\n''',
)

# ---------------------------------------------------------------------------
# Git safety: validate both sides of rename/copy and keep clone origin honest.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/gitops.py",
    '''    def ensure_clone(self) -> None:\n        if (self.root / ".git").exists():\n            return\n''',
    '''    def ensure_clone(self) -> None:\n        if (self.root / ".git").exists():\n            self.reconfigure_origin()\n            return\n''',
)
edit(
    "src/salamanda/gitops.py",
    '''    def _ensure_identity(self, cwd: Path) -> None:\n''',
    '''    def reconfigure_origin(self) -> None:\n        """Make an existing clone match the registry URL before any fetch.\n\n        Repository Manager permits an existing ID to be pointed at another\n        repository. Reusing the old directory without updating origin would\n        silently execute the old repository while the UI reports the new URL.\n        """\n        if not (self.root / ".git").exists():\n            return\n        current = run(["git", "remote", "get-url", "origin"], cwd=self.root).strip()\n        if current != self.url:\n            run(["git", "remote", "set-url", "origin", self.url], cwd=self.root)\n\n    def _ensure_identity(self, cwd: Path) -> None:\n''',
)
edit(
    "src/salamanda/gitops.py",
    '''            code = entry[:2]\n            path = entry[3:]\n            if code[0] in {"R", "C"} or code[1] in {"R", "C"}:\n                if i + 1 < len(parts) and parts[i + 1]:\n                    path = parts[i + 1]\n                    i += 1\n            if not (path == ".agent/local" or path.startswith(".agent/local/")):\n                paths.append(path)\n''',
    '''            code = entry[:2]\n            path = entry[3:]\n            candidates = [path]\n            if code[0] in {"R", "C"} or code[1] in {"R", "C"}:\n                if i + 1 < len(parts) and parts[i + 1]:\n                    # porcelain -z reports the destination in the first entry\n                    # and the source as the following NUL-delimited path. Both\n                    # must be scope-checked.\n                    candidates.append(parts[i + 1])\n                    i += 1\n            for candidate in candidates:\n                if not (\n                    candidate == ".agent/local"\n                    or candidate.startswith(".agent/local/")\n                ):\n                    paths.append(candidate)\n''',
)
edit(
    "src/salamanda/gitops.py",
    '''            health = str(payload.get("health", {}).get("health_status") or "UNKNOWN")\n''',
    '''            health_payload = payload.get("health") or {}\n            if not isinstance(health_payload, dict):\n                health_payload = {}\n            health = str(health_payload.get("health_status") or "UNKNOWN")\n''',
)

# ---------------------------------------------------------------------------
# Evaluator containment and robust UNKNOWN evidence.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/evaluation.py",
    '''        count = sum(1 for item in worktree.glob(pattern) if item.exists())\n''',
    '''        root = worktree.resolve()\n        count = 0\n        escaped = 0\n        for item in worktree.glob(pattern):\n            if not item.exists():\n                continue\n            try:\n                resolved = item.resolve()\n            except OSError:\n                escaped += 1\n                continue\n            if resolved != root and root not in resolved.parents:\n                escaped += 1\n                continue\n            count += 1\n        if escaped:\n            return _unknown(\n                spec,\n                f"{pattern}: {escaped} match(es) escape the worktree",\n                {"pattern": pattern, "escaped_matches": escaped},\n            )\n''',
)
edit(
    "src/salamanda/evaluation.py",
    '''        hasher = sha256()\n        with path.open("rb") as handle:\n            for chunk in iter(lambda: handle.read(1024 * 1024), b""):\n                hasher.update(chunk)\n        digest = hasher.hexdigest()\n''',
    '''        hasher = sha256()\n        try:\n            with path.open("rb") as handle:\n                for chunk in iter(lambda: handle.read(1024 * 1024), b""):\n                    hasher.update(chunk)\n        except OSError as exc:\n            return _unknown(\n                spec,\n                f"{cfg['path']}: cannot read file for SHA-256: {exc}",\n                {"path": str(cfg["path"])},\n            )\n        digest = hasher.hexdigest()\n''',
)

# ---------------------------------------------------------------------------
# Scheduler pause boundary: claim and pause check live in one SQLite lock/txn.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/state.py",
    '''    def claim_task(\n        self,\n        repo_id: str,\n        task_id: str,\n        max_attempts: int,\n    ) -> int | None:\n        """Atomically claim pending/retry work before it enters the thread pool."""\n        with self._lock, self._conn:\n            row = self._conn.execute(\n''',
    '''    def claim_task(\n        self,\n        repo_id: str,\n        task_id: str,\n        max_attempts: int,\n        *,\n        respect_scheduler_pause: bool = False,\n    ) -> int | None:\n        """Atomically claim pending/retry work before it enters the thread pool."""\n        with self._lock, self._conn:\n            if respect_scheduler_pause:\n                paused = self._conn.execute(\n                    "SELECT value FROM control_state WHERE key='scheduler_paused'"\n                ).fetchone()\n                if paused is not None and str(paused["value"]) == "1":\n                    return None\n            row = self._conn.execute(\n''',
)
edit(
    "src/salamanda/controller.py",
    '''                    claimed = self.state.claim_task(\n                        row.repo_id,\n                        row.task_id,\n                        self.cfg.controller.max_attempts,\n                    )\n''',
    '''                    claimed = self.state.claim_task(\n                        row.repo_id,\n                        row.task_id,\n                        self.cfg.controller.max_attempts,\n                        respect_scheduler_pause=True,\n                    )\n''',
)

# Allow a managed controller to remain alive with an empty registry so the user
# can paste a new repository after removing all old ones.
edit(
    "src/salamanda/controller.py",
    '''class Controller:\n    def __init__(self, cfg: Config):\n''',
    '''class Controller:\n    def __init__(self, cfg: Config, *, allow_empty_repos: bool = False):\n''',
)
edit(
    "src/salamanda/controller.py",
    '''        if not enabled:\n            raise ValueError("no enabled repositories")\n''',
    '''        if not enabled and not allow_empty_repos:\n            raise ValueError("no enabled repositories")\n''',
)

# ---------------------------------------------------------------------------
# Repository registry: preserve legacy per-repo agent command and harden policy.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/repository_manager.py",
    '''from urllib.parse import urlparse\nimport json\n''',
    '''from urllib.parse import urlparse\nimport json\nimport shlex\n''',
)
edit(
    "src/salamanda/repository_manager.py",
    '''    install_policy: bool = True\n    scan_requested_at: float = 0.0\n''',
    '''    install_policy: bool = True\n    agent_command: tuple[str, ...] | None = None\n    scan_requested_at: float = 0.0\n''',
)
edit(
    "src/salamanda/repository_manager.py",
    '''            task_glob=self.task_glob,\n            agent_command=None,\n''',
    '''            task_glob=self.task_glob,\n            agent_command=self.agent_command,\n''',
)
edit(
    "src/salamanda/repository_manager.py",
    '''        owner, repo = parts\n        if repo.endswith(".git"):\n''',
    '''        owner, repo = parts\n        if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(\n            r"[A-Za-z0-9_.-]+(?:\\.git)?", repo\n        ):\n            raise ValueError("repository owner/name contains unsupported characters")\n        if repo.endswith(".git"):\n''',
)
edit(
    "src/salamanda/repository_manager.py",
    '''        chosen = (branch or default_branch or "main").strip()\n        if branch:\n''',
    '''        chosen = (branch or default_branch or "main").strip()\n        check = subprocess.run(\n            ["git", "check-ref-format", "--branch", chosen],\n            text=True,\n            stdout=subprocess.PIPE,\n            stderr=subprocess.STDOUT,\n            check=False,\n        )\n        if check.returncode != 0:\n            raise ValueError(f"unsafe or invalid branch name: {chosen!r}")\n        if branch:\n''',
)
edit(
    "src/salamanda/repository_manager.py",
    '''                    install_policy=bool(item.get("install_policy", True)),\n                    scan_requested_at=float(item.get("scan_requested_at", 0.0)),\n''',
    '''                    install_policy=bool(item.get("install_policy", True)),\n                    agent_command=(\n                        tuple(str(value) for value in item["agent_command"])\n                        if isinstance(item.get("agent_command"), list)\n                        and all(isinstance(value, str) for value in item["agent_command"])\n                        else None\n                    ),\n                    scan_requested_at=float(item.get("scan_requested_at", 0.0)),\n''',
)
edit(
    "src/salamanda/repository_manager.py",
    '''                install_policy=False,\n                updated_at=0.0,\n''',
    '''                install_policy=False,\n                agent_command=repo.agent_command,\n                updated_at=0.0,\n''',
)
edit(
    "src/salamanda/repository_manager.py",
    '''        previous = repos.get(repo_id)\n        repo = ManagedRepo(\n''',
    '''        previous = repos.get(repo_id)\n        bootstrap = next((item for item in self.bootstrap if item.id == repo_id), None)\n        inherited_agent_command = (\n            previous.agent_command\n            if previous is not None\n            else (bootstrap.agent_command if bootstrap is not None else None)\n        )\n        repo = ManagedRepo(\n''',
)
edit(
    "src/salamanda/repository_manager.py",
    '''            install_policy=install_policy,\n            scan_requested_at=(previous.scan_requested_at if previous else time.time()),\n''',
    '''            install_policy=install_policy,\n            agent_command=inherited_agent_command,\n            scan_requested_at=(previous.scan_requested_at if previous else time.time()),\n''',
)
edit(
    "src/salamanda/repository_manager.py",
    '''            install_policy=effective.install_policy,\n        )\n\n    def request_scan''',
    '''            install_policy=effective.install_policy,\n        )\n\n    def request_scan''',
)
# request_scan constructs ManagedRepo directly, so preserve the field there.
edit(
    "src/salamanda/repository_manager.py",
    '''            install_policy=effective.install_policy,\n            scan_requested_at=time.time(),\n            updated_at=time.time(),\n        )\n        repos[repo_id] = repo\n''',
    '''            install_policy=effective.install_policy,\n            agent_command=effective.agent_command,\n            scan_requested_at=time.time(),\n            updated_at=time.time(),\n        )\n        repos[repo_id] = repo\n''',
)

# Managed policy: parse destructive argv structurally, including common aliases.
edit(
    "src/salamanda/repository_manager.py",
    '''    def validate_task_policy(self, repo_id: str, repo_root: Path, task_path: Path, task: Any) -> None:\n''',
    '''    @staticmethod\n    def _argv_is_destructive(argv: tuple[str, ...] | list[str]) -> bool:\n        if not argv:\n            return False\n        exe = Path(str(argv[0])).name.lower()\n        args = [str(value) for value in argv[1:]]\n        lower = [value.lower() for value in args]\n\n        if exe == "rm":\n            flags = "".join(value[1:] for value in lower if value.startswith("-") and not value.startswith("--"))\n            recursive = "r" in flags or "R" in flags or any(\n                value in {"--recursive"} for value in lower\n            )\n            force = "f" in flags or any(value == "--force" for value in lower)\n            return recursive and force\n        if exe == "git" and lower:\n            if lower[0] == "clean":\n                flags = lower[1:]\n                has_force = any(value in {"-f", "--force"} or (value.startswith("-") and "f" in value[1:]) for value in flags)\n                has_delete = any(value in {"-d", "--dirs"} or (value.startswith("-") and "d" in value[1:]) for value in flags)\n                return has_force and has_delete\n            if lower[0] == "reset":\n                return any(value == "--hard" or value.startswith("--hard=") for value in lower[1:])\n        if exe.startswith("mkfs"):\n            return True\n        if exe in {"bash", "sh", "zsh", "dash"}:\n            for i, value in enumerate(lower):\n                if value in {"-c", "--command"} and i + 1 < len(args):\n                    try:\n                        tokens = shlex.split(args[i + 1])\n                    except ValueError:\n                        return True\n                    # Shell compound syntax is intentionally conservative: any\n                    # destructive token sequence requires explicit authorization.\n                    for separator in ("&&", ";", "||", "|"):\n                        if separator in tokens:\n                            chunks: list[list[str]] = []\n                            current: list[str] = []\n                            for token in tokens:\n                                if token == separator:\n                                    if current:\n                                        chunks.append(current)\n                                    current = []\n                                else:\n                                    current.append(token)\n                            if current:\n                                chunks.append(current)\n                            return any(RepositoryRegistry._argv_is_destructive(chunk) for chunk in chunks)\n                    return RepositoryRegistry._argv_is_destructive(tokens)\n        joined = " ".join([exe, *lower])\n        return "drop database" in joined or "truncate table" in joined\n\n    def validate_task_policy(self, repo_id: str, repo_root: Path, task_path: Path, task: Any) -> None:\n''',
)
edit(
    "src/salamanda/repository_manager.py",
    '''        if policy.get("acknowledged") is not True:\n            raise ValueError("task policy.acknowledged must be true")\n        if not getattr(task, "steps", ()):\n''',
    '''        if policy.get("acknowledged") is not True:\n            raise ValueError("task policy.acknowledged must be true")\n        if getattr(task, "test_commands", ()):\n            raise ValueError(\n                "managed tasks may not use shell test_commands; express validation as explicit steps and evaluators"\n            )\n        raw_steps = meta.get("steps")\n        if not isinstance(raw_steps, list):\n            raise ValueError("managed tasks must declare [[steps]] explicitly")\n        required_step_keys = {\n            "id", "argv", "cwd", "resource_group", "timeout_minutes",\n            "idempotent", "max_attempts", "success_exit_codes",\n        }\n        for index, raw_step in enumerate(raw_steps):\n            if not isinstance(raw_step, dict):\n                raise ValueError(f"managed steps[{index}] must be a TOML table")\n            missing = sorted(required_step_keys - set(raw_step))\n            if missing:\n                raise ValueError(\n                    f"managed step {raw_step.get('id', index)!r} must explicitly declare: "\n                    + ", ".join(missing)\n                )\n            if int(raw_step.get("max_attempts", 1)) > 1 and "retry_delay_seconds" not in raw_step:\n                raise ValueError("managed retryable steps must explicitly declare retry_delay_seconds")\n        if not getattr(task, "steps", ()):\n''',
)
edit(
    "src/salamanda/repository_manager.py",
    '''        destructive_patterns = (\n            "rm -rf",\n            "git clean -fd",\n            "git clean -df",\n            "git reset --hard",\n            "mkfs",\n            "drop database",\n            "truncate table",\n        )\n        joined = "\\n".join(" ".join(step.argv).lower() for step in task.steps)\n        destructive = any(pattern in joined for pattern in destructive_patterns)\n''',
    '''        destructive = any(\n            self._argv_is_destructive(step.argv) for step in task.steps\n        )\n''',
)

# ---------------------------------------------------------------------------
# Dynamic controller reconciliation + policy quarantine.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/managed_controller.py",
    '''        super().__init__(merged)\n        self._registry_revision = self.registry.revision()\n''',
    '''        super().__init__(merged, allow_empty_repos=True)\n        self._registry_revision = self.registry.revision()\n        self._deferred_registry_sync = False\n''',
)
edit(
    "src/salamanda/managed_controller.py",
    '''        revision = self.registry.revision()\n        if revision == self._registry_revision:\n            return\n        self._registry_revision = revision\n''',
    '''        revision = self.registry.revision()\n        if revision == self._registry_revision and not self._deferred_registry_sync:\n            return\n        self._registry_revision = revision\n        self._deferred_registry_sync = False\n''',
)
edit(
    "src/salamanda/managed_controller.py",
    '''            if repo_id in self.active_repos:\n                log.info("deferring repository removal while task is active repo=%s", repo_id)\n                continue\n''',
    '''            if repo_id in self.active_repos:\n                log.info("deferring repository removal while task is active repo=%s", repo_id)\n                self._deferred_registry_sync = True\n                continue\n''',
)
edit(
    "src/salamanda/managed_controller.py",
    '''                if repo_id in self.active_repos:\n                    log.info("deferring repository update while task is active repo=%s", repo_id)\n                else:\n                    git = GitRepo(\n''',
    '''                if repo_id in self.active_repos:\n                    log.info("deferring repository update while task is active repo=%s", repo_id)\n                    self._deferred_registry_sync = True\n                else:\n                    git = GitRepo(\n''',
)
edit(
    "src/salamanda/managed_controller.py",
    '''                    self.repos[repo_id] = RepoRuntime(rc, git, now)\n                    log.info("repository hot-updated repo=%s branch=%s", repo_id, rc.branch)\n''',
    '''                    git.reconfigure_origin()\n                    self.repos[repo_id] = RepoRuntime(rc, git, now)\n                    log.info("repository hot-updated repo=%s branch=%s", repo_id, rc.branch)\n''',
)
edit(
    "src/salamanda/managed_controller.py",
    '''                except Exception as exc:\n                    rejected += 1\n                    log.error("%s: rejected task %s: %s", rr.cfg.id, path, exc)\n''',
    '''                except Exception as exc:\n                    rejected += 1\n                    # If policy enforcement was enabled after this task had\n                    # already been discovered, quarantine the old runnable row\n                    # and cached specification so dispatch cannot bypass policy.\n                    try:\n                        task_id = task.id  # type: ignore[name-defined]\n                    except Exception:\n                        task_id = None\n                    if task_id and self.registry.policy_required(rr.cfg.id):\n                        try:\n                            row = self.state.get_task(rr.cfg.id, task_id)\n                            if row.status in {"pending", "retry"}:\n                                self.state.mark_needs_gpt(\n                                    rr.cfg.id,\n                                    task_id,\n                                    f"policy validation rejected queued task: {exc}",\n                                )\n                        except KeyError:\n                            pass\n                        self._task_specs.pop((rr.cfg.id, task_id), None)\n                    log.error("%s: rejected task %s: %s", rr.cfg.id, path, exc)\n''',
)
# Ensure a failed parse cannot accidentally reuse the previous loop's task.
edit(
    "src/salamanda/managed_controller.py",
    '''            for path in files:\n                try:\n                    task = parse_task(path)\n''',
    '''            for path in files:\n                task = None\n                try:\n                    task = parse_task(path)\n''',
)

# ---------------------------------------------------------------------------
# Dashboard correctness: terminal health is historical, not current attention.
# Also allow v0.6 to supply the live managed repo list to base dashboard pages.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/dashboard.py",
    '''from typing import Any\n''',
    '''from typing import Any, Callable\n''',
)
edit(
    "src/salamanda/dashboard.py",
    '''from .config import Config\n''',
    '''from .config import Config, RepoConfig\n''',
)
edit(
    "src/salamanda/dashboard.py",
    '''class DashboardData:\n    cfg: Config\n\n    def __post_init__(self) -> None:\n''',
    '''class DashboardData:\n    cfg: Config\n    repo_provider: Callable[[], tuple[RepoConfig, ...]] | None = None\n\n    def repo_configs(self) -> tuple[RepoConfig, ...]:\n        if self.repo_provider is not None:\n            return tuple(self.repo_provider())\n        return self.cfg.repos\n\n    def __post_init__(self) -> None:\n''',
)
edit(
    "src/salamanda/dashboard.py",
    '''    @staticmethod\n    def _is_attention(task: dict[str, Any]) -> bool:\n        if task["status"] in {"needs_gpt", "failed", "spec_conflict"}:\n            return True\n        return any(\n            step.get("health_status") in {"STALLED", "UNKNOWN"}\n            or step.get("progress_status") == "REGRESSED"\n            for step in task.get("steps", [])\n        )\n''',
    '''    @staticmethod\n    def _is_attention(task: dict[str, Any]) -> bool:\n        if task["status"] in {"needs_gpt", "failed", "spec_conflict"}:\n            return True\n        if task.get("status") != "running":\n            return False\n        return any(\n            step.get("status") == "running"\n            and (\n                step.get("health_status") in {"STALLED", "UNKNOWN"}\n                or step.get("progress_status") == "REGRESSED"\n            )\n            for step in task.get("steps", [])\n        )\n''',
)
edit(
    "src/salamanda/dashboard.py",
    '''        stalled = [\n            task for task in tasks\n            if any(step.get("health_status") == "STALLED" for step in task.get("steps", []))\n        ]\n''',
    '''        stalled = [\n            task for task in tasks\n            if task.get("status") == "running"\n            and any(\n                step.get("status") == "running"\n                and step.get("health_status") == "STALLED"\n                for step in task.get("steps", [])\n            )\n        ]\n''',
)
edit(
    "src/salamanda/dashboard.py",
    '''        for repo_cfg in self.cfg.repos:\n''',
    '''        for repo_cfg in self.repo_configs():\n''',
)
edit(
    "src/salamanda/webapp.py",
    '''            repos=[r.id for r in cfg.repos],\n''',
    '''            repos=[r.id for r in data.repo_configs()],\n''',
)
edit(
    "src/salamanda/webapp_v06.py",
    '''    registry = RepositoryRegistry(cfg.controller.workspace_root, cfg.repos)\n    templates = Jinja2Templates''',
    '''    registry = RepositoryRegistry(cfg.controller.workspace_root, cfg.repos)\n    app.state.dashboard.repo_provider = registry.effective_configs\n    templates = Jinja2Templates''',
)

# ---------------------------------------------------------------------------
# Repository API validation: JSON booleans must be booleans; poll/task glob safe.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/webapp_v06.py",
    '''def create_app(cfg: Config):\n''',
    '''def _json_bool(payload: dict[str, Any], key: str, default: bool) -> bool:\n    value = payload.get(key, default)\n    if not isinstance(value, bool):\n        raise ValueError(f"{key} must be a JSON boolean")\n    return value\n\n\ndef _safe_task_glob(value: Any) -> str:\n    glob = str(value or ".agent/tasks/*.md").strip()\n    candidate = Path(glob)\n    if candidate.is_absolute() or ".." in candidate.parts or not glob:\n        raise ValueError("task_glob must be a safe relative glob")\n    return glob\n\n\ndef create_app(cfg: Config):\n''',
)
edit(
    "src/salamanda/webapp_v06.py",
    '''            enforce_policy = bool(payload.get("enforce_policy", True))\n            install_policy = bool(payload.get("install_policy", True))\n            poll_raw = payload.get("poll_seconds")\n            poll_seconds = int(poll_raw) if poll_raw not in {None, ""} else None\n''',
    '''            enforce_policy = _json_bool(payload, "enforce_policy", True)\n            install_policy = _json_bool(payload, "install_policy", True)\n            poll_raw = payload.get("poll_seconds")\n            poll_seconds = int(poll_raw) if poll_raw not in {None, ""} else None\n            if poll_seconds is not None and not 5 <= poll_seconds <= 86400:\n                raise ValueError("poll_seconds must be between 5 and 86400")\n            task_glob = _safe_task_glob(payload.get("task_glob"))\n''',
)
edit(
    "src/salamanda/webapp_v06.py",
    '''                task_glob=str(payload.get("task_glob") or ".agent/tasks/*.md"),\n''',
    '''                task_glob=task_glob,\n''',
)
edit(
    "src/salamanda/webapp_v06.py",
    '''                "message": "Repository removed/disabled from Salamanda. Local clone was retained.",\n''',
    '''                "message": "Repository removed from Salamanda management. Local clone was retained.",\n''',
)

# ---------------------------------------------------------------------------
# UI XSS hardening. Never interpolate repo-provided text into innerHTML raw.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/web/templates/repositories.html",
    '''const result = document.getElementById('repo-result');\n\nfunction showResult''',
    '''const result = document.getElementById('repo-result');\n\nfunction escapeHtml(value) {\n  return String(value ?? '')\n    .replaceAll('&', '&amp;')\n    .replaceAll('<', '&lt;')\n    .replaceAll('>', '&gt;')\n    .replaceAll('"', '&quot;')\n    .replaceAll("'", '&#039;');\n}\n\nfunction showResult''',
)
edit(
    "src/salamanda/web/templates/repositories.html",
    '''    root.innerHTML = data.repositories.map(r => `\n      <div class="repo-card" style="display:block">\n        <strong>${r.id}</strong>\n        <span>${r.branch} · ${r.enabled ? 'Active' : 'Disabled'} · ${r.source}</span>\n        <span>${r.running} running · ${r.queued} queued · ${r.attention} attention</span>\n        <span>Policy: ${r.policy.status}${r.enforce_policy ? ' (enforced)' : ''}</span>\n        <small>${r.url}</small>\n        <small>scan ${r.last_scan_human}${r.last_error ? ' · ERROR: ' + r.last_error : ''}</small>\n''',
    '''    root.innerHTML = data.repositories.map(r => `\n      <div class="repo-card" style="display:block">\n        <strong>${escapeHtml(r.id)}</strong>\n        <span>${escapeHtml(r.branch)} · ${r.enabled ? 'Active' : 'Disabled'} · ${escapeHtml(r.source)}</span>\n        <span>${Number(r.running) || 0} running · ${Number(r.queued) || 0} queued · ${Number(r.attention) || 0} attention</span>\n        <span>Policy: ${escapeHtml(r.policy?.status)}${r.enforce_policy ? ' (enforced)' : ''}</span>\n        <small>${escapeHtml(r.url)}</small>\n        <small>scan ${escapeHtml(r.last_scan_human)}${r.last_error ? ' · ERROR: ' + escapeHtml(r.last_error) : ''}</small>\n''',
)

# ---------------------------------------------------------------------------
# Progress regression high-water mark. A 10 -> 5 -> 6 sequence remains
# regressed until progress reaches the previous high-water 10.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/health.py",
    '''    last_progress_change_at: float | None\n    reason: str\n''',
    '''    last_progress_change_at: float | None\n    progress_high_water: float | int | None\n    reason: str\n''',
)
edit(
    "src/salamanda/health.py",
    '''    previous_progress = previous.get("progress")\n    previous_change = previous.get("last_progress_change_at")\n''',
    '''    previous_progress = previous.get("progress")\n    previous_change = previous.get("last_progress_change_at")\n    previous_high_water = previous.get("progress_high_water", previous_progress)\n    high_water = _numeric(previous_high_water)\n''',
)
edit(
    "src/salamanda/health.py",
    '''            last_progress_change_at=(\n                float(previous_change) if isinstance(previous_change, (int, float)) else None\n            ),\n            reason=(\n''',
    '''            last_progress_change_at=(\n                float(previous_change) if isinstance(previous_change, (int, float)) else None\n            ),\n            progress_high_water=high_water,\n            reason=(\n''',
)
edit(
    "src/salamanda/health.py",
    '''            elif previous_progress is None:\n                progress_status = "OBSERVED"\n                last_change = now\n            elif (\n                isinstance(previous_progress, (int, float))\n                and progress < previous_progress\n            ):\n                progress_status = "REGRESSED"\n            elif progress != previous_progress:\n                progress_status = "ADVANCING"\n                last_change = now\n            else:\n''',
    '''            elif high_water is None:\n                progress_status = "OBSERVED"\n                high_water = progress\n                last_change = now\n            elif progress < high_water:\n                progress_status = "REGRESSED"\n            elif progress > high_water:\n                progress_status = "ADVANCING"\n                high_water = progress\n                last_change = now\n            elif progress != previous_progress:\n                # Recovered to the previous high-water mark.\n                progress_status = "ADVANCING"\n                last_change = now\n            else:\n''',
)
edit(
    "src/salamanda/health.py",
    '''        last_progress_change_at=last_change,\n        reason=reason,\n''',
    '''        last_progress_change_at=last_change,\n        progress_high_water=high_water,\n        reason=reason,\n''',
)

# ---------------------------------------------------------------------------
# Terminal live-status failure must remain publish_pending; don't discard outbox.
# ---------------------------------------------------------------------------
edit(
    "src/salamanda/plan_worker.py",
    '''    except Exception as exc:\n        error_path.parent.mkdir(parents=True, exist_ok=True)\n        error_path.write_text(\n            f"{type(exc).__name__}: {exc}\\n",\n            encoding="utf-8",\n        )\n\n\ndef _stage_publication''',
    '''    except Exception as exc:\n        error_path.parent.mkdir(parents=True, exist_ok=True)\n        error_path.write_text(\n            f"{type(exc).__name__}: {exc}\\n",\n            encoding="utf-8",\n        )\n        # Bubble the failure into _publish_staged so the durable outbox is\n        # retained and only publication (never task execution) is retried.\n        raise\n\n\ndef _stage_publication''',
)

# ---------------------------------------------------------------------------
# Regression tests covering the audit findings. Keep these component-level and
# deterministic; CI still runs the existing integration suite as well.
# ---------------------------------------------------------------------------
append_test(
    "tests/test_audit_hardening.py",
    r'''from __future__ import annotations

from pathlib import Path
import json
import subprocess
import tempfile
import unittest
from unittest import mock

from salamanda.config import Config, ControllerConfig, AgentConfig, ExecutionConfig, RepoConfig
from salamanda.controller import Controller
from salamanda.dashboard import DashboardData
from salamanda.evaluation import run_evaluators
from salamanda.gitops import GitRepo
from salamanda.health import sample_health
from salamanda.repository_manager import RepositoryRegistry, GPT_POLICY_TEXT, POLICY_RELATIVE_PATH
from salamanda.state import StateDB
from salamanda.task import EvaluatorSpec, HealthSpec, parse_task


class AuditHardeningTests(unittest.TestCase):
    def test_idempotent_requires_toml_boolean(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "task.md"
            path.write_text(
                '''+++\nid = "TASK-BOOL"\nstatus = "pending"\n[[steps]]\nid = "x"\nargv = ["true"]\nidempotent = "false"\n+++\nbody\n''',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "idempotent must be a TOML boolean"):
                parse_task(path)

    def test_changed_paths_keeps_rename_source_and_destination(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
            (root / "src").mkdir()
            (root / "src" / "a").write_text("x", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)
            (root / "secret").mkdir()
            subprocess.run(["git", "mv", "src/a", "secret/a"], cwd=root, check=True)
            changed = GitRepo.changed_paths(root)
            self.assertIn("src/a", changed)
            self.assertIn("secret/a", changed)
            self.assertEqual(GitRepo.validate_paths(changed, ("src/**",)), ["secret/a"])

    def test_existing_clone_origin_is_reconfigured(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "clone"
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "remote", "add", "origin", "https://github.com/old/old.git"], cwd=root, check=True)
            repo = GitRepo(root, "https://github.com/new/new.git", "main")
            repo.ensure_clone()
            value = subprocess.check_output(["git", "remote", "get-url", "origin"], cwd=root, text=True).strip()
            self.assertEqual(value, "https://github.com/new/new.git")

    def test_registry_preserves_bootstrap_agent_command(self):
        with tempfile.TemporaryDirectory() as td:
            bootstrap = (RepoConfig(id="demo", url="https://github.com/o/r.git", agent_command=("custom-agent", "--x")),)
            registry = RepositoryRegistry(Path(td), bootstrap)
            self.assertEqual(registry.effective_configs()[0].agent_command, ("custom-agent", "--x"))
            registry.upsert(repo_id="demo", url="https://github.com/o/r.git", branch="main")
            self.assertEqual(registry.effective_configs()[0].agent_command, ("custom-agent", "--x"))

    def test_destructive_variants_are_detected(self):
        yes = [
            ("rm", "-r", "-f", "cache"),
            ("git", "clean", "--force", "-d"),
            ("git", "reset", "--hard=HEAD"),
            ("bash", "-c", "rm -r -f cache"),
            ("mkfs.ext4", "/dev/example"),
        ]
        for argv in yes:
            with self.subTest(argv=argv):
                self.assertTrue(RepositoryRegistry._argv_is_destructive(argv))
        self.assertFalse(RepositoryRegistry._argv_is_destructive(("rm", "-r", "cache")))

    def test_atomic_claim_respects_pause(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.sqlite3")
            try:
                db.upsert_discovered("r", "TASK-PAUSE", "h", "agent/TASK-PAUSE")
                db.set_scheduler_paused(True)
                self.assertIsNone(db.claim_task("r", "TASK-PAUSE", 3, respect_scheduler_pause=True))
                self.assertEqual(db.get_task("r", "TASK-PAUSE").status, "pending")
                db.set_scheduler_paused(False)
                self.assertEqual(db.claim_task("r", "TASK-PAUSE", 3, respect_scheduler_pause=True), 1)
            finally:
                db.close()

    def test_managed_controller_can_be_empty_after_all_removed(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Config(
                controller=ControllerConfig(workspace_root=Path(td) / "ws"),
                agent=AgentConfig(command=("true",)),
                execution=ExecutionConfig(),
                repos=(RepoConfig(id="demo", url="https://github.com/o/r.git"),),
            )
            registry = RepositoryRegistry(cfg.controller.workspace_root, cfg.repos)
            registry.remove("demo")
            from salamanda.managed_controller import ManagedController
            controller = ManagedController(cfg)
            try:
                self.assertEqual(controller.repos, {})
            finally:
                controller.close()

    def test_glob_evaluator_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            work = base / "work"
            outside = base / "outside"
            work.mkdir(); outside.mkdir()
            (outside / "proof.txt").write_text("secret", encoding="utf-8")
            (work / "reports").mkdir()
            (work / "reports" / "ext").symlink_to(outside, target_is_directory=True)
            spec = EvaluatorSpec("g", "glob_count", "error", {"pattern":"reports/ext/*.txt", "min_count":1})
            report = run_evaluators(work, (spec,))
            self.assertEqual(report.verdict, "FAIL")
            self.assertEqual(report.results[0].status, "UNKNOWN")

    def test_sha_read_error_becomes_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "proof.bin"
            path.write_bytes(b"abc")
            spec = EvaluatorSpec("s", "sha256", "error", {"path":"proof.bin", "expected":"x"})
            original_open = Path.open
            def broken_open(self, *args, **kwargs):
                if self.name == "proof.bin":
                    raise OSError("synthetic read failure")
                return original_open(self, *args, **kwargs)
            with mock.patch("pathlib.Path.open", broken_open):
                report = run_evaluators(root, (spec,))
            self.assertEqual(report.results[0].status, "UNKNOWN")
            self.assertEqual(report.verdict, "FAIL")

    def test_progress_regression_keeps_high_water(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            health_file = root / "health.json"
            spec = HealthSpec(
                path="health.json", stale_after_seconds=100, startup_grace_seconds=0,
                poll_seconds=1.0, progress_key="progress", total_key=None, phase_key=None,
                progress_stale_after_seconds=None, status_publish_seconds=30,
            )
            health_file.write_text(json.dumps({"progress":10}), encoding="utf-8")
            first = sample_health(worktree=root, spec=spec, started_at=1, now=10)
            health_file.write_text(json.dumps({"progress":5}), encoding="utf-8")
            second = sample_health(worktree=root, spec=spec, started_at=1, previous_json=json.dumps(first.to_dict()), now=11)
            self.assertEqual(second.progress_status, "REGRESSED")
            health_file.write_text(json.dumps({"progress":6}), encoding="utf-8")
            third = sample_health(worktree=root, spec=spec, started_at=1, previous_json=json.dumps(second.to_dict()), now=12)
            self.assertEqual(third.progress_status, "REGRESSED")
            self.assertEqual(third.progress_high_water, 10)

    def test_completed_stale_health_is_not_attention(self):
        task = {"status":"completed", "steps":[{"status":"succeeded", "health_status":"STALLED", "progress_status":"REGRESSED"}]}
        self.assertFalse(DashboardData._is_attention(task))


if __name__ == "__main__":
    unittest.main()
''',
)

print("Audit hardening patch applied successfully")
