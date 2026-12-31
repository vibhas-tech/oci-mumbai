"""Persistent deployment state management and orphan git branch sync (oci-state)."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from src.config import (
    ALLOWED_BOOT_VOLUME_GB,
    ALLOWED_MEMORY_GB,
    ALLOWED_OCPUS,
    EXPECTED_INSTANCE_NAME,
    EXPECTED_REGION,
    SHAPE,
)

STATE_BRANCH = "oci-state"
STATE_FILENAME = "deployment-state.json"


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(ts: str | None) -> datetime | None:
    """Parse an ISO-8601 Z timestamp into an aware UTC datetime."""
    if not ts:
        return None
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    return datetime.fromisoformat(ts)


class DeploymentStateStore:
    """Reads and atomically writes non-sensitive deployment state JSON."""

    def __init__(self, state_dir: Path | str) -> None:
        self.state_dir = Path(state_dir)
        self.state_path = self.state_dir / STATE_FILENAME

    def read(self) -> dict[str, Any] | None:
        """Return parsed deployment-state.json if present, else None."""
        if not self.state_path.exists():
            return None
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def clear(self) -> None:
        """Remove local deployment-state.json."""
        if self.state_path.exists():
            self.state_path.unlink()

    def write_state(
        self,
        *,
        status: str,
        lifecycle_state: str | None = None,
        opc_retry_token: str | None = None,
        retry_token_created_at: str | None = None,
        attempt_count: int = 0,
        retry_after_until: str | None = None,
        last_error_category: str | None = None,
        last_message: str = "",
        workflow_disabled: bool = False,
    ) -> dict[str, Any]:
        """Atomically persist sanitized state (never storing secrets, OCIDs, or IPs)."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "schema_version": 2,
            "status": status,
            "lifecycle_state": lifecycle_state,
            "opc_retry_token": opc_retry_token,
            "retry_token_created_at": retry_token_created_at,
            "instance_name": EXPECTED_INSTANCE_NAME,
            "region": EXPECTED_REGION,
            "shape": SHAPE,
            "ocpus": ALLOWED_OCPUS,
            "memory_gb": ALLOWED_MEMORY_GB,
            "boot_volume_gb": ALLOWED_BOOT_VOLUME_GB,
            "attempt_count": attempt_count,
            "retry_after_until": retry_after_until,
            "last_error_category": last_error_category,
            "last_message": last_message,
            "workflow_disabled": workflow_disabled,
            "updated_at": utc_now_iso(),
        }
        fd, tmp_name = tempfile.mkstemp(prefix=".state-", dir=str(self.state_dir))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.state_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink()
            raise
        return payload


@contextlib.contextmanager
def _git_askpass_env(token: str | None) -> Iterator[dict[str, str]]:
    """Provide GITHUB_TOKEN via GIT_ASKPASS without storing credentials on disk."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if not token:
        yield env
        return

    with tempfile.TemporaryDirectory(prefix="git-askpass-") as tmpdir:
        os.chmod(tmpdir, 0o700)
        askpass = Path(tmpdir) / "askpass.sh"
        askpass.write_text(
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            "  *Username*) printf '%s\\n' 'x-access-token' ;;\n"
            "  *Password*) printf '%s\\n' \"$OCI_GIT_TOKEN\" ;;\n"
            "  *) printf '\\n' ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        os.chmod(askpass, stat.S_IRUSR | stat.S_IXUSR)
        env["GIT_ASKPASS"] = str(askpass)
        env["OCI_GIT_TOKEN"] = token
        yield env


def _git(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        check=check,
    )


class GitStateBackend:
    """Synchronizes deployment-state.json with the isolated oci-state git branch."""

    def __init__(
        self,
        state_dir: Path | str,
        *,
        repo_dir: Path | str = ".",
        remote_url: str | None = None,
        token: str | None = None,
        branch: str = STATE_BRANCH,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.repo_dir = Path(repo_dir)
        self.remote_url = remote_url
        self.token = token
        self.branch = branch

    def _resolve_remote(self) -> str:
        if self.remote_url:
            return self.remote_url
        return _git(["remote", "get-url", "origin"], cwd=self.repo_dir).stdout.strip()

    def pull(self) -> bool:
        """Fetch oci-state branch into state_dir. Returns True if remote branch exists."""
        url = self._resolve_remote()
        with _git_askpass_env(self.token) as env:
            probe = _git(
                ["ls-remote", "--exit-code", "--heads", url, self.branch],
                env=env,
                check=False,
            )
            if (self.state_dir / ".git").exists():
                if probe.returncode == 0:
                    _git(["fetch", "--depth", "1", "origin", self.branch], cwd=self.state_dir, env=env)
                    _git(["checkout", "-B", self.branch, "FETCH_HEAD"], cwd=self.state_dir, env=env)
                    return True
                return False

            self.state_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.state_dir, 0o700)
            if probe.returncode == 0:
                _git(
                    ["clone", "--single-branch", "--branch", self.branch, "--depth", "1", url, str(self.state_dir)],
                    env=env,
                )
                return True

            _git(["init", "-b", self.branch], cwd=self.state_dir, env=env)
            _git(["remote", "add", "origin", url], cwd=self.state_dir, env=env)
            return False

    def push(self, *, message: str = "Update OCI deployment state") -> bool:
        """Commit and push deployment-state.json changes (including removal) to oci-state."""
        if not (self.state_dir / ".git").exists():
            return False

        state_file = self.state_dir / STATE_FILENAME
        has_head = _git(["rev-parse", "--verify", "HEAD"], cwd=self.state_dir, check=False).returncode == 0
        if not state_file.exists() and not has_head:
            return False

        with _git_askpass_env(self.token) as env:
            _git(["config", "user.name", "github-actions[bot]"], cwd=self.state_dir, env=env)
            _git(
                ["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
                cwd=self.state_dir,
                env=env,
            )
            status = _git(["status", "--porcelain", "--", STATE_FILENAME], cwd=self.state_dir, env=env)
            if not status.stdout.strip():
                return False

            _git(["add", "-A", "--", STATE_FILENAME], cwd=self.state_dir, env=env)
            _git(["commit", "-m", message], cwd=self.state_dir, env=env)
            _git(["push", "origin", f"HEAD:refs/heads/{self.branch}"], cwd=self.state_dir, env=env)
            return True
