"""Configuration, secret loading, and credential sanitization for OCI provisioning."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import oci

REGION = "ap-mumbai-1"
INSTANCE_NAME = "vibhas-whatsapp-server"
SHAPE = "VM.Standard.A1.Flex"
OCPUS = 2
MEMORY_IN_GBS = 12
BOOT_VOLUME_SIZE_IN_GBS = 50
MAX_FREE_STORAGE_GB = 200
VCN_NAME = "vibhas-vcn"
SUBNET_NAME = "public subnet-vibhas-vcn"
IMAGE_DISPLAY_NAME_PATTERN = r"^Canonical-Ubuntu-24[.]04-Minimal-aarch64-"
RETRY_INTERVAL_SECONDS = 120
MAX_TOTAL_SECONDS = 24 * 60 * 60
DEFAULT_CHUNK_MAX_SECONDS = 17280  # 4h 48m (< 6h runner limit; 5 chunks = 24h)
REQUIRED_CONFIRM_WORD = "CREATE"

_FINGERPRINT_RE = re.compile(r"^([0-9a-fA-F]{2}:){15}[0-9a-fA-F]{2}$")
_SSH_PREFIXES = ("ssh-rsa ", "ssh-ed25519 ", "ecdsa-sha2-nistp256 ")


class ConfigError(RuntimeError):
    """Raised when environment configuration or secret validation fails."""


def require(condition: bool, message: str) -> None:
    """Assert a precondition or raise ConfigError without exposing secrets."""
    if not condition:
        raise ConfigError(message)


@dataclass(frozen=True)
class RuntimeSecrets:
    """Validated runtime credentials sourced strictly from environment variables."""

    user_ocid: str
    tenancy_ocid: str
    fingerprint: str
    private_key_pem: str
    subnet_ocid: str
    ssh_public_key: str
    region: str = REGION

    def redaction_values(self) -> list[str]:
        """Return non-empty secret strings that must never appear in logs or files."""
        values = [
            self.user_ocid,
            self.tenancy_ocid,
            self.fingerprint,
            self.subnet_ocid,
            self.ssh_public_key,
        ]
        for line in self.private_key_pem.splitlines():
            stripped = line.strip()
            if len(stripped) >= 8 and "PRIVATE KEY" not in stripped:
                values.append(stripped)
        return [v for v in values if v]


def normalize_pem(raw_pem: str) -> str:
    """Normalize line endings and validate basic PEM private key structure."""
    text = raw_pem.strip().replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in text and "\\n" in text:
        text = text.replace("\\n", "\n")
    require(
        "-----BEGIN " in text and "PRIVATE KEY-----" in text,
        "OCI_PRIVATE_KEY must be a valid PEM private key.",
    )
    return text + "\n"


def validate_ssh_public_key(raw_key: str, *, verify_with_ssh_keygen: bool = True) -> str:
    """Validate single-line SSH public key format and optionally check with ssh-keygen."""
    text = raw_key.strip().replace("\r\n", "\n").replace("\r", "\n")
    require(bool(text) and "\n" not in text, "SSH_PUBLIC_KEY must be a single-line public key.")
    require(
        text.startswith(_SSH_PREFIXES),
        "SSH_PUBLIC_KEY must start with ssh-rsa, ssh-ed25519, or ecdsa-sha2-nistp256.",
    )
    require(len(text.split()) >= 2, "SSH_PUBLIC_KEY is malformed.")

    if verify_with_ssh_keygen:
        with tempfile.TemporaryDirectory(prefix="ssh-pub-") as tmpdir:
            os.chmod(tmpdir, 0o700)
            pub_path = Path(tmpdir) / "key.pub"
            pub_path.write_text(text + "\n", encoding="utf-8")
            os.chmod(pub_path, 0o600)
            result = subprocess.run(
                ["ssh-keygen", "-lf", str(pub_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            require(
                result.returncode == 0,
                "SSH_PUBLIC_KEY failed ssh-keygen fingerprint validation.",
            )

    return " ".join(text.split()[:2])


def load_env_config(
    environ: Mapping[str, str] | None = None,
    *,
    verify_ssh_keygen: bool = True,
) -> RuntimeSecrets:
    """Load and validate all OCI and SSH secrets from environment variables."""
    env = os.environ if environ is None else environ

    def get_req(name: str) -> str:
        val = (env.get(name) or "").strip()
        require(bool(val), f"Missing required environment secret: {name}")
        return val

    user_ocid = get_req("OCI_USER_OCID")
    tenancy_ocid = get_req("OCI_TENANCY_OCID")
    fingerprint = get_req("OCI_FINGERPRINT")
    raw_key = get_req("OCI_PRIVATE_KEY")
    subnet_ocid = get_req("OCI_SUBNET_OCID")
    raw_ssh_pub = get_req("SSH_PUBLIC_KEY")

    require(user_ocid.startswith("ocid1.user."), "OCI_USER_OCID must start with 'ocid1.user.'.")
    require(
        tenancy_ocid.startswith("ocid1.tenancy."),
        "OCI_TENANCY_OCID must start with 'ocid1.tenancy.'.",
    )
    require(
        bool(_FINGERPRINT_RE.match(fingerprint)),
        "OCI_FINGERPRINT must be a 16-byte colon-separated hex fingerprint.",
    )
    require(
        subnet_ocid.startswith("ocid1.subnet."),
        "OCI_SUBNET_OCID must start with 'ocid1.subnet.'.",
    )

    region = (env.get("OCI_REGION") or REGION).strip()
    require(region == REGION, f"Only {REGION} is supported.")

    pem = normalize_pem(raw_key)
    ssh_pub = validate_ssh_public_key(raw_ssh_pub, verify_with_ssh_keygen=verify_ssh_keygen)

    return RuntimeSecrets(
        user_ocid=user_ocid,
        tenancy_ocid=tenancy_ocid,
        fingerprint=fingerprint,
        private_key_pem=pem,
        subnet_ocid=subnet_ocid,
        ssh_public_key=ssh_pub,
        region=region,
    )


class TemporaryOciConfig:
    """Context manager writing the OCI private key to a restricted temp file for SDK use."""

    def __init__(self, secrets: RuntimeSecrets) -> None:
        self._secrets = secrets
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.config: dict[str, str] | None = None

    def __enter__(self) -> dict[str, str]:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="oci-cfg-")
        os.chmod(self._tmpdir.name, 0o700)
        key_path = Path(self._tmpdir.name) / "api_key.pem"
        key_path.write_text(self._secrets.private_key_pem, encoding="utf-8")
        os.chmod(key_path, 0o600)

        cfg = {
            "user": self._secrets.user_ocid,
            "fingerprint": self._secrets.fingerprint,
            "tenancy": self._secrets.tenancy_ocid,
            "region": self._secrets.region,
            "key_file": str(key_path),
        }
        oci.config.validate_config(cfg)
        self.config = cfg
        return cfg

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.config = None
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None


def sanitize_text(text: str, secrets: RuntimeSecrets | None = None) -> str:
    """Redact known secrets and OCID/fingerprint patterns from error or log strings."""
    cleaned = str(text)
    if secrets is not None:
        for secret_val in secrets.redaction_values():
            cleaned = cleaned.replace(secret_val, "[REDACTED]")
    cleaned = re.sub(r"ocid1\.[a-z0-9_]+\.[a-z0-9_.-]+", "[REDACTED_OCID]", cleaned, flags=re.I)
    cleaned = re.sub(r"([0-9a-fA-F]{2}:){15}[0-9a-fA-F]{2}", "[REDACTED_FINGERPRINT]", cleaned)
    return cleaned
