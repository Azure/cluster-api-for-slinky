# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Common Kubernetes deployments installed onto workload clusters."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pulumi
import pulumi_kubernetes as k8s
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from lib.config import (
    NonEmptyStr,
    PulumiConfigModel,
    StrictNonNegativeInt,
    StrictPositiveInt,
)
from stacks.workload_cluster.workload_cluster_infrastructure import (
    COMPUTE_NODE_TYPE,
    NODE_HEALTH_CONDITION_TYPE,
    NODE_TYPE_LABEL,
    POD_SECURITY_PRIVILEGED_LABELS,
    controller_node_affinity,
    controller_node_selector,
    controller_pod_spec,
    controller_tolerations,
    node_type_affinity,
)
from stacks.kubernetes_annotations import pulumi_patch_force, pulumi_wait_for


_CERT_MANAGER_CHART_REPO = "https://charts.jetstack.io"
_CERT_MANAGER_CHART_NAME = "cert-manager"
_CERT_MANAGER_CHART_VERSION = "v1.21.3"
_CERT_MANAGER_NAMESPACE = "cert-manager"

_PROMETHEUS_CHART_REPO = "https://prometheus-community.github.io/helm-charts"
_PROMETHEUS_CHART_NAME = "kube-prometheus-stack"
_PROMETHEUS_CHART_VERSION = "96.4.0"
_PROMETHEUS_NAMESPACE = "prometheus"

_KEDA_CHART_REPO = "https://kedacore.github.io/charts"
_KEDA_CHART_NAME = "keda"
_KEDA_CHART_VERSION = "2.21.2"
_KEDA_SCALED_OBJECT_API_VERSION = "keda.sh/v1alpha1"
_SLURM_NODESET_API_VERSION = "slinky.slurm.net/v1beta1"
_PROMETHEUS_PORT = 9090
_SLURM_CAPACITY_NAME = "slurm-capacity-metrics"
_SLURM_CAPACITY_PORT = 9091
_SLURM_CAPACITY_IMAGE = "ghcr.io/slinkyproject/slurmctld:26.05-ubuntu26.04"

_SLINKY_CHART_OCI_PREFIX = "oci://ghcr.io/slinkyproject/charts"
_SLINKY_CHART_VERSION = "1.3.1"
_SLINKY_OPERATOR_NAMESPACE = "slinky"
_SLURM_NAMESPACE = "slurm"
_SLURM_BRIDGE_CHART = "oci://ghcr.io/slinkyproject/charts/slurm-bridge"
_SLURM_BRIDGE_CHART_VERSION = "1.3.1"
_SLURM_BRIDGE_NAMESPACE = "slurm-bridge"
_SLURM_BRIDGE_PARTITION = "compute"
_SLURM_BRIDGE_SCHEDULER_NAME = "slurm-bridge-scheduler"
_SLURM_BRIDGE_TOKEN_NAME = "slurm-bridge-token"
_SLURM_BRIDGE_TOKEN_API_VERSION = "slinky.slurm.net/v1beta1"

_JOBSET_CHART = "oci://registry.k8s.io/jobset/charts/jobset"
_JOBSET_CHART_VERSION = "0.13.1"
_JOBSET_NAMESPACE = "jobset-system"

_NVIDIA_GPU_OPERATOR_CHART_REPO = "https://helm.ngc.nvidia.com/nvidia"
_NVIDIA_GPU_OPERATOR_CHART_NAME = "gpu-operator"
_NVIDIA_GPU_OPERATOR_CHART_VERSION = "v26.7.3"
_NVIDIA_GPU_OPERATOR_NAMESPACE = "gpu-operator"
_NVIDIA_NFD_PCI_LABEL = "feature.node.kubernetes.io/pci-10de.present"

_NVIDIA_DRA_CHART = "oci://registry.k8s.io/dra-driver-nvidia/charts/dra-driver-nvidia-gpu"
_NVIDIA_DRA_CHART_VERSION = "0.5.1"
_NVIDIA_DRA_NAMESPACE = "dra-driver-nvidia-gpu"

_AMD_DRA_CHART_REPO = "https://rocm.github.io/k8s-gpu-dra-driver"
_AMD_DRA_CHART_NAME = "k8s-gpu-dra-driver"
_AMD_DRA_CHART_VERSION = "v1.1.0"
_AMD_DRA_NAMESPACE = "kube-amd-gpu"
_AMD_DRM_RENDER_START = 128

_DRANET_CHART = "oci://registry.k8s.io/networking/charts/dranet"
_DRANET_CHART_VERSION = "v1.6.0"
_DRANET_NAMESPACE = "kube-system"
_DRA_API_VERSION = "resource.k8s.io/v1"
_DRANET_DEVICE_CLASS_ALL = "dra.net"
_DRANET_DEVICE_CLASS_RDMA = "rdma.dra.net"

_NODE_HEALTH_NAMESPACE = "ca4s-node-health"
_NODE_HEALTH_NAME = "ca4s-node-health"
_NODE_HEALTH_IMAGE = "mcr.microsoft.com/azurelinux/base/python:3.12.9-9-azl3.0.20260304"

_NVSENTINEL_CHART = "oci://ghcr.io/nvidia/nvsentinel"
_NVSENTINEL_CHART_VERSION = "v1.38.0"
_NVSENTINEL_NAMESPACE = "nvsentinel"
_NVSENTINEL_CONDITION_PREFIXES = ("Gpu", "SysLogs")

_AZNHC_NV_IMAGE = "mcr.microsoft.com/aznhc/aznhc-nv:1.3.0"
_AZNHC_ROCM_IMAGE = "mcr.microsoft.com/aznhc/aznhc-rocm:1.1.0"
_AZNHC_RESULT_DIR = "/var/run/ca4s-aznhc"
_AZNHC_RESULT_FILE = f"{_AZNHC_RESULT_DIR}/result.json"
_AZNHC_CONF_CONFIGMAP_NAME = "ca4s-aznhc-conf"


class SlinkyImageConfig(PulumiConfigModel):
    repository: NonEmptyStr
    tag: NonEmptyStr | None = None
    digest: NonEmptyStr | None = None

    @model_validator(mode="after")
    def validate_reference(self) -> SlinkyImageConfig:
        if (self.tag is None) == (self.digest is None):
            raise ValueError("exactly one of tag or digest is required")
        return self

    def to_helm_values(self) -> dict[str, str]:
        values = {"repository": self.repository}
        if self.tag is not None:
            values["tag"] = self.tag
        if self.digest is not None:
            values["digest"] = self.digest
        return values


class SlinkyDeploymentConfig(PulumiConfigModel):
    chart_oci_prefix: NonEmptyStr = _SLINKY_CHART_OCI_PREFIX
    chart_plain_http: StrictBool = False
    operator_crds_chart_version: NonEmptyStr = _SLINKY_CHART_VERSION
    operator_chart_version: NonEmptyStr = _SLINKY_CHART_VERSION
    slurm_chart_version: NonEmptyStr = _SLINKY_CHART_VERSION
    operator_image: SlinkyImageConfig | None = None
    webhook_image: SlinkyImageConfig | None = None
    image_pull_secrets: tuple[NonEmptyStr, ...] = ()

    @model_validator(mode="after")
    def validate_chart_source(self) -> SlinkyDeploymentConfig:
        if self.chart_plain_http and not self.chart_oci_prefix.startswith("oci://"):
            raise ValueError(
                "chartPlainHttp requires chartOciPrefix to use the oci:// scheme"
            )
        return self

    def chart(self, name: str) -> str:
        return f"{self.chart_oci_prefix.rstrip('/')}/{name}"


class JobSetDeploymentConfig(PulumiConfigModel):
    enabled: StrictBool = False
    chart_version: NonEmptyStr = _JOBSET_CHART_VERSION


class NvidiaGpuOperatorConfig(PulumiConfigModel):
    """NVIDIA GPU Operator settings (auto-enabled whenever dra.nvidiaGpu is enabled).

    Omitted fields stay unset so upstream nvidia/gpu-operator Helm chart defaults
    apply; CA4S only injects placement, slurm-bridge tolerations, and DRA
    devicePlugin mutual exclusion automatically.
    """

    enabled: StrictBool = False
    chart_version: NonEmptyStr = _NVIDIA_GPU_OPERATOR_CHART_VERSION
    driver_enabled: StrictBool | None = None
    toolkit_enabled: StrictBool | None = None
    device_plugin_enabled: StrictBool | None = None
    cdi_enabled: StrictBool | None = None
    dcgm_enabled: StrictBool | None = None
    dcgm_exporter_enabled: StrictBool | None = None
    gfd_enabled: StrictBool | None = None
    mig_manager_enabled: StrictBool | None = None
    nfd_enabled: StrictBool | None = None
    driver_install_dir: NonEmptyStr | None = None
    extra_values: dict[str, Any] = Field(default_factory=dict)


class NvidiaGpuDRAConfig(PulumiConfigModel):
    enabled: StrictBool = False
    chart_version: NonEmptyStr = _NVIDIA_DRA_CHART_VERSION
    compute_domains_enabled: StrictBool = False
    nvidia_driver_root: NonEmptyStr | None = None
    slurm_gres_count: StrictPositiveInt | None = None

    @model_validator(mode="after")
    def validate_slurm_gres(self) -> NvidiaGpuDRAConfig:
        if self.slurm_gres_count is not None and not self.enabled:
            raise ValueError("slurmGresCount requires enabled: true")
        return self


class AmdGpuDRAConfig(PulumiConfigModel):
    enabled: StrictBool = False
    chart_version: NonEmptyStr = _AMD_DRA_CHART_VERSION
    slurm_gres_count: StrictPositiveInt | None = None

    @model_validator(mode="after")
    def validate_slurm_gres(self) -> AmdGpuDRAConfig:
        if self.slurm_gres_count is not None and not self.enabled:
            raise ValueError("slurmGresCount requires enabled: true")
        return self


class DRANETConfig(PulumiConfigModel):
    enabled: StrictBool = False
    chart_version: NonEmptyStr = _DRANET_CHART_VERSION
    move_ib_interfaces: StrictBool = False
    slurm_gres_count: StrictPositiveInt | None = None

    @model_validator(mode="after")
    def validate_slurm_gres(self) -> DRANETConfig:
        if self.slurm_gres_count is not None and not self.enabled:
            raise ValueError("slurmGresCount requires enabled: true")
        return self


class DRADeploymentConfig(PulumiConfigModel):
    nvidia_gpu: NvidiaGpuDRAConfig = NvidiaGpuDRAConfig()
    amd_gpu: AmdGpuDRAConfig = AmdGpuDRAConfig()
    dranet: DRANETConfig = DRANETConfig()


class JobSetOutputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    chart_version: str
    namespace: str
    status: Any


class NvidiaGpuOperatorOutputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    chart_version: str
    namespace: str
    driver_enabled: bool | None
    toolkit_enabled: bool | None
    device_plugin_enabled: bool | None
    status: Any


class NvidiaGpuDRAOutputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    chart_version: str
    namespace: str
    compute_domains_enabled: bool
    nvidia_driver_root: str
    status: Any


class AmdGpuDRAOutputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    chart_version: str
    namespace: str
    status: Any


class DRANETOutputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    chart_version: str
    namespace: str
    device_classes: list[str]
    status: Any


class DRAOutputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    nvidia_gpu: NvidiaGpuDRAOutputs | None = None
    amd_gpu: AmdGpuDRAOutputs | None = None
    dranet: DRANETOutputs | None = None


class NVSentinelConfig(PulumiConfigModel):
    """Detect-only NVIDIA NVSentinel monitor; fatal Gpu*/SysLogs* conditions feed CA4SNodeHealthy."""

    enabled: StrictBool = False
    chart_version: NonEmptyStr = _NVSENTINEL_CHART_VERSION
    extra_values: dict[str, Any] = Field(default_factory=dict)


class AZNHCConfig(PulumiConfigModel):
    """Boot-time one-shot Azure HPC Health Checks gate on compute nodes."""

    enabled: StrictBool = False
    image: NonEmptyStr | None = None
    timeout_seconds: StrictPositiveInt = 500
    conf: NonEmptyStr | None = None
    runtime_class_name: NonEmptyStr | None = None


class NVSentinelOutputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    chart_version: str
    namespace: str
    status: Any


class AZNHCOutputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    image: str
    timeout_seconds: int
    custom_conf: bool


class NodeHealthCheckConfig(PulumiConfigModel):
    enabled: StrictBool = False
    startup_grace_seconds: StrictNonNegativeInt = 300
    interval_seconds: StrictPositiveInt = 60
    check_slurm_gres: StrictBool | None = None
    expected_gpus: StrictPositiveInt | None = None
    expected_rdma_nics: StrictNonNegativeInt | None = None
    unhealthy_condition_prefixes: tuple[NonEmptyStr, ...] | None = None
    nvsentinel: NVSentinelConfig = NVSentinelConfig()
    aznhc: AZNHCConfig = AZNHCConfig()


class NodeHealthCheckOutputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    namespace: str
    daemonset_name: str
    condition_type: str
    gpu_vendor: str
    expected_gpus: int | None
    expected_rdma_nics: int
    check_slurm_gres: bool
    unhealthy_condition_prefixes: list[str] = Field(default_factory=list)
    nvsentinel: NVSentinelOutputs | None = None
    aznhc: AZNHCOutputs | None = None


class SlurmNodeSetSpec(PulumiConfigModel):
    name: NonEmptyStr
    node_type: NonEmptyStr
    replicas: StrictPositiveInt


class KEDANodeSetScalerSpec(PulumiConfigModel):
    node_set_name: NonEmptyStr
    min_replicas: StrictNonNegativeInt
    max_replicas: StrictPositiveInt


class KEDAOutputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    chart_version: str
    namespace: str
    release_name: str
    scaled_object_names: list[str]
    status: Any


def _keda_namespace(instance: str) -> str:
    return _resource_name(instance, "keda")


def _keda_release_name(instance: str) -> str:
    return _resource_name(instance, "keda")


def _keda_scaled_object_name(instance: str, worker_name: str) -> str:
    return _resource_name(instance, f"{worker_name}-nodeset-scaler")


def _resource_name(tenant: str, suffix: str) -> str:
    import re

    dns_label_invalid_chars = re.compile(r"[^a-z0-9]+")
    dns_label_max_length = 63
    normalized = dns_label_invalid_chars.sub("-", tenant.lower()).strip("-")
    if not normalized:
        raise ValueError("tenant must contain at least one alphanumeric character")
    normalized = normalized[: dns_label_max_length - len(suffix) - 1].rstrip("-")
    return f"{normalized}-{suffix}"


def _slurm_nodeset_name(slurm_release_name: str, worker_name: str) -> str:
    return f"{slurm_release_name}-worker-{worker_name}"


def _slurm_bridge_toleration() -> dict[str, str]:
    return {
        "key": "slinky.slurm.net/managed-node",
        "operator": "Equal",
        "value": _SLURM_BRIDGE_SCHEDULER_NAME,
        "effect": "NoExecute",
    }


def _slurm_bridge_device_profiles_with_amd() -> list[dict[str, object]]:
    # Setting sharedConfig.deviceProfiles replaces slurm-bridge's built-in list,
    # so keep the built-in cpu, gpu.nvidia.com, and dranet-rdma profiles alongside
    # gpu.amd.com.
    return [
        {
            "name": "cpu",
            "driver": "dra.cpu",
            "selector": 'device.driver == "dra.cpu"',
            "backend": {"type": "core-bitmap"},
        },
        {
            "name": "gpu.nvidia.com",
            "driver": "gpu.nvidia.com",
            "selector": (
                "device.driver == 'gpu.nvidia.com' && "
                "device.attributes['gpu.nvidia.com'].type == 'gpu'"
            ),
            "backend": {"type": "indexed-gres", "gresName": "gpu"},
        },
        {
            "name": "dranet-rdma",
            "driver": "dra.net",
            "selector": (
                "device.driver == 'dra.net' && "
                "has(device.attributes['dra.net'].pciAddress) && "
                "has(device.attributes['dra.net'].rdma) && "
                "device.attributes['dra.net'].rdma == true"
            ),
            "backend": {"type": "indexed-gres", "gresName": "nic"},
        },
        {
            "name": "gpu.amd.com",
            "driver": "gpu.amd.com",
            "selector": "device.driver == 'gpu.amd.com'",
            "backend": {"type": "indexed-gres", "gresName": "gpu"},
        },
    ]


def _slurm_bridge_values(
    dra: DRADeploymentConfig | None = None,
) -> dict[str, object]:
    placement = controller_pod_spec()
    shared_config: dict[str, object] = {
        "slurmJwtSecret": {
            "name": _SLURM_BRIDGE_TOKEN_NAME,
            "key": "auth-token",
        },
    }
    if dra is not None and dra.amd_gpu.enabled:
        shared_config["deviceProfiles"] = _slurm_bridge_device_profiles_with_amd()
    return {
        "schedulerConfig": {"partition": _SLURM_BRIDGE_PARTITION},
        "sharedConfig": shared_config,
        "upgradeHook": {
            "nodeSelector": controller_node_selector(),
            "tolerations": controller_tolerations(),
        },
        "admission": placement,
        "scheduler": placement,
    }


def _slurm_bridge_token_spec() -> dict[str, object]:
    return {
        "jwtKeyRef": {"name": "slurm-auth-jwt", "key": "jwt.key"},
        "secretRef": {"name": _SLURM_BRIDGE_TOKEN_NAME, "key": "auth-token"},
        "username": "slurm",
        "refresh": True,
        "lifetime": "8760h",
    }


def _prometheus_service_name(prometheus_release_name: str) -> str:
    return f"{prometheus_release_name}-kube-p-prometheus"


def _prometheus_server_address(prometheus_release_name: str) -> str:
    return (
        f"http://{_prometheus_service_name(prometheus_release_name)}."
        f"{_PROMETHEUS_NAMESPACE}.svc.cluster.local:{_PROMETHEUS_PORT}"
    )


def _keda_values() -> dict[str, object]:
    component_placement = {
        "affinity": controller_node_affinity(),
        "tolerations": controller_tolerations(),
    }
    return {
        **component_placement,
        "metricsServer": component_placement,
        "webhooks": component_placement,
    }


def _keda_scaled_object_spec(
    *,
    node_set_name: pulumi.Input[str],
    partition_name: str,
    min_replicas: int,
    max_replicas: int,
    prometheus_server_address: pulumi.Input[str],
) -> dict[str, object]:
    return {
        "scaleTargetRef": {
            "apiVersion": _SLURM_NODESET_API_VERSION,
            "kind": "NodeSet",
            "name": node_set_name,
        },
        "minReplicaCount": min_replicas,
        "maxReplicaCount": max_replicas,
        "triggers": [
            {
                "type": "prometheus",
                "metadata": {
                    "serverAddress": prometheus_server_address,
                    "query": (
                        "max(ca4s_slurm_worker_demand"
                        f"{{namespace={json.dumps(_SLURM_NAMESPACE)},"
                        f"partition={json.dumps(partition_name)}}} "
                        "and on (job, instance) "
                        f'(up{{namespace="{_SLURM_NAMESPACE}",'
                        f'service="{_SLURM_CAPACITY_NAME}"}} == 1))'
                    ),
                    "threshold": "1",
                    "ignoreNullValues": "false",
                    "unsafeSsl": "true",
                },
            }
        ],
    }


def _slurm_operator_values(
    config: SlinkyDeploymentConfig | None = None,
) -> dict[str, object]:
    config = config or SlinkyDeploymentConfig()
    values: dict[str, object] = {
        "operator": {
            **controller_pod_spec(),
        },
        "webhook": {
            **controller_pod_spec(),
            "podsBinding": True,
            "mutating": {"failurePolicy": "Fail"},
        },
    }
    if config.operator_image is not None:
        values["operator"]["image"] = config.operator_image.to_helm_values()
    if config.webhook_image is not None:
        values["webhook"]["image"] = config.webhook_image.to_helm_values()
    if config.image_pull_secrets:
        values["imagePullSecrets"] = [
            {"name": name} for name in config.image_pull_secrets
        ]
    return values


def _cert_manager_values() -> dict[str, object]:
    return {
        "crds": {"enabled": True},
        **controller_pod_spec(),
        "webhook": controller_pod_spec(),
        "cainjector": controller_pod_spec(),
        "startupapicheck": controller_pod_spec(),
    }


def _prometheus_values() -> dict[str, object]:
    affinity = controller_node_affinity()
    tolerations = controller_tolerations()
    return {
        "prometheus": {
            "prometheusSpec": {
                "serviceMonitorSelectorNilUsesHelmValues": False,
                "podMonitorSelectorNilUsesHelmValues": False,
                "affinity": affinity,
                "tolerations": tolerations,
            },
        },
        "alertmanager": {
            "alertmanagerSpec": {
                "affinity": affinity,
                "tolerations": tolerations,
            },
        },
        "prometheusOperator": {
            "affinity": affinity,
            "tolerations": tolerations,
            "admissionWebhooks": {
                "patch": {
                    "affinity": affinity,
                    "tolerations": tolerations,
                },
            },
        },
        "grafana": {
            "affinity": affinity,
            "tolerations": tolerations,
        },
        "kube-state-metrics": {
            "affinity": affinity,
            "tolerations": tolerations,
        },
    }


def _coredns_controller_placement_spec() -> dict[str, object]:
    return {"template": {"spec": controller_pod_spec()}}


def _jobset_values() -> dict[str, object]:
    return {
        "controller": {
            **controller_pod_spec(),
        },
        "certManager": {"enable": False},
    }


def _deep_merge(
    base: dict[str, Any],
    override: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(merged.get(key), dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


_DEFAULT_GPU_OPERATOR_DRIVER_INSTALL_DIR = "/run/nvidia/driver"


def _resolve_gpu_operator_device_plugin(
    config: NvidiaGpuOperatorConfig,
    *,
    dra_enabled: bool,
) -> bool | None:
    if dra_enabled and config.device_plugin_enabled is True:
        raise ValueError(
            "gpuOperator.devicePluginEnabled cannot be true when dra.nvidiaGpu.enabled is true"
        )
    if config.device_plugin_enabled is not None:
        return config.device_plugin_enabled
    if dra_enabled:
        return False
    return None


def _resolve_nvidia_driver_root(
    dra_config: NvidiaGpuDRAConfig,
    gpu_operator: NvidiaGpuOperatorConfig | None,
) -> str:
    if dra_config.nvidia_driver_root is not None:
        return dra_config.nvidia_driver_root
    # Upstream gpu-operator enables driver management by default (installing
    # under /run/nvidia/driver); only switch to "/" when driverEnabled is False.
    driver_enabled = (
        True
        if gpu_operator is None or gpu_operator.driver_enabled is None
        else gpu_operator.driver_enabled
    )
    if driver_enabled:
        return (
            gpu_operator.driver_install_dir
            if gpu_operator is not None and gpu_operator.driver_install_dir is not None
            else _DEFAULT_GPU_OPERATOR_DRIVER_INSTALL_DIR
        )
    return "/"


def _nvidia_gpu_operator_values(
    config: NvidiaGpuOperatorConfig,
    *,
    dra_enabled: bool,
    worker_node_type: str = COMPUTE_NODE_TYPE,
) -> dict[str, object]:
    device_plugin_enabled = _resolve_gpu_operator_device_plugin(
        config,
        dra_enabled=dra_enabled,
    )
    controller_placement = {
        "affinity": controller_node_affinity(),
        "tolerations": controller_tolerations(),
    }
    worker_tolerations = [
        {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
        _slurm_bridge_toleration(),
    ]
    values: dict[str, Any] = {
        "operator": {
            # nodeSelector + tolerations are also inherited by the pre-upgrade CRD Job.
            "nodeSelector": {
                "kubernetes.io/os": "linux",
                **controller_node_selector(),
            },
            **controller_placement,
        },
        "daemonsets": {
            "tolerations": worker_tolerations,
        },
        "node-feature-discovery": {
            "master": controller_placement,
            "gc": controller_placement,
            "worker": {
                "affinity": node_type_affinity(worker_node_type),
                "tolerations": worker_tolerations,
            },
        },
    }
    if config.driver_install_dir is not None:
        values["hostPaths"] = {"driverInstallDir": config.driver_install_dir}
    for key, toggle in (
        ("nfd", config.nfd_enabled),
        ("cdi", config.cdi_enabled),
        ("driver", config.driver_enabled),
        ("toolkit", config.toolkit_enabled),
        ("devicePlugin", device_plugin_enabled),
        ("dcgm", config.dcgm_enabled),
        ("dcgmExporter", config.dcgm_exporter_enabled),
        ("gfd", config.gfd_enabled),
        ("migManager", config.mig_manager_enabled),
    ):
        if toggle is not None:
            values[key] = {"enabled": toggle}
    if config.extra_values:
        values = _deep_merge(values, config.extra_values)
    return values


def _nvidia_dra_values(
    config: NvidiaGpuDRAConfig,
    *,
    gpu_operator: NvidiaGpuOperatorConfig | None = None,
    worker_node_type: str = COMPUTE_NODE_TYPE,
) -> dict[str, object]:
    match_expressions: list[dict[str, object]] = [
        {
            "key": NODE_TYPE_LABEL,
            "operator": "In",
            "values": [worker_node_type],
        }
    ]
    nfd_enabled = (
        True
        if gpu_operator is None or gpu_operator.nfd_enabled is None
        else gpu_operator.nfd_enabled
    )
    if nfd_enabled:
        match_expressions.append(
            {
                "key": _NVIDIA_NFD_PCI_LABEL,
                "operator": "In",
                "values": ["true"],
            }
        )
    return {
        "gpuResourcesEnabledOverride": True,
        "nvidiaDriverRoot": _resolve_nvidia_driver_root(config, gpu_operator),
        "resources": {
            "gpus": {"enabled": True},
            "computeDomains": {"enabled": config.compute_domains_enabled},
        },
        "controller": {
            **controller_pod_spec(),
        },
        "kubeletPlugin": {
            "affinity": {
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {
                        "nodeSelectorTerms": [
                            {"matchExpressions": match_expressions}
                        ]
                    }
                }
            },
            "tolerations": [
                {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
                _slurm_bridge_toleration(),
            ],
        },
    }


def _amd_dra_values(
    config: AmdGpuDRAConfig,
    *,
    worker_node_type: str = COMPUTE_NODE_TYPE,
) -> dict[str, object]:
    _ = config
    return {
        "kubeletPlugin": {
            "affinity": node_type_affinity(worker_node_type),
            "tolerations": [
                {"key": "amd.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
                _slurm_bridge_toleration(),
            ],
        },
    }


def _dranet_values(
    config: DRANETConfig,
    *,
    worker_node_type: str = COMPUTE_NODE_TYPE,
) -> dict[str, object]:
    return {
        "args": {
            "moveIBInterfaces": config.move_ib_interfaces,
            # Retain allocated devices and attributes in ResourceSlices so
            # slurm-bridge keeps a stable GRES inventory on active nodes.
            "featureGates": "PersistentResourceSliceAttributes=true",
        },
        "affinity": node_type_affinity(worker_node_type),
        "tolerations": [
            {"operator": "Exists", "effect": "NoSchedule"},
            _slurm_bridge_toleration(),
        ],
    }


def _dranet_device_class_specs() -> dict[str, dict[str, object]]:
    return {
        _DRANET_DEVICE_CLASS_ALL: {
            "selectors": [
                {"cel": {"expression": "device.driver == 'dra.net'"}},
            ],
        },
        _DRANET_DEVICE_CLASS_RDMA: {
            "selectors": [
                {
                    "cel": {
                        # Single quotes match slurm-bridge's built-in
                        # dranet-rdma deviceProfile selector verbatim.
                        "expression": (
                            "device.driver == 'dra.net' && "
                            "has(device.attributes['dra.net'].pciAddress) && "
                            "has(device.attributes['dra.net'].rdma) && "
                            "device.attributes['dra.net'].rdma == true"
                        )
                    }
                },
            ],
        },
    }


def _gres_file_ranges(
    count: int,
    *,
    file_prefix: str,
    start_index: int = 0,
    sort_by_name_prefix: str | None = None,
) -> list[str]:
    indices = list(range(start_index, start_index + count))
    if sort_by_name_prefix is not None:
        # Without AutoDetect, Slurm indexes gres.conf File= entries in record
        # order; match slurm-bridge's lexicographic DRA device-name order
        # (e.g. gpu-0, gpu-1, gpu-10, gpu-11, gpu-2...).
        indices.sort(key=lambda idx: f"{sort_by_name_prefix}{idx}")

    ranges: list[str] = []
    start = prev = indices[0]
    for idx in indices[1:]:
        if idx == prev + 1:
            prev = idx
            continue
        ranges.append(
            f"{file_prefix}{start}"
            if start == prev
            else f"{file_prefix}[{start}-{prev}]"
        )
        start = prev = idx
    ranges.append(
        f"{file_prefix}{start}"
        if start == prev
        else f"{file_prefix}[{start}-{prev}]"
    )
    return ranges


def _slurm_dra_gres_config(
    dra: DRADeploymentConfig | None,
) -> tuple[list[str], str | None, str | None]:
    if dra is None:
        return [], None, None

    gres_types: list[str] = []
    gres_conf_lines: list[str] = []
    nodeset_gres_entries: list[str] = []

    if dra.nvidia_gpu.enabled or dra.amd_gpu.enabled:
        gres_types.append("gpu")
    if dra.nvidia_gpu.enabled and dra.nvidia_gpu.slurm_gres_count is not None:
        for file_range in _gres_file_ranges(
            dra.nvidia_gpu.slurm_gres_count,
            file_prefix="/dev/nvidia",
            sort_by_name_prefix="gpu-",
        ):
            gres_conf_lines.append(
                f"Name=gpu Type=gpu.nvidia.com File={file_range}"
            )
        nodeset_gres_entries.append(
            f"gpu:gpu.nvidia.com:{dra.nvidia_gpu.slurm_gres_count}"
        )
    if dra.amd_gpu.enabled and dra.amd_gpu.slurm_gres_count is not None:
        for file_range in _gres_file_ranges(
            dra.amd_gpu.slurm_gres_count,
            file_prefix="/dev/dri/renderD",
            start_index=_AMD_DRM_RENDER_START,
        ):
            gres_conf_lines.append(
                f"Name=gpu Type=gpu.amd.com File={file_range}"
            )
        nodeset_gres_entries.append(
            f"gpu:gpu.amd.com:{dra.amd_gpu.slurm_gres_count}"
        )

    if dra.dranet.enabled:
        gres_types.append("nic")
        if dra.dranet.slurm_gres_count is not None:
            for file_range in _gres_file_ranges(
                dra.dranet.slurm_gres_count,
                file_prefix="/dev/infiniband/uverbs",
            ):
                gres_conf_lines.append(
                    f"Name=nic Type=dranet-rdma File={file_range}"
                )
            nodeset_gres_entries.append(
                f"nic:dranet-rdma:{dra.dranet.slurm_gres_count}"
            )

    gres_conf = "\n".join(gres_conf_lines) + "\n" if gres_conf_lines else None
    nodeset_gres = ",".join(nodeset_gres_entries) if nodeset_gres_entries else None
    return gres_types, gres_conf, nodeset_gres


def _nvsentinel_values(config: NVSentinelConfig) -> dict[str, object]:
    values: dict[str, Any] = {
        "global": {
            "systemNodeSelector": controller_node_selector(),
            "systemNodeTolerations": controller_tolerations(),
        },
    }
    if config.extra_values:
        values = _deep_merge(values, config.extra_values)
    return values


def _resolve_aznhc_image(
    config: AZNHCConfig,
    dra: DRADeploymentConfig,
) -> str:
    if config.image is not None:
        return config.image
    if dra.amd_gpu.enabled and not dra.nvidia_gpu.enabled:
        return _AZNHC_ROCM_IMAGE
    return _AZNHC_NV_IMAGE


def _resolve_aznhc_runtime_class(
    config: AZNHCConfig,
    *,
    dra: DRADeploymentConfig,
    gpu_operator_installed: bool,
) -> str | None:
    if config.runtime_class_name is not None:
        return config.runtime_class_name
    if (gpu_operator_installed or dra.nvidia_gpu.enabled) and not dra.amd_gpu.enabled:
        return "nvidia"
    return None


def _resolve_node_health_settings(
    config: NodeHealthCheckConfig,
    dra: DRADeploymentConfig,
) -> tuple[str, int | None, int, bool, tuple[str, ...]]:
    if dra.nvidia_gpu.enabled and not dra.amd_gpu.enabled:
        gpu_vendor = "nvidia"
        default_gpus = dra.nvidia_gpu.slurm_gres_count
    elif dra.amd_gpu.enabled and not dra.nvidia_gpu.enabled:
        gpu_vendor = "amd"
        default_gpus = dra.amd_gpu.slurm_gres_count
    else:
        gpu_vendor = "none"
        default_gpus = None

    expected_gpus = (
        config.expected_gpus if config.expected_gpus is not None else default_gpus
    )
    expected_rdma_nics = (
        config.expected_rdma_nics
        if config.expected_rdma_nics is not None
        else (dra.dranet.slurm_gres_count or 0 if dra.dranet.enabled else 0)
    )
    has_slurm_gres = any(
        (
            dra.nvidia_gpu.enabled and dra.nvidia_gpu.slurm_gres_count is not None,
            dra.amd_gpu.enabled and dra.amd_gpu.slurm_gres_count is not None,
            dra.dranet.enabled and dra.dranet.slurm_gres_count is not None,
        )
    )
    check_slurm_gres = (
        config.check_slurm_gres
        if config.check_slurm_gres is not None
        else has_slurm_gres
    )
    unhealthy_prefixes = (
        config.unhealthy_condition_prefixes
        if config.unhealthy_condition_prefixes is not None
        else (_NVSENTINEL_CONDITION_PREFIXES if config.nvsentinel.enabled else ())
    )
    return (
        gpu_vendor,
        expected_gpus,
        expected_rdma_nics,
        check_slurm_gres,
        unhealthy_prefixes,
    )


def _node_health_args(
    config: NodeHealthCheckConfig,
    dra: DRADeploymentConfig,
) -> list[str]:
    (
        gpu_vendor,
        expected_gpus,
        expected_rdma_nics,
        check_slurm_gres,
        unhealthy_prefixes,
    ) = _resolve_node_health_settings(config, dra)
    args = [
        "/opt/ca4s/node_health.py",
        "--node-name=$(NODE_NAME)",
        f"--condition-type={NODE_HEALTH_CONDITION_TYPE}",
        f"--gpu-vendor={gpu_vendor}",
        f"--expected-rdma-nics={expected_rdma_nics}",
        f"--startup-grace-seconds={config.startup_grace_seconds}",
        f"--interval-seconds={config.interval_seconds}",
    ]
    if expected_gpus is not None:
        args.append(f"--expected-gpus={expected_gpus}")
    if check_slurm_gres:
        args.append("--check-slurm-gres")
    for prefix in unhealthy_prefixes:
        args.append(f"--unhealthy-condition-prefix={prefix}")
    if config.aznhc.enabled:
        args.append(f"--aznhc-result-file={_AZNHC_RESULT_FILE}")
    return args


def _aznhc_init_container(
    config: AZNHCConfig,
    *,
    dra: DRADeploymentConfig,
) -> dict[str, object]:
    image = _resolve_aznhc_image(config, dra)
    wait_amd = (
        "while [ ! -d /sys/class/kfd ] || [ ! -d /sys/module/amdgpu/drivers ]; do "
        "echo 'waiting for amdgpu driver before AZNHC'; sleep 2; done\n"
        if dra.amd_gpu.enabled and not dra.nvidia_gpu.enabled
        else ""
    )
    script = (
        "set -u\n"
        f"{wait_amd}"
        "if [ -f /host/var/log/syslog ]; then ln -sf /host/var/log/syslog /azure-nhc/syslog; "
        "elif [ -f /host/var/log/messages ]; then ln -sf /host/var/log/messages /azure-nhc/syslog; fi\n"
        "mkdir -p /azure-nhc/output\n"
        "bash /azure-nhc/aznhc-entrypoint.sh\n"
        "rc=$?\n"
        "summary=$(grep -E 'ERROR:|not supported' /azure-nhc/output/aznhc.log 2>/dev/null | tail -n 3 | tr '\\n' ' ' | sed 's/\"/\\\\\"/g')\n"
        "if [ -z \"$summary\" ] && [ -f /azure-nhc/output/aznhc.log ]; then "
        "summary=$(tail -n 3 /azure-nhc/output/aznhc.log | tr '\\n' ' ' | sed 's/\"/\\\\\"/g'); fi\n"
        "passed=false\n"
        "if [ \"$rc\" -eq 0 ]; then passed=true; summary=\"AZNHC passed\"; fi\n"
        f"printf '{{\"passed\":%s,\"exit_code\":%d,\"summary\":\"%s\"}}\\n' \"$passed\" \"$rc\" \"$summary\" > {_AZNHC_RESULT_FILE}\n"
        f"cat {_AZNHC_RESULT_FILE}\n"
        "exit 0\n"
    )
    env: list[dict[str, str]] = [
        {"name": "TIMEOUT", "value": str(config.timeout_seconds)},
        {"name": "NHC_ARGS", "value": "-v"},
    ]
    if not dra.amd_gpu.enabled:
        env.extend([
            {"name": "NVIDIA_VISIBLE_DEVICES", "value": "all"},
            {"name": "NVIDIA_DRIVER_CAPABILITIES", "value": "all"},
        ])
    volume_mounts: list[dict[str, object]] = [
        {"name": "aznhc-result", "mountPath": _AZNHC_RESULT_DIR},
        {"name": "dshm", "mountPath": "/dev/shm"},
        {"name": "host-var-log", "mountPath": "/host/var/log", "readOnly": True},
    ]
    if config.conf is not None:
        volume_mounts.append(
            {
                "name": "aznhc-conf",
                "mountPath": "/azure-nhc/conf/aznhc.conf",
                "subPath": "aznhc.conf",
                "readOnly": True,
            }
        )
    return {
        "name": "ca4s-aznhc",
        "image": image,
        "command": ["bash", "-c", script],
        "env": env,
        "securityContext": {
            "privileged": True,
            "capabilities": {
                "add": ["SYS_ADMIN", "SYS_NICE", "IPC_LOCK"],
            },
        },
        "volumeMounts": volume_mounts,
    }


def _node_health_daemonset_spec(
    *,
    config: NodeHealthCheckConfig,
    dra: DRADeploymentConfig,
    script: str,
    gpu_operator_installed: bool = False,
    worker_node_type: str = COMPUTE_NODE_TYPE,
) -> dict[str, object]:
    args = _node_health_args(config, dra)
    checksum_material = (
        script
        + json.dumps(args)
        + (config.aznhc.conf or "")
        + (_resolve_aznhc_image(config.aznhc, dra) if config.aznhc.enabled else "")
    )
    checksum = hashlib.sha256(checksum_material.encode()).hexdigest()
    labels = {"app.kubernetes.io/name": _NODE_HEALTH_NAME}
    volume_mounts: list[dict[str, object]] = [
        {"name": "script", "mountPath": "/opt/ca4s", "readOnly": True},
        {"name": "host-dev", "mountPath": "/host/dev", "readOnly": True},
        {"name": "host-sys", "mountPath": "/host/sys", "readOnly": True},
    ]
    volumes: list[dict[str, object]] = [
        {"name": "script", "configMap": {"name": _NODE_HEALTH_NAME}},
        {"name": "host-dev", "hostPath": {"path": "/dev"}},
        {"name": "host-sys", "hostPath": {"path": "/sys"}},
    ]
    pod_spec: dict[str, Any] = {
        "serviceAccountName": _NODE_HEALTH_NAME,
        "priorityClassName": "system-node-critical",
        "affinity": node_type_affinity(worker_node_type),
        "tolerations": [
            {"operator": "Exists", "effect": "NoSchedule"},
            _slurm_bridge_toleration(),
        ],
    }
    if config.aznhc.enabled:
        runtime_class = _resolve_aznhc_runtime_class(
            config.aznhc,
            dra=dra,
            gpu_operator_installed=gpu_operator_installed,
        )
        pod_spec["hostNetwork"] = True
        pod_spec["dnsPolicy"] = "ClusterFirstWithHostNet"
        if runtime_class is not None:
            pod_spec["runtimeClassName"] = runtime_class
        pod_spec["initContainers"] = [
            _aznhc_init_container(config.aznhc, dra=dra),
        ]
        volume_mounts.append(
            {
                "name": "aznhc-result",
                "mountPath": _AZNHC_RESULT_DIR,
                "readOnly": True,
            }
        )
        volumes.extend([
            {"name": "aznhc-result", "emptyDir": {}},
            {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": "8Gi"}},
            {"name": "host-var-log", "hostPath": {"path": "/var/log"}},
        ])
        if config.aznhc.conf is not None:
            volumes.append(
                {
                    "name": "aznhc-conf",
                    "configMap": {"name": _AZNHC_CONF_CONFIGMAP_NAME},
                }
            )
    pod_spec["containers"] = [
        {
            "name": _NODE_HEALTH_NAME,
            "image": _NODE_HEALTH_IMAGE,
            "command": ["python3"],
            "args": args,
            "env": [
                {
                    "name": "NODE_NAME",
                    "valueFrom": {
                        "fieldRef": {"fieldPath": "spec.nodeName"},
                    },
                }
            ],
            "resources": {
                "requests": {"cpu": "10m", "memory": "32Mi"},
                "limits": {"cpu": "100m", "memory": "128Mi"},
            },
            "volumeMounts": volume_mounts,
        }
    ]
    pod_spec["volumes"] = volumes
    return {
        "selector": {"matchLabels": labels},
        "template": {
            "metadata": {
                "labels": labels,
                "annotations": {"checksum/ca4s-node-health": checksum},
            },
            "spec": pod_spec,
        },
    }


def _slurm_nodeset_values(
    node_set: SlurmNodeSetSpec,
    *,
    gres: str | None = None,
) -> dict[str, object]:
    values: dict[str, object] = {
        "enabled": True,
        "replicas": node_set.replicas,
        "slurmd": {
            "image": {
                "repository": "ghcr.io/slinkyproject/slurmd",
                "tag": "26.05-ubuntu26.04",
            },
            "args": [],
            "resources": {},
            "volumeMounts": [],
        },
        "logfile": {
            "image": {
                "repository": "public.ecr.aws/docker/library/alpine",
                "tag": "3.25.1",
            },
        },
        "partition": {"enabled": True, "configMap": {}},
        "useResourceLimits": True,
        "updateStrategy": {
            "type": "RollingUpdate",
            "rollingUpdate": {"maxUnavailable": "25%"},
        },
        "scaleStrategy": {
            "statefulset": {"pinToNode": True},
        },
        "preferKubernetesNodeName": True,
        "pruneSlurmNodeRecords": "Auto",
        "oversubscribeNode": False,
        "podSpec": {
            "affinity": node_type_affinity(node_set.node_type),
            "tolerations": [_slurm_bridge_toleration()],
        },
    }
    if gres:
        values["extraConfMap"] = {"Gres": gres}
    return values


def _slurm_values(
    node_sets: tuple[SlurmNodeSetSpec, ...],
    scaled_node_sets: tuple[KEDANodeSetScalerSpec, ...] = (),
    *,
    dra: DRADeploymentConfig | None = None,
) -> dict[str, object]:
    gres_types, gres_conf, nodeset_gres = _slurm_dra_gres_config(dra)
    config_files: dict[str, str] = {
        "cgroup.conf": "CgroupPlugin=cgroup/v2\nIgnoreSystemd=yes\n",
    }
    if gres_conf is not None:
        config_files["gres.conf"] = gres_conf

    controller_extra_conf: dict[str, object] = {
        "ReturnToService": "2",
        "MCSPlugin": "mcs/label",
        "MCSParameters": ["ondemand", "ondemandselect"],
    }
    if gres_types:
        controller_extra_conf["GresTypes"] = gres_types

    values = {
        "configFiles": config_files,
        "controller": {
            "extraConfMap": controller_extra_conf,
            "logfile": {
                "image": {
                    "repository": "public.ecr.aws/docker/library/alpine",
                    "tag": "3.25.1",
                },
            },
            "metrics": {
                "enabled": True,
                "serviceMonitor": {"enabled": True},
            },
            "podSpec": controller_pod_spec(),
        },
        "loginsets": {
            "slinky": {
                "enabled": True,
                "initconf": {
                    "image": {
                        "repository": "public.ecr.aws/docker/library/alpine",
                        "tag": "3.25.1",
                    },
                },
                "sssdConf": """[sssd]
config_file_version = 2
services = nss,pam
domains = LOCAL

[nss]
filter_groups = root,slurm
filter_users = root,slurm

[pam]

[domain/LOCAL]
id_provider = files
auth_provider = none
""",
                "podSpec": controller_pod_spec(),
            },
        },
        "nodesets": {
            "slinky": {"enabled": False},
            **{
                node_set.name: _slurm_nodeset_values(node_set, gres=nodeset_gres)
                for node_set in node_sets
            },
        },
        "restapi": {"podSpec": controller_pod_spec()},
    }
    if scaled_node_sets:
        script = Path(__file__).with_name("slurm_capacity.py").read_text()
        limits = json.dumps({
            scaler.node_set_name: scaler.max_replicas for scaler in scaled_node_sets
        }, sort_keys=True)
        name = _SLURM_CAPACITY_NAME
        label = {"ca4s.azure.com/slurm-capacity": "enabled"}
        values["controller"]["metadata"] = {
            "labels": label,
            "annotations": {
                "checksum/ca4s-slurm-capacity": hashlib.sha256(
                    (script + limits).encode()
                ).hexdigest(),
            },
        }
        values["controller"]["podSpec"].update({
            "containers": [{
                "name": name,
                "image": _SLURM_CAPACITY_IMAGE,
                "command": ["python3", "/opt/ca4s/slurm_capacity.py", "--limits", limits],
                "ports": [{"name": "capacity", "containerPort": _SLURM_CAPACITY_PORT}],
                "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}},
                "volumeMounts": [
                    {"name": name, "mountPath": "/opt/ca4s", "readOnly": True},
                    {"name": "slurm-etc", "mountPath": "/etc/slurm", "readOnly": True},
                    {"name": "slurm-authsocket", "mountPath": "/run/slurmctld", "readOnly": True},
                ],
                "readinessProbe": {
                    "httpGet": {"path": "/healthz", "port": "capacity"},
                },
                "livenessProbe": {
                    "tcpSocket": {"port": "capacity"},
                    "timeoutSeconds": 5,
                    "periodSeconds": 30,
                },
            }],
            "volumes": [{"name": name, "configMap": {"name": name}}],
        })
        values["extraObjects"] = [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": name, "annotations": pulumi_patch_force()},
                "data": {"slurm_capacity.py": script},
            },
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": name, "labels": label},
                "spec": {
                    "selector": label,
                    "ports": [{"name": "capacity", "port": _SLURM_CAPACITY_PORT}],
                },
            },
            {
                "apiVersion": "monitoring.coreos.com/v1",
                "kind": "ServiceMonitor",
                "metadata": {"name": name},
                "spec": {
                    "selector": {"matchLabels": label},
                    "endpoints": [{
                        "port": "capacity",
                        "interval": "30s",
                        "scrapeTimeout": "25s",
                    }],
                },
            },
        ]
    return values


class KEDANodeSetScaler(pulumi.ComponentResource):
    """Translate occupied workers plus eligible queued capacity into replicas."""

    status: pulumi.Output[Any]
    outputs: pulumi.Output[KEDAOutputs]

    def __init__(
        self,
        name: str,
        *,
        instance: str,
        prometheus_release_name: pulumi.Input[str],
        slurm_release_name: pulumi.Input[str],
        scaled_node_sets: tuple[KEDANodeSetScalerSpec, ...],
        provider: k8s.Provider,
        depends_on: list[pulumi.Input[pulumi.Resource]] | None = None,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            "ca4s:workload:KEDANodeSetScaler",
            name,
            props={},
            opts=opts,
        )

        if not scaled_node_sets:
            raise ValueError("KEDANodeSetScaler requires at least one scaled NodeSet")

        namespace_name = _keda_namespace(instance)
        release_name = _keda_release_name(instance)
        prometheus_server_address = pulumi.Output.from_input(
            prometheus_release_name
        ).apply(_prometheus_server_address)

        def child_options(
            *,
            depends_on: list[pulumi.Input[pulumi.Resource]] | None = None,
            delete_before_replace: bool | None = None,
        ) -> pulumi.ResourceOptions:
            return pulumi.ResourceOptions(
                parent=self,
                provider=provider,
                depends_on=depends_on,
                delete_before_replace=delete_before_replace,
            )

        namespace = k8s.core.v1.Namespace(
            "namespace",
            metadata={"name": namespace_name},
            opts=child_options(depends_on=depends_on),
        )
        release = k8s.helm.v3.Release(
            "release",
            chart=_KEDA_CHART_NAME,
            name=release_name,
            version=_KEDA_CHART_VERSION,
            repository_opts={"repo": _KEDA_CHART_REPO},
            namespace=namespace_name,
            cleanup_on_fail=True,
            atomic=True,
            wait_for_jobs=True,
            timeout=600,
            values=_keda_values(),
            opts=child_options(
                depends_on=[namespace],
                delete_before_replace=True,
            ),
        )

        scaled_object_names: list[str] = []
        for scaled_node_set in scaled_node_sets:
            scaled_object_name = _keda_scaled_object_name(instance, scaled_node_set.node_set_name)
            scaled_object_names.append(scaled_object_name)
            node_set_name = pulumi.Output.from_input(slurm_release_name).apply(
                lambda resolved_release_name, worker_name=scaled_node_set.node_set_name: _slurm_nodeset_name(
                    resolved_release_name,
                    worker_name,
                )
            )
            k8s.apiextensions.CustomResource(
                f"{scaled_node_set.node_set_name}-scaled-object",
                api_version=_KEDA_SCALED_OBJECT_API_VERSION,
                kind="ScaledObject",
                metadata={
                    "name": scaled_object_name,
                    "namespace": _SLURM_NAMESPACE,
                },
                spec=_keda_scaled_object_spec(
                    node_set_name=node_set_name,
                    partition_name=scaled_node_set.node_set_name,
                    min_replicas=scaled_node_set.min_replicas,
                    max_replicas=scaled_node_set.max_replicas,
                    prometheus_server_address=prometheus_server_address,
                ),
                opts=child_options(depends_on=[release, *(depends_on or [])]),
            )

        self.status = release.status
        outputs = {
            "chart_version": pulumi.Output.from_input(_KEDA_CHART_VERSION),
            "namespace": pulumi.Output.from_input(namespace_name),
            "release_name": pulumi.Output.from_input(release_name),
            "scaled_object_names": pulumi.Output.from_input(scaled_object_names),
            "status": self.status,
        }
        self.outputs = pulumi.Output.all(**outputs).apply(KEDAOutputs.model_validate)
        self.register_outputs(outputs)


class WorkloadClusterDeployments(pulumi.ComponentResource):
    """Kubernetes deployments installed after a workload cluster exists."""

    keda: pulumi.Output[KEDAOutputs] | None
    prometheus_namespace: pulumi.Output[str]
    prometheus_status: pulumi.Output[Any]
    slurm_bridge_chart_version: pulumi.Output[str]
    slurm_operator_status: pulumi.Output[Any]
    slurm_status: pulumi.Output[Any]
    slurm_bridge_status: pulumi.Output[Any]
    jobset: pulumi.Output[JobSetOutputs] | None
    gpu_operator: pulumi.Output[NvidiaGpuOperatorOutputs] | None
    dra: pulumi.Output[DRAOutputs] | None
    health_check: pulumi.Output[NodeHealthCheckOutputs] | None
    workload_cluster_ready: pulumi.Output[bool]

    def __init__(
        self,
        name: str,
        *,
        instance: str,
        slurm_node_sets: tuple[SlurmNodeSetSpec, ...],
        keda_scaled_node_sets: tuple[KEDANodeSetScalerSpec, ...] = (),
        slinky: SlinkyDeploymentConfig | None = None,
        jobset: JobSetDeploymentConfig | None = None,
        gpu_operator: NvidiaGpuOperatorConfig | None = None,
        dra: DRADeploymentConfig | None = None,
        health_check: NodeHealthCheckConfig | None = None,
        workload_provider: k8s.Provider,
        pin_coredns_to_controller: bool = False,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            "ca4s:workload:WorkloadClusterDeployments",
            name,
            props={},
            opts=opts,
        )
        slinky = slinky or SlinkyDeploymentConfig()
        jobset_config = jobset or JobSetDeploymentConfig()
        gpu_operator_config = gpu_operator or NvidiaGpuOperatorConfig()
        dra_config = dra or DRADeploymentConfig()
        health_check_config = health_check or NodeHealthCheckConfig()
        install_gpu_operator = (
            gpu_operator_config.enabled or dra_config.nvidia_gpu.enabled
        )
        if install_gpu_operator:
            _resolve_gpu_operator_device_plugin(
                gpu_operator_config,
                dra_enabled=dra_config.nvidia_gpu.enabled,
            )
        def child_options(
            *,
            provider: pulumi.ProviderResource | None = None,
            depends_on: list[pulumi.Input[pulumi.Resource]] | None = None,
            retain_on_delete: bool | None = None,
        ) -> pulumi.ResourceOptions:
            return pulumi.ResourceOptions(
                parent=self,
                provider=provider,
                depends_on=depends_on,
                retain_on_delete=retain_on_delete,
            )

        if pin_coredns_to_controller:
            k8s.apps.v1.DeploymentPatch(
                "coredns-controller-placement",
                metadata={
                    "name": "coredns",
                    "namespace": "kube-system",
                    "annotations": pulumi_patch_force(),
                },
                spec=_coredns_controller_placement_spec(),
                opts=child_options(provider=workload_provider),
            )

        cert_manager_namespace = k8s.core.v1.Namespace(
            "workload-cert-manager-namespace",
            metadata={"name": _CERT_MANAGER_NAMESPACE},
            opts=child_options(
                provider=workload_provider,
                retain_on_delete=True,
            ),
        )
        cert_manager = k8s.helm.v3.Release(
            "workload-cert-manager",
            chart=_CERT_MANAGER_CHART_NAME,
            version=_CERT_MANAGER_CHART_VERSION,
            repository_opts={"repo": _CERT_MANAGER_CHART_REPO},
            namespace=_CERT_MANAGER_NAMESPACE,
            cleanup_on_fail=True,
            atomic=True,
            wait_for_jobs=True,
            timeout=600,
            values=_cert_manager_values(),
            opts=child_options(
                provider=workload_provider,
                depends_on=[cert_manager_namespace],
                retain_on_delete=True,
            ),
        )

        prometheus_namespace = k8s.core.v1.Namespace(
            "prometheus-namespace",
            metadata={
                "name": _PROMETHEUS_NAMESPACE,
                "labels": POD_SECURITY_PRIVILEGED_LABELS,
            },
            opts=child_options(
                provider=workload_provider,
                retain_on_delete=True,
            ),
        )
        prometheus = k8s.helm.v3.Release(
            "prometheus",
            chart=_PROMETHEUS_CHART_NAME,
            version=_PROMETHEUS_CHART_VERSION,
            repository_opts={"repo": _PROMETHEUS_CHART_REPO},
            namespace=_PROMETHEUS_NAMESPACE,
            cleanup_on_fail=True,
            atomic=True,
            wait_for_jobs=True,
            timeout=900,
            values=_prometheus_values(),
            opts=child_options(
                provider=workload_provider,
                depends_on=[prometheus_namespace],
                retain_on_delete=True,
            ),
        )

        slinky_namespace = k8s.core.v1.Namespace(
            "slinky-operator-namespace",
            metadata={
                "name": _SLINKY_OPERATOR_NAMESPACE,
                "labels": POD_SECURITY_PRIVILEGED_LABELS,
            },
            opts=child_options(
                provider=workload_provider,
                depends_on=[prometheus],
                retain_on_delete=True,
            ),
        )
        slurm_namespace = k8s.core.v1.Namespace(
            "slurm-namespace",
            metadata={
                "name": _SLURM_NAMESPACE,
                "labels": POD_SECURITY_PRIVILEGED_LABELS,
            },
            opts=child_options(
                provider=workload_provider,
                depends_on=[prometheus],
                retain_on_delete=True,
            ),
        )
        slurm_bridge_namespace = k8s.core.v1.Namespace(
            "slurm-bridge-namespace",
            metadata={"name": _SLURM_BRIDGE_NAMESPACE},
            opts=child_options(
                provider=workload_provider,
                retain_on_delete=True,
            ),
        )
        # TODO: Unify on Helm v4 once Pulumi ships a production Release resource
        # with plain-HTTP OCI support, atomic cleanup, job waits, timeouts, and
        # release status. The current v4 Chart only renders and manages manifests.
        if slinky.chart_plain_http:
            slurm_operator_crds = k8s.helm.v4.Chart(
                "slurm-operator-crds",
                chart=slinky.chart("slurm-operator-crds"),
                name="slurm-operator-crds",
                version=slinky.operator_crds_chart_version,
                namespace=_SLINKY_OPERATOR_NAMESPACE,
                plain_http=True,
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[slinky_namespace, prometheus],
                    retain_on_delete=True,
                ),
            )
            slurm_operator = k8s.helm.v4.Chart(
                "slurm-operator",
                chart=slinky.chart("slurm-operator"),
                name="slurm-operator",
                version=slinky.operator_chart_version,
                namespace=_SLINKY_OPERATOR_NAMESPACE,
                plain_http=True,
                values=_slurm_operator_values(slinky),
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[slinky_namespace, cert_manager, slurm_operator_crds],
                    retain_on_delete=True,
                ),
            )
            slurm_release_name: pulumi.Input[str] = "slurm"
            slurm_release = k8s.helm.v4.Chart(
                "slurm",
                chart=slinky.chart("slurm"),
                name=slurm_release_name,
                version=slinky.slurm_chart_version,
                namespace=_SLURM_NAMESPACE,
                plain_http=True,
                values=_slurm_values(
                    slurm_node_sets,
                    keda_scaled_node_sets,
                    dra=dra_config,
                ),
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[slurm_namespace, slurm_operator],
                    retain_on_delete=True,
                ),
            )
            slurm_operator_status = slurm_operator.resources.apply(
                lambda _: {
                    "chart": "slurm-operator",
                    "name": "slurm-operator",
                    "namespace": _SLINKY_OPERATOR_NAMESPACE,
                    "status": "deployed",
                    "version": slinky.operator_chart_version,
                }
            )
            slurm_status = slurm_release.resources.apply(
                lambda _: {
                    "chart": "slurm",
                    "name": "slurm",
                    "namespace": _SLURM_NAMESPACE,
                    "status": "deployed",
                    "version": slinky.slurm_chart_version,
                }
            )
            slurm_ready = slurm_release.resources
        else:
            slurm_operator_crds = k8s.helm.v3.Release(
                "slurm-operator-crds",
                chart=slinky.chart("slurm-operator-crds"),
                version=slinky.operator_crds_chart_version,
                namespace=_SLINKY_OPERATOR_NAMESPACE,
                cleanup_on_fail=True,
                atomic=True,
                wait_for_jobs=True,
                timeout=600,
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[slinky_namespace, prometheus],
                    retain_on_delete=True,
                ),
            )
            slurm_operator = k8s.helm.v3.Release(
                "slurm-operator",
                chart=slinky.chart("slurm-operator"),
                version=slinky.operator_chart_version,
                namespace=_SLINKY_OPERATOR_NAMESPACE,
                cleanup_on_fail=True,
                atomic=True,
                wait_for_jobs=True,
                timeout=600,
                values=_slurm_operator_values(slinky),
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[slinky_namespace, cert_manager, slurm_operator_crds],
                    retain_on_delete=True,
                ),
            )
            slurm_release = k8s.helm.v3.Release(
                "slurm",
                chart=slinky.chart("slurm"),
                version=slinky.slurm_chart_version,
                namespace=_SLURM_NAMESPACE,
                cleanup_on_fail=True,
                atomic=True,
                wait_for_jobs=True,
                timeout=900,
                values=_slurm_values(
                    slurm_node_sets,
                    keda_scaled_node_sets,
                    dra=dra_config,
                ),
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[slurm_namespace, slurm_operator],
                    retain_on_delete=True,
                ),
            )
            slurm_release_name = slurm_release.status.name
            slurm_operator_status = slurm_operator.status
            slurm_status = slurm_release.status
            slurm_ready = slurm_release.status

        slurm_bridge_token = k8s.apiextensions.CustomResource(
            "slurm-bridge-token",
            api_version=_SLURM_BRIDGE_TOKEN_API_VERSION,
            kind="Token",
            metadata={
                "name": _SLURM_BRIDGE_TOKEN_NAME,
                "namespace": _SLURM_NAMESPACE,
                "annotations": pulumi_wait_for("jsonpath={.status.issuedAt}"),
            },
            spec=_slurm_bridge_token_spec(),
            opts=child_options(
                provider=workload_provider,
                depends_on=[slurm_release, slurm_operator],
                retain_on_delete=True,
            ),
        )
        slurm_bridge = k8s.helm.v3.Release(
            "slurm-bridge",
            chart=_SLURM_BRIDGE_CHART,
            name="slurm-bridge",
            version=_SLURM_BRIDGE_CHART_VERSION,
            namespace=_SLURM_NAMESPACE,
            cleanup_on_fail=True,
            atomic=True,
            wait_for_jobs=True,
            timeout=600,
            values=_slurm_bridge_values(dra_config),
            opts=child_options(
                provider=workload_provider,
                depends_on=[
                    slurm_bridge_namespace,
                    slurm_bridge_token,
                    slurm_release,
                    cert_manager,
                ],
                retain_on_delete=True,
            ),
        )
        keda: KEDANodeSetScaler | None = None
        if keda_scaled_node_sets:
            keda = KEDANodeSetScaler(
                "keda-nodeset-scaler",
                instance=instance,
                prometheus_release_name=prometheus.status.name,
                slurm_release_name=slurm_release_name,
                scaled_node_sets=keda_scaled_node_sets,
                provider=workload_provider,
                depends_on=[prometheus, slurm_release],
                opts=child_options(provider=workload_provider),
            )

        jobset_outputs: pulumi.Output[JobSetOutputs] | None = None
        jobset_ready: list[pulumi.Input[Any]] = []
        if jobset_config.enabled:
            jobset_namespace = k8s.core.v1.Namespace(
                "jobset-namespace",
                metadata={"name": _JOBSET_NAMESPACE},
                opts=child_options(
                    provider=workload_provider,
                    retain_on_delete=True,
                ),
            )
            jobset_release = k8s.helm.v3.Release(
                "jobset",
                name="jobset",
                chart=_JOBSET_CHART,
                version=jobset_config.chart_version,
                namespace=_JOBSET_NAMESPACE,
                cleanup_on_fail=True,
                atomic=True,
                wait_for_jobs=True,
                timeout=600,
                values=_jobset_values(),
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[jobset_namespace],
                    retain_on_delete=True,
                ),
            )
            jobset_ready.append(jobset_release.status)
            jobset_outputs = jobset_release.status.apply(
                lambda status: JobSetOutputs(
                    chart_version=jobset_config.chart_version,
                    namespace=_JOBSET_NAMESPACE,
                    status=status,
                )
            )

        gpu_operator_outputs: pulumi.Output[NvidiaGpuOperatorOutputs] | None = None
        gpu_operator_release: k8s.helm.v3.Release | None = None
        gpu_operator_ready: list[pulumi.Input[Any]] = []
        if install_gpu_operator:
            gpu_operator_device_plugin = _resolve_gpu_operator_device_plugin(
                gpu_operator_config,
                dra_enabled=dra_config.nvidia_gpu.enabled,
            )
            gpu_operator_namespace = k8s.core.v1.Namespace(
                "gpu-operator-namespace",
                metadata={
                    "name": _NVIDIA_GPU_OPERATOR_NAMESPACE,
                    "labels": POD_SECURITY_PRIVILEGED_LABELS,
                },
                opts=child_options(
                    provider=workload_provider,
                    retain_on_delete=True,
                ),
            )
            gpu_operator_release = k8s.helm.v3.Release(
                "gpu-operator",
                name="gpu-operator",
                chart=_NVIDIA_GPU_OPERATOR_CHART_NAME,
                repository_opts={"repo": _NVIDIA_GPU_OPERATOR_CHART_REPO},
                version=gpu_operator_config.chart_version,
                namespace=_NVIDIA_GPU_OPERATOR_NAMESPACE,
                cleanup_on_fail=True,
                atomic=True,
                wait_for_jobs=True,
                timeout=900,
                values=_nvidia_gpu_operator_values(
                    gpu_operator_config,
                    dra_enabled=dra_config.nvidia_gpu.enabled,
                ),
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[gpu_operator_namespace, prometheus],
                    retain_on_delete=True,
                ),
            )
            gpu_operator_ready.append(gpu_operator_release.status)
            gpu_operator_outputs = gpu_operator_release.status.apply(
                lambda status: NvidiaGpuOperatorOutputs(
                    chart_version=gpu_operator_config.chart_version,
                    namespace=_NVIDIA_GPU_OPERATOR_NAMESPACE,
                    driver_enabled=gpu_operator_config.driver_enabled,
                    toolkit_enabled=gpu_operator_config.toolkit_enabled,
                    device_plugin_enabled=gpu_operator_device_plugin,
                    status=status,
                )
            )

        nvidia_dra_outputs: pulumi.Output[NvidiaGpuDRAOutputs] | None = None
        amd_dra_outputs: pulumi.Output[AmdGpuDRAOutputs] | None = None
        dranet_outputs: pulumi.Output[DRANETOutputs] | None = None
        dra_ready: list[pulumi.Input[Any]] = []
        if dra_config.nvidia_gpu.enabled:
            nvidia_driver_root = _resolve_nvidia_driver_root(
                dra_config.nvidia_gpu,
                gpu_operator_config,
            )
            nvidia_dra_namespace = k8s.core.v1.Namespace(
                "nvidia-dra-namespace",
                metadata={
                    "name": _NVIDIA_DRA_NAMESPACE,
                    "labels": POD_SECURITY_PRIVILEGED_LABELS,
                },
                opts=child_options(
                    provider=workload_provider,
                    retain_on_delete=True,
                ),
            )
            nvidia_dra_deps: list[pulumi.Input[pulumi.Resource]] = [
                nvidia_dra_namespace
            ]
            if gpu_operator_release is not None:
                nvidia_dra_deps.append(gpu_operator_release)
            nvidia_dra_release = k8s.helm.v3.Release(
                "dra-driver-nvidia-gpu",
                name="dra-driver-nvidia-gpu",
                chart=_NVIDIA_DRA_CHART,
                version=dra_config.nvidia_gpu.chart_version,
                namespace=_NVIDIA_DRA_NAMESPACE,
                cleanup_on_fail=True,
                atomic=True,
                wait_for_jobs=True,
                timeout=600,
                values=_nvidia_dra_values(
                    dra_config.nvidia_gpu,
                    gpu_operator=gpu_operator_config,
                ),
                opts=child_options(
                    provider=workload_provider,
                    depends_on=nvidia_dra_deps,
                    retain_on_delete=True,
                ),
            )
            dra_ready.append(nvidia_dra_release.status)
            nvidia_dra_outputs = nvidia_dra_release.status.apply(
                lambda status: NvidiaGpuDRAOutputs(
                    chart_version=dra_config.nvidia_gpu.chart_version,
                    namespace=_NVIDIA_DRA_NAMESPACE,
                    compute_domains_enabled=dra_config.nvidia_gpu.compute_domains_enabled,
                    nvidia_driver_root=nvidia_driver_root,
                    status=status,
                )
            )

        if dra_config.amd_gpu.enabled:
            amd_dra_namespace = k8s.core.v1.Namespace(
                "amd-dra-namespace",
                metadata={
                    "name": _AMD_DRA_NAMESPACE,
                    "labels": POD_SECURITY_PRIVILEGED_LABELS,
                },
                opts=child_options(
                    provider=workload_provider,
                    retain_on_delete=True,
                ),
            )
            amd_dra_release = k8s.helm.v3.Release(
                "k8s-gpu-dra-driver",
                name="k8s-gpu-dra-driver",
                chart=_AMD_DRA_CHART_NAME,
                repository_opts={"repo": _AMD_DRA_CHART_REPO},
                version=dra_config.amd_gpu.chart_version,
                namespace=_AMD_DRA_NAMESPACE,
                cleanup_on_fail=True,
                atomic=True,
                wait_for_jobs=True,
                timeout=600,
                values=_amd_dra_values(dra_config.amd_gpu),
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[amd_dra_namespace],
                    retain_on_delete=True,
                ),
            )
            dra_ready.append(amd_dra_release.status)
            amd_dra_outputs = amd_dra_release.status.apply(
                lambda status: AmdGpuDRAOutputs(
                    chart_version=dra_config.amd_gpu.chart_version,
                    namespace=_AMD_DRA_NAMESPACE,
                    status=status,
                )
            )

        if dra_config.dranet.enabled:
            dranet_release = k8s.helm.v3.Release(
                "dranet",
                name="dranet",
                chart=_DRANET_CHART,
                version=dra_config.dranet.chart_version,
                namespace=_DRANET_NAMESPACE,
                cleanup_on_fail=True,
                atomic=True,
                wait_for_jobs=True,
                timeout=600,
                values=_dranet_values(dra_config.dranet),
                opts=child_options(
                    provider=workload_provider,
                    retain_on_delete=True,
                ),
            )
            device_class_specs = _dranet_device_class_specs()
            dranet_device_classes = [
                k8s.apiextensions.CustomResource(
                    f"dranet-device-class-{class_name.replace('.', '-')}",
                    api_version=_DRA_API_VERSION,
                    kind="DeviceClass",
                    metadata={"name": class_name},
                    spec=spec,
                    opts=child_options(
                        provider=workload_provider,
                        depends_on=[dranet_release],
                        retain_on_delete=True,
                    ),
                )
                for class_name, spec in device_class_specs.items()
            ]
            dra_ready.extend([dranet_release.status, *(dc.id for dc in dranet_device_classes)])
            dranet_outputs = dranet_release.status.apply(
                lambda status, names=list(device_class_specs): DRANETOutputs(
                    chart_version=dra_config.dranet.chart_version,
                    namespace=_DRANET_NAMESPACE,
                    device_classes=names,
                    status=status,
                )
            )

        dra_outputs: pulumi.Output[DRAOutputs] | None = None
        if (
            nvidia_dra_outputs is not None
            or amd_dra_outputs is not None
            or dranet_outputs is not None
        ):
            dra_outputs = pulumi.Output.all(
                nvidia_gpu=(
                    nvidia_dra_outputs.apply(lambda value: value.model_dump())
                    if nvidia_dra_outputs is not None
                    else None
                ),
                amd_gpu=(
                    amd_dra_outputs.apply(lambda value: value.model_dump())
                    if amd_dra_outputs is not None
                    else None
                ),
                dranet=(
                    dranet_outputs.apply(lambda value: value.model_dump())
                    if dranet_outputs is not None
                    else None
                ),
            ).apply(DRAOutputs.model_validate)

        health_check_outputs: pulumi.Output[NodeHealthCheckOutputs] | None = None
        health_check_ready: list[pulumi.Input[Any]] = []
        install_health_check = (
            health_check_config.enabled
            or health_check_config.nvsentinel.enabled
            or health_check_config.aznhc.enabled
        )
        nvsentinel_outputs: pulumi.Output[NVSentinelOutputs] | None = None
        if health_check_config.nvsentinel.enabled:
            nvsentinel_namespace = k8s.core.v1.Namespace(
                "nvsentinel-namespace",
                metadata={
                    "name": _NVSENTINEL_NAMESPACE,
                    "labels": POD_SECURITY_PRIVILEGED_LABELS,
                },
                opts=child_options(
                    provider=workload_provider,
                    retain_on_delete=True,
                ),
            )
            nvsentinel_deps: list[pulumi.Input[pulumi.Resource]] = [
                nvsentinel_namespace,
                prometheus,
            ]
            if gpu_operator_release is not None:
                nvsentinel_deps.append(gpu_operator_release)
            nvsentinel_release = k8s.helm.v3.Release(
                "nvsentinel",
                name="nvsentinel",
                chart=_NVSENTINEL_CHART,
                version=health_check_config.nvsentinel.chart_version,
                namespace=_NVSENTINEL_NAMESPACE,
                cleanup_on_fail=True,
                atomic=True,
                wait_for_jobs=True,
                timeout=600,
                values=_nvsentinel_values(health_check_config.nvsentinel),
                opts=child_options(
                    provider=workload_provider,
                    depends_on=nvsentinel_deps,
                    retain_on_delete=True,
                ),
            )
            health_check_ready.append(nvsentinel_release.status)
            nvsentinel_outputs = nvsentinel_release.status.apply(
                lambda status: NVSentinelOutputs(
                    chart_version=health_check_config.nvsentinel.chart_version,
                    namespace=_NVSENTINEL_NAMESPACE,
                    status=status,
                )
            )

        if install_health_check:
            script = Path(__file__).with_name("node_health.py").read_text()
            (
                gpu_vendor,
                expected_gpus,
                expected_rdma_nics,
                check_slurm_gres,
                unhealthy_prefixes,
            ) = _resolve_node_health_settings(health_check_config, dra_config)
            health_namespace = k8s.core.v1.Namespace(
                "node-health-namespace",
                metadata={
                    "name": _NODE_HEALTH_NAMESPACE,
                    "labels": POD_SECURITY_PRIVILEGED_LABELS,
                },
                opts=child_options(
                    provider=workload_provider,
                    retain_on_delete=True,
                ),
            )
            health_sa = k8s.core.v1.ServiceAccount(
                "node-health-service-account",
                metadata={
                    "name": _NODE_HEALTH_NAME,
                    "namespace": _NODE_HEALTH_NAMESPACE,
                },
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[health_namespace],
                    retain_on_delete=True,
                ),
            )
            health_role = k8s.rbac.v1.ClusterRole(
                "node-health-cluster-role",
                metadata={"name": _NODE_HEALTH_NAME},
                rules=[
                    {
                        "apiGroups": [""],
                        "resources": ["nodes"],
                        "verbs": ["get"],
                    },
                    {
                        "apiGroups": [""],
                        "resources": ["nodes/status"],
                        "verbs": ["patch"],
                    },
                ],
                opts=child_options(
                    provider=workload_provider,
                    retain_on_delete=True,
                ),
            )
            health_binding = k8s.rbac.v1.ClusterRoleBinding(
                "node-health-cluster-role-binding",
                metadata={"name": _NODE_HEALTH_NAME},
                role_ref={
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "ClusterRole",
                    "name": _NODE_HEALTH_NAME,
                },
                subjects=[
                    {
                        "kind": "ServiceAccount",
                        "name": _NODE_HEALTH_NAME,
                        "namespace": _NODE_HEALTH_NAMESPACE,
                    }
                ],
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[health_sa, health_role],
                    retain_on_delete=True,
                ),
            )
            health_configmap = k8s.core.v1.ConfigMap(
                "node-health-script",
                metadata={
                    "name": _NODE_HEALTH_NAME,
                    "namespace": _NODE_HEALTH_NAMESPACE,
                    "annotations": pulumi_patch_force(),
                },
                data={"node_health.py": script},
                opts=child_options(
                    provider=workload_provider,
                    depends_on=[health_namespace],
                    retain_on_delete=True,
                ),
            )
            daemonset_deps: list[pulumi.Input[pulumi.Resource]] = [
                health_binding,
                health_configmap,
            ]
            if health_check_config.aznhc.enabled:
                if gpu_operator_release is not None:
                    daemonset_deps.append(gpu_operator_release)
                if health_check_config.aznhc.conf is not None:
                    aznhc_conf_cm = k8s.core.v1.ConfigMap(
                        "node-health-aznhc-conf",
                        metadata={
                            "name": _AZNHC_CONF_CONFIGMAP_NAME,
                            "namespace": _NODE_HEALTH_NAMESPACE,
                            "annotations": pulumi_patch_force(),
                        },
                        data={"aznhc.conf": health_check_config.aznhc.conf},
                        opts=child_options(
                            provider=workload_provider,
                            depends_on=[health_namespace],
                            retain_on_delete=True,
                        ),
                    )
                    daemonset_deps.append(aznhc_conf_cm)
            health_daemonset = k8s.apps.v1.DaemonSet(
                "node-health-daemonset",
                metadata={
                    "name": _NODE_HEALTH_NAME,
                    "namespace": _NODE_HEALTH_NAMESPACE,
                },
                spec=_node_health_daemonset_spec(
                    config=health_check_config,
                    dra=dra_config,
                    script=script,
                    gpu_operator_installed=gpu_operator_release is not None,
                ),
                opts=child_options(
                    provider=workload_provider,
                    depends_on=daemonset_deps,
                    retain_on_delete=True,
                ),
            )
            health_check_ready.append(health_daemonset.id)
            aznhc_output = (
                AZNHCOutputs(
                    image=_resolve_aznhc_image(health_check_config.aznhc, dra_config),
                    timeout_seconds=health_check_config.aznhc.timeout_seconds,
                    custom_conf=health_check_config.aznhc.conf is not None,
                ).model_dump()
                if health_check_config.aznhc.enabled
                else None
            )
            health_check_outputs = pulumi.Output.all(
                ds_id=health_daemonset.id,
                nvsentinel=(
                    nvsentinel_outputs.apply(lambda value: value.model_dump())
                    if nvsentinel_outputs is not None
                    else None
                ),
            ).apply(
                lambda values: NodeHealthCheckOutputs.model_validate(
                    {
                        "namespace": _NODE_HEALTH_NAMESPACE,
                        "daemonset_name": _NODE_HEALTH_NAME,
                        "condition_type": NODE_HEALTH_CONDITION_TYPE,
                        "gpu_vendor": gpu_vendor,
                        "expected_gpus": expected_gpus,
                        "expected_rdma_nics": expected_rdma_nics,
                        "check_slurm_gres": check_slurm_gres,
                        "unhealthy_condition_prefixes": list(unhealthy_prefixes),
                        "nvsentinel": values["nvsentinel"],
                        "aznhc": aznhc_output,
                    }
                )
            )

        self.keda = keda.outputs if keda is not None else None
        self.jobset = jobset_outputs
        self.gpu_operator = gpu_operator_outputs
        self.dra = dra_outputs
        self.health_check = health_check_outputs
        self.prometheus_namespace = pulumi.Output.from_input(_PROMETHEUS_NAMESPACE)
        self.prometheus_status = prometheus.status
        self.slurm_operator_status = slurm_operator_status
        self.slurm_status = slurm_status
        self.slurm_bridge_chart_version = pulumi.Output.from_input(
            _SLURM_BRIDGE_CHART_VERSION
        )
        self.slurm_bridge_status = slurm_bridge.status
        ready_inputs: list[pulumi.Input[Any]] = [
            prometheus.status,
            slurm_operator_status,
            slurm_ready,
            slurm_bridge.status,
            *jobset_ready,
            *gpu_operator_ready,
            *dra_ready,
            *health_check_ready,
        ]
        if keda is not None:
            ready_inputs.append(keda.status)
        self.workload_cluster_ready = pulumi.Output.all(*ready_inputs).apply(lambda _: True)

        self.register_outputs(
            {
                "keda": (
                    self.keda.apply(lambda outputs: outputs.model_dump())
                    if self.keda is not None
                    else None
                ),
                "jobset": (
                    self.jobset.apply(lambda outputs: outputs.model_dump())
                    if self.jobset is not None
                    else None
                ),
                "gpu_operator": (
                    self.gpu_operator.apply(lambda outputs: outputs.model_dump())
                    if self.gpu_operator is not None
                    else None
                ),
                "dra": (
                    self.dra.apply(lambda outputs: outputs.model_dump())
                    if self.dra is not None
                    else None
                ),
                "health_check": (
                    self.health_check.apply(lambda outputs: outputs.model_dump())
                    if self.health_check is not None
                    else None
                ),
                "prometheus_chart_version": _PROMETHEUS_CHART_VERSION,
                "prometheus_namespace": self.prometheus_namespace,
                "prometheus_status": self.prometheus_status,
                "workload_cluster_ready": self.workload_cluster_ready,
                "slurm_operator_chart_version": slinky.operator_chart_version,
                "slurm_operator_status": self.slurm_operator_status,
                "slurm_chart_version": slinky.slurm_chart_version,
                "slurm_status": self.slurm_status,
                "slurm_bridge_chart_version": self.slurm_bridge_chart_version,
                "slurm_bridge_status": self.slurm_bridge_status,
            }
        )