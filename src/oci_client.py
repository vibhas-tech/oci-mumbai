"""OCI SDK client construction, Mumbai resource discovery, launch payload, and error classification."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import oci

from src.config import (
    EXPECTED_REGION,
    IMAGE_DISPLAY_NAME_PATTERN,
    SHAPE,
    SUBNET_NAME,
    VCN_NAME,
    RuntimeConfig,
    build_in_memory_oci_config,
)
from src.guards import GuardError


@dataclass(frozen=True)
class OciClients:
    """Grouped OCI SDK service clients initialized with in-memory credentials."""

    identity: Any
    compute: Any
    blockstorage: Any
    network: Any
    work_requests: Any


@dataclass(frozen=True)
class DiscoveredResources:
    """Validated OCI Mumbai networking, AD-1, and Ubuntu 24.04 Minimal ARM64 targets."""

    availability_domain: str
    vcn_name: str
    subnet_id: str
    subnet_name: str
    image_id: str
    image_name: str


@dataclass(frozen=True)
class ClassifiedError:
    """Normalized OCI error classification without exposing secrets."""

    category: str
    retry_on_next_schedule: bool
    reconcile_required: bool
    manual_action_required: bool
    http_status: int | None = None
    oci_code: str | None = None
    retry_after_seconds: int | None = None


def build_clients(cfg: RuntimeConfig) -> OciClients:
    """Build all OCI SDK clients using pure in-memory config (no PEM file on disk)."""
    sdk_cfg = build_in_memory_oci_config(cfg)
    work_requests = None
    if hasattr(oci, "work_requests") and hasattr(oci.work_requests, "WorkRequestClient"):
        work_requests = oci.work_requests.WorkRequestClient(sdk_cfg)
    return OciClients(
        identity=oci.identity.IdentityClient(sdk_cfg),
        compute=oci.core.ComputeClient(sdk_cfg),
        blockstorage=oci.core.BlockstorageClient(sdk_cfg),
        network=oci.core.VirtualNetworkClient(sdk_cfg),
        work_requests=work_requests,
    )


def _list_all(fn: Any, **kwargs: Any) -> list[Any]:
    return list(oci.pagination.list_call_get_all_results(fn, **kwargs).data)


def _expect_one(items: list[Any], label: str) -> Any:
    if len(items) != 1:
        raise GuardError(
            f"Expected exactly one {label} (found {len(items)}). "
            "Check Mumbai region, compartment, and exact resource names."
        )
    return items[0]


def discover_target_resources(clients: OciClients, cfg: RuntimeConfig) -> DiscoveredResources:
    """Discover Mumbai AD-1, existing VCN/public subnet, and latest Ubuntu 24.04 Minimal ARM64 image."""
    subs = _list_all(clients.identity.list_region_subscriptions, tenancy_id=cfg.tenancy_ocid)
    if not any(s.is_home_region and s.region_name == EXPECTED_REGION for s in subs):
        raise GuardError(f"{EXPECTED_REGION} must be your OCI home region for Always Free A1.")

    ads = _list_all(clients.identity.list_availability_domains, compartment_id=cfg.compartment_ocid)
    ad1_candidates = [a for a in ads if str(a.name).upper().endswith("-AD-1")]
    if len(ad1_candidates) == 1:
        ad_name = ad1_candidates[0].name
    else:
        ad_name = _expect_one(ads, "Mumbai availability domain").name

    vcns = [
        v
        for v in _list_all(clients.network.list_vcns, compartment_id=cfg.compartment_ocid)
        if v.display_name == VCN_NAME and v.lifecycle_state == "AVAILABLE"
    ]
    vcn = _expect_one(vcns, f"AVAILABLE VCN named '{VCN_NAME}'")

    subnets = [
        s
        for s in _list_all(
            clients.network.list_subnets,
            compartment_id=cfg.compartment_ocid,
            vcn_id=vcn.id,
        )
        if s.display_name == SUBNET_NAME
        and s.prohibit_public_ip_on_vnic is False
        and s.lifecycle_state == "AVAILABLE"
    ]
    subnet = _expect_one(subnets, f"AVAILABLE public subnet named '{SUBNET_NAME}'")
    if subnet.id != cfg.subnet_ocid:
        raise GuardError(
            f"OCI_SUBNET_OCID secret does not match the discovered '{SUBNET_NAME}' subnet."
        )

    images = [
        img
        for img in _list_all(
            clients.compute.list_images,
            compartment_id=cfg.compartment_ocid,
            shape=SHAPE,
            operating_system="Canonical Ubuntu",
        )
        if img.compartment_id is None
        and img.lifecycle_state == "AVAILABLE"
        and re.match(IMAGE_DISPLAY_NAME_PATTERN, img.display_name or "", re.I)
    ]
    if not images:
        raise GuardError("No compatible Canonical Ubuntu 24.04 Minimal ARM64 image found.")
    latest_image = max(images, key=lambda i: i.time_created)

    return DiscoveredResources(
        availability_domain=ad_name,
        vcn_name=vcn.display_name,
        subnet_id=subnet.id,
        subnet_name=subnet.display_name,
        image_id=latest_image.id,
        image_name=latest_image.display_name,
    )


def build_launch_details(cfg: RuntimeConfig, resources: DiscoveredResources) -> Any:
    """Build exact LaunchInstanceDetails matching Always Free on-demand Ubuntu 24.04 Minimal ARM64."""
    models = oci.core.models
    return models.LaunchInstanceDetails(
        compartment_id=cfg.compartment_ocid,
        display_name=cfg.instance_name,
        availability_domain=resources.availability_domain,
        shape=SHAPE,
        shape_config=models.LaunchInstanceShapeConfigDetails(
            ocpus=cfg.ocpus,
            memory_in_gbs=cfg.memory_gb,
        ),
        source_details=models.InstanceSourceViaImageDetails(
            image_id=resources.image_id,
            boot_volume_size_in_gbs=cfg.boot_volume_gb,
        ),
        create_vnic_details=models.CreateVnicDetails(
            subnet_id=resources.subnet_id,
            assign_public_ip=True,
            assign_ipv6_ip=False,
        ),
        metadata={"ssh_authorized_keys": cfg.ssh_public_key},
        fault_domain=None,
    )


def _extract_retry_after(headers: dict[str, Any] | None) -> int | None:
    if not headers:
        return None
    for key, value in headers.items():
        if str(key).lower() == "retry-after":
            try:
                return max(1, int(str(value).strip()))
            except ValueError:
                return 300
    return None


def classify_oci_error(err: oci.exceptions.ServiceError) -> ClassifiedError:
    """Classify OCI ServiceError into Out of Capacity, rate limit, ambiguous, or fatal manual stop."""
    status = getattr(err, "status", None)
    code = str(getattr(err, "code", "") or "")
    message = str(getattr(err, "message", "") or "")
    headers = getattr(err, "headers", None)

    if status == 500 and re.search(r"out of (host )?capacity", message, re.I):
        return ClassifiedError(
            category="OUT_OF_CAPACITY",
            retry_on_next_schedule=True,
            reconcile_required=False,
            manual_action_required=False,
            http_status=status,
            oci_code=code,
        )

    if status == 429 or code == "TooManyRequests":
        return ClassifiedError(
            category="RATE_LIMITED",
            retry_on_next_schedule=True,
            reconcile_required=True,
            manual_action_required=False,
            http_status=status,
            oci_code=code,
            retry_after_seconds=_extract_retry_after(headers) or 300,
        )

    if status in (401, 403) or code in ("NotAuthenticated", "NotAuthorizedOrNotFound"):
        return ClassifiedError(
            category="AUTH_OR_PERMISSION_ERROR",
            retry_on_next_schedule=False,
            reconcile_required=False,
            manual_action_required=True,
            http_status=status,
            oci_code=code,
        )

    if (
        status == 402
        or re.search(
            r"payment|billing|credit|subscription|account.*suspend|upgrade.*account|free tier",
            message,
            re.I,
        )
    ):
        return ClassifiedError(
            category="BILLING_OR_ACCOUNT_ERROR",
            retry_on_next_schedule=False,
            reconcile_required=False,
            manual_action_required=True,
            http_status=status,
            oci_code=code,
        )

    if code in ("LimitExceeded", "QuotaExceeded") or re.search(r"limit|quota", message, re.I):
        return ClassifiedError(
            category="QUOTA_EXCEEDED",
            retry_on_next_schedule=False,
            reconcile_required=False,
            manual_action_required=True,
            http_status=status,
            oci_code=code,
        )

    if status in (500, 502, 503, 504):
        return ClassifiedError(
            category="AMBIGUOUS_SERVER_ERROR",
            retry_on_next_schedule=True,
            reconcile_required=True,
            manual_action_required=False,
            http_status=status,
            oci_code=code,
        )

    return ClassifiedError(
        category="INVALID_OR_UNEXPECTED_ERROR",
        retry_on_next_schedule=False,
        reconcile_required=False,
        manual_action_required=True,
        http_status=status,
        oci_code=code,
    )
