"""Safety guards for trusted CI execution, free-tier limits, duplicate prevention, and rate limits."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

import oci

from src.config import MAX_ALWAYS_FREE_STORAGE_GB, SHAPE, RuntimeConfig
from src.deployment_state import parse_iso


class GuardError(RuntimeError):
    """Raised when a safety, trust, quota, or duplicate-prevention guard blocks deployment."""


class PendingWorkRequestError(GuardError):
    """Raised when an OCI Compute launch work request is already accepted or in progress."""


@dataclass(frozen=True)
class ExistingInstanceInfo:
    """Sanitized status of an existing non-terminated OCI instance (no OCIDs or IPs)."""

    lifecycle_state: str
    matches_target_name: bool
    shape: str


def verify_trusted_execution(environ: Mapping[str, str] | None = None) -> None:
    """Enforce default-branch-only execution and reject untrusted pull request events."""
    env = os.environ if environ is None else environ
    if (env.get("GITHUB_ACTIONS") or "").lower() != "true":
        return

    event_name = (env.get("GITHUB_EVENT_NAME") or "").strip()
    if event_name not in ("schedule", "workflow_dispatch"):
        raise GuardError(
            f"Refusing execution for untrusted GitHub event '{event_name}'. "
            "Only 'schedule' and 'workflow_dispatch' are allowed."
        )

    default_branch = (env.get("DEFAULT_BRANCH") or "main").strip()
    expected_ref = f"refs/heads/{default_branch}"
    actual_ref = (env.get("GITHUB_REF") or "").strip()
    if actual_ref != expected_ref:
        raise GuardError(
            f"Refusing execution on non-default ref '{actual_ref}'. "
            f"Only '{expected_ref}' is trusted."
        )


def verify_activation_gates(cfg: RuntimeConfig, *, dry_run_requested: bool) -> str:
    """Determine execution mode ('dry_run', 'standby', or 'deploy') from gates."""
    if dry_run_requested:
        if not cfg.free_tier_confirmed:
            raise GuardError(
                "FREE_TIER_CONFIRMED must be set to 'true' after verifying OCI Always Free eligibility."
            )
        return "dry_run"
    if not cfg.deploy_enabled:
        return "standby"
    if not cfg.free_tier_confirmed:
        raise GuardError(
            "FREE_TIER_CONFIRMED must be set to 'true' after verifying OCI Always Free eligibility."
        )
    return "deploy"


def check_rate_limit_backoff(state: dict[str, Any] | None, *, now: datetime | None = None) -> bool:
    """Return True if a previous Retry-After window is still active."""
    if not state:
        return False
    retry_after = parse_iso(state.get("retry_after_until"))
    if retry_after is None:
        return False
    current = now or datetime.now(timezone.utc)
    return current < retry_after


def evaluate_persistent_lock(state: dict[str, Any] | None) -> str:
    """Interpret persistent state into 'proceed', 'monitor', 'reconcile', or 'already_disabled'."""
    if not state:
        return "proceed"
    status = state.get("status", "idle")
    if status == "idle":
        return "proceed"
    if status == "provisioning":
        return "monitor"
    if status == "running":
        if state.get("workflow_disabled"):
            return "already_disabled"
        return "monitor"
    if status == "reconcile_needed":
        return "reconcile"
    if status == "terminated_externally":
        raise GuardError(
            "Previous instance was terminated externally. Automatic recreation is disabled; "
            "perform a manual state reset only if you intentionally want a new deployment."
        )
    if status == "blocked_manual":
        category = state.get("last_error_category") or "UNKNOWN"
        raise GuardError(
            f"Deployment paused pending manual resolution (last_error_category={category}). "
            "Fix the underlying OCI issue and reset state before resuming."
        )
    raise GuardError(f"Unrecognized persistent deployment state '{status}'. Stopping safely.")


def _list_all(fn: Any, **kwargs: Any) -> list[Any]:
    return list(oci.pagination.list_call_get_all_results(fn, **kwargs).data)


def find_active_instance(compute_client: Any, cfg: RuntimeConfig) -> ExistingInstanceInfo | None:
    """Inspect all non-TERMINATED instances matching target name or Always Free A1 shape."""
    instances = _list_all(compute_client.list_instances, compartment_id=cfg.compartment_ocid)
    matching = [
        inst
        for inst in instances
        if inst.lifecycle_state != "TERMINATED"
        and (inst.display_name == cfg.instance_name or inst.shape == SHAPE)
    ]
    if not matching:
        return None

    # Prefer exact target name match if multiple exist
    target = next((i for i in matching if i.display_name == cfg.instance_name), matching[0])
    return ExistingInstanceInfo(
        lifecycle_state=str(target.lifecycle_state),
        matches_target_name=(target.display_name == cfg.instance_name),
        shape=str(target.shape),
    )


def check_pending_work_requests(work_requests_client: Any, compartment_id: str) -> None:
    """Check for in-flight Compute launch work requests to prevent duplicate launches."""
    if work_requests_client is None:
        return
    try:
        response = work_requests_client.list_work_requests(compartment_id=compartment_id, limit=50)
        data = getattr(response, "data", [])
        items = getattr(data, "items", data) or []
    except oci.exceptions.ServiceError as err:
        if getattr(err, "status", None) in (403, 404):
            print(
                "Note: WorkRequest listing unavailable under current IAM permissions; "
                "relying on instance inventory and persistent state.",
                flush=True,
            )
            return
        raise

    for wr in items:
        status = str(getattr(wr, "status", "") or "").upper()
        op_type = str(getattr(wr, "operation_type", "") or "").upper()
        if status in ("ACCEPTED", "IN_PROGRESS") and ("INSTANCE" in op_type or "LAUNCH" in op_type):
            raise PendingWorkRequestError(
                f"Pending OCI work request detected (status={status}). "
                "Refusing duplicate launch attempt."
            )


def check_storage_allowance(
    blockstorage_client: Any,
    cfg: RuntimeConfig,
    availability_domain: str,
) -> int:
    """Verify total non-terminated boot + block storage remains within 200 GB Always Free cap."""
    boot_vols = _list_all(
        blockstorage_client.list_boot_volumes,
        availability_domain=availability_domain,
        compartment_id=cfg.compartment_ocid,
    )
    block_vols = _list_all(
        blockstorage_client.list_volumes,
        compartment_id=cfg.compartment_ocid,
    )
    used_gb = sum(
        int(v.size_in_gbs)
        for v in (boot_vols + block_vols)
        if getattr(v, "lifecycle_state", None) != "TERMINATED"
    )
    if used_gb + cfg.boot_volume_gb > MAX_ALWAYS_FREE_STORAGE_GB:
        raise GuardError(
            f"Always Free storage allowance would be exceeded "
            f"(used={used_gb} GB, requested={cfg.boot_volume_gb} GB, cap={MAX_ALWAYS_FREE_STORAGE_GB} GB)."
        )
    return used_gb
