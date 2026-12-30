"""Git branch synchronization for persistent duplicate-prevention state (oci-state)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Iterator

from scripts.state_store import RECORD_FILENAME

STATE_BRANCH = "oci-state"


@contextlib.contextmanager
def _git_env_with_askpass(token: str | None) -> Iterator[dict[str, str]]:
    """Provide GITHUB_TOKEN to git via GIT_ASKPASS without storing credentials in .git/config."""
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


def _run_git(args: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        check=check,
    )


def resolve_remote_url(repo_dir: Path, remote_override: str | None = None) -> str:
    """Resolve the git remote URL from override or existing repository."""
    if remote_override:
        return remote_override
    proc = _run_git(["remote", "get-url", "origin"], cwd=repo_dir)
    return proc.stdout.strip()


def pull_state(
    state_dir: Path,
    *,
    repo_dir: Path,
    remote_url: str | None = None,
    token: str | None = None,
    branch: str = STATE_BRANCH,
) -> bool:
    """Fetch persistent state branch into state_dir. Returns True if remote branch existed."""
    url = resolve_remote_url(repo_dir, remote_url)
    with _git_env_with_askpass(token) as env:
        probe = _run_git(
            ["ls-remote", "--exit-code", "--heads", url, branch],
            env=env,
            check=False,
        )
        if state_dir.exists():
            # Clean directory only if empty; otherwise reuse existing git dir if valid
            if (state_dir / ".git").exists():
                if probe.returncode == 0:
                    _run_git(["fetch", "--depth", "1", "origin", branch], cwd=state_dir, env=env)
                    _run_git(["checkout", "-B", branch, "FETCH_HEAD"], cwd=state_dir, env=env)
                    return True
                return False

        state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(state_dir, 0o700)

        if probe.returncode == 0:
            _run_git(
                ["clone", "--single-branch", "--branch", branch, "--depth", "1", url, str(state_dir)],
                env=env,
            )
            return True

        _run_git(["init", "-b", branch], cwd=state_dir, env=env)
        _run_git(["remote", "add", "origin", url], cwd=state_dir, env=env)
        return False


def push_state(
    state_dir: Path,
    *,
    token: str | None = None,
    branch: str = STATE_BRANCH,
    commit_message: str = "Update OCI provisioning launch record",
) -> bool:
    """Commit and push launch-record.json to state branch if present and changed.

    Returns True if a commit was pushed, False if there was nothing to persist.
    """
    record_file = state_dir / RECORD_FILENAME
    if not record_file.exists():
        return False
    if not (state_dir / ".git").exists():
        raise RuntimeError(f"State directory {state_dir} is not initialized as a git repo.")

    with _git_env_with_askpass(token) as env:
        _run_git(["config", "user.name", "github-actions[bot]"], cwd=state_dir, env=env)
        _run_git(
            ["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
            cwd=state_dir,
            env=env,
        )
        status = _run_git(["status", "--porcelain", "--", RECORD_FILENAME], cwd=state_dir, env=env)
        if not status.stdout.strip():
            return False

        _run_git(["add", "--", RECORD_FILENAME], cwd=state_dir, env=env)
        _run_git(["commit", "-m", commit_message], cwd=state_dir, env=env)
        _run_git(["push", "origin", f"HEAD:refs/heads/{branch}"], cwd=state_dir, env=env)
        return True


def format_state_status(state_dir: Path) -> str:
    """Return a human-readable status summary of launch-record.json without secrets."""
    record_file = state_dir / RECORD_FILENAME
    if not record_file.exists():
        return "No persistent launch lock present (launch-record.json absent)."
    data = json.loads(record_file.read_text(encoding="utf-8"))
    parts = [
        f"status={data.get('status', 'unknown')}",
        f"instance_name={data.get('instance_name', 'unknown')}",
        f"shape={data.get('shape', 'unknown')}",
        f"region={data.get('region', 'unknown')}",
        f"updated_at={data.get('updated_at', 'unknown')}",
    ]
    if data.get("error_category"):
        parts.append(f"error_category={data['error_category']}")
    if data.get("lifecycle_state"):
        parts.append(f"lifecycle_state={data['lifecycle_state']}")
    return "Persistent launch lock present: " + ", ".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync OCI persistent launch state branch.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_pull = sub.add_parser("pull")
    p_pull.add_argument("--state-dir", required=True, type=Path)
    p_pull.add_argument("--repo-dir", default=Path("."), type=Path)
    p_pull.add_argument("--remote-url", default=None)

    p_push = sub.add_parser("push")
    p_push.add_argument("--state-dir", required=True, type=Path)
    p_push.add_argument("--message", default="Update OCI provisioning launch record")

    p_status = sub.add_parser("status")
    p_status.add_argument("--state-dir", required=True, type=Path)

    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN")

    if args.command == "pull":
        existed = pull_state(
            args.state_dir,
            repo_dir=args.repo_dir,
            remote_url=args.remote_url,
            token=token,
        )
        print(f"State branch '{STATE_BRANCH}' {'fetched' if existed else 'initialized locally'}.")
        return 0

    if args.command == "push":
        pushed = push_state(args.state_dir, token=token, commit_message=args.message)
        print("State pushed to remote." if pushed else "No persistent launch record to push.")
        return 0

    if args.command == "status":
        print(format_state_status(args.state_dir))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
