"""OCI read-only discovery, safety checks, error classification, and instance launch."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

import oci

from scripts.config import (
    BOOT_VOLUME_SIZE_IN_GBS,
    IMAGE_DISPLAY_NAME_PATTERN,
    INSTANCE_NAME,
    MAX_FREE_STORAGE_GB,
    MEMORY_IN_GBS,
    OCPUS,
    REGION,
    SHAPE,
    SUBNET_NAME,
    VCN_NAME,
)
from scripts.state_store import StateStore


class SafetyCheckError(RuntimeError):
    """Raised when pre-launch inventory, duplicate, storage, or network checks fail."""


class NonRetryableOciError(RuntimeError):
    """Raised on authentication, quota, billing, or unexpected OCI errors that must stop retries."""

    def __init__(
        self,
        message: str,
        *,
        category: str,
        status: int | None = None,
        code: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.status = status
        self.code = code
        self.request_id = request_id


@dataclass(frozen=True)
class OciClients:
    """Grouped OCI SDK service clients."""

    identity: Any
    compute: Any
    blockstorage: Any
    network: Any


@dataclass(frozen=True)
class TargetResources:
    """Validated OCI Mumbai resources used for the launch payload."""

    availability_domain: str
    vcn_name: str
    subnet_id: str
    subnet_name: str
    image_id: str
    image_name: str


def build_clients(cfg: dict[str, str]) -> OciClients:
    """Construct standard OCI SDK clients from validated config."""
    return OciClients(
        identity=oci.identity.IdentityClient(cfg),
        compute=oci.core.ComputeClient(cfg),
        blockstorage=oci.core.BlockstorageClient(cfg),
        network=oci.core.VirtualNetworkClient(cfg),
    )


def list_all(fn: Any, **kwargs: Any) -> list[Any]:
    """Paginate through all OCI list results."""
    return list(oci.pagination.list_call_get_all_results(fn, **kwargs).data)


def expect_one(items: list[Any], label: str) -> Any:
    """Ensure exactly one matching OCI resource exists."""
    if len(items) != 1:
        raise SafetyCheckError(
            f"Expected exactly one {label} (found {len(items)}). "
            "Check Mumbai region, root compartment, and exact resource names."
        )
    return items[0]


def verify_home_region(identity_client: Any, tenancy_id: str, expected_region: str = REGION) -> None:
    """Verify that ap-mumbai-1 is the tenancy's home region."""
    subs = list_all(identity_client.list_region_subscriptions, tenancy_id=tenancy_id)
    if not any(x.is_home_region and x.region_name == expected_region for x in subs):
        raise SafetyCheckError(f"{expected_region} must be your OCI home region.")


def discover_resources(
    clients: OciClients,
    tenancy_id: str,
    expected_subnet_ocid: str,
) -> TargetResources:
    """Verify home region, VCN, public subnet, AD, and Ubuntu 24.04 Minimal ARM64 image."""
    verify_home_region(clients.identity, tenancy_id, REGION)

    ad = expect_one(
        list_all(clients.identity.list_availability_domains, compartment_id=tenancy_id),
        "availability domain",
    ).name

    vcns = [
        v
        for v in list_all(clients.network.list_vcns, compartment_id=tenancy_id)
        if v.display_name == VCN_NAME and v.lifecycle_state == "AVAILABLE"
    ]
    vcn = expect_one(vcns, f"AVAILABLE VCN named '{VCN_NAME}'")

    subnets = [
        s
        for s in list_all(clients.network.list_subnets, compartment_id=tenancy_id, vcn_id=vcn.id)
        if s.display_name == SUBNET_NAME
        and s.prohibit_public_ip_on_vnic is False
        and s.lifecycle_state == "AVAILABLE"
    ]
    subnet = expect_one(subnets, f"AVAILABLE public subnet named '{SUBNET_NAME}'")
    if subnet.id != expected_subnet_ocid:
        raise SafetyCheckError(
            f"OCI_SUBNET_OCID secret does not match the discovered '{SUBNET_NAME}' subnet."
        )

    imgs = [
        i
        for i in list_all(
            clients.compute.list_images,
            compartment_id=tenancy_id,
            shape=SHAPE,
            operating_system="Canonical Ubuntu",
        )
        if i.compartment_id is None
        and i.lifecycle_state == "AVAILABLE"
        and re.match(IMAGE_DISPLAY_NAME_PATTERN, i.display_name or "", re.I)
    ]
    if not imgs:
        raise SafetyCheckError(
            "No compatible Ubuntu 24.04 Minimal ARM64 platform image found. Stopping."
        )
    img = max(imgs, key=lambda i: i.time_created)

    return TargetResources(
        availability_domain=ad,
        vcn_name=vcn.display_name,
        subnet_id=subnet.id,
        subnet_name=subnet.display_name,
        image_id=img.id,
        image_name=img.display_name,
    )


def check_capacity_and_duplicates(
    compute_client: Any,
    blockstorage_client: Any,
    tenancy_id: str,
    availability_domain: str,
) -> int:
    """Verify no existing A1/same-name VM exists and Always Free storage stays <= 200 GB."""
    for inst in list_all(compute_client.list_instances, compartment_id=tenancy_id):
        if inst.lifecycle_state != "TERMINATED":
            if inst.display_name == INSTANCE_NAME or inst.shape == SHAPE:
                raise SafetyCheckError(
                    f"Existing {SHAPE} or '{INSTANCE_NAME}' instance found "
                    f"(state={inst.lifecycle_state}). Refusing to launch duplicate."
                )

    volumes = list_all(
        blockstorage_client.list_boot_volumes,
        availability_domain=availability_domain,
        compartment_id=tenancy_id,
    ) + list_all(
        blockstorage_client.list_volumes,
        compartment_id=tenancy_id,
    )
    used = sum(int(v.size_in_gbs) for v in volumes if v.lifecycle_state != "TERMINATED")
    if used + BOOT_VOLUME_SIZE_IN_GBS > MAX_FREE_STORAGE_GB:
        raise SafetyCheckError(
            f"Storage allowance may be exceeded (used={used} GB, requested={BOOT_VOLUME_SIZE_IN_GBS} GB, "
            f"limit={MAX_FREE_STORAGE_GB} GB)."
        )
    return used


def build_launch_details(
    tenancy_id: str,
    resources: TargetResources,
    ssh_public_key: str,
) -> Any:
    """Construct OCI LaunchInstanceDetails with strict Always Free specifications."""
    models = oci.core.models
    return models.LaunchInstanceDetails(
        compartment_id=tenancy_id,
        display_name=INSTANCE_NAME,
        availability_domain=resources.availability_domain,
        shape=SHAPE,
        shape_config=models.LaunchInstanceShapeConfigDetails(
            ocpus=OCPUS,
            memory_in_gbs=MEMORY_IN_GBS,
        ),
        source_details=models.InstanceSourceViaImageDetails(
            image_id=resources.image_id,
            boot_volume_size_in_gbs=BOOT_VOLUME_SIZE_IN_GBS,
        ),
        create_vnic_details=models.CreateVnicDetails(
            subnet_id=resources.subnet_id,
            assign_public_ip=True,
        ),
        metadata={"ssh_authorized_keys": ssh_public_key},
        fault_domain=None,
    )


def is_out_of_capacity_error(err: oci.exceptions.ServiceError) -> bool:
    """Return True ONLY for confirmed OCI HTTP 500 Out of Capacity responses."""
    return err.status == 500 and bool(
        re.search(r"out of (host )?capacity", str(err.message or ""), re.I)
    )


def classify_service_error(err: oci.exceptions.ServiceError) -> str:
    """Classify an OCI ServiceError into explicit safety categories."""
    if is_out_of_capacity_error(err):
        return "OUT_OF_CAPACITY"

    code = str(getattr(err, "code", "") or "")
    message = str(getattr(err, "message", "") or "")
    status = getattr(err, "status", None)

    if status in (401, 403) or code in ("NotAuthenticated", "NotAuthorizedOrNotFound"):
        return "AUTH_ERROR"

    if (
        status == 402
        or re.search(
            r"payment|billing|credit|subscription|account.*suspend|upgrade.*account|free tier",
            message,
            re.I,
        )
    ):
        return "BILLING_OR_ACCOUNT_ERROR"

    if (
        status == 429
        or code in ("LimitExceeded", "QuotaExceeded", "TooManyRequests")
        or re.search(r"limit|quota", message, re.I)
    ):
        return "QUOTA_OR_RATE_LIMIT"

    return "UNEXPECTED_OCI_ERROR"


def attempt_launch(
    compute_client: Any,
    details: Any,
    state_store: StateStore,
    *,
    run_id: str | None = None,
) -> bool:
    """Execute one idempotent OCI launch_instance call with opc_retry_token and lock tracking.

    Returns True on accepted provisioning, False on confirmed Out of Capacity.
    Raises on any auth, quota, billing, network, or unexpected error while keeping
    the persistent launch record locked as uncertain.
    """
    token = str(uuid.uuid4())
    state_store.create_in_flight(token, run_id=run_id)
    try:
        response = compute_client.launch_instance(
            details,
            opc_retry_token=token,
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
    except oci.exceptions.ServiceError as err:
        if is_out_of_capacity_error(err):
            state_store.clear_in_flight()
            return False

        category = classify_service_error(err)
        state_store.mark_uncertain(
            token,
            category,
            http_status=getattr(err, "status", None),
            oci_code=getattr(err, "code", None),
            request_id=getattr(err, "request_id", None),
            run_id=run_id,
        )
        raise NonRetryableOciError(
            f"Stopped safely on {category} (status={err.status}, code={err.code}, "
            f"request_id={err.request_id}).",
            category=category,
            status=err.status,
            code=err.code,
            request_id=err.request_id,
        ) from err
    except BaseException as exc:
        state_store.mark_uncertain(
            token,
            f"UNEXPECTED_{type(exc).__name__}",
            run_id=run_id,
        )
        raise

    lifecycle_state = getattr(getattr(response, "data", None), "lifecycle_state", "UNKNOWN")
    state_store.mark_provisioned(token, lifecycle_state=lifecycle_state, run_id=run_id)
    print(
        f"Oracle accepted launch. Lifecycle state: {lifecycle_state}. "
        "Confirm status in OCI Console > Compute > Instances.",
        flush=True,
    )
    return True
