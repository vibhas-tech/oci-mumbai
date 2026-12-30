"""CLI entrypoint for dry-run validation, preflight, and chunked 120s OCI retry execution."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from scripts.config import (
    BOOT_VOLUME_SIZE_IN_GBS,
    DEFAULT_CHUNK_MAX_SECONDS,
    INSTANCE_NAME,
    MAX_TOTAL_SECONDS,
    MEMORY_IN_GBS,
    OCPUS,
    REGION,
    REQUIRED_CONFIRM_WORD,
    RETRY_INTERVAL_SECONDS,
    SHAPE,
    ConfigError,
    RuntimeSecrets,
    TemporaryOciConfig,
    load_env_config,
    sanitize_text,
)
from scripts.oci_client import (
    NonRetryableOciError,
    SafetyCheckError,
    attempt_launch,
    build_clients,
    build_launch_details,
    check_capacity_and_duplicates,
    discover_resources,
)
from scripts.state_store import LaunchBlockedError, StateStore


class TerminationRequested(BaseException):
    """Raised on SIGINT/SIGTERM to exit safely without masking in-flight launch locks."""


@dataclass(frozen=True)
class ChunkResult:
    """Outcome of a single execution chunk."""

    outcome: str
    should_continue: bool
    attempts: int
    exit_code: int


def _install_signal_handlers() -> None:
    def _handle(signum: int, _frame) -> None:
        raise TerminationRequested(f"Received signal {signum}")

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)


def write_github_output(path: Path | None, values: dict[str, str]) -> None:
    """Write key=value outputs for GitHub Actions if GITHUB_OUTPUT path is provided."""
    if path is None:
        return
    with path.open("a", encoding="utf-8") as handle:
        for key, val in values.items():
            handle.write(f"{key}={val}\n")


def append_step_summary(path: Path | None, markdown: str) -> None:
    """Append sanitized markdown summary to GITHUB_STEP_SUMMARY if provided."""
    if path is None:
        return
    with path.open("a", encoding="utf-8") as handle:
        handle.write(markdown + "\n")


def run_retry_loop(
    *,
    clients,
    secrets: RuntimeSecrets,
    resources,
    details,
    state_store: StateStore,
    chunk_index: int,
    chunk_max_seconds: int,
    deadline_epoch: float,
    retry_interval: int = RETRY_INTERVAL_SECONDS,
    run_id: str | None = None,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> ChunkResult:
    """Run 120s-spaced OCI launch retries within chunk (<6h) and global (24h) budgets."""
    chunk_start = now_fn()
    chunk_deadline = min(chunk_start + chunk_max_seconds, deadline_epoch)
    attempts = 0

    while True:
        now = now_fn()
        if now >= deadline_epoch:
            print("24-hour maximum execution window reached. Stopping all retries.", flush=True)
            return ChunkResult(
                outcome="time_budget_exceeded",
                should_continue=False,
                attempts=attempts,
                exit_code=0,
            )
        if now >= chunk_deadline:
            print(
                f"Chunk {chunk_index} time budget reached. Handing off to next chunk.",
                flush=True,
            )
            return ChunkResult(
                outcome="chunk_handoff",
                should_continue=True,
                attempts=attempts,
                exit_code=0,
            )

        check_capacity_and_duplicates(
            clients.compute,
            clients.blockstorage,
            secrets.tenancy_ocid,
            resources.availability_domain,
        )

        attempts += 1
        print(
            f"[Chunk {chunk_index} | Attempt {attempts}] Launching {INSTANCE_NAME} "
            f"({SHAPE}, {OCPUS} OCPU, {MEMORY_IN_GBS} GB RAM, {BOOT_VOLUME_SIZE_IN_GBS} GB boot)...",
            flush=True,
        )

        if attempt_launch(clients.compute, details, state_store, run_id=run_id):
            print("Provisioning accepted. Stopping all retries immediately.", flush=True)
            return ChunkResult(
                outcome="provisioned",
                should_continue=False,
                attempts=attempts,
                exit_code=0,
            )

        print("Confirmed Out of Capacity (HTTP 500).", flush=True)

        after_attempt = now_fn()
        if after_attempt + retry_interval >= deadline_epoch:
            print(
                "24-hour maximum execution window would be exceeded before next attempt. "
                "Stopping all retries.",
                flush=True,
            )
            return ChunkResult(
                outcome="time_budget_exceeded",
                should_continue=False,
                attempts=attempts,
                exit_code=0,
            )
        if after_attempt + retry_interval >= chunk_deadline:
            print(
                f"Chunk {chunk_index} time budget complete before next 120s retry. "
                "Handing off to next chunk.",
                flush=True,
            )
            return ChunkResult(
                outcome="chunk_handoff",
                should_continue=True,
                attempts=attempts,
                exit_code=0,
            )

        print(f"Retrying in {retry_interval} seconds.", flush=True)
        sleep_fn(retry_interval)


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OCI Mumbai A1 Flex GitHub Actions provisioner.")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate secrets, persistent lock, and OCI resources without launching (default).",
    )
    mode_group.add_argument(
        "--preflight",
        action="store_true",
        help="Validate secrets, confirmation word, lock, and OCI resources before chunk execution.",
    )
    mode_group.add_argument(
        "--execute",
        action="store_true",
        help="Run real provisioning loop (requires --confirm CREATE or CONFIRM_LAUNCH=CREATE).",
    )
    parser.add_argument(
        "--confirm",
        default=os.environ.get("CONFIRM_LAUNCH", ""),
        help=f"Must equal '{REQUIRED_CONFIRM_WORD}' for real provisioning.",
    )
    parser.add_argument("--state-dir", type=Path, default=Path(".oci_state"))
    parser.add_argument("--chunk-index", type=int, default=1)
    parser.add_argument("--chunk-max-seconds", type=int, default=DEFAULT_CHUNK_MAX_SECONDS)
    parser.add_argument("--deadline-epoch", type=float, default=None)
    parser.add_argument("--retry-interval", type=int, default=RETRY_INTERVAL_SECONDS)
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
    is_dry_run = not args.execute and not args.preflight

    if args.chunk_max_seconds <= 0 or args.chunk_max_seconds >= 6 * 3600:
        print("Error: --chunk-max-seconds must be > 0 and strictly < 21600 (6 hours).", file=sys.stderr)
        return 2
    if args.retry_interval < RETRY_INTERVAL_SECONDS:
        print(f"Error: --retry-interval must be >= {RETRY_INTERVAL_SECONDS} seconds.", file=sys.stderr)
        return 2

    if not is_dry_run and args.confirm.strip() != REQUIRED_CONFIRM_WORD:
        print(
            f"Safety gate blocked execution: confirmation must equal '{REQUIRED_CONFIRM_WORD}'.",
            file=sys.stderr,
        )
        write_github_output(args.github_output, {"outcome": "confirmation_missing", "should_continue": "false"})
        return 2

    _install_signal_handlers()

    secrets: RuntimeSecrets | None = None
    state_store = StateStore(args.state_dir)
    run_id = os.environ.get("GITHUB_RUN_ID")
    result = ChunkResult(outcome="failed", should_continue=False, attempts=0, exit_code=1)

    try:
        state_store.acquire_process_lock()
        state_store.ensure_no_blocking_record()
        secrets = load_env_config()

        with TemporaryOciConfig(secrets) as cfg:
            clients = build_clients(cfg)
            resources = discover_resources(clients, secrets.tenancy_ocid, secrets.subnet_ocid)
            used_gb = check_capacity_and_duplicates(
                clients.compute,
                clients.blockstorage,
                secrets.tenancy_ocid,
                resources.availability_domain,
            )
            details = build_launch_details(secrets.tenancy_ocid, resources, secrets.ssh_public_key)

            print(
                f"Read-only checks passed ({REGION}). Current root/AD storage: {used_gb} GB. "
                f"Target: {INSTANCE_NAME} | {SHAPE} ({OCPUS} OCPU / {MEMORY_IN_GBS} GB / "
                f"{BOOT_VOLUME_SIZE_IN_GBS} GB) | AD: {resources.availability_domain} | "
                f"VCN: {resources.vcn_name} | Subnet: {resources.subnet_name} | "
                f"Image: {resources.image_name} | Public IPv4: Enabled | Fault Domain: Automatic",
                flush=True,
            )

            if is_dry_run:
                print(
                    "[DRY-RUN] All validations passed. Real provisioning is disabled; "
                    "no launch_instance call was made.",
                    flush=True,
                )
                result = ChunkResult(
                    outcome="dry_run_complete",
                    should_continue=False,
                    attempts=0,
                    exit_code=0,
                )
            elif args.preflight:
                print("[PREFLIGHT] Confirmed CREATE gate and pre-launch checks passed.", flush=True)
                result = ChunkResult(
                    outcome="preflight_passed",
                    should_continue=True,
                    attempts=0,
                    exit_code=0,
                )
            else:
                now = time.time()
                deadline_epoch = (
                    args.deadline_epoch
                    if args.deadline_epoch is not None
                    else now + MAX_TOTAL_SECONDS
                )
                deadline_epoch = min(deadline_epoch, now + MAX_TOTAL_SECONDS)
                result = run_retry_loop(
                    clients=clients,
                    secrets=secrets,
                    resources=resources,
                    details=details,
                    state_store=state_store,
                    chunk_index=args.chunk_index,
                    chunk_max_seconds=args.chunk_max_seconds,
                    deadline_epoch=deadline_epoch,
                    retry_interval=args.retry_interval,
                    run_id=run_id,
                )
    except (ConfigError, LaunchBlockedError, SafetyCheckError, NonRetryableOciError) as exc:
        print(f"Stopped safely: {sanitize_text(str(exc), secrets)}", file=sys.stderr, flush=True)
        result = ChunkResult(outcome="stopped_safely", should_continue=False, attempts=0, exit_code=1)
    except TerminationRequested as exc:
        print(f"Interrupted: {exc}", file=sys.stderr, flush=True)
        result = ChunkResult(outcome="interrupted", should_continue=False, attempts=0, exit_code=130)
    except Exception as exc:
        print(
            f"Stopped on unexpected {type(exc).__name__}: {sanitize_text(str(exc), secrets)}",
            file=sys.stderr,
            flush=True,
        )
        result = ChunkResult(outcome="unexpected_error", should_continue=False, attempts=0, exit_code=1)
    finally:
        state_store.release_process_lock()
        write_github_output(
            args.github_output,
            {
                "outcome": result.outcome,
                "should_continue": "true" if result.should_continue else "false",
                "attempts": str(result.attempts),
            },
        )
        append_step_summary(
            args.summary_file,
            (
                f"### OCI Mumbai Provisioning — Chunk {args.chunk_index}\n"
                f"- **Mode:** {'Dry Run' if is_dry_run else ('Preflight' if args.preflight else 'Execute')}\n"
                f"- **Outcome:** `{result.outcome}`\n"
                f"- **Attempts in step:** `{result.attempts}`\n"
                f"- **Continue to next chunk:** `{result.should_continue}`\n"
            ),
        )

    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(run_cli())
