# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Azure BYO workload-cluster class composition."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import UUID

import pulumi
from azure_container_registry import (
    AzureContainerRegistryConfig,
)
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_validator,
)

from lib.config import NonEmptyStr, PulumiConfigModel, StrictPositiveInt
from localenv import discover_azure_host_network, discover_azure_resource_placement
from stacks.workload_cluster.kubernetes_node_install import (
    validate_kubernetes_install_version,
)
from stacks.workload_cluster.workload_cluster_deployments import (
    DRADeploymentConfig,
    DRAOutputs,
    JobSetDeploymentConfig,
    JobSetOutputs,
    KEDAOutputs,
    KEDANodeSetScalerSpec,
    NodeHealthCheckConfig,
    NodeHealthCheckOutputs,
    NvidiaGpuOperatorConfig,
    NvidiaGpuOperatorOutputs,
    SlinkyDeploymentConfig,
    SlurmNodeSetSpec,
    _PROMETHEUS_CHART_VERSION,
    _resolve_gpu_operator_device_plugin,
    WorkloadClusterDeployments,
)
from stacks.workload_cluster.workload_cluster_infrastructure import (
    ClusterAPIAutoscalerOutputs,
)
from stacks.workload_cluster.workload_cluster_infrastructure_azure_byo import (
    AzureBYOMachineHealthCheckConfig,
    AzureBYONodePoolSpec,
    AzureBYOPeerVNet,
    AzureBYOSubnet,
    AzureBYOWorkloadClusterInfrastructure,
    _resource_name,
)


_CLUSTER_CLASS = "azure-byo"
_DEFAULT_KUBERNETES_VERSION = "v1.37.4"
_DEFAULT_CONTROL_PLANE_VM_SIZE = "Standard_D2as_v5"
_DEFAULT_WORKER_VM_SIZE = "Standard_D2as_v5"
_DEFAULT_SSH_USERNAME = "capi"
_KUBERNETES_VERSION_PATTERN = re.compile(r"^v?(\d+)\.(\d+)(?:\.\d+)?(?:[-+].*)?$")
_IMAGE_ID_PATTERN = re.compile(
    r"/subscriptions/[^/\s]+/resourceGroups/[^/\s]+/providers/Microsoft\.Compute/"
    r"(?:galleries/[^/\s]+/images/[^/\s]+/versions/\d+\.\d+\.\d+|images/[^/\s]+)",
    re.IGNORECASE,
)
_UAMI_ID_PATTERN = re.compile(
    r"/subscriptions/[^/\s]+/resourceGroups/[^/\s]+/providers/"
    r"Microsoft\.ManagedIdentity/userAssignedIdentities/[^/\s]+",
    re.IGNORECASE,
)
_ACR_MATCH_IMAGE_PATTERN = re.compile(r"^(?:\*\.)?[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::\d+)?$", re.IGNORECASE)
_CONTROLLER_NODE_TYPE = "controller"
_COMPUTE_NODE_TYPE = "compute"


_DEFAULT_CREATED_SUBNET_PREFIX_LENGTH = 24
_MIN_CREATED_SUBNET_PREFIX_LENGTH = 16
_MAX_CREATED_SUBNET_PREFIX_LENGTH = 28


class AzureBYOSubnetConfig(PulumiConfigModel):
    """Existing subnet in the explicitly selected VNet."""

    mode: Literal["existing"] = "existing"
    name: NonEmptyStr
    address_prefix: NonEmptyStr | None = None


class AzureBYOCreateSubnetConfig(PulumiConfigModel):
    """Cluster-owned subnet created inside the explicitly selected VNet."""

    mode: Literal["create"]
    name: NonEmptyStr | None = None
    address_prefix: NonEmptyStr | None = None
    prefix_length: (
        Annotated[
            int,
            Field(
                ge=_MIN_CREATED_SUBNET_PREFIX_LENGTH,
                le=_MAX_CREATED_SUBNET_PREFIX_LENGTH,
                strict=True,
            ),
        ]
        | None
    ) = None

    @field_validator("address_prefix")
    @classmethod
    def validate_address_prefix(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                network = ipaddress.IPv4Network(value, strict=True)
            except ValueError as exc:
                raise ValueError(
                    f"address_prefix must be a valid IPv4 CIDR: {exc}"
                ) from exc
            if network.prefixlen > _MAX_CREATED_SUBNET_PREFIX_LENGTH:
                raise ValueError(
                    f"address_prefix must be /{_MAX_CREATED_SUBNET_PREFIX_LENGTH} or larger"
                )
        return value

    @model_validator(mode="after")
    def validate_cidr_selection(self) -> AzureBYOCreateSubnetConfig:
        if self.address_prefix is not None and self.prefix_length is not None:
            raise ValueError("specify either address_prefix or prefix_length, not both")
        return self


def _default_subnet_mode(value: object) -> object:
    if isinstance(value, Mapping) and "mode" not in value:
        return {"mode": "existing", **value}
    return value


AzureBYOVNetSubnetConfig = Annotated[
    Annotated[
        AzureBYOSubnetConfig | AzureBYOCreateSubnetConfig,
        Field(discriminator="mode"),
    ],
    BeforeValidator(_default_subnet_mode),
]


class AzureBYOVNetConfig(PulumiConfigModel):
    """Existing Azure VNet and its cluster subnet selected by the user."""

    name: NonEmptyStr
    resource_group: NonEmptyStr
    subnet: AzureBYOVNetSubnetConfig
    # Lets the management cluster on the host VNet reach the private API server. CAPZ
    # owns both peerings and deletes them with the cluster, so leave this off when the
    # VNets are already peered.
    peer_with_host_vnet: StrictBool = False

    @model_validator(mode="after")
    def validate_peered_subnet_range(self) -> AzureBYOVNetConfig:
        if (
            self.peer_with_host_vnet
            and isinstance(self.subnet, AzureBYOSubnetConfig)
            and self.subnet.address_prefix is None
        ):
            raise ValueError("peer_with_host_vnet requires subnet.address_prefix")
        return self


class AzureBYOWorkloadSpec(PulumiConfigModel):
    """Azure subscription, location, and tags for one BYO workload."""

    subscription_id: UUID = Field(
        default_factory=lambda: UUID(
            discover_azure_resource_placement(raise_on_missing=True).subscription_id
        )
    )
    location: NonEmptyStr = Field(
        default_factory=lambda: (
            discover_azure_resource_placement(raise_on_missing=True).location
        )
    )
    additional_tags: Mapping[NonEmptyStr, str] = Field(default_factory=dict)
    kubernetes_version: NonEmptyStr = _DEFAULT_KUBERNETES_VERSION
    control_plane_vm_size: NonEmptyStr = _DEFAULT_CONTROL_PLANE_VM_SIZE
    # Like the VM size, also applies to the head node.
    control_plane_image_id: NonEmptyStr | None = None
    control_plane_identity_resource_ids: tuple[NonEmptyStr, ...] = ()
    worker_vm_size: NonEmptyStr = _DEFAULT_WORKER_VM_SIZE
    worker_zone: NonEmptyStr | None = None
    worker_image_id: NonEmptyStr | None = None
    worker_security_type: Literal["TrustedLaunch"] | None = None
    worker_identity_resource_ids: tuple[NonEmptyStr, ...] = ()
    worker_min_replicas: StrictPositiveInt = 1
    worker_max_replicas: StrictPositiveInt = 10
    ssh_username: NonEmptyStr = _DEFAULT_SSH_USERNAME
    ssh_authorized_keys: tuple[NonEmptyStr, ...] = ()
    additional_acr_servers: tuple[NonEmptyStr, ...] = ()
    vnet: AzureBYOVNetConfig | None = None
    use_auto_discovered_vnet: StrictBool | None = None
    use_discovered_resource_group: StrictBool = False
    machine_health_check: AzureBYOMachineHealthCheckConfig = (
        AzureBYOMachineHealthCheckConfig()
    )

    @field_serializer("subscription_id")
    def serialize_subscription_id(self, value: UUID) -> str:
        return str(value)

    @field_validator("kubernetes_version")
    @classmethod
    def validate_kubernetes_version(cls, value: str) -> str:
        match = _KUBERNETES_VERSION_PATTERN.fullmatch(value)
        if match is None or tuple(map(int, match.groups())) < (1, 37):
            raise ValueError(
                "kubernetes_version must be v1.37 or newer for native PodGroup support"
            )
        return value

    @field_validator("control_plane_image_id", "worker_image_id")
    @classmethod
    def validate_image_id(cls, value: str | None, info: ValidationInfo) -> str | None:
        # TODO: Accept VHD-only builds by converting the blob to a managed image.
        # TODO: Replicate gallery versions to the workload location. This needs write
        # access to the gallery, which the runner identity may lack.
        if value is not None and _IMAGE_ID_PATTERN.fullmatch(value) is None:
            raise ValueError(
                f"{info.field_name} must be the ARM ID of a gallery image version "
                "(with an exact Major.Minor.Patch version) or a managed image"
            )
        return value

    @field_validator(
        "control_plane_identity_resource_ids",
        "worker_identity_resource_ids",
    )
    @classmethod
    def validate_identity_resource_ids(
        cls,
        value: tuple[str, ...],
        info: ValidationInfo,
    ) -> tuple[str, ...]:
        seen: set[str] = set()
        for resource_id in value:
            if _UAMI_ID_PATTERN.fullmatch(resource_id) is None:
                raise ValueError(
                    f"{info.field_name} entries must be Azure user-assigned "
                    "managed identity ARM resource IDs"
                )
            key = resource_id.casefold()
            if key in seen:
                raise ValueError(f"{info.field_name} must not contain duplicate IDs")
            seen.add(key)
        return value

    @field_validator("additional_acr_servers")
    @classmethod
    def validate_additional_acr_servers(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        seen: set[str] = set()
        for entry in value:
            if _ACR_MATCH_IMAGE_PATTERN.fullmatch(entry) is None:
                raise ValueError(
                    "additional_acr_servers entries must be registry hostnames or "
                    f"wildcard patterns (e.g. 'hpcimageacr.azurecr.io' or '*.azurecr.io'), got {entry!r}"
                )
            key = entry.casefold()
            if key in seen:
                raise ValueError(
                    f"additional_acr_servers must not contain duplicate entries: {entry!r}"
                )
            seen.add(key)
        return value

    @model_validator(mode="after")
    def validate_worker_replica_bounds(self) -> AzureBYOWorkloadSpec:
        if self.worker_min_replicas > self.worker_max_replicas:
            raise ValueError("worker_min_replicas must not exceed worker_max_replicas")
        return self

    @property
    def worker_autoscaler_bounds(self) -> tuple[int, int] | None:
        """Scaling bounds, or None when equal bounds request a fixed worker count."""
        if self.worker_min_replicas == self.worker_max_replicas:
            return None
        return self.worker_min_replicas, self.worker_max_replicas

    @model_validator(mode="after")
    def validate_image_kubernetes_version(self) -> AzureBYOWorkloadSpec:
        if self.control_plane_image_id is not None or self.worker_image_id is not None:
            validate_kubernetes_install_version(self.kubernetes_version)
        return self

    @field_serializer("additional_tags")
    def serialize_additional_tags(
        self,
        additional_tags: Mapping[NonEmptyStr, str],
    ) -> dict[str, str]:
        return dict(additional_tags)


class AzureBYOWorkloadClusterConfig(PulumiConfigModel):
    class_name: Literal["azure-byo"] = _CLUSTER_CLASS
    parameters: AzureBYOWorkloadSpec
    slinky: SlinkyDeploymentConfig = SlinkyDeploymentConfig()
    jobset: JobSetDeploymentConfig = JobSetDeploymentConfig()
    gpu_operator: NvidiaGpuOperatorConfig = NvidiaGpuOperatorConfig()
    dra: DRADeploymentConfig = DRADeploymentConfig()
    health_check: NodeHealthCheckConfig = NodeHealthCheckConfig()
    acr: AzureContainerRegistryConfig | None = None

    @model_validator(mode="after")
    def validate_nvidia_stack(self) -> AzureBYOWorkloadClusterConfig:
        if self.gpu_operator.enabled or self.dra.nvidia_gpu.enabled:
            _resolve_gpu_operator_device_plugin(
                self.gpu_operator,
                dra_enabled=self.dra.nvidia_gpu.enabled,
            )
        return self

    @field_serializer("class_name")
    def serialize_class_name(self, class_name: str) -> str:
        return class_name


class AzureBYOWorkloadClusterOutputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    cluster_class: str
    cluster_instance: str
    resource_group_id: str
    resource_group_name: str
    vmss_flex_id: str
    vmss_flex_name: str
    byo_subnet: dict[str, object] | None
    cluster_name: str
    control_plane_name: str
    worker_machine_deployment_names: list[str]
    machine_health_check_names: list[str] = Field(default_factory=list)
    control_plane_ready: bool
    azure_cloud_provider_chart_version: str
    azure_cloud_provider_status: Any
    calico_chart_version: str
    calico_status: Any
    local_path_storage_class_name: str
    cluster_autoscaler: ClusterAPIAutoscalerOutputs | None
    keda: KEDAOutputs | None
    jobset: JobSetOutputs | None = None
    gpu_operator: NvidiaGpuOperatorOutputs | None = None
    dra: DRAOutputs | None = None
    health_check: NodeHealthCheckOutputs | None = None
    prometheus_chart_version: str
    prometheus_namespace: str
    prometheus_status: Any
    slurm_operator_chart_version: str
    slurm_operator_status: Any
    slurm_chart_version: str
    slurm_status: Any
    slurm_bridge_chart_version: str
    slurm_bridge_status: Any
    workload_cluster_ready: bool
    todo: str


def _default_node_pools(
    parameters: AzureBYOWorkloadSpec,
) -> tuple[AzureBYONodePoolSpec, ...]:
    return (
        AzureBYONodePoolSpec.model_validate(
            {
                "name": "control-plane",
                "node_type": "control-plane",
                "vm_size": parameters.control_plane_vm_size,
                "image_id": parameters.control_plane_image_id,
                "identity_resource_ids": parameters.control_plane_identity_resource_ids,
                "replicas": 1,
                "kubernetes_control_plane": True,
            }
        ),
        AzureBYONodePoolSpec.model_validate(
            {
                "name": "head",
                "node_type": _CONTROLLER_NODE_TYPE,
                "vm_size": parameters.control_plane_vm_size,
                "image_id": parameters.control_plane_image_id,
                "identity_resource_ids": parameters.control_plane_identity_resource_ids,
                "replicas": 1,
            }
        ),
        AzureBYONodePoolSpec.model_validate(
            {
                "name": "compute",
                "node_type": _COMPUTE_NODE_TYPE,
                "vm_size": parameters.worker_vm_size,
                "image_id": parameters.worker_image_id,
                "security_type": parameters.worker_security_type,
                "identity_resource_ids": parameters.worker_identity_resource_ids,
                "replicas": parameters.worker_min_replicas,
                "attach_to_flex": True,
                "failure_domain": parameters.worker_zone,
                "autoscaler_bounds": parameters.worker_autoscaler_bounds,
            }
        ),
    )


def _default_slurm_node_sets(
    parameters: AzureBYOWorkloadSpec,
) -> tuple[SlurmNodeSetSpec, ...]:
    return (
        SlurmNodeSetSpec(
            name="compute",
            node_type=_COMPUTE_NODE_TYPE,
            replicas=parameters.worker_min_replicas,
        ),
    )


def _default_keda_scaled_node_sets(
    parameters: AzureBYOWorkloadSpec,
) -> tuple[KEDANodeSetScalerSpec, ...]:
    bounds = parameters.worker_autoscaler_bounds
    if bounds is None:
        return ()
    min_replicas, max_replicas = bounds
    return (
        KEDANodeSetScalerSpec(
            node_set_name="compute",
            min_replicas=min_replicas,
            max_replicas=max_replicas,
        ),
    )


def _azure_resource_id(
    *,
    subscription_id: UUID,
    resource_group: str,
    provider_path: str,
) -> str:
    return (
        f"/subscriptions/{subscription_id}/resourceGroups/{resource_group}"
        f"/providers/{provider_path}"
    )


def _explicit_byo_subnet(
    parameters: AzureBYOWorkloadSpec,
    *,
    instance: str | None = None,
) -> AzureBYOSubnet | None:
    if parameters.vnet is None:
        return None
    # TODO: Look up the subnet's network security group, as host discovery does, if
    # LoadBalancer Services are needed here. CAPZ otherwise points the cloud controller
    # at "<cluster>-nsg", which does not exist, so the Slurm login Service never gets an
    # external IP.
    vnet_id = _azure_resource_id(
        subscription_id=parameters.subscription_id,
        resource_group=parameters.vnet.resource_group,
        provider_path=f"Microsoft.Network/virtualNetworks/{parameters.vnet.name}",
    )
    subnet = parameters.vnet.subnet
    if isinstance(subnet, AzureBYOCreateSubnetConfig):
        subnet_name = subnet.name or (
            _resource_name(instance, "subnet") if instance is not None else "cluster-subnet"
        )
        return AzureBYOSubnet(
            subscription_id=str(parameters.subscription_id),
            location=parameters.location,
            vnet_id=vnet_id,
            vnet_name=parameters.vnet.name,
            vnet_resource_group=parameters.vnet.resource_group,
            subnet_id=f"{vnet_id}/subnets/{subnet_name}",
            subnet_name=subnet_name,
            address_prefix=subnet.address_prefix,
            create=True,
            prefix_length=subnet.prefix_length or _DEFAULT_CREATED_SUBNET_PREFIX_LENGTH,
        )
    return AzureBYOSubnet(
        subscription_id=str(parameters.subscription_id),
        location=parameters.location,
        vnet_id=vnet_id,
        vnet_name=parameters.vnet.name,
        vnet_resource_group=parameters.vnet.resource_group,
        subnet_id=f"{vnet_id}/subnets/{subnet.name}",
        subnet_name=subnet.name,
        address_prefix=subnet.address_prefix,
    )


def _with_host_peer_vnet(subnet: AzureBYOSubnet) -> AzureBYOSubnet:
    network = discover_azure_host_network(raise_on_missing=True)
    if network.subscription_id.casefold() != subnet.subscription_id.casefold():
        raise ValueError("peer_with_host_vnet requires both VNets in one subscription")
    if network.vnet_id.casefold() == subnet.vnet_id.casefold():
        raise ValueError("peer_with_host_vnet requires a VNet other than the host VNet")
    return subnet.model_copy(
        update={
            "peer_vnet": AzureBYOPeerVNet(
                name=network.vnet_name,
                resource_group=network.vnet_resource_group,
            )
        }
    )


def _resolve_byo_subnet(
    parameters: AzureBYOWorkloadSpec,
    *,
    instance: str | None = None,
) -> AzureBYOSubnet | None:
    explicit = _explicit_byo_subnet(parameters, instance=instance)
    if parameters.use_auto_discovered_vnet is not True and explicit is not None:
        if parameters.vnet is not None and parameters.vnet.peer_with_host_vnet:
            return _with_host_peer_vnet(explicit)
        return explicit
    if parameters.use_auto_discovered_vnet is False:
        return None
    network = discover_azure_host_network(raise_on_missing=True)
    if network.subscription_id.casefold() != str(parameters.subscription_id).casefold():
        raise ValueError(
            "auto-discovered VNet subscription does not match azure-byo subscriptionId"
        )
    if network.location.casefold() != parameters.location.casefold():
        raise ValueError(
            "auto-discovered VNet location does not match azure-byo location"
        )
    return AzureBYOSubnet.from_host_network(network)


def _resolve_resource_group(parameters: AzureBYOWorkloadSpec) -> str | None:
    if not parameters.use_discovered_resource_group:
        return None

    placement = discover_azure_resource_placement(raise_on_missing=True)
    if placement.subscription_id.casefold() != str(parameters.subscription_id).casefold():
        raise ValueError(
            "auto-discovered resource group subscription does not match "
            "azure-byo subscriptionId"
        )
    return placement.resource_group


class AzureBYOWorkloadClusterClass(pulumi.ComponentResource):
    """Azure BYO class whose first increment owns the Flex placement VMSS."""

    outputs: pulumi.Output[AzureBYOWorkloadClusterOutputs]

    def __init__(
        self,
        name: str,
        *,
        instance: str,
        config: AzureBYOWorkloadClusterConfig,
        identity_name: pulumi.Input[str] | None,
        identity_namespace: pulumi.Input[str] | None,
        azure_client_id: pulumi.Input[str] | None,
        azure_tenant_id: pulumi.Input[str] | None,
        azure_identity_resource_id: pulumi.Input[str] | None,
        node_pools: tuple[AzureBYONodePoolSpec, ...] | None = None,
        slurm_node_sets: tuple[SlurmNodeSetSpec, ...] | None = None,
        keda_scaled_node_sets: tuple[KEDANodeSetScalerSpec, ...] | None = None,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            "ca4s:workload:AzureBYOWorkloadClusterClass",
            name,
            props={},
            opts=opts,
        )
        if azure_client_id is None:
            raise ValueError("azure-byo workload class requires azure_client_id")
        if azure_tenant_id is None:
            raise ValueError("azure-byo workload class requires azure_tenant_id")
        if identity_name is None:
            raise ValueError("azure-byo workload class requires identity_name")
        if identity_namespace is None:
            raise ValueError("azure-byo workload class requires identity_namespace")

        parameters = config.parameters
        node_pools = node_pools or _default_node_pools(parameters)
        if azure_identity_resource_id is None and any(
            not pool.identity_resource_ids for pool in node_pools
        ):
            raise ValueError(
                "azure-byo workload class requires configured pool UAMIs or an "
                "auto-discovered UAMI resource ID"
            )
        if slurm_node_sets is None:
            slurm_node_sets = _default_slurm_node_sets(parameters)
        if keda_scaled_node_sets is None:
            keda_scaled_node_sets = _default_keda_scaled_node_sets(parameters)
        byo_subnet = _resolve_byo_subnet(parameters, instance=instance)
        resource_group_name = _resolve_resource_group(parameters)
        infrastructure = AzureBYOWorkloadClusterInfrastructure(
            "infrastructure",
            instance=instance,
            subscription_id=str(parameters.subscription_id),
            tenant_id=azure_tenant_id,
            client_id=azure_client_id,
            node_identity_resource_id=azure_identity_resource_id,
            identity_name=identity_name,
            identity_namespace=identity_namespace,
            location=parameters.location,
            resource_group_name=resource_group_name,
            additional_tags=parameters.additional_tags,
            byo_subnet=byo_subnet,
            kubernetes_version=parameters.kubernetes_version,
            acr_server=config.acr.server if config.acr is not None else None,
            additional_acr_servers=parameters.additional_acr_servers,
            ssh_username=parameters.ssh_username,
            ssh_authorized_keys=parameters.ssh_authorized_keys,
            node_pools=node_pools,
            machine_health_check=parameters.machine_health_check,
            opts=pulumi.ResourceOptions(parent=self),
        )
        deployments = WorkloadClusterDeployments(
            "deployments",
            instance=instance,
            slurm_node_sets=slurm_node_sets,
            keda_scaled_node_sets=keda_scaled_node_sets,
            slinky=config.slinky,
            jobset=config.jobset,
            gpu_operator=config.gpu_operator,
            dra=config.dra,
            health_check=config.health_check,
            workload_provider=infrastructure.workload_provider,
            pin_coredns_to_controller=True,
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[infrastructure],
            ),
        )

        outputs = {
            "cluster_class": pulumi.Output.from_input(_CLUSTER_CLASS),
            "cluster_instance": pulumi.Output.from_input(instance),
            "resource_group_id": infrastructure.resource_group_id,
            "resource_group_name": infrastructure.resource_group_name,
            "vmss_flex_id": infrastructure.vmss_flex_id,
            "vmss_flex_name": infrastructure.vmss_flex_name,
            "byo_subnet": infrastructure.byo_subnet.apply(
                lambda value: value.model_dump()
            ),
            "cluster_name": infrastructure.cluster_name,
            "control_plane_name": infrastructure.control_plane_name,
            "worker_machine_deployment_names": (
                pulumi.Output.all(*infrastructure.worker_machine_deployment_names)
            ),
            "machine_health_check_names": (
                pulumi.Output.all(*infrastructure.machine_health_check_names)
            ),
            "control_plane_ready": infrastructure.control_plane_ready,
            "azure_cloud_provider_chart_version": (
                infrastructure.azure_cloud_provider_chart_version
            ),
            "azure_cloud_provider_status": infrastructure.azure_cloud_provider_status,
            "calico_chart_version": infrastructure.calico_chart_version,
            "calico_status": infrastructure.calico_status,
            "local_path_storage_class_name": (
                infrastructure.local_path_storage_class_name
            ),
            "cluster_autoscaler": (
                infrastructure.cluster_autoscaler.apply(
                    lambda value: value.model_dump()
                )
                if infrastructure.cluster_autoscaler is not None
                else None
            ),
            "keda": (
                deployments.keda.apply(lambda value: value.model_dump())
                if deployments.keda is not None
                else None
            ),
            "jobset": (
                deployments.jobset.apply(lambda value: value.model_dump())
                if deployments.jobset is not None
                else None
            ),
            "gpu_operator": (
                deployments.gpu_operator.apply(lambda value: value.model_dump())
                if deployments.gpu_operator is not None
                else None
            ),
            "dra": (
                deployments.dra.apply(lambda value: value.model_dump())
                if deployments.dra is not None
                else None
            ),
            "health_check": (
                deployments.health_check.apply(lambda value: value.model_dump())
                if deployments.health_check is not None
                else None
            ),
            "prometheus_chart_version": _PROMETHEUS_CHART_VERSION,
            "prometheus_namespace": deployments.prometheus_namespace,
            "prometheus_status": deployments.prometheus_status,
            "slurm_operator_chart_version": config.slinky.operator_chart_version,
            "slurm_operator_status": deployments.slurm_operator_status,
            "slurm_chart_version": config.slinky.slurm_chart_version,
            "slurm_status": deployments.slurm_status,
            "slurm_bridge_chart_version": deployments.slurm_bridge_chart_version,
            "slurm_bridge_status": deployments.slurm_bridge_status,
            "workload_cluster_ready": pulumi.Output.all(
                infrastructure.workload_cluster_ready,
                deployments.workload_cluster_ready,
            ).apply(lambda _: True),
            "todo": pulumi.Output.from_input(
                "Validate VMSS Flex worker replacement and uninterrupted "
                "single-pass outer teardown."
            ),
        }
        self.outputs = pulumi.Output.all(**outputs).apply(
            AzureBYOWorkloadClusterOutputs.model_validate
        )
        self.register_outputs(outputs)


WorkloadClusterClass = AzureBYOWorkloadClusterClass
