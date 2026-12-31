"""Configuration loading, strict Always Free bounds, in-memory OCI auth, and log sanitization."""

from __future__ import annotations

import base64
import binascii
import os
import re
import struct
from dataclasses import dataclass
from typing import Mapping

import oci

EXPECTED_REGION = "ap-mumbai-1"
EXPECTED_INSTANCE_NAME = "vibhas-whatsapp-server"
SHAPE = "VM.Standard.A1.Flex"
ALLOWED_OCPUS = 2
ALLOWED_MEMORY_GB = 12
ALLOWED_BOOT_VOLUME_GB = 50
MAX_ALWAYS_FREE_STORAGE_GB = 200
VCN_NAME = "vibhas-vcn"
SUBNET_NAME = "public subnet-vibhas-vcn"
IMAGE_DISPLAY_NAME_PATTERN = r"^Canonical-Ubuntu-24[.]04-Minimal-aarch64-"

_FINGERPRINT_RE = re.compile(r"^([0-9a-fA-F]{2}:){15}[0-9a-fA-F]{2}$")
_SSH_PREFIXES = ("ssh-rsa", "ssh-ed25519", "ecdsa-sha2-nistp256")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


class ConfigError(RuntimeError):
    """Raised when secrets, repository variables, or free-tier bounds fail validation."""


def require(condition: bool, message: str) -> None:
    """Raise ConfigError when a precondition fails."""
    if not condition:
        raise ConfigError(message)


@dataclass(frozen=True)
class RuntimeConfig:
    """Validated OCI secrets and repository variables held only in memory."""

    user_ocid: str
    tenancy_ocid: str
    compartment_ocid: str
    fingerprint: str
    private_key_pem: str
    subnet_ocid: str
    ssh_public_key: str
    region: str
    instance_name: str
    ocpus: int
    memory_gb: int
    boot_volume_gb: int
    deploy_enabled: bool
    free_tier_confirmed: bool

    def redaction_values(self) -> list[str]:
        """Return sensitive strings that must never appear in logs, summaries, or state files."""
        values = [
            self.user_ocid,
            self.tenancy_ocid,
            self.compartment_ocid,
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
    """Normalize PEM line endings and verify private key header/footer in memory."""
    text = raw_pem.strip().replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in text and "\\n" in text:
        text = text.replace("\\n", "\n")
    require(
        "-----BEGIN " in text and "PRIVATE KEY-----" in text and "-----END " in text,
        "OCI_PRIVATE_KEY must be a valid PEM private key.",
    )
    return text + "\n"


def validate_ssh_public_key_in_memory(raw_key: str) -> str:
    """Validate single-line OpenSSH public key format and wire header without writing files."""
    text = raw_key.strip().replace("\r\n", "\n").replace("\r", "\n")
    require(bool(text) and "\n" not in text, "OCI_SSH_PUBLIC_KEY must be a single line.")
    parts = text.split()
    require(len(parts) >= 2, "OCI_SSH_PUBLIC_KEY is malformed.")
    key_type, key_b64 = parts[0], parts[1]
    require(
        key_type in _SSH_PREFIXES,
        "OCI_SSH_PUBLIC_KEY must use ssh-rsa, ssh-ed25519, or ecdsa-sha2-nistp256.",
    )

    try:
        blob = base64.b64decode(key_b64.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError) as exc:
        raise ConfigError("OCI_SSH_PUBLIC_KEY contains invalid base64 data.") from exc

    require(len(blob) >= 8, "OCI_SSH_PUBLIC_KEY key blob is too short.")
    algo_len = struct.unpack(">I", blob[:4])[0]
    require(4 + algo_len <= len(blob), "OCI_SSH_PUBLIC_KEY wire length is invalid.")
    wire_type = blob[4 : 4 + algo_len].decode("ascii", errors="strict")
    require(wire_type == key_type, "OCI_SSH_PUBLIC_KEY algorithm header mismatch.")

    return f"{key_type} {key_b64}"


def _parse_bool(raw: str | None, *, default: bool = False) -> bool:
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().lower()
    require(val in ("true", "false"), f"Expected 'true' or 'false', got invalid boolean value.")
    return val == "true"


def _parse_int(raw: str | None, *, default: int, name: str) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer.") from exc


def load_runtime_config(environ: Mapping[str, str] | None = None) -> RuntimeConfig:
    """Load and strictly validate GitHub Secrets and repository variables."""
    env = os.environ if environ is None else environ

    def req_secret(name: str) -> str:
        val = (env.get(name) or "").strip()
        require(bool(val), f"Missing required secret: {name}")
        return val

    user_ocid = req_secret("OCI_USER_OCID")
    tenancy_ocid = req_secret("OCI_TENANCY_OCID")
    compartment_ocid = req_secret("OCI_COMPARTMENT_OCID")
    fingerprint = req_secret("OCI_FINGERPRINT")
    raw_key = req_secret("OCI_PRIVATE_KEY")
    subnet_ocid = req_secret("OCI_SUBNET_OCID")
    raw_ssh = req_secret("OCI_SSH_PUBLIC_KEY")

    require(user_ocid.startswith("ocid1.user."), "OCI_USER_OCID must start with 'ocid1.user.'.")
    require(
        tenancy_ocid.startswith("ocid1.tenancy."),
        "OCI_TENANCY_OCID must start with 'ocid1.tenancy.'.",
    )
    require(
        compartment_ocid.startswith(("ocid1.compartment.", "ocid1.tenancy.")),
        "OCI_COMPARTMENT_OCID must start with 'ocid1.compartment.' or 'ocid1.tenancy.'.",
    )
    require(
        bool(_FINGERPRINT_RE.match(fingerprint)),
        "OCI_FINGERPRINT must be a 16-byte colon-separated hex fingerprint.",
    )
    require(
        subnet_ocid.startswith("ocid1.subnet."),
        "OCI_SUBNET_OCID must start with 'ocid1.subnet.'.",
    )

    pem = normalize_pem(raw_key)
    ssh_pub = validate_ssh_public_key_in_memory(raw_ssh)

    region = (env.get("OCI_REGION") or EXPECTED_REGION).strip()
    instance_name = (env.get("OCI_INSTANCE_NAME") or EXPECTED_INSTANCE_NAME).strip()
    ocpus = _parse_int(env.get("OCI_OCPUS"), default=ALLOWED_OCPUS, name="OCI_OCPUS")
    memory_gb = _parse_int(env.get("OCI_MEMORY_GB"), default=ALLOWED_MEMORY_GB, name="OCI_MEMORY_GB")
    boot_volume_gb = _parse_int(
        env.get("OCI_BOOT_VOLUME_GB"), default=ALLOWED_BOOT_VOLUME_GB, name="OCI_BOOT_VOLUME_GB"
    )
    deploy_enabled = _parse_bool(env.get("DEPLOY_ENABLED"), default=False)
    free_tier_confirmed = _parse_bool(env.get("FREE_TIER_CONFIRMED"), default=False)

    # Strict Always Free & exact configuration lock (never upgrade CPU, RAM, or storage)
    require(region == EXPECTED_REGION, f"OCI_REGION must be '{EXPECTED_REGION}'.")
    require(
        instance_name == EXPECTED_INSTANCE_NAME,
        f"OCI_INSTANCE_NAME must be '{EXPECTED_INSTANCE_NAME}'.",
    )
    require(ocpus == ALLOWED_OCPUS, f"OCI_OCPUS must be {ALLOWED_OCPUS} (Always Free locked).")
    require(
        memory_gb == ALLOWED_MEMORY_GB,
        f"OCI_MEMORY_GB must be {ALLOWED_MEMORY_GB} (Always Free locked).",
    )
    require(
        boot_volume_gb == ALLOWED_BOOT_VOLUME_GB,
        f"OCI_BOOT_VOLUME_GB must be {ALLOWED_BOOT_VOLUME_GB} (Always Free locked).",
    )

    return RuntimeConfig(
        user_ocid=user_ocid,
        tenancy_ocid=tenancy_ocid,
        compartment_ocid=compartment_ocid,
        fingerprint=fingerprint,
        private_key_pem=pem,
        subnet_ocid=subnet_ocid,
        ssh_public_key=ssh_pub,
        region=region,
        instance_name=instance_name,
        ocpus=ocpus,
        memory_gb=memory_gb,
        boot_volume_gb=boot_volume_gb,
        deploy_enabled=deploy_enabled,
        free_tier_confirmed=free_tier_confirmed,
    )


def build_in_memory_oci_config(cfg: RuntimeConfig) -> dict[str, str]:
    """Build and validate an in-memory OCI SDK config dict (no key_file written to disk)."""
    oci_cfg = {
        "user": cfg.user_ocid,
        "fingerprint": cfg.fingerprint,
        "tenancy": cfg.tenancy_ocid,
        "region": cfg.region,
        "key_content": cfg.private_key_pem,
    }
    oci.config.validate_config(oci_cfg)
    return oci_cfg


def sanitize_text(text: str, cfg: RuntimeConfig | None = None) -> str:
    """Redact secrets, OCIDs, fingerprints, and IPv4 addresses from public log output."""
    cleaned = str(text)
    if cfg is not None:
        for secret in cfg.redaction_values():
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = re.sub(r"ocid1\.[a-z0-9_]+\.[a-z0-9_.-]+", "[REDACTED_OCID]", cleaned, flags=re.I)
    cleaned = re.sub(r"([0-9a-fA-F]{2}:){15}[0-9a-fA-F]{2}", "[REDACTED_FINGERPRINT]", cleaned)
    cleaned = _IPV4_RE.sub("[REDACTED_IP]", cleaned)
    return cleaned
