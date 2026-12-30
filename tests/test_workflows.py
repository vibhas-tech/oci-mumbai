"""Static validation tests for GitHub Actions workflows and repository hygiene."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_yaml(path: Path) -> dict:
    """Parse YAML using PyYAML if installed, or Ruby's stdlib YAML parser offline."""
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


class WorkflowValidationTests(unittest.TestCase):
    def test_provision_workflow_structure_and_limits(self):
        data = load_yaml(ROOT / ".github/workflows/provision.yml")
        on_section = data.get("on") or data.get(True) or data.get("true")
        inputs = on_section["workflow_dispatch"]["inputs"]
        self.assertTrue(inputs["dry_run"]["default"])
        self.assertEqual(inputs["confirm_launch"]["default"], "")

        self.assertEqual(data["concurrency"]["group"], "oci-mumbai-a1-provision")
        self.assertFalse(data["concurrency"]["cancel-in-progress"])
        self.assertEqual(data["permissions"]["contents"], "write")

        jobs = data["jobs"]
        self.assertEqual(jobs["init"]["runs-on"], "ubuntu-latest")
        for idx in range(1, 6):
            job = jobs[f"chunk_{idx}"]
            self.assertEqual(job["runs-on"], "ubuntu-latest")
            self.assertLess(job["timeout-minutes"], 360)
            step = job["steps"][0]
            self.assertEqual(step["with"]["chunk_max_seconds"], "17280")
            self.assertEqual(step["with"]["retry_interval"], "120")

        raw = (ROOT / ".github/workflows/provision.yml").read_text(encoding="utf-8")
        for secret_name in (
            "OCI_USER_OCID",
            "OCI_TENANCY_OCID",
            "OCI_FINGERPRINT",
            "OCI_PRIVATE_KEY",
            "OCI_SUBNET_OCID",
            "SSH_PUBLIC_KEY",
        ):
            self.assertIn(f"secrets.{secret_name}", raw)

    def test_stop_and_test_workflows_valid(self):
        stop = load_yaml(ROOT / ".github/workflows/stop.yml")
        self.assertEqual(stop["permissions"]["actions"], "write")
        self.assertEqual(stop["jobs"]["stop"]["runs-on"], "ubuntu-latest")

        test_wf = load_yaml(ROOT / ".github/workflows/test.yml")
        self.assertEqual(test_wf["jobs"]["test"]["runs-on"], "ubuntu-latest")

        action = load_yaml(ROOT / ".github/actions/run-chunk/action.yml")
        self.assertEqual(action["runs"]["using"], "composite")

    def test_no_real_credentials_committed_in_repo(self):
        # Ensure no private keys, non-placeholder OCIDs, or fingerprints appear in repo files
        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            content = path.read_text(encoding="utf-8", errors="ignore")
            if path.name != "test_provision.py":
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
                val = match.group(0).lower()
                self.assertEqual(
                    val,
                    "aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99",
                    f"Real fingerprint found in {path}",
                )


if __name__ == "__main__":
    unittest.main()
