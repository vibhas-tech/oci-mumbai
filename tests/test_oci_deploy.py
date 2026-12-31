"""Mocked tests covering capacity retries, guards, reconciliation, monitoring, and locks."""

from __future__ import annotations

from tests.oci_stub import ensure_oci_module

ensure_oci_module()

import base64
import json
import struct
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import oci

from src import config, deploy, deployment_state, guards, oci_client


def _make_valid_ssh_ed25519() -> str:
    algo = b"ssh-ed25519"
    key_bytes = b"\x00" * 32
    blob = struct.pack(">I", len(algo)) + algo + struct.pack(">I", len(key_bytes)) + key_bytes
    return f"ssh-ed25519 {base64.b64encode(blob).decode('ascii')} mock-test"


MOCK_ENV = {
    "OCI_USER_OCID": "ocid1.user.oc1..mockuser000000000000000000000000000000000000000000000",
    "OCI_TENANCY_OCID": "ocid1.tenancy.oc1..mocktenancy00000000000000000000000000000000000",
    "OCI_COMPARTMENT_OCID": "ocid1.compartment.oc1..mockcomp000000000000000000000000000000000",
    "OCI_FINGERPRINT": "aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99",
    "OCI_PRIVATE_KEY": (
        "-----BEGIN PRIVATE KEY-----\n"
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQCmockkeydata\n"
        "-----END PRIVATE KEY-----"
    ),
    "OCI_SUBNET_OCID": "ocid1.subnet.oc1.ap-mumbai-1.mocksubnet000000000000000000000000",
    "OCI_SSH_PUBLIC_KEY": _make_valid_ssh_ed25519(),
    "OCI_REGION": "ap-mumbai-1",
    "OCI_INSTANCE_NAME": "vibhas-whatsapp-server",
    "OCI_OCPUS": "2",
    "OCI_MEMORY_GB": "12",
    "OCI_BOOT_VOLUME_GB": "50",
    "DEPLOY_ENABLED": "true",
    "FREE_TIER_CONFIRMED": "true",
}


def make_mock_clients(
    *,
    instances=None,
    boot_volumes=None,
    block_volumes=None,
    work_requests=None,
    subnet_id=None,
):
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
                id="ocid1.image.oc1.ap-mumbai-1.mockminimal",
                display_name="Canonical-Ubuntu-24.04-Minimal-aarch64-2026.05.10-0",
                compartment_id=None,
                lifecycle_state="AVAILABLE",
                time_created=datetime(2026, 5, 10, tzinfo=timezone.utc),
            )
        ]
    )
    compute.list_instances.return_value = SimpleNamespace(data=instances or [])

    blockstorage = Mock()
    blockstorage.list_boot_volumes.return_value = SimpleNamespace(data=boot_volumes or [])
    blockstorage.list_volumes.return_value = SimpleNamespace(data=block_volumes or [])

    wr_client = Mock()
    wr_client.list_work_requests.return_value = SimpleNamespace(data=work_requests or [])

    return oci_client.OciClients(
        identity=identity,
        compute=compute,
        blockstorage=blockstorage,
        network=network,
        work_requests=wr_client,
    )


class ConfigAndTrustTests(unittest.TestCase):
    def test_missing_secrets_and_in_memory_auth(self):
        for secret in (
            "OCI_USER_OCID",
            "OCI_TENANCY_OCID",
            "OCI_COMPARTMENT_OCID",
            "OCI_FINGERPRINT",
            "OCI_PRIVATE_KEY",
            "OCI_SUBNET_OCID",
            "OCI_SSH_PUBLIC_KEY",
        ):
            bad = dict(MOCK_ENV)
            del bad[secret]
            with self.assertRaises(config.ConfigError):
                config.load_runtime_config(bad)

        cfg = config.load_runtime_config(MOCK_ENV)
        oci_cfg = config.build_in_memory_oci_config(cfg)
        self.assertIn("key_content", oci_cfg)
        self.assertNotIn("key_file", oci_cfg)

    def test_invalid_credentials_and_always_free_bounds(self):
        with self.assertRaises(config.ConfigError):
            config.load_runtime_config(dict(MOCK_ENV, OCI_FINGERPRINT="bad"))
        with self.assertRaises(config.ConfigError):
            config.load_runtime_config(dict(MOCK_ENV, OCI_PRIVATE_KEY="not-a-pem"))
        with self.assertRaises(config.ConfigError):
            config.load_runtime_config(dict(MOCK_ENV, OCI_SSH_PUBLIC_KEY="ssh-ed25519 invalid!!!"))
        with self.assertRaises(config.ConfigError):
            config.load_runtime_config(dict(MOCK_ENV, OCI_OCPUS="4"))
        with self.assertRaises(config.ConfigError):
            config.load_runtime_config(dict(MOCK_ENV, OCI_MEMORY_GB="24"))
        with self.assertRaises(config.ConfigError):
            config.load_runtime_config(dict(MOCK_ENV, OCI_BOOT_VOLUME_GB="100"))

    def test_trusted_branch_rejects_pull_requests(self):
        guards.verify_trusted_execution(
            {
                "GITHUB_ACTIONS": "true",
                "GITHUB_EVENT_NAME": "schedule",
                "GITHUB_REF": "refs/heads/main",
                "DEFAULT_BRANCH": "main",
            }
        )
        with self.assertRaises(guards.GuardError):
            guards.verify_trusted_execution(
                {
                    "GITHUB_ACTIONS": "true",
                    "GITHUB_EVENT_NAME": "pull_request",
                    "GITHUB_REF": "refs/heads/main",
                }
            )
        with self.assertRaises(guards.GuardError):
            guards.verify_trusted_execution(
                {
                    "GITHUB_ACTIONS": "true",
                    "GITHUB_EVENT_NAME": "workflow_dispatch",
                    "GITHUB_REF": "refs/heads/feature-untrusted",
                    "DEFAULT_BRANCH": "main",
                }
            )


class SingleAttemptDeployTests(unittest.TestCase):
    def setUp(self):
        # Fixtures return a single page with .data, not OCI Response objects.
        self.enterContext(patch.object(
            oci.pagination, "list_call_get_all_results",
            new=lambda fn, **kwargs: fn(**kwargs),
        ))

    def test_standby_when_deploy_disabled_by_default(self):
        with TemporaryDirectory() as tmp:
            store = deployment_state.DeploymentStateStore(Path(tmp))
            res = deploy.execute_single_run(
                environ={"DEPLOY_ENABLED": "false", "FREE_TIER_CONFIRMED": "false"},
                state_store=store,
            )
            self.assertEqual(res.outcome, "standby_disabled")
            self.assertEqual(res.exit_code, 0)
            self.assertFalse(res.should_disable_workflow)

    def test_unconfirmed_account_can_only_validate(self):
        clients = make_mock_clients()
        with TemporaryDirectory() as tmp:
            store = deployment_state.DeploymentStateStore(Path(tmp))
            for enabled, dry, expected in [
                ("false", True, "dry_run_passed"),
                ("true", False, "stopped_safely"),
            ]:
                with self.subTest(enabled=enabled, dry=dry):
                    result = deploy.execute_single_run(
                        environ=dict(MOCK_ENV, DEPLOY_ENABLED=enabled, FREE_TIER_CONFIRMED="false"),
                        state_store=store,
                        dry_run_requested=dry,
                        clients_factory=lambda _c: clients,
                    )
                    self.assertEqual(result.outcome, expected)
                    self.assertFalse(result.state_changed)
                    self.assertFalse(result.should_disable_workflow)
                    clients.compute.launch_instance.assert_not_called()

    def test_dry_run_validates_without_launching(self):
        clients = make_mock_clients()
        with TemporaryDirectory() as tmp:
            store = deployment_state.DeploymentStateStore(Path(tmp))
            res = deploy.execute_single_run(
                environ=dict(MOCK_ENV, DEPLOY_ENABLED="false"),
                state_store=store,
                dry_run_requested=True,
                clients_factory=lambda _c: clients,
            )
            self.assertEqual(res.outcome, "dry_run_passed")
            self.assertEqual(res.exit_code, 0)
            clients.compute.launch_instance.assert_not_called()

    def test_out_of_capacity_exits_cleanly_without_lock(self):
        clients = make_mock_clients()
        clients.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
            500, "InternalError", {}, "Out of capacity for shape VM.Standard.A1.Flex"
        )
        with TemporaryDirectory() as tmp:
            store = deployment_state.DeploymentStateStore(Path(tmp))
            res = deploy.execute_single_run(
                environ=MOCK_ENV,
                state_store=store,
                clients_factory=lambda _c: clients,
            )
            self.assertEqual(res.outcome, "out_of_capacity")
            self.assertEqual(res.exit_code, 0)
            self.assertFalse(res.should_disable_workflow)
            self.assertIsNone(store.read())
            clients.compute.launch_instance.assert_called_once()
            details = clients.compute.launch_instance.call_args[0][0]
            self.assertEqual(details.create_vnic_details.assign_public_ip, True)
            self.assertEqual(details.create_vnic_details.assign_ipv6_ip, False)
            self.assertIsNone(details.fault_domain)

    def test_successful_provisioning_monitors_until_running_and_disables(self):
        # Step 1: Launch accepted in PROVISIONING -> persists lock, does NOT disable yet
        clients = make_mock_clients()
        clients.compute.launch_instance.return_value = SimpleNamespace(
            data=SimpleNamespace(lifecycle_state="PROVISIONING")
        )
        with TemporaryDirectory() as tmp:
            store = deployment_state.DeploymentStateStore(Path(tmp))
            r1 = deploy.execute_single_run(
                environ=MOCK_ENV,
                state_store=store,
                clients_factory=lambda _c: clients,
            )
            self.assertEqual(r1.outcome, "provisioning_started")
            self.assertEqual(r1.exit_code, 0)
            self.assertFalse(r1.should_disable_workflow)
            self.assertEqual(store.read()["status"], "provisioning")

            # Step 2: Next cron run sees PROVISIONING -> does NOT call launch_instance
            clients.compute.launch_instance.reset_mock()
            clients.compute.list_instances.return_value = SimpleNamespace(
                data=[
                    SimpleNamespace(
                        display_name="vibhas-whatsapp-server",
                        shape="VM.Standard.A1.Flex",
                        lifecycle_state="PROVISIONING",
                    )
                ]
            )
            r2 = deploy.execute_single_run(
                environ=MOCK_ENV,
                state_store=store,
                clients_factory=lambda _c: clients,
            )
            self.assertEqual(r2.outcome, "monitoring_provisioning")
            self.assertFalse(r2.should_disable_workflow)
            clients.compute.launch_instance.assert_not_called()

            # Step 3: Next cron run sees RUNNING -> triggers workflow disable & clean summary
            clients.compute.list_instances.return_value = SimpleNamespace(
                data=[
                    SimpleNamespace(
                        display_name="vibhas-whatsapp-server",
                        shape="VM.Standard.A1.Flex",
                        lifecycle_state="RUNNING",
                    )
                ]
            )
            r3 = deploy.execute_single_run(
                environ=MOCK_ENV,
                state_store=store,
                clients_factory=lambda _c: clients,
            )
            self.assertEqual(r3.outcome, "running")
            self.assertTrue(r3.should_disable_workflow)
            self.assertEqual(store.read()["status"], "running")
            self.assertTrue(store.read()["workflow_disabled"])
            self.assertIn("vibhas-whatsapp-server", r3.message)
            self.assertIn("ap-mumbai-1", r3.message)
            for secret_val in (
                MOCK_ENV["OCI_USER_OCID"],
                MOCK_ENV["OCI_TENANCY_OCID"],
                MOCK_ENV["OCI_PRIVATE_KEY"],
                MOCK_ENV["OCI_SSH_PUBLIC_KEY"],
            ):
                self.assertNotIn(secret_val, r3.message)

    def test_existing_running_or_provisioning_instance_prevents_duplicate(self):
        for state_name, expected_disable in [("PROVISIONING", False), ("RUNNING", True)]:
            clients = make_mock_clients(
                instances=[
                    SimpleNamespace(
                        display_name="vibhas-whatsapp-server",
                        shape="VM.Standard.A1.Flex",
                        lifecycle_state=state_name,
                    )
                ]
            )
            with TemporaryDirectory() as tmp:
                store = deployment_state.DeploymentStateStore(Path(tmp))
                res = deploy.execute_single_run(
                    environ=MOCK_ENV,
                    state_store=store,
                    clients_factory=lambda _c: clients,
                )
                self.assertEqual(res.should_disable_workflow, expected_disable)
                clients.compute.launch_instance.assert_not_called()

    def test_pending_work_request_blocks_duplicate_launch(self):
        for status in ("ACCEPTED", "IN_PROGRESS"):
            for dry_run in (False, True):
                with self.subTest(status=status, dry_run=dry_run), TemporaryDirectory() as tmp:
                    clients = make_mock_clients(
                        work_requests=[SimpleNamespace(status=status, operation_type="LAUNCHINSTANCE")]
                    )
                    store = deployment_state.DeploymentStateStore(Path(tmp))
                    res = deploy.execute_single_run(
                        environ=MOCK_ENV,
                        state_store=store,
                        dry_run_requested=dry_run,
                        clients_factory=lambda _c: clients,
                    )
                    self.assertEqual(res.outcome, "pending_work_request")
                    self.assertEqual(res.exit_code, 0)
                    self.assertFalse(res.state_changed)
                    self.assertFalse(res.should_disable_workflow)
                    clients.compute.launch_instance.assert_not_called()

    def test_free_tier_storage_quota_exceeded_stops_safely(self):
        clients = make_mock_clients(
            boot_volumes=[SimpleNamespace(size_in_gbs=160, lifecycle_state="AVAILABLE")]
        )
        with TemporaryDirectory() as tmp:
            store = deployment_state.DeploymentStateStore(Path(tmp))
            res = deploy.execute_single_run(
                environ=MOCK_ENV,
                state_store=store,
                clients_factory=lambda _c: clients,
            )
            self.assertEqual(res.outcome, "stopped_safely")
            self.assertEqual(res.exit_code, 1)
            clients.compute.launch_instance.assert_not_called()

    def test_auth_and_quota_errors_lock_manual_stop(self):
        for status, code, message, expected_cat in [
            (401, "NotAuthenticated", "Auth failed", "AUTH_OR_PERMISSION_ERROR"),
            (400, "LimitExceeded", "Quota exceeded", "QUOTA_EXCEEDED"),
            (402, "PaymentRequired", "Account billing hold", "BILLING_OR_ACCOUNT_ERROR"),
        ]:
            clients = make_mock_clients()
            clients.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
                status, code, {}, message
            )
            with TemporaryDirectory() as tmp:
                store = deployment_state.DeploymentStateStore(Path(tmp))
                res = deploy.execute_single_run(
                    environ=MOCK_ENV,
                    state_store=store,
                    clients_factory=lambda _c: clients,
                )
                self.assertEqual(res.outcome, "blocked_manual")
                self.assertEqual(res.exit_code, 1)
                self.assertEqual(store.read()["last_error_category"], expected_cat)

                # Subsequent run stays locked without calling launch_instance
                clients.compute.launch_instance.reset_mock()
                r2 = deploy.execute_single_run(
                    environ=MOCK_ENV,
                    state_store=store,
                    clients_factory=lambda _c: clients,
                )
                self.assertEqual(r2.outcome, "stopped_safely")
                self.assertEqual(r2.exit_code, 1)
                clients.compute.launch_instance.assert_not_called()

    def test_network_timeout_and_ambiguous_rate_limit_reconciliation(self):
        clients = make_mock_clients()
        clients.compute.launch_instance.side_effect = TimeoutError("read timed out")
        t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)

        with TemporaryDirectory() as tmp:
            store = deployment_state.DeploymentStateStore(Path(tmp))
            r1 = deploy.execute_single_run(
                environ=MOCK_ENV,
                state_store=store,
                clients_factory=lambda _c: clients,
                now_fn=lambda: t0,
            )
            self.assertEqual(r1.outcome, "reconcile_scheduled")
            self.assertEqual(r1.exit_code, 0)
            saved_token = store.read()["opc_retry_token"]
            self.assertTrue(saved_token)

            # Next run reconciles against OCI (no instance found) & reuses SAME opc_retry_token
            clients.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
                429, "TooManyRequests", {"Retry-After": "120"}, "Rate limit"
            )
            r2 = deploy.execute_single_run(
                environ=MOCK_ENV,
                state_store=store,
                clients_factory=lambda _c: clients,
                now_fn=lambda: t0 + timedelta(minutes=5),
            )
            self.assertEqual(r2.outcome, "reconcile_scheduled")
            self.assertEqual(
                clients.compute.launch_instance.call_args[1]["opc_retry_token"], saved_token
            )

            # Run during Retry-After window skips OCI call cleanly
            clients.compute.launch_instance.reset_mock()
            r3 = deploy.execute_single_run(
                environ=MOCK_ENV,
                state_store=store,
                clients_factory=lambda _c: clients,
                now_fn=lambda: t0 + timedelta(minutes=6),
            )
            self.assertEqual(r3.outcome, "rate_limit_backoff")
            clients.compute.launch_instance.assert_not_called()

    def test_terminated_instance_not_recreated_and_manual_reset(self):
        clients = make_mock_clients(instances=[])
        with TemporaryDirectory() as tmp:
            store = deployment_state.DeploymentStateStore(Path(tmp))
            store.write_state(status="running", lifecycle_state="RUNNING", workflow_disabled=False)

            res = deploy.execute_single_run(
                environ=MOCK_ENV,
                state_store=store,
                clients_factory=lambda _c: clients,
            )
            self.assertEqual(res.outcome, "terminated_externally")
            self.assertEqual(res.exit_code, 1)
            clients.compute.launch_instance.assert_not_called()

            # Subsequent run refuses to recreate automatically
            r2 = deploy.execute_single_run(
                environ=MOCK_ENV,
                state_store=store,
                clients_factory=lambda _c: clients,
            )
            self.assertEqual(r2.outcome, "stopped_safely")
            clients.compute.launch_instance.assert_not_called()

            # Manual reset works only with confirm_reset='RESET' when no active VM exists
            r3 = deploy.execute_single_run(
                environ=MOCK_ENV,
                state_store=store,
                reset_requested=True,
                confirm_reset="RESET",
                clients_factory=lambda _c: clients,
            )
            self.assertEqual(r3.outcome, "state_reset")
            self.assertIsNone(store.read())

    def test_persistent_git_state_backend_across_runs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "remote.git"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)

            s1_dir = root / "r1"
            b1 = deployment_state.GitStateBackend(s1_dir, repo_dir=repo)
            self.assertFalse(b1.pull())
            deployment_state.DeploymentStateStore(s1_dir).write_state(
                status="running", lifecycle_state="RUNNING", workflow_disabled=True
            )
            self.assertTrue(b1.push(message="Persist RUNNING state"))

            s2_dir = root / "r2"
            b2 = deployment_state.GitStateBackend(s2_dir, repo_dir=repo)
            self.assertTrue(b2.pull())
            loaded = deployment_state.DeploymentStateStore(s2_dir).read()
            self.assertEqual(loaded["status"], "running")
            self.assertTrue(loaded["workflow_disabled"])


if __name__ == "__main__":
    unittest.main()
