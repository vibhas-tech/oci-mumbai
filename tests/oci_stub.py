"""Registers an offline OCI SDK stub ONLY if the real 'oci' package is unavailable."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace


def ensure_oci_module() -> None:
    """Provide an offline mock 'oci' module when running tests without oci installed."""
    try:
        import oci  # noqa: F401
        return
    except ImportError:
        pass

    oci_mod = types.ModuleType("oci")

    exceptions_mod = types.ModuleType("oci.exceptions")

    class ServiceError(Exception):
        def __init__(self, status, code, headers, message, request_id="mock-req-id"):
            super().__init__(message)
            self.status = status
            self.code = code
            self.headers = headers
            self.message = message
            self.request_id = request_id

    class RequestException(Exception):
        pass

    class InvalidConfig(Exception):
        pass

    exceptions_mod.ServiceError = ServiceError
    exceptions_mod.RequestException = RequestException
    exceptions_mod.InvalidConfig = InvalidConfig

    config_mod = types.ModuleType("oci.config")

    def validate_config(cfg):
        for key in ("user", "fingerprint", "tenancy", "region"):
            if not cfg.get(key):
                raise InvalidConfig(f"Missing {key}")
        if not cfg.get("key_content") and not cfg.get("key_file"):
            raise InvalidConfig("Missing key_content or key_file")

    config_mod.validate_config = validate_config

    retry_mod = types.ModuleType("oci.retry")

    class NoneRetryStrategy:
        pass

    retry_mod.NoneRetryStrategy = NoneRetryStrategy

    pagination_mod = types.ModuleType("oci.pagination")

    def list_call_get_all_results(fn, **kwargs):
        return SimpleNamespace(data=fn(**kwargs).data)

    pagination_mod.list_call_get_all_results = list_call_get_all_results

    core_mod = types.ModuleType("oci.core")
    models_mod = types.ModuleType("oci.core.models")

    class _BaseModel:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    class LaunchInstanceDetails(_BaseModel):
        pass

    class LaunchInstanceShapeConfigDetails(_BaseModel):
        pass

    class InstanceSourceViaImageDetails(_BaseModel):
        pass

    class CreateVnicDetails(_BaseModel):
        pass

    models_mod.LaunchInstanceDetails = LaunchInstanceDetails
    models_mod.LaunchInstanceShapeConfigDetails = LaunchInstanceShapeConfigDetails
    models_mod.InstanceSourceViaImageDetails = InstanceSourceViaImageDetails
    models_mod.CreateVnicDetails = CreateVnicDetails

    class ComputeClient:
        def __init__(self, cfg):
            self.cfg = cfg

    class BlockstorageClient:
        def __init__(self, cfg):
            self.cfg = cfg

    class VirtualNetworkClient:
        def __init__(self, cfg):
            self.cfg = cfg

    core_mod.models = models_mod
    core_mod.ComputeClient = ComputeClient
    core_mod.BlockstorageClient = BlockstorageClient
    core_mod.VirtualNetworkClient = VirtualNetworkClient

    identity_mod = types.ModuleType("oci.identity")

    class IdentityClient:
        def __init__(self, cfg):
            self.cfg = cfg

    identity_mod.IdentityClient = IdentityClient

    work_requests_mod = types.ModuleType("oci.work_requests")

    class WorkRequestClient:
        def __init__(self, cfg):
            self.cfg = cfg

    work_requests_mod.WorkRequestClient = WorkRequestClient

    oci_mod.exceptions = exceptions_mod
    oci_mod.config = config_mod
    oci_mod.retry = retry_mod
    oci_mod.pagination = pagination_mod
    oci_mod.core = core_mod
    oci_mod.identity = identity_mod
    oci_mod.work_requests = work_requests_mod

    sys.modules["oci"] = oci_mod
    sys.modules["oci.exceptions"] = exceptions_mod
    sys.modules["oci.config"] = config_mod
    sys.modules["oci.retry"] = retry_mod
    sys.modules["oci.pagination"] = pagination_mod
    sys.modules["oci.core"] = core_mod
    sys.modules["oci.core.models"] = models_mod
    sys.modules["oci.identity"] = identity_mod
    sys.modules["oci.work_requests"] = work_requests_mod
