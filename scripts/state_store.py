"""Persistent duplicate-prevention state store and local process lock."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.config import INSTANCE_NAME, REGION, SHAPE

RECORD_FILENAME = "launch-record.json"
LOCK_FILENAME = "process.lock"


class LaunchBlockedError(RuntimeError):
    """Raised when an existing launch record blocks further provisioning attempts."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class StateStore:
    """Manages local process locking and persistent launch-record JSON state."""

    def __init__(self, state_dir: Path | str) -> None:
        self.state_dir = Path(state_dir)
        self.record_path = self.state_dir / RECORD_FILENAME
        self.lock_path = self.state_dir / LOCK_FILENAME
        self._lock_handle = None

    def ensure_dir(self) -> None:
        """Create state directory with restrictive owner-only permissions."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)

    def acquire_process_lock(self) -> None:
        """Acquire a non-blocking exclusive flock to prevent parallel local runs."""
        self.ensure_dir()
        handle = self.lock_path.open("w", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise LaunchBlockedError(
                "Another provisioning process is already running in this state directory."
            ) from exc
        self._lock_handle = handle

    def release_process_lock(self) -> None:
        """Release the process lock if currently held."""
        if self._lock_handle is not None:
            try:
                fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_handle.close()
                self._lock_handle = None

    def read_record(self) -> dict[str, Any] | None:
        """Return parsed launch-record.json if it exists, otherwise None."""
        if not self.record_path.exists():
            return None
        return json.loads(self.record_path.read_text(encoding="utf-8"))

    def ensure_no_blocking_record(self) -> None:
        """Refuse to run if a prior launch record exists (provisioned, in_flight, or uncertain)."""
        if not self.record_path.exists():
            return
        try:
            data = self.read_record() or {}
        except (OSError, json.JSONDecodeError) as exc:
            raise LaunchBlockedError(
                "Unreadable launch-record.json exists. Inspect OCI Console before clearing state."
            ) from exc
        status = data.get("status", "unknown")
        updated_at = data.get("updated_at", "unknown")
        raise LaunchBlockedError(
            f"Launch blocked by persistent launch-record.json (status={status}, updated_at={updated_at}). "
            "Verify Compute > Instances in OCI Console before clearing oci-state."
        )

    def create_in_flight(self, token: str, run_id: str | None = None) -> dict[str, Any]:
        """Atomically create launch-record.json before calling OCI launch_instance."""
        self.ensure_dir()
        payload = self._build_payload(
            status="in_flight",
            token=token,
            run_id=run_id,
        )
        # O_CREAT | O_EXCL semantics via mode 'x' prevent two concurrent attempts.
        with self.record_path.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(self.record_path, 0o600)
        return payload

    def clear_in_flight(self) -> None:
        """Remove launch-record.json ONLY after a confirmed Out of Capacity rejection."""
        if self.record_path.exists():
            self.record_path.unlink()

    def mark_provisioned(
        self,
        token: str,
        lifecycle_state: str,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist provisioned state after OCI accepts launch_instance."""
        payload = self._build_payload(
            status="provisioned",
            token=token,
            lifecycle_state=lifecycle_state,
            run_id=run_id,
        )
        self._atomic_write(payload)
        return payload

    def mark_uncertain(
        self,
        token: str,
        error_category: str,
        *,
        http_status: int | None = None,
        oci_code: str | None = None,
        request_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist uncertain/blocked state after timeout, interruption, or non-capacity error."""
        payload = self._build_payload(
            status="uncertain",
            token=token,
            error_category=error_category,
            http_status=http_status,
            oci_code=oci_code,
            request_id=request_id,
            run_id=run_id,
        )
        self._atomic_write(payload)
        return payload

    def _build_payload(
        self,
        *,
        status: str,
        token: str,
        lifecycle_state: str | None = None,
        error_category: str | None = None,
        http_status: int | None = None,
        oci_code: str | None = None,
        request_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "status": status,
            "opc_retry_token": token,
            "instance_name": INSTANCE_NAME,
            "shape": SHAPE,
            "region": REGION,
            "lifecycle_state": lifecycle_state,
            "error_category": error_category,
            "http_status": http_status,
            "oci_code": oci_code,
            "request_id": request_id,
            "github_run_id": run_id,
            "updated_at": _utc_now_iso(),
        }

    def _atomic_write(self, payload: dict[str, Any]) -> None:
        self.ensure_dir()
        fd, tmp_name = tempfile.mkstemp(prefix=".record-", dir=str(self.state_dir))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.record_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink()
            raise
