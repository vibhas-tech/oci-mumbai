"""Single-attempt OCI deployment, reconciliation, lifecycle monitoring, and summary generator."""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import oci

from src.config import (
    EXPECTED_REGION,
    SHAPE,
    ConfigError,
    RuntimeConfig,
    load_runtime_config,
    sanitize_text,
)
from src.deployment_state import DeploymentStateStore, GitStateBackend, parse_iso, utc_now_iso
from src.guards import (
    GuardError,
    PendingWorkRequestError,
    check_pending_work_requests,
    check_rate_limit_backoff,
    check_storage_allowance,
    evaluate_persistent_lock,
    find_active_instance,
    verify_activation_gates,
    verify_trusted_execution,
)
from src.oci_client import (
    OciClients,
    build_clients,
    build_launch_details,
    classify_oci_error,
    discover_target_resources,
)

TOKEN_MAX_AGE_HOURS = 23
OCI_INSTANCES_CONSOLE_URL = "https://cloud.oracle.com/compute/instances?region=ap-mumbai-1"


@dataclass(frozen=True)
class DeployResult:
    """Structured outcome of a single scheduled or manual execution."""

    outcome: str
    should_disable_workflow: bool
    exit_code: int
    state_changed: bool
    message: str


def _write_github_outputs(path: Path | None, values: dict[str, str]) -> None:
    if path is None:
        return
    with path.open("a", encoding="utf-8") as handle:
        for key, val in values.items():
            handle.write(f"{key}={val}\n")


def _append_summary(path: Path | None, markdown: str) -> None:
    if path is None:
        return
    with path.open("a", encoding="utf-8") as handle:
        handle.write(markdown + "\n")


def _format_success_summary(cfg: RuntimeConfig, lifecycle_state: str) -> str:
    return (
        "## OCI Always Free Deployment Summary\n\n"
        f"- **Instance Name:** `{cfg.instance_name}`\n"
        f"- **Region:** `{cfg.region}`\n"
        f"- **Shape:** `{SHAPE}`\n"
        f"- **CPU / RAM:** `{cfg.ocpus} OCPU / {cfg.memory_gb} GB RAM`\n"
        f"- **Boot Volume:** `{cfg.boot_volume_gb} GB`\n"
        f"- **Status:** `{lifecycle_state}`\n"
        f"- **Automatic Retries:** Stopped (workflow disabled automatically after `RUNNING`)\n"
        f"- **Oracle Console:** [View Compute Instances in Mumbai]({OCI_INSTANCES_CONSOLE_URL})\n\n"
        "> Public IP, OCIDs, and credentials are intentionally omitted from public logs.\n"
    )


def _select_idempotent_token(state: dict[str, Any] | None, *, now: datetime) -> tuple[str, str]:
    """Reuse an unexpired (<23h) opc_retry_token during reconciliation, else generate a new UUID."""
    if state and state.get("status") == "reconcile_needed" and state.get("opc_retry_token"):
        created = parse_iso(state.get("retry_token_created_at"))
        if created is not None and (now - created) < timedelta(hours=TOKEN_MAX_AGE_HOURS):
            return str(state["opc_retry_token"]), str(state["retry_token_created_at"])
    return str(uuid.uuid4()), utc_now_iso()


def execute_single_run(
    *,
    environ: Mapping[str, str] | None = None,
    state_store: DeploymentStateStore,
    dry_run_requested: bool = False,
    reset_requested: bool = False,
    confirm_reset: str = "",
    clients_factory=build_clients,
    now_fn=lambda: datetime.now(timezone.utc),
) -> DeployResult:
    """Execute exactly one safety-checked deploy/monitor/reconcile pass and exit."""
    env = os.environ if environ is None else environ
    verify_trusted_execution(env)

    state = state_store.read()
    now = now_fn()

    if check_rate_limit_backoff(state, now=now):
        return DeployResult(
            outcome="rate_limit_backoff",
            should_disable_workflow=False,
            exit_code=0,
            state_changed=False,
            message="Respecting OCI Retry-After backoff window; skipping this scheduled attempt.",
        )

    cfg: RuntimeConfig | None = None
    try:
        # Keep scheduled runs silent and green until the user explicitly enables deployment or dry-run
        deploy_flag = (env.get("DEPLOY_ENABLED") or "false").strip().lower()
        if not dry_run_requested and not reset_requested and deploy_flag == "false":
            return DeployResult(
                outcome="standby_disabled",
                should_disable_workflow=False,
                exit_code=0,
                state_changed=False,
                message="DEPLOY_ENABLED is false. Standby mode active; no secrets required and no launch attempted.",
            )

        cfg = load_runtime_config(env)
        mode = verify_activation_gates(cfg, dry_run_requested=dry_run_requested)

        if mode == "standby":
            return DeployResult(
                outcome="standby_disabled",
                should_disable_workflow=False,
                exit_code=0,
                state_changed=False,
                message="DEPLOY_ENABLED is false. Standby mode active; no launch attempted.",
            )

        clients: OciClients = clients_factory(cfg)
        resources = discover_target_resources(clients, cfg)

        if mode == "dry_run":
            # Read-only checks must precede lock updates, resets and provisioning.
            find_active_instance(clients.compute, cfg)
            check_pending_work_requests(clients.work_requests, cfg.compartment_ocid)
            used_gb = check_storage_allowance(
                clients.blockstorage, cfg, resources.availability_domain
            )
            return DeployResult(
                outcome="dry_run_passed",
                should_disable_workflow=False,
                exit_code=0,
                state_changed=False,
                message=(
                    f"[DRY-RUN] Verified {EXPECTED_REGION} ({resources.availability_domain}), "
                    f"VCN '{resources.vcn_name}', subnet '{resources.subnet_name}', "
                    f"image '{resources.image_name}', storage used={used_gb} GB. "
                    "No launch_instance call was made."
                ),
            )

        if reset_requested:
            if confirm_reset.strip() != "RESET":
                raise GuardError("Manual state reset requires confirm_reset='RESET'.")
            existing_before_reset = find_active_instance(clients.compute, cfg)
            if existing_before_reset is not None:
                raise GuardError(
                    f"Cannot reset state while '{cfg.instance_name}' or {SHAPE} is active "
                    f"(state={existing_before_reset.lifecycle_state})."
                )
            check_pending_work_requests(clients.work_requests, cfg.compartment_ocid)
            state_store.clear()
            return DeployResult(
                outcome="state_reset",
                should_disable_workflow=False,
                exit_code=0,
                state_changed=True,
                message="Persistent deployment state manually reset after verifying no active OCI instance.",
            )

        lock_action = evaluate_persistent_lock(state)
        if lock_action == "already_disabled":
            return DeployResult(
                outcome="already_running",
                should_disable_workflow=True,
                exit_code=0,
                state_changed=False,
                message="Instance already recorded as RUNNING and locked.",
            )

        existing = find_active_instance(clients.compute, cfg)

        if lock_action == "monitor":
            if existing is None:
                state_store.write_state(
                    status="terminated_externally",
                    lifecycle_state="TERMINATED",
                    attempt_count=int((state or {}).get("attempt_count", 0)),
                    last_message="Instance no longer active in OCI; automatic recreation disabled.",
                    workflow_disabled=False,
                )
                return DeployResult(
                    outcome="terminated_externally",
                    should_disable_workflow=False,
                    exit_code=1,
                    state_changed=True,
                    message="Previously provisioned instance is terminated/missing. Refusing to recreate automatically.",
                )

            if existing.lifecycle_state == "RUNNING":
                state_store.write_state(
                    status="running",
                    lifecycle_state="RUNNING",
                    opc_retry_token=(state or {}).get("opc_retry_token"),
                    retry_token_created_at=(state or {}).get("retry_token_created_at"),
                    attempt_count=int((state or {}).get("attempt_count", 1)),
                    last_message="Instance reached RUNNING state; automatic retries stopped.",
                    workflow_disabled=True,
                )
                return DeployResult(
                    outcome="running",
                    should_disable_workflow=True,
                    exit_code=0,
                    state_changed=True,
                    message=_format_success_summary(cfg, "RUNNING"),
                )

            state_store.write_state(
                status="provisioning",
                lifecycle_state=existing.lifecycle_state,
                opc_retry_token=(state or {}).get("opc_retry_token"),
                retry_token_created_at=(state or {}).get("retry_token_created_at"),
                attempt_count=int((state or {}).get("attempt_count", 1)),
                last_message=f"Monitoring existing instance (state={existing.lifecycle_state}).",
                workflow_disabled=False,
            )
            return DeployResult(
                outcome="monitoring_provisioning",
                should_disable_workflow=False,
                exit_code=0,
                state_changed=True,
                message=f"Existing instance is {existing.lifecycle_state}. Monitoring until RUNNING.",
            )

        # If lock was idle/reconcile, still check live OCI for any existing instance or pending work request
        if existing is not None:
            is_running = existing.lifecycle_state == "RUNNING"
            state_store.write_state(
                status="running" if is_running else "provisioning",
                lifecycle_state=existing.lifecycle_state,
                attempt_count=int((state or {}).get("attempt_count", 0)),
                last_message=f"Detected existing OCI instance (state={existing.lifecycle_state}).",
                workflow_disabled=is_running,
            )
            return DeployResult(
                outcome="running" if is_running else "monitoring_provisioning",
                should_disable_workflow=is_running,
                exit_code=0,
                state_changed=True,
                message=(
                    _format_success_summary(cfg, "RUNNING")
                    if is_running
                    else f"Existing instance found ({existing.lifecycle_state}); skipping launch and monitoring."
                ),
            )

        check_pending_work_requests(clients.work_requests, cfg.compartment_ocid)
        used_gb = check_storage_allowance(
            clients.blockstorage, cfg, resources.availability_domain
        )

        details = build_launch_details(cfg, resources)
        token, token_ts = _select_idempotent_token(state, now=now)
        attempts = int((state or {}).get("attempt_count", 0)) + 1

        # Persist reconcile_needed BEFORE sending the HTTP request in case the runner crashes mid-call
        state_store.write_state(
            status="reconcile_needed",
            opc_retry_token=token,
            retry_token_created_at=token_ts,
            attempt_count=attempts,
            last_message="Launch request in flight.",
        )

        try:
            response = clients.compute.launch_instance(
                details,
                opc_retry_token=token,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
        except oci.exceptions.ServiceError as err:
            classified = classify_oci_error(err)
            if classified.category == "OUT_OF_CAPACITY":
                state_store.clear()
                return DeployResult(
                    outcome="out_of_capacity",
                    should_disable_workflow=False,
                    exit_code=0,
                    state_changed=(state is not None),
                    message="Out of capacity for shape VM.Standard.A1.Flex. Will retry on next scheduled run.",
                )

            if classified.reconcile_required:
                retry_until = None
                if classified.retry_after_seconds:
                    retry_until = (now + timedelta(seconds=classified.retry_after_seconds)).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                state_store.write_state(
                    status="reconcile_needed",
                    opc_retry_token=token,
                    retry_token_created_at=token_ts,
                    attempt_count=attempts,
                    retry_after_until=retry_until,
                    last_error_category=classified.category,
                    last_message=f"Transient/ambiguous OCI response ({classified.category}); reconciliation required.",
                )
                return DeployResult(
                    outcome="reconcile_scheduled",
                    should_disable_workflow=False,
                    exit_code=0,
                    state_changed=True,
                    message=f"Deferred cleanly on {classified.category}; next run will reconcile before retrying.",
                )

            state_store.write_state(
                status="blocked_manual",
                opc_retry_token=token,
                retry_token_created_at=token_ts,
                attempt_count=attempts,
                last_error_category=classified.category,
                last_message=f"Stopped safely on {classified.category} (status={classified.http_status}).",
            )
            return DeployResult(
                outcome="blocked_manual",
                should_disable_workflow=False,
                exit_code=1,
                state_changed=True,
                message=f"Stopped safely on {classified.category} (status={classified.http_status}, code={classified.oci_code}).",
            )
        except Exception as exc:
            state_store.write_state(
                status="reconcile_needed",
                opc_retry_token=token,
                retry_token_created_at=token_ts,
                attempt_count=attempts,
                last_error_category=f"NETWORK_{type(exc).__name__}",
                last_message="Network timeout or ambiguous response during launch; reconciliation required.",
            )
            return DeployResult(
                outcome="reconcile_scheduled",
                should_disable_workflow=False,
                exit_code=0,
                state_changed=True,
                message=f"Network/timeout error ({type(exc).__name__}); next run will reconcile OCI resources before retrying.",
            )

        lifecycle_state = str(
            getattr(getattr(response, "data", None), "lifecycle_state", "PROVISIONING")
        )
        is_running = lifecycle_state == "RUNNING"
        state_store.write_state(
            status="running" if is_running else "provisioning",
            lifecycle_state=lifecycle_state,
            opc_retry_token=token,
            retry_token_created_at=token_ts,
            attempt_count=attempts,
            last_message=f"Launch accepted by OCI (state={lifecycle_state}).",
            workflow_disabled=is_running,
        )
        return DeployResult(
            outcome="running" if is_running else "provisioning_started",
            should_disable_workflow=is_running,
            exit_code=0,
            state_changed=True,
            message=(
                _format_success_summary(cfg, lifecycle_state)
                if is_running
                else f"Launch accepted (state={lifecycle_state}). Persistent lock active; next run will monitor until RUNNING."
            ),
        )
    except PendingWorkRequestError as exc:
        # A launch may still be in flight even if no instance is visible yet.
        # Keep the existing lock, never resubmit and recheck on the next tick.
        return DeployResult(
            outcome="pending_work_request",
            should_disable_workflow=False,
            exit_code=1 if reset_requested else 0,
            state_changed=False,
            message=f"{exc} Waiting for OCI; recheck on the next schedule. No launch submitted.",
        )
    except (ConfigError, GuardError) as exc:
        return DeployResult(
            outcome="stopped_safely",
            should_disable_workflow=False,
            exit_code=1,
            state_changed=False,
            message=f"Stopped safely: {sanitize_text(str(exc), cfg)}",
        )
    except oci.exceptions.ServiceError as exc:
        classified = classify_oci_error(exc)
        return DeployResult(
            outcome="oci_error",
            should_disable_workflow=False,
            exit_code=1,
            state_changed=False,
            message=f"OCI error during preflight ({classified.category}, status={classified.http_status}).",
        )
    except Exception as exc:
        return DeployResult(
            outcome="unexpected_error",
            should_disable_workflow=False,
            exit_code=1,
            state_changed=False,
            message=f"Stopped on unexpected {type(exc).__name__}: {sanitize_text(str(exc), cfg)}",
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Single-attempt OCI Mumbai Always Free deployer.")
    parser.add_argument("--state-dir", type=Path, default=Path(".oci_state"))
    parser.add_argument("--repo-dir", type=Path, default=Path("."))
    parser.add_argument("--sync-git", action="store_true", help="Pull/push oci-state branch.")
    parser.add_argument("--dry-run", action="store_true", help="Force dry-run validation only.")
    parser.add_argument("--reset-state", action="store_true", help="Manually clear persistent lock.")
    parser.add_argument("--confirm-reset", default="")
    parser.add_argument(
        "--github-output",
        type=Path,
        default=Path(os.environ["GITHUB_OUTPUT"]) if os.environ.get("GITHUB_OUTPUT") else None,
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=Path(os.environ["GITHUB_STEP_SUMMARY"]) if os.environ.get("GITHUB_STEP_SUMMARY") else None,
    )
    args = parser.parse_args(argv)

    backend: GitStateBackend | None = None
    if args.sync_git:
        backend = GitStateBackend(
            args.state_dir,
            repo_dir=args.repo_dir,
            token=os.environ.get("GITHUB_TOKEN"),
        )
        backend.pull()

    store = DeploymentStateStore(args.state_dir)
    result = execute_single_run(
        state_store=store,
        dry_run_requested=args.dry_run,
        reset_requested=args.reset_state,
        confirm_reset=args.confirm_reset,
    )

    if backend is not None and result.state_changed:
        backend.push(message=f"OCI state update: {result.outcome}")

    stream = sys.stdout if result.exit_code == 0 else sys.stderr
    print(result.message, file=stream, flush=True)

    _write_github_outputs(
        args.github_output,
        {
            "outcome": result.outcome,
            "should_disable_workflow": "true" if result.should_disable_workflow else "false",
        },
    )
    if result.outcome in ("running", "provisioning_started"):
        _append_summary(args.summary_file, result.message)
    else:
        _append_summary(
            args.summary_file,
            f"### OCI Auto-Deploy Run\n- **Outcome:** `{result.outcome}`\n- **Details:** {result.message}\n",
        )

    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
