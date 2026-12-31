# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Azure BYO workload infrastructure owned by the PKO init stack."""

from __future__ import annotations

import base64
import ipaddress
import json
import re
from collections.abc import Mapping, Sequence
from typing import Literal

import pulumi
import pulumi_azure_native as azure_native
import pulumi_kubernetes as k8s
from pydantic import BaseModel, ConfigDict, StrictBool, field_validator

from lib.config import NonEmptyStr, PulumiConfigModel, StrictPositiveInt
from localenv import AzureHostNetwork
from stacks.kubernetes_annotations import (
    PULUMI_SKIP_AWAIT_ANNOTATION,
    background_delete_annotations,
    pulumi_wait_for,
)
from stacks.workload_cluster.kubernetes_node_install import (
    kubernetes_install_command,
    kubernetes_install_files,
)
from stacks.workload_cluster.workload_cluster_addons import (
    AzureCloudProvider,
    CalicoCNI,
)
from stacks.workload_cluster.workload_cluster_infrastructure import (
    AUTOSCALER_MAX_ANNOTATION,
    AUTOSCALER_MIN_ANNOTATION,
    COMPUTE_NODE_TYPE,
    ClusterAPIAutoscaler,
    ClusterAPIAutoscalerOutputs,
    CONTROLLER_NODE_TYPE,
    NATIVE_WORKLOAD_FEATURE_GATES,
    NATIVE_WORKLOAD_RUNTIME_CONFIG,
    NATIVE_WORKLOAD_SCHEDULER_FEATURE_GATES,
    NODE_HEALTH_CONDITION_TYPE,
    controller_taint,
    machine_deployment_labels,
    worker_labels,
)
from stacks.workload_cluster.workload_cluster_storage import LocalPathStorage

try:
    from azure_subnet import AllocatedAzureSubnet
except ModuleNotFoundError:
    from stacks.init.azure_subnet import AllocatedAzureSubnet


_FLEX_ORCHESTRATION_MODE = "Flexible"
_DEFAULT_PLATFORM_FAULT_DOMAIN_COUNT = 1
# Every zone number Azure uses in any region; CAPZ ignores ones a region lacks. A zone
# missing here would become the only one CAPI can pick. See _azure_cluster_spec.
_AVAILABILITY_ZONES = ("1", "2", "3", "4")
_API_SERVER_IP_OFFSET = 100
_CAPI_API_VERSION = "cluster.x-k8s.io/v1beta1"
_BOOTSTRAP_API_VERSION = "bootstrap.cluster.x-k8s.io/v1beta1"
_CONTROL_PLANE_API_VERSION = "controlplane.cluster.x-k8s.io/v1beta1"
_CONTROL_PLANE_READY_API_VERSION = "controlplane.cluster.x-k8s.io/v1beta2"
_INFRASTRUCTURE_API_VERSION = "infrastructure.cluster.x-k8s.io/v1beta1"
_NAMESPACE = "default"
_ACR_PROVIDER_DIR = "/var/lib/kubelet/credential-provider"
_ACR_PROVIDER_CONFIG = "/var/lib/kubelet/credential-provider-config.yaml"
_INSTALL_ACR_PROVIDER = """set -eu
case "$(uname -m)" in
    x86_64) arch=amd64; checksum=24f36b8bfb6d1b0913f7b3280e2f35d484e00cec9e6a428ede5254fe058f5799 ;;
    aarch64|arm64) arch=arm64; checksum=f953f25aa5a8fba973623a43466848f430f18acda9a4cbb872d8758dd70fd02b ;;
    *) echo 'Unsupported ACR credential provider architecture' >&2; exit 1 ;;
esac
download=$(mktemp)
trap 'rm -f "$download"' EXIT
curl -fsSL --retry 5 "https://github.com/kubernetes-sigs/cloud-provider-azure/releases/download/v1.37.6/azure-acr-credential-provider-linux-$arch" -o "$download"
printf '%s  %s\\n' "$checksum" "$download" | sha256sum -c -
install -D -m 0755 "$download" /var/lib/kubelet/credential-provider/acr-credential-provider
"""
_POD_CIDR = "192.168.0.0/16"
_SERVICE_CIDR = "10.96.0.0/12"
_SERVICE_DOMAIN = "cluster.local"
_WORKLOAD_KUBECONFIG_SECRET_KEY = "value"
_WAIT_FOR_CONTROL_PLANE_INITIALIZED = "condition=Initialized"
_WAIT_FOR_CONTROL_PLANE_AVAILABLE = "condition=ControlPlaneReady"
_CAPI_LIFECYCLE_TIMEOUT = "60m"
_AZURE_PROVIDER_ID_PREFIX = "azure://"
_DNS_LABEL_MAX_LENGTH = 63
_DNS_LABEL_INVALID_CHARS = re.compile(r"[^a-z0-9]+")
_GO_DURATION_PATTERN = re.compile(r"^(?:[1-9]\d*[smh])+$")
_PERCENT_PATTERN = re.compile(r"^([1-9]\d?)%$|^100%$")


class AzureBYOMachineHealthCheckConfig(PulumiConfigModel):
    """CAPI MachineHealthCheck policy for compute worker Machines."""

    enabled: StrictBool = False
    node_startup_timeout: NonEmptyStr = "15m"
    unhealthy_timeout: NonEmptyStr = "5m"
    hardware_unhealthy_timeout: NonEmptyStr = "2m"
    max_unhealthy: StrictPositiveInt | NonEmptyStr = 1
    node_drain_timeout: NonEmptyStr = "2m"

    @field_validator(
        "node_startup_timeout",
        "unhealthy_timeout",
        "hardware_unhealthy_timeout",
        "node_drain_timeout",
    )
    @classmethod
    def validate_duration(cls, value: str) -> str:
        if not _GO_DURATION_PATTERN.match(value):
            raise ValueError(
                f"duration must use positive s/m/h units (e.g. '5m', '15m'), got {value!r}"
            )
        return value

    @field_validator("max_unhealthy")
    @classmethod
    def validate_max_unhealthy(cls, value: int | str) -> int | str:
        if isinstance(value, str) and not _PERCENT_PATTERN.match(value):
            raise ValueError(
                f"maxUnhealthy string must be a percentage between 1% and 100%, got {value!r}"
            )
        return value


def _cluster_annotations() -> dict[str, str]:
    return background_delete_annotations(
        {PULUMI_SKIP_AWAIT_ANNOTATION: "true"}
    )


def _control_plane_annotations() -> dict[str, str]:
    return background_delete_annotations(
        {PULUMI_SKIP_AWAIT_ANNOTATION: "true"}
    )


def _control_plane_ready_annotations() -> dict[str, str]:
    return pulumi_wait_for(_WAIT_FOR_CONTROL_PLANE_INITIALIZED)


class AzureBYONodePoolSpec(PulumiConfigModel):
    """One self-managed Azure node role rendered through CAPI resources."""

    name: NonEmptyStr
    node_type: NonEmptyStr
    vm_size: NonEmptyStr
    image_id: NonEmptyStr | None = None
    security_type: Literal["TrustedLaunch"] | None = None
    identity_resource_ids: tuple[NonEmptyStr, ...] = ()
    replicas: StrictPositiveInt
    kubernetes_control_plane: StrictBool = False
    attach_to_flex: StrictBool = False
    failure_domain: NonEmptyStr | None = None
    autoscaler_bounds: tuple[StrictPositiveInt, StrictPositiveInt] | None = None


def _autoscaler_annotations(
    bounds: tuple[int, int] | None,
) -> dict[str, str]:
    if bounds is None:
        return {}
    min_replicas, max_replicas = bounds
    if min_replicas > max_replicas:
        raise ValueError("autoscaler minimum replicas must not exceed maximum")
    return {
        AUTOSCALER_MIN_ANNOTATION: str(min_replicas),
        AUTOSCALER_MAX_ANNOTATION: str(max_replicas),
    }


class AzureBYOPeerVNet(BaseModel):
    """VNet that CAPZ peers with the cluster VNet and links to its private DNS zone."""

    model_config = ConfigDict(frozen=True)

    name: str
    resource_group: str


class AzureBYOSubnet(BaseModel):
    """Resolved existing subnet consumed by the Azure BYO CAPI graph."""

    model_config = ConfigDict(frozen=True)

    subscription_id: str
    location: str
    vnet_id: str
    vnet_name: str
    vnet_resource_group: str
    subnet_id: str
    subnet_name: str
    address_prefix: str | None = None
    network_security_group_id: str | None = None
    route_table_id: str | None = None
    peer_vnet: AzureBYOPeerVNet | None = None
    create: bool = False
    prefix_length: int = 24

    @classmethod
    def from_host_network(cls, network: AzureHostNetwork) -> AzureBYOSubnet:
        return cls(
            subscription_id=network.subscription_id,
            location=network.location,
            vnet_id=network.vnet_id,
            vnet_name=network.vnet_name,
            vnet_resource_group=network.vnet_resource_group,
            subnet_id=network.subnet_id,
            subnet_name=network.subnet_name,
            address_prefix=network.subnet_address_prefix,
            network_security_group_id=network.network_security_group_id,
            route_table_id=network.route_table_id,
        )


def _resource_name(instance: str, suffix: str) -> str:
    normalized = _DNS_LABEL_INVALID_CHARS.sub("-", instance.lower()).strip("-")
    if not normalized:
        raise ValueError("instance must contain at least one alphanumeric character")
    normalized_suffix = _DNS_LABEL_INVALID_CHARS.sub(
        "-", suffix.lower()
    ).strip("-")
    if not normalized_suffix:
        raise ValueError("resource suffix must contain at least one alphanumeric character")
    if len(normalized_suffix) >= _DNS_LABEL_MAX_LENGTH:
        raise ValueError("resource suffix must be shorter than 63 characters")
    normalized = normalized[
        : _DNS_LABEL_MAX_LENGTH - len(normalized_suffix) - 1
    ].rstrip("-")
    return f"{normalized}-{normalized_suffix}"


def _cluster_name(instance: str) -> str:
    normalized = _DNS_LABEL_INVALID_CHARS.sub("-", instance.lower()).strip("-")
    if not normalized:
        raise ValueError("instance must contain at least one alphanumeric character")
    return normalized[:_DNS_LABEL_MAX_LENGTH].rstrip("-")


def _partition_node_pools(
    node_pools: tuple[AzureBYONodePoolSpec, ...],
) -> tuple[AzureBYONodePoolSpec, tuple[AzureBYONodePoolSpec, ...]]:
    control_planes = tuple(
        node for node in node_pools if node.kubernetes_control_plane
    )
    workers = tuple(
        node for node in node_pools if not node.kubernetes_control_plane
    )
    if len(control_planes) != 1:
        raise ValueError(
            "azure-byo requires exactly one Kubernetes control-plane node spec"
        )
    if not workers:
        raise ValueError("azure-byo requires at least one worker node spec")
    return control_planes[0], workers


def _validate_node_pool_names(
    instance: str,
    node_pools: tuple[AzureBYONodePoolSpec, ...],
) -> None:
    logical_names = [node.name for node in node_pools]
    if len(logical_names) != len(set(logical_names)):
        raise ValueError("azure-byo node pool names must be unique")
    resource_names = [_resource_name(instance, node.name) for node in node_pools]
    if len(resource_names) != len(set(resource_names)):
        raise ValueError(
            "azure-byo node pool names must remain unique after normalization"
        )


def _resource_group_name(instance: str) -> str:
    return _resource_name(instance, "rg")


def _vmss_flex_name(instance: str) -> str:
    return _resource_name(instance, "flex")


def _object_ref(
    api_version: str,
    kind: str,
    name: pulumi.Input[str],
) -> dict[str, object]:
    return {"apiVersion": api_version, "kind": kind, "name": name}


def _resource_id_name(resource_id: str | None) -> str | None:
    return resource_id.rstrip("/").rsplit("/", 1)[-1] if resource_id else None


def _cluster_spec(*, cluster_name: str, control_plane_name: str) -> dict[str, object]:
    return {
        "clusterNetwork": {
            "pods": {"cidrBlocks": [_POD_CIDR]},
            "services": {"cidrBlocks": [_SERVICE_CIDR]},
            "serviceDomain": _SERVICE_DOMAIN,
        },
        "controlPlaneRef": _object_ref(
            _CONTROL_PLANE_API_VERSION,
            "KubeadmControlPlane",
            control_plane_name,
        ),
        "infrastructureRef": _object_ref(
            _INFRASTRUCTURE_API_VERSION,
            "AzureCluster",
            cluster_name,
        ),
    }


def _api_server_private_ip(address_prefix: str) -> str:
    network = ipaddress.ip_network(address_prefix)
    last_usable = network.num_addresses - 2
    return str(network[min(_API_SERVER_IP_OFFSET, last_usable)])


def _azure_cluster_spec(
    *,
    cluster_name: str,
    identity_name: pulumi.Input[str],
    identity_namespace: pulumi.Input[str],
    location: str,
    resource_group: pulumi.Input[str],
    subscription_id: str,
    subnet: AzureBYOSubnet,
    additional_tags: Mapping[str, str],
) -> dict[str, object]:
    cluster_subnet: dict[str, object] = {
        # The ID tells CAPZ the subnet already exists. Without it, CAPZ creates a NAT
        # gateway that it cannot attach to a subnet it does not own, and then keeps
        # workers out of nodeOutboundLB, leaving them without explicit outbound access.
        # A NAT gateway attached to the subnet still takes precedence in Azure.
        "id": subnet.subnet_id,
        "name": subnet.subnet_name,
        "role": "cluster",
    }
    api_server_lb: dict[str, object] = {
        "name": f"{cluster_name}-internal-lb",
        "type": "Internal",
    }
    if subnet.address_prefix is not None:
        # CAPZ otherwise assumes 10.0.0.0/16 and 10.0.0.100 for any existing subnet.
        cluster_subnet["cidrBlocks"] = [subnet.address_prefix]
        api_server_lb["frontendIPs"] = [
            {
                "name": f"{cluster_name}-internal-lb-frontEnd",
                "privateIP": _api_server_private_ip(subnet.address_prefix),
            }
        ]
    security_group_name = _resource_id_name(subnet.network_security_group_id)
    route_table_name = _resource_id_name(subnet.route_table_id)
    if security_group_name is not None:
        cluster_subnet["securityGroup"] = {"name": security_group_name}
    if route_table_name is not None:
        cluster_subnet["routeTable"] = {"name": route_table_name}

    vnet: dict[str, object] = {
        "name": subnet.vnet_name,
        "resourceGroup": subnet.vnet_resource_group,
    }
    if subnet.address_prefix is not None:
        # Without cidrBlocks, CAPZ defaults vnet.cidrBlocks to ["10.0.0.0/8"] and its
        # validating webhook rejects subnets inside non-10/8 BYO VNets (e.g. 172.16/16).
        vnet["cidrBlocks"] = [subnet.address_prefix]
    if subnet.peer_vnet is not None:
        vnet["peerings"] = [
            {
                "remoteVnetName": subnet.peer_vnet.name,
                "resourceGroup": subnet.peer_vnet.resource_group,
                "forwardPeeringProperties": {"allowVirtualNetworkAccess": True},
                "reversePeeringProperties": {"allowVirtualNetworkAccess": True},
            }
        ]

    return {
        "identityRef": {
            **_object_ref(
                _INFRASTRUCTURE_API_VERSION,
                "AzureClusterIdentity",
                identity_name,
            ),
            "namespace": identity_namespace,
        },
        "location": location,
        "resourceGroup": resource_group,
        "subscriptionID": subscription_id,
        # This does not keep the control plane out of these zones. It leaves CAPI no
        # zone to choose, so the VM request names none and Azure may use any zone.
        # Omitting failureDomains is not equivalent: CAPZ then offers CAPI every zone in
        # the region, and CAPI pins the VM to one without checking that it offers the VM
        # size or has capacity. With several control plane replicas, this also gives up
        # spreading them across zones.
        "failureDomains": {
            zone: {"controlPlane": False} for zone in _AVAILABILITY_ZONES
        },
        "networkSpec": {
            "vnet": vnet,
            "subnets": [cluster_subnet],
            "apiServerLB": api_server_lb,
            "controlPlaneOutboundLB": {"frontendIPsCount": 1},
            "nodeOutboundLB": {"frontendIPsCount": 1},
        },
        "additionalTags": dict(additional_tags),
    }


def _machine_template_spec(
    *,
    node: AzureBYONodePoolSpec,
    subnet_name: str,
    node_identity_provider_ids: Sequence[pulumi.Input[str]],
    additional_tags: Mapping[str, str],
    virtual_machine_scale_set_id: pulumi.Input[str] | None = None,
) -> dict[str, object]:
    if not node_identity_provider_ids:
        raise ValueError(
            f"node pool {node.name!r} requires at least one user-assigned identity"
        )
    spec: dict[str, object] = {
        "vmSize": node.vm_size,
        "osDisk": {
            "diskSizeGB": 128,
            "managedDisk": {"storageAccountType": "Premium_LRS"},
            "osType": "Linux",
        },
        "identity": "UserAssigned",
        # CAPZ populates /etc/kubernetes/azure.json from userAssignedIdentities[0].
        "userAssignedIdentities": [
            {"providerID": provider_id}
            for provider_id in node_identity_provider_ids
        ],
        "networkInterfaces": [{"subnetName": subnet_name}],
        "additionalTags": dict(additional_tags),
    }
    if node.image_id is not None:
        spec["image"] = {"id": node.image_id}
    if node.security_type is not None:
        spec["securityProfile"] = {
            "securityType": node.security_type,
            "uefiSettings": {"secureBootEnabled": True, "vTpmEnabled": True},
        }
    if virtual_machine_scale_set_id is not None:
        spec["virtualMachineScaleSetID"] = virtual_machine_scale_set_id
    return {"template": {"spec": spec}}


def _cloud_config_file(*, secret_name: str, key: str) -> dict[str, object]:
    return {
        "contentFrom": {"secret": {"name": secret_name, "key": key}},
        "owner": "root:root",
        "path": "/etc/kubernetes/azure.json",
        "permissions": "0644",
    }


def _kubernetes_install_files(
    node: AzureBYONodePoolSpec, kubernetes_version: str
) -> list[dict[str, object]]:
    # Pools without a custom image use CAPZ's default, which ships both binaries.
    return kubernetes_install_files(kubernetes_version) if node.image_id is not None else []


def _kubernetes_install_commands(
    node: AzureBYONodePoolSpec, kubernetes_version: str
) -> list[str]:
    return [kubernetes_install_command(kubernetes_version)] if node.image_id is not None else []


def _acr_match_images(
    server: str | None,
    additional_servers: Sequence[str] = (),
) -> list[str]:
    match_images: list[str] = []
    seen: set[str] = set()
    for candidate in (server, *additional_servers):
        if not candidate:
            continue
        key = candidate.casefold()
        if key in seen:
            continue
        seen.add(key)
        match_images.append(candidate)
    return match_images


def _acr_provider_files(
    server: str | None,
    additional_servers: Sequence[str] = (),
) -> list[dict[str, object]]:
    match_images = _acr_match_images(server, additional_servers)
    if not match_images:
        return []
    return [{
        "path": _ACR_PROVIDER_CONFIG,
        "owner": "root:root",
        "permissions": "0644",
        "content": json.dumps({
            "apiVersion": "kubelet.config.k8s.io/v1",
            "kind": "CredentialProviderConfig",
            "providers": [{
                "name": "acr-credential-provider",
                "matchImages": match_images,
                "defaultCacheDuration": "10m",
                "apiVersion": "credentialprovider.kubelet.k8s.io/v1",
                "args": ["/etc/kubernetes/azure.json"],
            }],
        }),
    }]


def _node_registration(
    *,
    node_type: str | None = None,
    acr_server: str | None = None,
    additional_acr_servers: Sequence[str] = (),
) -> dict[str, object]:
    extra_args: dict[str, str] = {"cloud-provider": "external"}
    if _acr_match_images(acr_server, additional_acr_servers):
        extra_args.update({
            "image-credential-provider-bin-dir": _ACR_PROVIDER_DIR,
            "image-credential-provider-config": _ACR_PROVIDER_CONFIG,
        })
    if node_type is not None:
        extra_args["node-labels"] = f"slinky.slurm.net/node-type={node_type}"
    registration: dict[str, object] = {
        "name": '{{ ds.meta_data["local_hostname"] }}',
        "kubeletExtraArgs": extra_args,
    }
    if node_type == CONTROLLER_NODE_TYPE:
        registration["taints"] = [controller_taint()]
    return registration


def _ssh_users(
    *,
    ssh_username: str,
    ssh_authorized_keys: tuple[str, ...],
) -> list[dict[str, object]]:
    if not ssh_authorized_keys:
        return []
    return [
        {
            "name": ssh_username,
            "sshAuthorizedKeys": list(ssh_authorized_keys),
        }
    ]


def _kubeadm_control_plane_spec(
    *,
    node: AzureBYONodePoolSpec,
    cluster_name: str,
    control_plane_name: str,
    kubernetes_version: str,
    acr_server: str | None = None,
    additional_acr_servers: Sequence[str] = (),
    ssh_username: str = "capi",
    ssh_authorized_keys: tuple[str, ...] = (),
) -> dict[str, object]:
    has_acr_provider = bool(_acr_match_images(acr_server, additional_acr_servers))
    kubeadm_config_spec: dict[str, object] = {
        "clusterConfiguration": {
            "apiServer": {
                "extraArgs": {
                    "feature-gates": NATIVE_WORKLOAD_FEATURE_GATES,
                    "runtime-config": NATIVE_WORKLOAD_RUNTIME_CONFIG,
                }
            },
            "controllerManager": {
                "extraArgs": {
                    "allocate-node-cidrs": "false",
                    "cloud-provider": "external",
                    "cluster-name": cluster_name,
                    "feature-gates": NATIVE_WORKLOAD_FEATURE_GATES,
                }
            },
            "scheduler": {
                "extraArgs": {
                    "feature-gates": NATIVE_WORKLOAD_SCHEDULER_FEATURE_GATES,
                }
            },
        },
        "files": [
            _cloud_config_file(
                secret_name=f"{control_plane_name}-azure-json",
                key="control-plane-azure.json",
            ),
            *_kubernetes_install_files(node, kubernetes_version),
            *_acr_provider_files(acr_server, additional_acr_servers),
        ],
        "initConfiguration": {
            "nodeRegistration": _node_registration(
                acr_server=acr_server,
                additional_acr_servers=additional_acr_servers,
            )
        },
        "joinConfiguration": {
            "nodeRegistration": _node_registration(
                acr_server=acr_server,
                additional_acr_servers=additional_acr_servers,
            )
        },
        "preKubeadmCommands": [
            (
                "if [ -f /tmp/kubeadm.yaml ] || "
                "[ -f /run/kubeadm/kubeadm.yaml ]; then "
                f"echo '127.0.0.1 apiserver.{cluster_name}.capz.io apiserver' "
                ">> /etc/hosts; fi"
            ),
            *_kubernetes_install_commands(node, kubernetes_version),
            *([_INSTALL_ACR_PROVIDER] if has_acr_provider else []),
        ],
        "postKubeadmCommands": [
            (
                "if [ -f /tmp/kubeadm-join-config.yaml ] || "
                "[ -f /run/kubeadm/kubeadm-join-config.yaml ]; then "
                f"echo '127.0.0.1 apiserver.{cluster_name}.capz.io apiserver' "
                ">> /etc/hosts; fi"
            )
        ],
    }
    ssh_users = _ssh_users(
        ssh_username=ssh_username,
        ssh_authorized_keys=ssh_authorized_keys,
    )
    if ssh_users:
        kubeadm_config_spec["users"] = ssh_users

    return {
        "replicas": node.replicas,
        "version": kubernetes_version,
        "machineTemplate": {
            "infrastructureRef": _object_ref(
                _INFRASTRUCTURE_API_VERSION,
                "AzureMachineTemplate",
                control_plane_name,
            ),
        },
        "kubeadmConfigSpec": kubeadm_config_spec,
    }


def _worker_pool_match_labels(
    *,
    cluster_name: str,
    node: AzureBYONodePoolSpec,
) -> dict[str, str]:
    return {
        **worker_labels(cluster_name, node.node_type),
        f"{cluster_name}.worker": node.name,
    }


def _machine_deployment_spec(
    *,
    node: AzureBYONodePoolSpec,
    cluster_name: str,
    worker_name: str,
    kubernetes_version: str,
    node_drain_timeout: str | None = None,
) -> dict[str, object]:
    labels = _worker_pool_match_labels(cluster_name=cluster_name, node=node)
    autoscaler_annotations = _autoscaler_annotations(node.autoscaler_bounds)
    machine_spec: dict[str, object] = {
        "clusterName": cluster_name,
        "version": kubernetes_version,
        **(
            {"failureDomain": node.failure_domain}
            if node.failure_domain is not None
            else {}
        ),
        **(
            {"nodeDrainTimeout": node_drain_timeout}
            if node_drain_timeout is not None
            else {}
        ),
        "bootstrap": {
            "configRef": _object_ref(
                _BOOTSTRAP_API_VERSION,
                "KubeadmConfigTemplate",
                worker_name,
            )
        },
        "infrastructureRef": _object_ref(
            _INFRASTRUCTURE_API_VERSION,
            "AzureMachineTemplate",
            worker_name,
        ),
    }
    return {
        "clusterName": cluster_name,
        "replicas": node.replicas,
        "selector": {"matchLabels": labels},
        "template": {
            "metadata": {
                "labels": labels,
                **(
                    {"annotations": autoscaler_annotations}
                    if autoscaler_annotations
                    else {}
                ),
            },
            "spec": machine_spec,
        },
    }


def _machine_health_check_spec(
    *,
    node: AzureBYONodePoolSpec,
    cluster_name: str,
    config: AzureBYOMachineHealthCheckConfig,
) -> dict[str, object]:
    return {
        "clusterName": cluster_name,
        "selector": {
            "matchLabels": _worker_pool_match_labels(
                cluster_name=cluster_name,
                node=node,
            )
        },
        "nodeStartupTimeout": config.node_startup_timeout,
        "maxUnhealthy": config.max_unhealthy,
        "unhealthyConditions": [
            {
                "type": "Ready",
                "status": "False",
                "timeout": config.unhealthy_timeout,
            },
            {
                "type": "Ready",
                "status": "Unknown",
                "timeout": config.unhealthy_timeout,
            },
            {
                "type": NODE_HEALTH_CONDITION_TYPE,
                "status": "False",
                "timeout": config.hardware_unhealthy_timeout,
            },
        ],
    }


def _kubeadm_config_template_spec(
    *,
    node: AzureBYONodePoolSpec,
    worker_name: str,
    kubernetes_version: str,
    acr_server: str | None = None,
    additional_acr_servers: Sequence[str] = (),
    ssh_username: str = "capi",
    ssh_authorized_keys: tuple[str, ...] = (),
) -> dict[str, object]:
    has_acr_provider = bool(_acr_match_images(acr_server, additional_acr_servers))
    template_spec: dict[str, object] = {
        "files": [
            _cloud_config_file(
                secret_name=f"{worker_name}-azure-json",
                key="worker-node-azure.json",
            ),
            *_kubernetes_install_files(node, kubernetes_version),
            *_acr_provider_files(acr_server, additional_acr_servers),
        ],
        "joinConfiguration": {
            "nodeRegistration": _node_registration(
                node_type=node.node_type,
                acr_server=acr_server,
                additional_acr_servers=additional_acr_servers,
            )
        },
    }
    pre_kubeadm_commands = [
        *_kubernetes_install_commands(node, kubernetes_version),
        *([_INSTALL_ACR_PROVIDER] if has_acr_provider else []),
    ]
    if pre_kubeadm_commands:
        template_spec["preKubeadmCommands"] = pre_kubeadm_commands
    ssh_users = _ssh_users(
        ssh_username=ssh_username,
        ssh_authorized_keys=ssh_authorized_keys,
    )
    if ssh_users:
        template_spec["users"] = ssh_users

    return {
        "template": {
            "spec": template_spec,
        }
    }


def _decode_secret_data_value(data: Mapping[str, str], key: str) -> str:
    encoded_value = data.get(key)
    if not encoded_value:
        raise KeyError(f"Secret data[{key!r}] is missing")
    return base64.b64decode(encoded_value).decode("utf-8")


def _resource_group_args(
    *,
    instance: str,
    location: str,
    additional_tags: Mapping[str, str],
) -> azure_native.resources.ResourceGroupArgs:
    return azure_native.resources.ResourceGroupArgs(
        resource_group_name=_resource_group_name(instance),
        location=location,
        tags=dict(additional_tags),
    )


def _vmss_flex_args(
    *,
    instance: str,
    location: str,
    resource_group: pulumi.Input[str],
    additional_tags: Mapping[str, str],
    zone: str | None = None,
) -> azure_native.compute.VirtualMachineScaleSetArgs:
    """Azure Native inputs for an empty Flex placement container.

    The VMSS intentionally has no virtual-machine profile. CAPZ creates each
    AzureMachine independently and attaches it through the upstream
    ``virtualMachineScaleSetID`` field.

    A single fault domain keeps its VMs in one InfiniBand partition. Leaving the zone
    unset lets Azure choose one that offers the VM size; zones differ by VM size, and
    their numbers differ by subscription.
    """
    return azure_native.compute.VirtualMachineScaleSetArgs(
        resource_group_name=resource_group,
        vm_scale_set_name=_vmss_flex_name(instance),
        location=location,
        orchestration_mode=_FLEX_ORCHESTRATION_MODE,
        platform_fault_domain_count=_DEFAULT_PLATFORM_FAULT_DOMAIN_COUNT,
        zones=[zone] if zone is not None else None,
        tags=dict(additional_tags),
    )


class AzureBYOWorkloadClusterInfrastructure(pulumi.ComponentResource):
    """Create Azure resources that CAPZ consumes as BYO worker infrastructure."""

    resource_group_id: pulumi.Output[str]
    resource_group_name: pulumi.Output[str]
    vmss_flex_id: pulumi.Output[str]
    vmss_flex_name: pulumi.Output[str]
    byo_subnet: pulumi.Output[AzureBYOSubnet]
    cluster_name: pulumi.Output[str]
    control_plane_name: pulumi.Output[str]
    worker_machine_deployment_names: list[pulumi.Output[str]]
    machine_health_check_names: list[pulumi.Output[str]]
    control_plane_ready: pulumi.Output[bool]
    workload_kubeconfig: pulumi.Output[str]
    workload_provider: k8s.Provider
    azure_cloud_provider_chart_version: pulumi.Output[str]
    azure_cloud_provider_status: pulumi.Output[object]
    calico_chart_version: pulumi.Output[str]
    calico_status: pulumi.Output[object]
    local_path_storage_class_name: pulumi.Output[str]
    cluster_autoscaler: pulumi.Output[ClusterAPIAutoscalerOutputs] | None
    workload_cluster_ready: pulumi.Output[bool]

    def __init__(
        self,
        name: str,
        *,
        instance: str,
        subscription_id: str,
        tenant_id: pulumi.Input[str],
        client_id: pulumi.Input[str],
        node_identity_resource_id: pulumi.Input[str] | None = None,
        identity_name: pulumi.Input[str],
        identity_namespace: pulumi.Input[str],
        location: str,
        resource_group_name: str | None = None,
        additional_tags: Mapping[str, str],
        byo_subnet: AzureBYOSubnet | None = None,
        kubernetes_version: str,
        acr_server: str | None = None,
        additional_acr_servers: Sequence[str] = (),
        ssh_username: str = "capi",
        ssh_authorized_keys: tuple[str, ...] = (),
        node_pools: tuple[AzureBYONodePoolSpec, ...],
        machine_health_check: AzureBYOMachineHealthCheckConfig | None = None,
        provider: k8s.Provider | None = None,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            "ca4s:workload:AzureBYOWorkloadClusterInfrastructure",
            name,
            props={},
            opts=opts,
        )

        controller_node, worker_nodes = _partition_node_pools(node_pools)
        flex_zones = {node.failure_domain for node in worker_nodes if node.attach_to_flex}
        if len(flex_zones) > 1:
            raise ValueError("node pools attached to the Flex VMSS must share one zone")
        _validate_node_pool_names(instance, node_pools)
        if byo_subnet is None:
            raise ValueError(
                "azure-byo requires an explicit or auto-discovered VNet/subnet"
            )

        azure_provider = azure_native.Provider(
            "azure-native",
            subscription_id=subscription_id,
            tenant_id=tenant_id,
            client_id=client_id,
            use_msi=True,
            opts=pulumi.ResourceOptions(parent=self),
        )
        if resource_group_name is None:
            resource_group_resource = azure_native.resources.ResourceGroup(
                "resource-group",
                _resource_group_args(
                    instance=instance,
                    location=location,
                    additional_tags=additional_tags,
                ),
                opts=pulumi.ResourceOptions(
                    parent=self,
                    provider=azure_provider,
                ),
            )
            resource_group_name_output = resource_group_resource.name
            resource_group_id = resource_group_resource.id
            resource_group_dependencies: list[pulumi.Input[pulumi.Resource]] = [
                resource_group_resource
            ]
        else:
            existing_resource_group = azure_native.resources.get_resource_group_output(
                resource_group_name=resource_group_name,
                opts=pulumi.InvokeOutputOptions(
                    parent=self,
                    provider=azure_provider,
                ),
            )
            resource_group_name_output = existing_resource_group.name
            resource_group_id = existing_resource_group.id
            resource_group_dependencies = []
        flex = azure_native.compute.VirtualMachineScaleSet(
            "vmss-flex",
            _vmss_flex_args(
                instance=instance,
                location=location,
                resource_group=resource_group_name_output,
                additional_tags=additional_tags,
                zone=next(iter(flex_zones), None),
            ),
            opts=pulumi.ResourceOptions(
                parent=self,
                provider=azure_provider,
                delete_before_replace=True,
                replace_on_changes=[
                    "orchestrationMode",
                    "platformFaultDomainCount",
                    "zones",
                ],
                custom_timeouts=pulumi.CustomTimeouts(
                    create="30m",
                    update="30m",
                    delete="30m",
                ),
            ),
        )

        cluster_name = _cluster_name(instance)
        control_plane_name = _resource_name(instance, controller_node.name)
        fallback_identity_provider_id = (
            pulumi.Output.concat(_AZURE_PROVIDER_ID_PREFIX, node_identity_resource_id)
            if node_identity_resource_id is not None
            else None
        )

        def pool_identity_provider_ids(
            node: AzureBYONodePoolSpec,
        ) -> list[pulumi.Input[str]]:
            if node.identity_resource_ids:
                return [
                    f"{_AZURE_PROVIDER_ID_PREFIX}{resource_id}"
                    for resource_id in node.identity_resource_ids
                ]
            if fallback_identity_provider_id is None:
                raise ValueError(
                    f"node pool {node.name!r} requires identity_resource_ids when "
                    "no fallback runner UAMI resource ID is available"
                )
            return [fallback_identity_provider_id]

        subnet_dependencies: list[pulumi.Input[pulumi.Resource]] = []
        if byo_subnet.create:
            subnet_resource = AllocatedAzureSubnet(
                "cluster-subnet",
                subscription_id=byo_subnet.subscription_id,
                vnet_resource_group=byo_subnet.vnet_resource_group,
                vnet_name=byo_subnet.vnet_name,
                subnet_name=byo_subnet.subnet_name,
                prefix_length=byo_subnet.prefix_length,
                requested_address_prefix=byo_subnet.address_prefix,
                reserved_prefixes=(_POD_CIDR, _SERVICE_CIDR),
                client_id=client_id,
                opts=pulumi.ResourceOptions(parent=self),
            )
            subnet_dependencies = [subnet_resource]
            resolved_byo_subnet: pulumi.Output[AzureBYOSubnet] = pulumi.Output.all(
                subnet_id=subnet_resource.subnet_id,
                address_prefix=subnet_resource.address_prefix,
            ).apply(
                lambda values: byo_subnet.model_copy(
                    update={
                        "subnet_id": values["subnet_id"],
                        "address_prefix": values["address_prefix"],
                    }
                )
            )
            azure_cluster_spec: pulumi.Input[dict[str, object]] = pulumi.Output.all(
                identity_name=identity_name,
                identity_namespace=identity_namespace,
                resource_group=resource_group_name_output,
                subnet=resolved_byo_subnet,
            ).apply(
                lambda values: _azure_cluster_spec(
                    cluster_name=cluster_name,
                    identity_name=values["identity_name"],
                    identity_namespace=values["identity_namespace"],
                    location=location,
                    resource_group=values["resource_group"],
                    subscription_id=subscription_id,
                    subnet=values["subnet"],
                    additional_tags=additional_tags,
                )
            )
        else:
            resolved_byo_subnet = pulumi.Output.from_input(byo_subnet)
            azure_cluster_spec = _azure_cluster_spec(
                cluster_name=cluster_name,
                identity_name=identity_name,
                identity_namespace=identity_namespace,
                location=location,
                resource_group=resource_group_name_output,
                subscription_id=subscription_id,
                subnet=byo_subnet,
                additional_tags=additional_tags,
            )

        def child_options(
            *,
            depends_on: list[pulumi.Input[pulumi.Resource]] | None = None,
            capi_lifecycle: bool = False,
            ignore_changes: list[str] | None = None,
            deleted_with: pulumi.Resource | None = None,
        ) -> pulumi.ResourceOptions:
            return pulumi.ResourceOptions(
                parent=self,
                provider=provider,
                depends_on=depends_on,
                ignore_changes=ignore_changes,
                deleted_with=deleted_with,
                custom_timeouts=(
                    pulumi.CustomTimeouts(
                        create=_CAPI_LIFECYCLE_TIMEOUT,
                        update=_CAPI_LIFECYCLE_TIMEOUT,
                        delete=_CAPI_LIFECYCLE_TIMEOUT,
                    )
                    if capi_lifecycle
                    else None
                ),
            )

        cluster = k8s.apiextensions.CustomResource(
            "cluster",
            api_version=_CAPI_API_VERSION,
            kind="Cluster",
            metadata={
                "name": cluster_name,
                "namespace": _NAMESPACE,
                "annotations": _cluster_annotations(),
                "labels": {"cloud-provider": "azure"},
            },
            spec=_cluster_spec(cluster_name=cluster_name, control_plane_name=control_plane_name),
            opts=child_options(
                depends_on=[*resource_group_dependencies, *subnet_dependencies, flex],
                capi_lifecycle=True,
            ),
        )
        azure_cluster = k8s.apiextensions.CustomResource(
            "azure-cluster",
            api_version=_INFRASTRUCTURE_API_VERSION,
            kind="AzureCluster",
            metadata={
                "name": cluster_name,
                "namespace": _NAMESPACE,
                "annotations": background_delete_annotations(),
            },
            spec=azure_cluster_spec,
            opts=child_options(
                depends_on=[cluster],
                deleted_with=cluster,
                # CAPZ reconciles unmanaged BYO VNet cidrBlocks to the live VNet
                # address space after initial webhook validation.
                ignore_changes=["spec.networkSpec.vnet.cidrBlocks"],
                capi_lifecycle=True,
            ),
        )
        azure_cluster_ready = k8s.apiextensions.CustomResourcePatch(
            "azure-cluster-ready",
            api_version=_INFRASTRUCTURE_API_VERSION,
            kind="AzureCluster",
            metadata={
                "name": cluster_name,
                "namespace": _NAMESPACE,
                "annotations": pulumi_wait_for("condition=Ready"),
            },
            opts=child_options(depends_on=[azure_cluster], capi_lifecycle=True),
        )
        control_plane_machine_template = k8s.apiextensions.CustomResource(
            "control-plane-machine-template",
            api_version=_INFRASTRUCTURE_API_VERSION,
            kind="AzureMachineTemplate",
            metadata={"name": control_plane_name, "namespace": _NAMESPACE},
            spec=_machine_template_spec(
                node=controller_node,
                subnet_name=byo_subnet.subnet_name,
                node_identity_provider_ids=pool_identity_provider_ids(controller_node),
                additional_tags=additional_tags,
            ),
            opts=child_options(
                depends_on=[azure_cluster_ready], capi_lifecycle=True
            ),
        )
        control_plane = k8s.apiextensions.CustomResource(
            "control-plane",
            api_version=_CONTROL_PLANE_API_VERSION,
            kind="KubeadmControlPlane",
            metadata={
                "name": control_plane_name,
                "namespace": _NAMESPACE,
                "annotations": _control_plane_annotations(),
            },
            spec=_kubeadm_control_plane_spec(
                node=controller_node,
                cluster_name=cluster_name,
                control_plane_name=control_plane_name,
                kubernetes_version=kubernetes_version,
                acr_server=acr_server,
                additional_acr_servers=additional_acr_servers,
                ssh_username=ssh_username,
                ssh_authorized_keys=ssh_authorized_keys,
            ),
            opts=child_options(
                depends_on=[
                    cluster,
                    azure_cluster_ready,
                    control_plane_machine_template,
                ],
                deleted_with=cluster,
                capi_lifecycle=True,
            ),
        )
        control_plane_ready = k8s.apiextensions.CustomResourcePatch(
            "control-plane-ready",
            api_version=_CONTROL_PLANE_READY_API_VERSION,
            kind="KubeadmControlPlane",
            metadata={
                "name": control_plane_name,
                "namespace": _NAMESPACE,
                "annotations": _control_plane_ready_annotations(),
            },
            opts=child_options(
                depends_on=[control_plane],
                capi_lifecycle=True,
            ),
        )
        mhc_config = machine_health_check or AzureBYOMachineHealthCheckConfig()
        worker_machine_deployments: list[k8s.apiextensions.CustomResource] = []
        worker_names: list[str] = []
        machine_health_check_names: list[str] = []
        for worker_node in worker_nodes:
            worker_name = _resource_name(instance, worker_node.name)
            worker_names.append(worker_name)
            autoscaler_annotations = _autoscaler_annotations(
                worker_node.autoscaler_bounds
            )
            template_dependencies: list[pulumi.Input[pulumi.Resource]] = [
                azure_cluster_ready
            ]
            if worker_node.attach_to_flex:
                template_dependencies.append(flex)
            worker_machine_template = k8s.apiextensions.CustomResource(
                f"{worker_node.name}-machine-template",
                api_version=_INFRASTRUCTURE_API_VERSION,
                kind="AzureMachineTemplate",
                metadata={"name": worker_name, "namespace": _NAMESPACE},
                spec=_machine_template_spec(
                    node=worker_node,
                    subnet_name=byo_subnet.subnet_name,
                    node_identity_provider_ids=pool_identity_provider_ids(worker_node),
                    virtual_machine_scale_set_id=(
                        flex.id if worker_node.attach_to_flex else None
                    ),
                    additional_tags=additional_tags,
                ),
                opts=child_options(
                    depends_on=template_dependencies, capi_lifecycle=True
                ),
            )
            worker_bootstrap_template = k8s.apiextensions.CustomResource(
                f"{worker_node.name}-bootstrap-template",
                api_version=_BOOTSTRAP_API_VERSION,
                kind="KubeadmConfigTemplate",
                metadata={"name": worker_name, "namespace": _NAMESPACE},
                spec=_kubeadm_config_template_spec(
                    node=worker_node,
                    worker_name=worker_name,
                    kubernetes_version=kubernetes_version,
                    acr_server=acr_server,
                    additional_acr_servers=additional_acr_servers,
                    ssh_username=ssh_username,
                    ssh_authorized_keys=ssh_authorized_keys,
                ),
                opts=child_options(
                    depends_on=[cluster, azure_cluster_ready],
                    capi_lifecycle=True,
                ),
            )
            worker_machine_deployment = k8s.apiextensions.CustomResource(
                f"{worker_node.name}-machine-deployment",
                api_version=_CAPI_API_VERSION,
                kind="MachineDeployment",
                metadata={
                    "name": worker_name,
                    "namespace": _NAMESPACE,
                    "labels": machine_deployment_labels(
                        cluster_name,
                        worker_node.node_type,
                        autoscaler_enabled=(
                            worker_node.autoscaler_bounds is not None
                        ),
                    ),
                    "annotations": background_delete_annotations(
                        autoscaler_annotations
                    ),
                },
                spec=_machine_deployment_spec(
                    node=worker_node,
                    cluster_name=cluster_name,
                    worker_name=worker_name,
                    kubernetes_version=kubernetes_version,
                    node_drain_timeout=(
                        mhc_config.node_drain_timeout
                        if mhc_config.enabled
                        and worker_node.node_type == COMPUTE_NODE_TYPE
                        else None
                    ),
                ),
                opts=child_options(
                    depends_on=[
                        cluster,
                        control_plane,
                        worker_machine_template,
                        worker_bootstrap_template,
                    ],
                    deleted_with=cluster if worker_node.node_type == CONTROLLER_NODE_TYPE else None,
                    capi_lifecycle=True,
                    ignore_changes=(
                        ["spec.replicas"]
                        if worker_node.autoscaler_bounds is not None
                        else None
                    ),
                ),
            )
            worker_machine_deployments.append(worker_machine_deployment)
            if mhc_config.enabled and worker_node.node_type == COMPUTE_NODE_TYPE:
                mhc_name = f"{worker_name}-mhc"
                k8s.apiextensions.CustomResource(
                    f"{worker_node.name}-machine-health-check",
                    api_version=_CAPI_API_VERSION,
                    kind="MachineHealthCheck",
                    metadata={
                        "name": mhc_name,
                        "namespace": _NAMESPACE,
                        "annotations": background_delete_annotations(),
                    },
                    spec=_machine_health_check_spec(
                        node=worker_node,
                        cluster_name=cluster_name,
                        config=mhc_config,
                    ),
                    opts=child_options(
                        depends_on=[cluster, worker_machine_deployment],
                        deleted_with=cluster,
                        capi_lifecycle=True,
                    ),
                )
                machine_health_check_names.append(mhc_name)
        workload_kubeconfig_secret = k8s.core.v1.Secret.get(
            "workload-kubeconfig-secret",
            id=f"{_NAMESPACE}/{cluster_name}-kubeconfig",
            opts=child_options(depends_on=[control_plane_ready]),
        )
        workload_kubeconfig = pulumi.Output.secret(
            workload_kubeconfig_secret.data.apply(
                lambda data: _decode_secret_data_value(
                    data,
                    _WORKLOAD_KUBECONFIG_SECRET_KEY,
                )
            )
        )
        workload_provider = k8s.Provider(
            "workload-k8s",
            kubeconfig=workload_kubeconfig,
            delete_unreachable=True,
            upsert_existing_objects=True,
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[workload_kubeconfig_secret],
            ),
        )
        azure_cloud_provider = AzureCloudProvider(
            "azure-cloud-provider",
            cluster_name=cluster_name,
            pod_cidr=_POD_CIDR,
            provider=workload_provider,
            depends_on=[workload_kubeconfig_secret],
            opts=pulumi.ResourceOptions(parent=self),
        )
        calico = CalicoCNI(
            "calico-vxlan",
            pod_cidr=_POD_CIDR,
            provider=workload_provider,
            depends_on=[azure_cloud_provider],
            opts=pulumi.ResourceOptions(parent=self),
        )
        local_path_storage = LocalPathStorage(
            "local-path-storage",
            provider=workload_provider,
            depends_on=[azure_cloud_provider, calico],
            opts=pulumi.ResourceOptions(parent=self),
        )
        cluster_autoscaler_enabled = any(
            worker.autoscaler_bounds is not None for worker in worker_nodes
        )
        cluster_autoscaler: ClusterAPIAutoscaler | None = None
        if cluster_autoscaler_enabled:
            cluster_autoscaler = ClusterAPIAutoscaler(
                "cluster-autoscaler",
                instance=instance,
                cluster_name=cluster_name,
                workload_kubeconfig=workload_kubeconfig,
                provider=provider,
                depends_on=[
                    workload_kubeconfig_secret,
                    *worker_machine_deployments,
                ],
                opts=pulumi.ResourceOptions(parent=self),
            )
        cluster_control_plane_available = k8s.apiextensions.CustomResourcePatch(
            "cluster-control-plane-available",
            api_version=_CAPI_API_VERSION,
            kind="Cluster",
            metadata={
                "name": cluster_name,
                "namespace": _NAMESPACE,
                "annotations": pulumi_wait_for(_WAIT_FOR_CONTROL_PLANE_AVAILABLE),
            },
            opts=child_options(
                depends_on=[azure_cloud_provider, calico, local_path_storage],
                capi_lifecycle=True,
            ),
        )
        worker_available = [
            k8s.apiextensions.CustomResourcePatch(
                f"{worker_node.name}-machine-deployment-available",
                api_version=_CAPI_API_VERSION,
                kind="MachineDeployment",
                metadata={
                    "name": worker_name,
                    "namespace": _NAMESPACE,
                    "annotations": pulumi_wait_for("condition=Available"),
                },
                opts=child_options(
                    depends_on=[
                        worker_machine_deployment,
                        azure_cloud_provider,
                        calico,
                        local_path_storage,
                    ],
                    capi_lifecycle=True,
                ),
            )
            for worker_node, worker_name, worker_machine_deployment in zip(
                worker_nodes,
                worker_names,
                worker_machine_deployments,
                strict=True,
            )
        ]

        self.resource_group_id = resource_group_id
        self.resource_group_name = resource_group_name_output
        self.vmss_flex_id = flex.id
        self.vmss_flex_name = flex.name
        self.byo_subnet = resolved_byo_subnet
        self.cluster_name = pulumi.Output.from_input(cluster_name)
        self.control_plane_name = pulumi.Output.from_input(control_plane_name)
        self.worker_machine_deployment_names = [
            pulumi.Output.from_input(worker_name) for worker_name in worker_names
        ]
        self.machine_health_check_names = [
            pulumi.Output.from_input(mhc_name)
            for mhc_name in machine_health_check_names
        ]
        self.control_plane_ready = cluster_control_plane_available.id.apply(
            lambda _: True
        )
        self.workload_kubeconfig = workload_kubeconfig
        self.workload_provider = workload_provider
        self.azure_cloud_provider_chart_version = azure_cloud_provider.chart_version
        self.azure_cloud_provider_status = azure_cloud_provider.status
        self.calico_chart_version = calico.version
        self.calico_status = calico.status
        self.local_path_storage_class_name = local_path_storage.storage_class_name
        self.cluster_autoscaler = (
            cluster_autoscaler.outputs if cluster_autoscaler is not None else None
        )
        self.workload_cluster_ready = pulumi.Output.all(
            *[worker.id for worker in worker_available]
        ).apply(lambda _: True)
        self.register_outputs(
            {
                "resource_group_id": self.resource_group_id,
                "resource_group_name": self.resource_group_name,
                "vmss_flex_id": self.vmss_flex_id,
                "vmss_flex_name": self.vmss_flex_name,
                "byo_subnet": self.byo_subnet.apply(
                    lambda value: value.model_dump()
                ),
                "cluster_name": self.cluster_name,
                "control_plane_name": self.control_plane_name,
                "worker_machine_deployment_names": (
                    self.worker_machine_deployment_names
                ),
                "machine_health_check_names": self.machine_health_check_names,
                "control_plane_ready": self.control_plane_ready,
                "azure_cloud_provider_chart_version": (
                    self.azure_cloud_provider_chart_version
                ),
                "azure_cloud_provider_status": self.azure_cloud_provider_status,
                "calico_chart_version": self.calico_chart_version,
                "calico_status": self.calico_status,
                "local_path_storage_class_name": (
                    self.local_path_storage_class_name
                ),
                "cluster_autoscaler": (
                    self.cluster_autoscaler.apply(
                        lambda outputs: outputs.model_dump()
                    )
                    if self.cluster_autoscaler is not None
                    else None
                ),
                "workload_cluster_ready": self.workload_cluster_ready,
            }
        )
