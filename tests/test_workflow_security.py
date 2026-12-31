"""Workflow YAML security, pinned commit SHA, concurrency, and secret hygiene tests."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_yaml(path: Path) -> dict:
    try:
        import yaml  # type: ignore

        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except ImportError:
        proc = subprocess.run(
            ["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load_file(ARGV[0]))", str(path)],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)


class WorkflowSecurityTests(unittest.TestCase):
    def test_oci_deploy_workflow_triggers_concurrency_and_permissions(self):
        data = load_yaml(ROOT / ".github/workflows/oci-deploy.yml")
        on_section = data.get("on") or data.get(True) or data.get("true")

        self.assertEqual(on_section["schedule"], [{"cron": "3,8,13,18,23,28,33,38,43,48,53,58 * * * *"}])
        self.assertIn("workflow_dispatch", on_section)
        steps = data["jobs"]["deploy"]["steps"]
        timer = next(s for s in steps if s.get("id") == "run_deploy")["run"]
        self.assertIn("started + 300", timer)
        self.assertIn("checks=12", timer)
        self.assertIn("checks=3", timer)
        self.assertIn('"$INPUT_DRY_RUN" == true', timer)
        self.assertIn('"$FREE_TIER_CONFIRMED" == true', timer)
        self.assertIn('"$DEPLOY_ENABLED" == true', timer)
        self.assertIn("pending_work_request|out_of_capacity", timer)
        self.assertIn("*) break", timer)
        self.assertNotIn("pull_request", on_section)
        self.assertNotIn("pull_request_target", on_section)

        self.assertEqual(data["concurrency"]["group"], "vibhas-oci-auto-deploy")
        self.assertFalse(data["concurrency"]["cancel-in-progress"])
        self.assertEqual(data["permissions"], {})

        deploy_job = data["jobs"]["deploy"]
        self.assertEqual(deploy_job["runs-on"], "ubuntu-latest")
        self.assertEqual(deploy_job["permissions"], {"contents": "write"})
        self.assertIn("default_branch", deploy_job["if"])

        disable_job = data["jobs"]["disable_workflow"]
        self.assertEqual(disable_job["runs-on"], "ubuntu-latest")
        self.assertEqual(disable_job["permissions"], {"actions": "write"})
        self.assertEqual(disable_job["needs"], "deploy")
        self.assertIn("should_disable_workflow == 'true'", disable_job["if"])

    def test_live_window_handoff_and_stop(self):
        import tempfile
        data = load_yaml(ROOT / ".github/workflows/oci-deploy.yml")
        job = data["jobs"]["continue_waiting"]
        self.assertEqual(job["permissions"], {"actions": "write"})
        self.assertIn("keep_waiting == 'true'", job["if"])
        self.assertIn("!inputs.dry_run", job["if"])
        self.assertIn("!inputs.reset_state", job["if"])
        self.assertIn('next_check="$NEXT"', job["steps"][0]["run"])
        script = next(s["run"] for s in data["jobs"]["deploy"]["steps"]
                      if s.get("id") == "run_deploy")
        # Exercise the real timing loop with no credentials, network or waits.
        stub = r"""
        sleep() { echo "pause $1"; }
        python() {
          if [[ "$1" == - ]]; then cat >/dev/null; return; fi
          while [[ "$1" != --github-output ]]; do shift; done
          printf 'outcome=%s\nshould_disable_workflow=%s\n' "$MOCK" "$STOP" > "$2"
        }
        """
        for outcome, dry, count, repeat in (
            ("pending_work_request", "false", 12, True),
            ("out_of_capacity", "false", 12, True),
            ("running", "false", 1, False),
            ("already_running", "false", 1, False),
            ("pending_work_request", "true", 1, False),
        ):
            with self.subTest(outcome=outcome, dry=dry), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "outputs"
                env = dict(PATH="/usr/bin:/bin", RUNNER_TEMP=tmp, GITHUB_WORKSPACE=tmp,
                           GITHUB_EVENT_NAME="workflow_dispatch", RETRY_WINDOW="true",
                           NEXT_CHECK="1000000000", INPUT_RESET_STATE="false",
                           DEPLOY_ENABLED="true", FREE_TIER_CONFIRMED="true",
                           INPUT_DRY_RUN=dry, VERIFY_INTERVAL="false",
                           GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=tmp + "/summary",
                           MOCK=outcome, STOP=str(outcome.endswith("running")).lower())
                proc = subprocess.run(["bash", "-c", stub + script], env=env, cwd=tmp,
                                      capture_output=True, text=True, timeout=10)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.count("finished:"), count)
                self.assertEqual(proc.stdout.count("pause "), count - 1)
                self.assertEqual("keep_waiting=true" in output.read_text(), repeat)
                self.assertEqual("next_check=" in output.read_text(), repeat)

    def test_all_external_actions_pinned_to_40_char_shas(self):
        for wf_path in (ROOT / ".github/workflows").glob("*.yml"):
            data = load_yaml(wf_path)
            for job in data["jobs"].values():
                for step in job["steps"]:
                    uses = step.get("uses")
                    if uses:
                        self.assertRegex(
                            uses,
                            r"^[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+@[0-9a-f]{40}$",
                            f"Unpinned external action '{uses}' in {wf_path}",
                        )

    def test_secrets_and_variables_referenced_in_workflow(self):
        raw = (ROOT / ".github/workflows/oci-deploy.yml").read_text(encoding="utf-8")
        for secret_name in (
            "OCI_USER_OCID",
            "OCI_TENANCY_OCID",
            "OCI_COMPARTMENT_OCID",
            "OCI_FINGERPRINT",
            "OCI_PRIVATE_KEY",
            "OCI_SUBNET_OCID",
            "OCI_SSH_PUBLIC_KEY",
        ):
            self.assertIn(f"secrets.{secret_name}", raw)
        for var_name in (
            "OCI_REGION",
            "OCI_INSTANCE_NAME",
            "OCI_OCPUS",
            "OCI_MEMORY_GB",
            "OCI_BOOT_VOLUME_GB",
            "DEPLOY_ENABLED",
            "FREE_TIER_CONFIRMED",
        ):
            self.assertIn(f"vars.{var_name}", raw)

    def test_no_real_secrets_or_keys_in_workspace(self):
        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            content = path.read_text(encoding="utf-8", errors="ignore")
            if path.name != "test_oci_deploy.py":
                self.assertIsNone(
                    re.search(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----\s+[A-Za-z0-9+/=]{16,}", content),
                    f"Private key material found in {path}",
                )
            for match in re.finditer(r"ocid1\.[a-z0-9_]+\.[a-z0-9_.-]+", content, re.I):
                val = match.group(0)
                self.assertTrue(
                    "example" in val or "mock" in val,
                    f"Non-placeholder OCID found in {path}",
                )
            for match in re.finditer(r"([0-9a-fA-F]{2}:){15}[0-9a-fA-F]{2}", content):
                self.assertEqual(
                    match.group(0).lower(),
                    "aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99",
                    f"Real fingerprint found in {path}",
                )


if __name__ == "__main__":
    unittest.main()
