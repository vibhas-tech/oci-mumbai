"""Comprehensive mocked tests for OCI Mumbai GitHub Actions provisioning."""

from __future__ import annotations

from tests.oci_stub import ensure_oci_module

ensure_oci_module()

import io
import json
import os
import stat
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import oci

from scripts import config, oci_client, provision, state_store, state_sync


MOCK_ENV = {
    "OCI_USER_OCID": "ocid1.user.oc1..mockuser000000000000000000000000000000000000000000000",
    "OCI_TENANCY_OCID": "ocid1.tenancy.oc1..mocktenancy00000000000000000000000000000000000",
    "OCI_FINGERPRINT": "aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99",
    "OCI_PRIVATE_KEY": (
        "-----BEGIN PRIVATE KEY-----\n"
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQCmockkeydata\n"
        "-----END PRIVATE KEY-----"
    ),
    "OCI_SUBNET_OCID": "ocid1.subnet.oc1.ap-mumbai-1.mocksubnet000000000000000000000000",
    "SSH_PUBLIC_KEY": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockTestPublicKeyMaterialForUnitTestsOnly",
}


def make_mock_clients(*, instances=None, boot_volumes=None, block_volumes=None, subnet_id=None):
    """Build mocked Identity, Compute, Blockstorage, and VirtualNetwork clients."""
    subnet_id = subnet_id or MOCK_ENV["OCI_SUBNET_OCID"]

    identity = Mock()
    identity.list_region_subscriptions.return_value = SimpleNamespace(
        data=[SimpleNamespace(is_home_region=True, region_name="ap-mumbai-1")]
    )
    identity.list_availability_domains.return_value = SimpleNamespace(
        data=[SimpleNamespace(name="mUmB:AP-MUMBAI-1-AD-1")]
    )

    network = Mock()
    network.list_vcns.return_value = SimpleNamespace(
        data=[
            SimpleNamespace(
                id="ocid1.vcn.oc1.ap-mumbai-1.mockvcn",
                display_name="vibhas-vcn",
                lifecycle_state="AVAILABLE",
            )
        ]
    )
    network.list_subnets.return_value = SimpleNamespace(
        data=[
            SimpleNamespace(
                id=subnet_id,
                display_name="public subnet-vibhas-vcn",
                prohibit_public_ip_on_vnic=False,
                lifecycle_state="AVAILABLE",
            )
        ]
    )

    compute = Mock()
    compute.list_images.return_value = SimpleNamespace(
        data=[
            SimpleNamespace(
                id="ocid1.image.oc1.ap-mumbai-1.mockoldminimal",
                display_name="Canonical-Ubuntu-24.04-Minimal-aarch64-2025.01.01-0",
                compartment_id=None,
                lifecycle_state="AVAILABLE",
                time_created=datetime(2025, 1, 1, tzinfo=timezone.utc),
            ),
            SimpleNamespace(
                id="ocid1.image.oc1.ap-mumbai-1.mocknewminimal",
                display_name="Canonical-Ubuntu-24.04-Minimal-aarch64-2026.05.10-0",
                compartment_id=None,
                lifecycle_state="AVAILABLE",
                time_created=datetime(2026, 5, 10, tzinfo=timezone.utc),
            ),
            SimpleNamespace(
                id="ocid1.image.oc1.ap-mumbai-1.mocknonminimal",
                display_name="Canonical-Ubuntu-24.04-aarch64-2026.06.01-0",
                compartment_id=None,
                lifecycle_state="AVAILABLE",
                time_created=datetime(2026, 6, 1, tzinfo=timezone.utc),
            ),
        ]
    )
    compute.list_instances.return_value = SimpleNamespace(data=instances or [])

    blockstorage = Mock()
    blockstorage.list_boot_volumes.return_value = SimpleNamespace(data=boot_volumes or [])
    blockstorage.list_volumes.return_value = SimpleNamespace(data=block_volumes or [])

    return oci_client.OciClients(
        identity=identity,
        compute=compute,
        blockstorage=blockstorage,
        network=network,
    )


class ConfigAndSecretTests(unittest.TestCase):
    def test_load_env_config_valid_and_escaped_pem(self):
        env = dict(MOCK_ENV)
        env["OCI_PRIVATE_KEY"] = MOCK_ENV["OCI_PRIVATE_KEY"].replace("\n", "\\n")
        secrets = config.load_env_config(env, verify_ssh_keygen=False)
        self.assertEqual(secrets.region, "ap-mumbai-1")
        self.assertIn("\n-----END PRIVATE KEY-----\n", secrets.private_key_pem)

    def test_load_env_config_rejects_missing_and_invalid(self):
        for key in MOCK_ENV:
            bad = dict(MOCK_ENV)
            del bad[key]
            with self.assertRaises(config.ConfigError):
                config.load_env_config(bad, verify_ssh_keygen=False)

        bad_region = dict(MOCK_ENV, OCI_REGION="us-ashburn-1")
        with self.assertRaises(config.ConfigError):
            config.load_env_config(bad_region, verify_ssh_keygen=False)

        bad_fp = dict(MOCK_ENV, OCI_FINGERPRINT="not-a-fingerprint")
        with self.assertRaises(config.ConfigError):
            config.load_env_config(bad_fp, verify_ssh_keygen=False)

        bad_ssh = dict(MOCK_ENV, SSH_PUBLIC_KEY="ssh-ed25519 key1\nextra-line")
        with self.assertRaises(config.ConfigError):
            config.load_env_config(bad_ssh, verify_ssh_keygen=False)

    def test_temporary_oci_config_permissions_and_cleanup(self):
        secrets = config.load_env_config(MOCK_ENV, verify_ssh_keygen=False)
        with config.TemporaryOciConfig(secrets) as cfg:
            key_path = Path(cfg["key_file"])
            self.assertTrue(key_path.exists())
            mode = stat.S_IMODE(key_path.stat().st_mode)
            self.assertEqual(mode, 0o600)
        self.assertFalse(key_path.exists())

    def test_sanitize_text_redacts_all_secrets(self):
        secrets = config.load_env_config(MOCK_ENV, verify_ssh_keygen=False)
        leaked = (
            f"user={MOCK_ENV['OCI_USER_OCID']} tenancy={MOCK_ENV['OCI_TENANCY_OCID']} "
            f"fp={MOCK_ENV['OCI_FINGERPRINT']} subnet={MOCK_ENV['OCI_SUBNET_OCID']} "
            f"ssh={MOCK_ENV['SSH_PUBLIC_KEY']}"
        )
        cleaned = config.sanitize_text(leaked, secrets)
        for val in MOCK_ENV.values():
            self.assertNotIn(val, cleaned)

    def test_validate_ssh_public_key_with_ssh_keygen(self):
        with TemporaryDirectory() as tmp:
            key_base = Path(tmp) / "id_ed25519"
            subprocess.run(
                ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(key_base)],
                check=True,
                capture_output=True,
            )
            pub_text = Path(f"{key_base}.pub").read_text(encoding="utf-8").strip()
            normalized = config.validate_ssh_public_key(pub_text, verify_with_ssh_keygen=True)
            self.assertTrue(normalized.startswith("ssh-ed25519 "))

            with self.assertRaises(config.ConfigError):
                config.validate_ssh_public_key("ssh-ed25519 AAAAinvalidkey", verify_with_ssh_keygen=True)


class OciDiscoveryAndSafetyTests(unittest.TestCase):
    def test_discover_resources_selects_latest_minimal_arm_image(self):
        clients = make_mock_clients()
        res = oci_client.discover_resources(
            clients,
            MOCK_ENV["OCI_TENANCY_OCID"],
            MOCK_ENV["OCI_SUBNET_OCID"],
        )
        self.assertEqual(res.availability_domain, "mUmB:AP-MUMBAI-1-AD-1")
        self.assertEqual(res.image_id, "ocid1.image.oc1.ap-mumbai-1.mocknewminimal")
        self.assertIn("Minimal-aarch64", res.image_name)

    def test_discover_resources_rejects_subnet_mismatch(self):
        clients = make_mock_clients(subnet_id="ocid1.subnet.oc1.ap-mumbai-1.mockdifferent")
        with self.assertRaises(oci_client.SafetyCheckError) as ctx:
            oci_client.discover_resources(
                clients,
                MOCK_ENV["OCI_TENANCY_OCID"],
                MOCK_ENV["OCI_SUBNET_OCID"],
            )
        self.assertNotIn(MOCK_ENV["OCI_SUBNET_OCID"], str(ctx.exception))

    def test_check_capacity_and_duplicates(self):
        # Existing same-name instance blocks
        clients = make_mock_clients(
            instances=[SimpleNamespace(display_name="vibhas-whatsapp-server", shape="VM.Standard.E2.1.Micro", lifecycle_state="RUNNING")]
        )
        with self.assertRaises(oci_client.SafetyCheckError):
            oci_client.check_capacity_and_duplicates(
                clients.compute, clients.blockstorage, MOCK_ENV["OCI_TENANCY_OCID"], "AD-1"
            )

        # Existing A1.Flex shape blocks regardless of name
        clients = make_mock_clients(
            instances=[SimpleNamespace(display_name="other-vm", shape="VM.Standard.A1.Flex", lifecycle_state="PROVISIONING")]
        )
        with self.assertRaises(oci_client.SafetyCheckError):
            oci_client.check_capacity_and_duplicates(
                clients.compute, clients.blockstorage, MOCK_ENV["OCI_TENANCY_OCID"], "AD-1"
            )

        # Storage > 200 GB blocks (151 + 50 = 201)
        clients = make_mock_clients(
            instances=[SimpleNamespace(display_name="vibhas-whatsapp-server", shape="VM.Standard.A1.Flex", lifecycle_state="TERMINATED")],
            boot_volumes=[SimpleNamespace(size_in_gbs=101, lifecycle_state="AVAILABLE")],
            block_volumes=[SimpleNamespace(size_in_gbs=50, lifecycle_state="AVAILABLE")],
        )
        with self.assertRaises(oci_client.SafetyCheckError):
            oci_client.check_capacity_and_duplicates(
                clients.compute, clients.blockstorage, MOCK_ENV["OCI_TENANCY_OCID"], "AD-1"
            )

        # 150 GB used + 50 GB boot = 200 GB -> allowed
        clients = make_mock_clients(
            boot_volumes=[SimpleNamespace(size_in_gbs=100, lifecycle_state="AVAILABLE")],
            block_volumes=[
                SimpleNamespace(size_in_gbs=50, lifecycle_state="AVAILABLE"),
                SimpleNamespace(size_in_gbs=50, lifecycle_state="TERMINATED"),
            ],
        )
        used = oci_client.check_capacity_and_duplicates(
            clients.compute, clients.blockstorage, MOCK_ENV["OCI_TENANCY_OCID"], "AD-1"
        )
        self.assertEqual(used, 150)

    def test_build_launch_details_matches_exact_spec(self):
        clients = make_mock_clients()
        res = oci_client.discover_resources(
            clients, MOCK_ENV["OCI_TENANCY_OCID"], MOCK_ENV["OCI_SUBNET_OCID"]
        )
        details = oci_client.build_launch_details(
            MOCK_ENV["OCI_TENANCY_OCID"], res, MOCK_ENV["SSH_PUBLIC_KEY"]
        )
        self.assertEqual(details.display_name, "vibhas-whatsapp-server")
        self.assertEqual(details.shape, "VM.Standard.A1.Flex")
        self.assertEqual(details.shape_config.ocpus, 2)
        self.assertEqual(details.shape_config.memory_in_gbs, 12)
        self.assertEqual(details.source_details.boot_volume_size_in_gbs, 50)
        self.assertTrue(details.create_vnic_details.assign_public_ip)
        self.assertIsNone(details.fault_domain)
        self.assertEqual(details.metadata["ssh_authorized_keys"], MOCK_ENV["SSH_PUBLIC_KEY"])


class LaunchAndRetryTests(unittest.TestCase):
    def test_out_of_capacity_clears_lock_and_non_capacity_stops_safely(self):
        with TemporaryDirectory() as tmp:
            store = state_store.StateStore(Path(tmp))
            compute = Mock()

            # Confirmed HTTP 500 Out of Capacity -> returns False and removes lock
            compute.launch_instance.side_effect = oci.exceptions.ServiceError(
                500, "InternalError", {}, "Out of host capacity."
            )
            self.assertFalse(oci_client.attempt_launch(compute, None, store))
            self.assertFalse(store.record_path.exists())
            _, kwargs = compute.launch_instance.call_args
            self.assertTrue(kwargs["opc_retry_token"])
            self.assertIsInstance(kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)

            # Auth error (401) -> stops safely and preserves uncertain lock
            compute.launch_instance.side_effect = oci.exceptions.ServiceError(
                401, "NotAuthenticated", {}, "Authentication failed"
            )
            with self.assertRaises(oci_client.NonRetryableOciError) as ctx:
                oci_client.attempt_launch(compute, None, store)
            self.assertEqual(ctx.exception.category, "AUTH_ERROR")
            self.assertEqual(store.read_record()["status"], "uncertain")
            store.clear_in_flight()

            # Quota error (400 LimitExceeded) -> stops safely
            compute.launch_instance.side_effect = oci.exceptions.ServiceError(
                400, "LimitExceeded", {}, "Service limit exceeded for shape"
            )
            with self.assertRaises(oci_client.NonRetryableOciError) as ctx:
                oci_client.attempt_launch(compute, None, store)
            self.assertEqual(ctx.exception.category, "QUOTA_OR_RATE_LIMIT")
            store.clear_in_flight()

            # Billing error (402) -> stops safely
            compute.launch_instance.side_effect = oci.exceptions.ServiceError(
                402, "PaymentRequired", {}, "Billing account suspended"
            )
            with self.assertRaises(oci_client.NonRetryableOciError) as ctx:
                oci_client.attempt_launch(compute, None, store)
            self.assertEqual(ctx.exception.category, "BILLING_OR_ACCOUNT_ERROR")
            store.clear_in_flight()

            # TimeoutError -> keeps lock as uncertain
            compute.launch_instance.side_effect = TimeoutError("read timed out")
            with self.assertRaises(TimeoutError):
                oci_client.attempt_launch(compute, None, store)
            self.assertEqual(store.read_record()["status"], "uncertain")

            # Subsequent attempt blocked by persistent record
            with self.assertRaises(state_store.LaunchBlockedError):
                store.ensure_no_blocking_record()
            with self.assertRaises(FileExistsError):
                store.create_in_flight("another-token")

    def test_retry_loop_120s_sleeps_success_and_chunk_handoff(self):
        clients = make_mock_clients()
        secrets = config.load_env_config(MOCK_ENV, verify_ssh_keygen=False)
        res = oci_client.discover_resources(clients, secrets.tenancy_ocid, secrets.subnet_ocid)
        details = oci_client.build_launch_details(secrets.tenancy_ocid, res, secrets.ssh_public_key)

        clients.compute.launch_instance.side_effect = [
            oci.exceptions.ServiceError(500, "InternalError", {}, "Out of capacity for shape VM.Standard.A1.Flex"),
            oci.exceptions.ServiceError(500, "InternalError", {}, "Out of host capacity."),
            SimpleNamespace(data=SimpleNamespace(lifecycle_state="PROVISIONING")),
        ]

        sleeps = []
        fake_now = [1000.0]

        def now_fn():
            return fake_now[0]

        def sleep_fn(sec):
            sleeps.append(sec)
            fake_now[0] += sec

        with TemporaryDirectory() as tmp:
            store = state_store.StateStore(Path(tmp))
            result = provision.run_retry_loop(
                clients=clients,
                secrets=secrets,
                resources=res,
                details=details,
                state_store=store,
                chunk_index=1,
                chunk_max_seconds=17280,
                deadline_epoch=1000.0 + 86400.0,
                retry_interval=120,
                run_id="999",
                now_fn=now_fn,
                sleep_fn=sleep_fn,
            )
            self.assertEqual(result.outcome, "provisioned")
            self.assertFalse(result.should_continue)
            self.assertEqual(result.attempts, 3)
            self.assertEqual(sleeps, [120, 120])
            self.assertEqual(store.read_record()["status"], "provisioned")

    def test_retry_loop_chunk_handoff_and_24h_cap(self):
        clients = make_mock_clients()
        secrets = config.load_env_config(MOCK_ENV, verify_ssh_keygen=False)
        res = oci_client.discover_resources(clients, secrets.tenancy_ocid, secrets.subnet_ocid)
        details = oci_client.build_launch_details(secrets.tenancy_ocid, res, secrets.ssh_public_key)

        clients.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
            500, "InternalError", {}, "Out of capacity"
        )

        # Chunk handoff when chunk_max_seconds=250 (2 attempts, 1 sleep of 120s -> next sleep would exceed 250s)
        fake_now = [1000.0]

        def now_fn():
            return fake_now[0]

        def sleep_fn(sec):
            fake_now[0] += sec

        with TemporaryDirectory() as tmp:
            store = state_store.StateStore(Path(tmp))
            result = provision.run_retry_loop(
                clients=clients,
                secrets=secrets,
                resources=res,
                details=details,
                state_store=store,
                chunk_index=1,
                chunk_max_seconds=250,
                deadline_epoch=1000.0 + 86400.0,
                retry_interval=120,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
            )
            self.assertEqual(result.outcome, "chunk_handoff")
            self.assertTrue(result.should_continue)
            self.assertEqual(result.attempts, 3)
            self.assertFalse(store.record_path.exists())

        # Global 24h cap reached -> should_continue=False
        fake_now = [1000.0]
        with TemporaryDirectory() as tmp:
            store = state_store.StateStore(Path(tmp))
            result = provision.run_retry_loop(
                clients=clients,
                secrets=secrets,
                resources=res,
                details=details,
                state_store=store,
                chunk_index=5,
                chunk_max_seconds=17280,
                deadline_epoch=1100.0,
                retry_interval=120,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
            )
            self.assertEqual(result.outcome, "time_budget_exceeded")
            self.assertFalse(result.should_continue)
            self.assertEqual(result.attempts, 1)

    def test_termination_during_inflight_vs_during_sleep(self):
        clients = make_mock_clients()
        secrets = config.load_env_config(MOCK_ENV, verify_ssh_keygen=False)
        res = oci_client.discover_resources(clients, secrets.tenancy_ocid, secrets.subnet_ocid)
        details = oci_client.build_launch_details(secrets.tenancy_ocid, res, secrets.ssh_public_key)

        # Case 1: Interrupted during launch_instance -> record persists as uncertain
        clients.compute.launch_instance.side_effect = provision.TerminationRequested("SIGTERM")
        with TemporaryDirectory() as tmp:
            store = state_store.StateStore(Path(tmp))
            with self.assertRaises(provision.TerminationRequested):
                oci_client.attempt_launch(clients.compute, details, store)
            self.assertEqual(store.read_record()["status"], "uncertain")

        # Case 2: Interrupted during 120s sleep -> no record remains
        clients.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
            500, "InternalError", {}, "Out of capacity"
        )
        with TemporaryDirectory() as tmp:
            store = state_store.StateStore(Path(tmp))
            with self.assertRaises(provision.TerminationRequested):
                provision.run_retry_loop(
                    clients=clients,
                    secrets=secrets,
                    resources=res,
                    details=details,
                    state_store=store,
                    chunk_index=1,
                    chunk_max_seconds=17280,
                    deadline_epoch=9999999999.0,
                    retry_interval=120,
                    now_fn=lambda: 1000.0,
                    sleep_fn=lambda _s: (_ for _ in ()).throw(provision.TerminationRequested("SIGTERM")),
                )
            self.assertFalse(store.record_path.exists())


class CliAndGitStateSyncTests(unittest.TestCase):
    def test_cli_dry_run_default_never_launches_and_leaks_no_secrets(self):
        clients = make_mock_clients()
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            gh_out = tmp_path / "gh_output.txt"
            gh_sum = tmp_path / "gh_summary.md"
            state_dir = tmp_path / "state"

            out_buf, err_buf = io.StringIO(), io.StringIO()
            with (
                patch.dict(os.environ, MOCK_ENV, clear=False),
                patch.object(config, "validate_ssh_public_key", return_value=MOCK_ENV["SSH_PUBLIC_KEY"]),
                patch.object(provision, "build_clients", return_value=clients),
                redirect_stdout(out_buf),
                redirect_stderr(err_buf),
            ):
                rc = provision.run_cli(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--github-output",
                        str(gh_out),
                        "--summary-file",
                        str(gh_sum),
                    ]
                )

            self.assertEqual(rc, 0)
            clients.compute.launch_instance.assert_not_called()
            self.assertIn("outcome=dry_run_complete", gh_out.read_text(encoding="utf-8"))
            self.assertIn("should_continue=false", gh_out.read_text(encoding="utf-8"))
            combined = out_buf.getvalue() + err_buf.getvalue() + gh_out.read_text() + gh_sum.read_text()
            for secret_val in MOCK_ENV.values():
                self.assertNotIn(secret_val, combined)

    def test_cli_execute_requires_create_confirmation(self):
        with TemporaryDirectory() as tmp:
            gh_out = Path(tmp) / "gh_output.txt"
            with patch.dict(os.environ, MOCK_ENV, clear=False):
                rc = provision.run_cli(
                    [
                        "--execute",
                        "--confirm",
                        "NOPE",
                        "--state-dir",
                        str(Path(tmp) / "state"),
                        "--github-output",
                        str(gh_out),
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertIn("outcome=confirmation_missing", gh_out.read_text(encoding="utf-8"))

    def test_git_state_sync_persists_across_ephemeral_runners(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote_bare = root / "remote.git"
            subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)

            work_repo = root / "main-repo"
            work_repo.mkdir()
            subprocess.run(["git", "init", str(work_repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work_repo), "remote", "add", "origin", str(remote_bare)], check=True)

            # Runner 1: pull when oci-state doesn't exist yet, push without record -> no-op
            runner1_state = root / "runner1-state"
            existed = state_sync.pull_state(runner1_state, repo_dir=work_repo)
            self.assertFalse(existed)
            self.assertFalse(state_sync.push_state(runner1_state))

            # Runner 1 records provisioned launch and pushes to oci-state
            s1 = state_store.StateStore(runner1_state)
            s1.mark_provisioned("token-uuid-1", "PROVISIONING", run_id="101")
            self.assertTrue(state_sync.push_state(runner1_state))

            # Runner 2 (clean runner): pulls oci-state and blocks duplicate launch
            runner2_state = root / "runner2-state"
            existed2 = state_sync.pull_state(runner2_state, repo_dir=work_repo)
            self.assertTrue(existed2)
            s2 = state_store.StateStore(runner2_state)
            with self.assertRaises(state_store.LaunchBlockedError):
                s2.ensure_no_blocking_record()


if __name__ == "__main__":
    unittest.main()
