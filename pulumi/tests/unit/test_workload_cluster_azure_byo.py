# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Azure BYO workload-class config and empty Flex VMSS tests."""

from __future__ import annotations

import json
import base64
import subprocess
from typing import Any, cast

import pytest
import pulumi

from localenv import AzureHostNetwork, AzureResourcePlacement
import stacks.workload_cluster.workload_cluster_class_azure_byo as azure_byo_module
import stacks.workload_cluster.workload_cluster_infrastructure_azure_byo as infrastructure_module
from stacks.workload_cluster.workload_cluster_class_azure_byo import (
    AzureBYOSubnetConfig,
    AzureBYOVNetConfig,
    AzureBYOWorkloadClusterConfig,
    AzureBYOWorkloadSpec,
    _default_keda_scaled_node_sets,
    _default_node_pools,
    _default_slurm_node_sets,
    _explicit_byo_subnet,
    _resolve_byo_subnet,
    _resolve_resource_group,
)
from stacks.workload_cluster.workload_cluster_deployments import (
    KEDANodeSetScalerSpec,
    _slurm_values,
)
from stacks.workload_cluster.workload_cluster_infrastructure import (
    controller_taint,
)
from stacks.workload_cluster.workload_cluster_infrastructure_azure_byo import (
    _CONTROL_PLANE_READY_API_VERSION,
    _WAIT_FOR_CONTROL_PLANE_AVAILABLE,
    AzureBYONodePoolSpec,
    AzureBYOSubnet,
    _api_server_private_ip,
    _autoscaler_annotations,
    _cluster_annotations,
    _control_plane_annotations,
    _control_plane_ready_annotations,
    _azure_cluster_spec,
    _cluster_spec,
    _kubeadm_config_template_spec,
    _kubeadm_control_plane_spec,
    _machine_deployment_spec,
    _machine_template_spec,
    _partition_node_pools,
    _resource_name,
    _resource_group_args,
    _resource_group_name,
    _validate_node_pool_names,
    _vmss_flex_args,
    _vmss_flex_name,
)
from stacks.kubernetes_annotations import (
    DELETE_PROPAGATION_BACKGROUND,
    PULUMI_DELETION_PROPAGATION_POLICY_ANNOTATION,
    PULUMI_SKIP_AWAIT_ANNOTATION,
    PULUMI_WAIT_FOR_ANNOTATION,
)


_SUBSCRIPTION_ID = "44444444-4444-4444-4444-444444444444"
_OTHER_SUBSCRIPTION_ID = "55555555-5555-5555-5555-555555555555"


def test_default_kubernetes_patch_matches_published_capz_gallery() -> None:
    parameters = AzureBYOWorkloadSpec(
        subscription_id=_SUBSCRIPTION_ID,
        location="westus2",
    )
    assert parameters.kubernetes_version == "v1.37.4"


def _controller_node() -> AzureBYONodePoolSpec:
    return AzureBYONodePoolSpec(
        name="control-plane",
        node_type="controller",
        vm_size="Standard_D2as_v5",
        replicas=1,
        kubernetes_control_plane=True,
    )


def _compute_node() -> AzureBYONodePoolSpec:
    return AzureBYONodePoolSpec(
        name="compute",
        node_type="compute",
        vm_size="Standard_D2as_v5",
        replicas=1,
        attach_to_flex=True,
        autoscaler_bounds=(1, 10),
    )


def _head_node() -> AzureBYONodePoolSpec:
    return AzureBYONodePoolSpec(
        name="head",
        node_type="controller",
        vm_size="Standard_D2as_v5",
        replicas=1,
    )


def test_byo_cluster_owns_controller_deletion_before_flex_cleanup(monkeypatch) -> None:
    resources = {}
    options = {}

    class Mocks(pulumi.runtime.Mocks):
        def new_resource(self, args):
            resources[args.name] = args
            outputs = dict(args.inputs)
            outputs.setdefault("name", args.name)
            if args.typ == "kubernetes:core/v1:Secret":
                outputs["data"] = {"value": base64.b64encode(b"{}").decode()}
            return args.name, outputs

        def call(self, args):
            raise AssertionError(f"unexpected invoke: {args.token}")

    def record(args):
        options[args.name] = args.opts

    class Addon(pulumi.ComponentResource):
        def __init__(self, name, **kwargs):
            super().__init__("test:Addon", name, opts=kwargs.get("opts"))
            self.chart_version = pulumi.Output.from_input("test")
            self.version = pulumi.Output.from_input("test")
            self.status = pulumi.Output.from_input("ready")
            self.storage_class_name = pulumi.Output.from_input("local-path")

    for component in ("AzureCloudProvider", "CalicoCNI", "LocalPathStorage"):
        monkeypatch.setattr(infrastructure_module, component, Addon)
    pulumi.runtime.set_mocks(Mocks())

    @pulumi.runtime.test
    def check():
        infrastructure = infrastructure_module.AzureBYOWorkloadClusterInfrastructure(
            "infrastructure", instance="test", subscription_id=_SUBSCRIPTION_ID,
            tenant_id="tenant", client_id="client", node_identity_resource_id="/identities/nodes",
            identity_name="identity", identity_namespace="default", location="westus2",
            additional_tags={}, byo_subnet=AzureBYOSubnet.from_host_network(_host_network()),
            kubernetes_version="v1.36.1",
            node_pools=(_controller_node(), _head_node(), _compute_node().model_copy(update={"autoscaler_bounds": None})),
            opts=pulumi.ResourceOptions(transformations=[record]),
        )
        return infrastructure.workload_provider.urn

    check()
    cluster = options["head-machine-deployment"].deleted_with
    assert cluster is not None
    assert options["control-plane"].deleted_with is cluster
    assert options["azure-cluster"].deleted_with is cluster
    assert options["compute-machine-deployment"].deleted_with is None
    assert options["cluster"].deleted_with is None
    assert len(options["cluster"].depends_on) == 2
    assert resources["cluster"].inputs["metadata"]["annotations"][PULUMI_DELETION_PROPAGATION_POLICY_ANNOTATION] == "Background"
    assert not any(resource.typ == "azure-native:authorization:RoleAssignment" for resource in resources.values())


def test_cluster_lifecycle_annotations_defer_readiness_to_late_patch() -> None:
    assert _cluster_annotations() == {
        PULUMI_DELETION_PROPAGATION_POLICY_ANNOTATION: DELETE_PROPAGATION_BACKGROUND,
        PULUMI_SKIP_AWAIT_ANNOTATION: "true",
    }
    assert _WAIT_FOR_CONTROL_PLANE_AVAILABLE == "condition=ControlPlaneReady"


def test_control_plane_creation_defers_readiness_to_v1beta2_patch() -> None:
    assert _CONTROL_PLANE_READY_API_VERSION == (
        "controlplane.cluster.x-k8s.io/v1beta2"
    )
    assert _control_plane_annotations() == {
        PULUMI_DELETION_PROPAGATION_POLICY_ANNOTATION: DELETE_PROPAGATION_BACKGROUND,
        PULUMI_SKIP_AWAIT_ANNOTATION: "true",
    }
    assert _control_plane_ready_annotations() == {
        PULUMI_WAIT_FOR_ANNOTATION: "condition=Initialized",
    }


@pytest.fixture(autouse=True)
def _mock_local_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        azure_byo_module,
        "discover_azure_resource_placement",
        lambda *, raise_on_missing=False: AzureResourcePlacement(
            subscription_id=_SUBSCRIPTION_ID,
            location="westus2",
            resource_group="host-rg",
        ),
    )


def test_azure_byo_config_does_not_expose_resource_group_or_vmss() -> None:
    config = AzureBYOWorkloadClusterConfig(
        parameters=AzureBYOWorkloadSpec(
            subscription_id=_SUBSCRIPTION_ID,
            location="southcentralus",
            additional_tags={"Owner": "zheyushen"},
        )
    )

    assert config.to_config() == {
        "className": "azure-byo",
        "parameters": {
            "subscriptionId": _SUBSCRIPTION_ID,
            "location": "southcentralus",
            "additionalTags": {"Owner": "zheyushen"},
        },
    }


def test_azure_byo_config_serializes_auto_discovered_vnet_option() -> None:
    config = AzureBYOWorkloadClusterConfig(
        parameters=AzureBYOWorkloadSpec(
            subscription_id=_SUBSCRIPTION_ID,
            location="westus2",
            use_auto_discovered_vnet=True,
        )
    )

    assert config.to_config()["parameters"]["useAutoDiscoveredVnet"] is True


def test_azure_byo_config_serializes_discovered_resource_group_option() -> None:
    config = AzureBYOWorkloadClusterConfig(
        parameters=AzureBYOWorkloadSpec.model_validate(
            {
                "subscriptionId": _SUBSCRIPTION_ID,
                "location": "westus2",
                "useDiscoveredResourceGroup": True,
            }
        )
    )
    parameters = cast(dict[str, Any], config.to_config()["parameters"])

    assert parameters["useDiscoveredResourceGroup"] is True


def test_resolve_resource_group_owns_new_group_by_default() -> None:
    parameters = AzureBYOWorkloadSpec.model_validate(
        {"subscriptionId": _SUBSCRIPTION_ID, "location": "westus2"}
    )

    assert _resolve_resource_group(parameters) is None


def test_resolve_resource_group_uses_discovered_host_group() -> None:
    parameters = AzureBYOWorkloadSpec.model_validate(
        {
            "subscriptionId": _SUBSCRIPTION_ID,
            "location": "westus2",
            "useDiscoveredResourceGroup": True,
        }
    )

    assert _resolve_resource_group(parameters) == "host-rg"


def test_resolve_resource_group_rejects_subscription_mismatch() -> None:
    parameters = AzureBYOWorkloadSpec.model_validate(
        {
            "subscriptionId": _OTHER_SUBSCRIPTION_ID,
            "location": "westus2",
            "useDiscoveredResourceGroup": True,
        }
    )

    with pytest.raises(ValueError, match="subscription"):
        _resolve_resource_group(parameters)


def test_resolve_resource_group_allows_location_mismatch() -> None:
    parameters = AzureBYOWorkloadSpec.model_validate(
        {
            "subscriptionId": _SUBSCRIPTION_ID,
            "location": "eastus",
            "useDiscoveredResourceGroup": True,
        }
    )

    assert _resolve_resource_group(parameters) == "host-rg"


def test_azure_byo_config_serializes_ssh_authorized_keys() -> None:
    config = AzureBYOWorkloadClusterConfig(
        parameters=AzureBYOWorkloadSpec.model_validate(
            {
                "subscriptionId": _SUBSCRIPTION_ID,
                "location": "westus2",
                "sshUsername": "debugger",
                "sshAuthorizedKeys": (
                    "ssh-rsa AAAAfirst first@example.invalid",
                    "ssh-ed25519 AAAAsecond second@example.invalid",
                ),
            }
        )
    )
    parameters = cast(dict[str, Any], config.to_config()["parameters"])

    assert parameters["sshUsername"] == "debugger"
    assert parameters["sshAuthorizedKeys"] == [
                "ssh-rsa AAAAfirst first@example.invalid",
                "ssh-ed25519 AAAAsecond second@example.invalid",
    ]


def test_azure_byo_config_serializes_explicit_vnet_and_subnet() -> None:
    config = AzureBYOWorkloadClusterConfig(
        parameters=AzureBYOWorkloadSpec(
            subscription_id=_SUBSCRIPTION_ID,
            location="westus2",
            vnet=AzureBYOVNetConfig(
                name="shared-vnet",
                resource_group="network-rg",
                subnet=AzureBYOSubnetConfig(
                    name="cluster-subnet",
                    address_prefix="10.42.0.0/24",
                ),
            ),
        )
    )

    assert config.to_config()["parameters"] == {
        "subscriptionId": _SUBSCRIPTION_ID,
        "additionalTags": {},
        "vnet": {
            "name": "shared-vnet",
            "resourceGroup": "network-rg",
            "subnet": {
                "name": "cluster-subnet",
                "addressPrefix": "10.42.0.0/24",
            },
        },
    }


def _host_network(
    *,
    subscription_id: str = _SUBSCRIPTION_ID,
    location: str = "westus2",
) -> AzureHostNetwork:
    return AzureHostNetwork(
        subscription_id=subscription_id,
        location=location,
        vnet_id="/subscriptions/sub/resourceGroups/network-rg/providers/Microsoft.Network/virtualNetworks/host-vnet",
        vnet_name="host-vnet",
        vnet_resource_group="network-rg",
        subnet_id="/subscriptions/sub/resourceGroups/network-rg/providers/Microsoft.Network/virtualNetworks/host-vnet/subnets/default",
        subnet_name="default",
        subnet_address_prefix="10.0.0.0/24",
        network_security_group_id="/subscriptions/sub/resourceGroups/network-rg/providers/Microsoft.Network/networkSecurityGroups/host-nsg",
    )


@pytest.mark.parametrize("use_auto_discovered_vnet", [None, True])
def test_auto_discovered_vnet_resolves_byo_subnet_interface(
    monkeypatch: pytest.MonkeyPatch,
    use_auto_discovered_vnet: bool | None,
) -> None:
    monkeypatch.setattr(
        azure_byo_module,
        "discover_azure_host_network",
        lambda *, raise_on_missing=False: _host_network(),
    )

    subnet = _resolve_byo_subnet(
        AzureBYOWorkloadSpec(
            subscription_id=_SUBSCRIPTION_ID,
            location="westus2",
            use_auto_discovered_vnet=use_auto_discovered_vnet,
        )
    )

    assert subnet == AzureBYOSubnet(
        subscription_id=_SUBSCRIPTION_ID,
        location="westus2",
        vnet_id="/subscriptions/sub/resourceGroups/network-rg/providers/Microsoft.Network/virtualNetworks/host-vnet",
        vnet_name="host-vnet",
        vnet_resource_group="network-rg",
        subnet_id="/subscriptions/sub/resourceGroups/network-rg/providers/Microsoft.Network/virtualNetworks/host-vnet/subnets/default",
        subnet_name="default",
        address_prefix="10.0.0.0/24",
        network_security_group_id="/subscriptions/sub/resourceGroups/network-rg/providers/Microsoft.Network/networkSecurityGroups/host-nsg",
    )


def test_disabled_auto_discovery_does_not_resolve_subnet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        azure_byo_module,
        "discover_azure_host_network",
        lambda **_: pytest.fail("network discovery should not run"),
    )

    assert _resolve_byo_subnet(
        AzureBYOWorkloadSpec(
            subscription_id=_SUBSCRIPTION_ID,
            location="westus2",
            use_auto_discovered_vnet=False,
        )
    ) is None


def test_explicit_vnet_and_subnet_resolve_without_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        azure_byo_module,
        "discover_azure_host_network",
        lambda **_: pytest.fail("explicit network should bypass discovery"),
    )
    parameters = AzureBYOWorkloadSpec(
        subscription_id=_SUBSCRIPTION_ID,
        location="westus2",
        vnet=AzureBYOVNetConfig(
            name="shared-vnet",
            resource_group="network-rg",
            subnet=AzureBYOSubnetConfig(name="cluster-subnet"),
        ),
    )

    subnet = _resolve_byo_subnet(parameters)

    assert subnet == AzureBYOSubnet(
        subscription_id=_SUBSCRIPTION_ID,
        location="westus2",
        vnet_id=(
            f"/subscriptions/{_SUBSCRIPTION_ID}/resourceGroups/network-rg/"
            "providers/Microsoft.Network/virtualNetworks/shared-vnet"
        ),
        vnet_name="shared-vnet",
        vnet_resource_group="network-rg",
        subnet_id=(
            f"/subscriptions/{_SUBSCRIPTION_ID}/resourceGroups/network-rg/"
            "providers/Microsoft.Network/virtualNetworks/shared-vnet/"
            "subnets/cluster-subnet"
        ),
        subnet_name="cluster-subnet",
    )
    assert _explicit_byo_subnet(parameters) == subnet


def test_true_auto_discovery_overrides_explicit_vnet_and_subnet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        azure_byo_module,
        "discover_azure_host_network",
        lambda *, raise_on_missing=False: _host_network(),
    )
    parameters = AzureBYOWorkloadSpec(
        subscription_id=_SUBSCRIPTION_ID,
        location="westus2",
        vnet=AzureBYOVNetConfig(
            name="ignored-vnet",
            resource_group="ignored-rg",
            subnet=AzureBYOSubnetConfig(name="ignored-subnet"),
        ),
        use_auto_discovered_vnet=True,
    )

    subnet = _resolve_byo_subnet(parameters)

    assert subnet is not None
    assert subnet.vnet_name == "host-vnet"
    assert subnet.subnet_name == "default"


def test_false_auto_discovery_uses_explicit_vnet_and_subnet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        azure_byo_module,
        "discover_azure_host_network",
        lambda **_: pytest.fail("false should disable discovery"),
    )
    parameters = AzureBYOWorkloadSpec(
        subscription_id=_SUBSCRIPTION_ID,
        location="westus2",
        vnet=AzureBYOVNetConfig(
            name="shared-vnet",
            resource_group="network-rg",
            subnet=AzureBYOSubnetConfig(name="cluster-subnet"),
        ),
        use_auto_discovered_vnet=False,
    )

    subnet = _resolve_byo_subnet(parameters)

    assert subnet is not None
    assert subnet.vnet_name == "shared-vnet"
    assert subnet.subnet_name == "cluster-subnet"


def test_explicit_vnet_requires_nested_subnet() -> None:
    with pytest.raises(ValueError, match="subnet"):
        AzureBYOWorkloadSpec.model_validate(
            {
                "subscriptionId": _SUBSCRIPTION_ID,
                "location": "westus2",
                "vnet": {
                    "name": "shared-vnet",
                    "resourceGroup": "network-rg",
                },
            }
        )


@pytest.mark.parametrize(
    ("network", "message"),
    [
        (_host_network(subscription_id=_OTHER_SUBSCRIPTION_ID), "subscription"),
        (_host_network(location="eastus2"), "location"),
    ],
)
def test_auto_discovered_vnet_must_match_workload_placement(
    monkeypatch: pytest.MonkeyPatch,
    network: AzureHostNetwork,
    message: str,
) -> None:
    monkeypatch.setattr(
        azure_byo_module,
        "discover_azure_host_network",
        lambda *, raise_on_missing=False: network,
    )

    with pytest.raises(ValueError, match=message):
        _resolve_byo_subnet(
            AzureBYOWorkloadSpec(
                subscription_id=_SUBSCRIPTION_ID,
                location="westus2",
                use_auto_discovered_vnet=True,
            )
        )


def test_resource_group_args_derive_owned_resource_group() -> None:
    args = _resource_group_args(
        instance="caps-self",
        location="southcentralus",
        additional_tags={"Owner": "zheyushen"},
    )

    assert args.resource_group_name == "caps-self-rg"
    assert args.location == "southcentralus"
    assert args.tags == {"Owner": "zheyushen"}


def test_default_node_pools_match_minimum_cluster_sizing() -> None:
    parameters = AzureBYOWorkloadSpec(
        subscription_id=_SUBSCRIPTION_ID,
        location="westus2",
        control_plane_vm_size="Standard_D4as_v5",
        worker_vm_size="Standard_D8as_v5",
        worker_min_replicas=2,
    )

    control_plane, head, compute = _default_node_pools(parameters)

    assert control_plane == AzureBYONodePoolSpec(
        name="control-plane",
        node_type="control-plane",
        vm_size="Standard_D4as_v5",
        replicas=1,
        kubernetes_control_plane=True,
    )
    assert head == AzureBYONodePoolSpec(
        name="head",
        node_type="controller",
        vm_size="Standard_D4as_v5",
        replicas=1,
    )
    assert compute == AzureBYONodePoolSpec(
        name="compute",
        node_type="compute",
        vm_size="Standard_D8as_v5",
        replicas=2,
        attach_to_flex=True,
        autoscaler_bounds=(2, 10),
    )


def test_byo_autoscaler_annotations_define_worker_bounds() -> None:
    assert _autoscaler_annotations((1, 10)) == {
        "cluster.x-k8s.io/cluster-api-autoscaler-node-group-min-size": "1",
        "cluster.x-k8s.io/cluster-api-autoscaler-node-group-max-size": "10",
    }
    assert _autoscaler_annotations(None) == {}
    with pytest.raises(ValueError, match="minimum replicas"):
        _autoscaler_annotations((10, 1))


def test_node_pools_require_one_controller_and_worker() -> None:
    assert _partition_node_pools((_controller_node(), _compute_node())) == (
        _controller_node(),
        (_compute_node(),),
    )
    with pytest.raises(ValueError, match="exactly one Kubernetes control-plane"):
        _partition_node_pools((_compute_node(),))
    with pytest.raises(ValueError, match="at least one worker"):
        _partition_node_pools((_controller_node(),))

def test_node_pool_names_must_be_unique_after_normalization() -> None:
    nodes = (
        _controller_node(),
        AzureBYONodePoolSpec(
            name="compute_pool",
            node_type="compute",
            vm_size="Standard_D2as_v5",
            replicas=1,
        ),
        AzureBYONodePoolSpec(
            name="compute-pool",
            node_type="compute",
            vm_size="Standard_D2as_v5",
            replicas=1,
        ),
    )

    with pytest.raises(ValueError, match="after normalization"):
        _validate_node_pool_names("caps-self", nodes)


def test_node_pool_name_must_fit_dns_resource_suffix() -> None:
    node = AzureBYONodePoolSpec(
        name="n" * 63,
        node_type="compute",
        vm_size="Standard_D2as_v5",
        replicas=1,
    )

    with pytest.raises(ValueError, match="shorter than 63"):
        _validate_node_pool_names("caps-self", (_controller_node(), node))


def test_vmss_flex_args_describe_empty_placement_container() -> None:
    args = _vmss_flex_args(
        instance="caps-self",
        location="southcentralus",
        resource_group="rg-capz-self",
        additional_tags={"Owner": "zheyushen"},
    )

    assert args.resource_group_name == "rg-capz-self"
    assert args.vm_scale_set_name == "caps-self-flex"
    assert args.location == "southcentralus"
    assert args.orchestration_mode == "Flexible"
    assert args.platform_fault_domain_count == 1
    assert args.zones is None
    assert args.sku is None
    assert args.tags == {"Owner": "zheyushen"}


def test_owned_resource_names_derive_from_instance() -> None:
    assert _resource_group_name("Caps_Self") == "caps-self-rg"
    assert _vmss_flex_name("Caps_Self") == "caps-self-flex"


def test_resource_name_rejects_empty_instance() -> None:
    with pytest.raises(ValueError, match="at least one alphanumeric"):
        _resource_name("---", "flex")


def test_cluster_spec_wires_self_managed_refs_and_networks() -> None:
    assert _cluster_spec(
        cluster_name="caps-self",
        control_plane_name="caps-self-control-plane",
    ) == {
        "clusterNetwork": {
            "pods": {"cidrBlocks": ["192.168.0.0/16"]},
            "services": {"cidrBlocks": ["10.96.0.0/12"]},
            "serviceDomain": "cluster.local",
        },
        "controlPlaneRef": {
            "apiVersion": "controlplane.cluster.x-k8s.io/v1beta1",
            "kind": "KubeadmControlPlane",
            "name": "caps-self-control-plane",
        },
        "infrastructureRef": {
            "apiVersion": "infrastructure.cluster.x-k8s.io/v1beta1",
            "kind": "AzureCluster",
            "name": "caps-self",
        },
    }


def test_azure_cluster_spec_reuses_cluster_subnet_and_internal_lb() -> None:
    subnet = AzureBYOSubnet(
        subscription_id=_SUBSCRIPTION_ID,
        location="westus2",
        vnet_id="/vnet",
        vnet_name="host-vnet",
        vnet_resource_group="network-rg",
        subnet_id="/vnet/subnets/default",
        subnet_name="default",
        address_prefix="10.0.0.0/24",
        network_security_group_id="/networkSecurityGroups/host-nsg",
        route_table_id="/routeTables/host-routes",
    )

    spec = _azure_cluster_spec(
        cluster_name="caps-self",
        identity_name="cluster-identity",
        identity_namespace="default",
        location="westus2",
        resource_group="caps-self-rg",
        subscription_id=_SUBSCRIPTION_ID,
        subnet=subnet,
        additional_tags={"Owner": "zheyushen"},
    )

    assert spec["identityRef"] == {
        "apiVersion": "infrastructure.cluster.x-k8s.io/v1beta1",
        "kind": "AzureClusterIdentity",
        "name": "cluster-identity",
        "namespace": "default",
    }
    # Leaves CAPI no zone to pin the control plane to; Azure may still use any zone.
    assert spec["failureDomains"] == {
        zone: {"controlPlane": False} for zone in ("1", "2", "3", "4")
    }
    assert spec["networkSpec"] == {
        "vnet": {
            "name": "host-vnet",
            "resourceGroup": "network-rg",
            "cidrBlocks": ["10.0.0.0/24"],
        },
        "subnets": [
            {
                "id": "/vnet/subnets/default",
                "name": "default",
                "role": "cluster",
                "cidrBlocks": ["10.0.0.0/24"],
                "securityGroup": {"name": "host-nsg"},
                "routeTable": {"name": "host-routes"},
            }
        ],
        "apiServerLB": {
            "name": "caps-self-internal-lb",
            "type": "Internal",
            "frontendIPs": [
                {"name": "caps-self-internal-lb-frontEnd", "privateIP": "10.0.0.100"}
            ],
        },
        "controlPlaneOutboundLB": {"frontendIPsCount": 1},
        "nodeOutboundLB": {"frontendIPsCount": 1},
    }


def test_machine_template_attaches_uami_subnet_and_flex_vmss() -> None:
    spec = _machine_template_spec(
        node=_compute_node(),
        subnet_name="default",
        node_identity_provider_ids=("azure:///identity",),
        virtual_machine_scale_set_id="/vmss/flex",
        additional_tags={"Owner": "zheyushen"},
    )

    assert spec == {
        "template": {
            "spec": {
                "vmSize": "Standard_D2as_v5",
                "osDisk": {
                    "diskSizeGB": 128,
                    "managedDisk": {"storageAccountType": "Premium_LRS"},
                    "osType": "Linux",
                },
                "identity": "UserAssigned",
                "userAssignedIdentities": [
                    {"providerID": "azure:///identity"}
                ],
                "networkInterfaces": [{"subnetName": "default"}],
                "additionalTags": {"Owner": "zheyushen"},
                "virtualMachineScaleSetID": "/vmss/flex",
            }
        }
    }


def test_machine_template_omits_flex_vmss_for_non_flex_node_pool() -> None:
    node = AzureBYONodePoolSpec(
        name="services",
        node_type="controller",
        vm_size="Standard_D2as_v5",
        replicas=1,
    )

    spec = _machine_template_spec(
        node=node,
        subnet_name="default",
        node_identity_provider_ids=("azure:///identity",),
        additional_tags={},
    )

    assert "virtualMachineScaleSetID" not in spec["template"]["spec"]


def test_kubeadm_control_plane_uses_external_cloud_provider() -> None:
    spec = _kubeadm_control_plane_spec(
        node=_controller_node(),
        cluster_name="caps-self",
        control_plane_name="caps-self-control-plane",
        kubernetes_version="v1.36.1",
    )

    assert "failureDomain" not in spec["machineTemplate"]
    kubeadm = spec["kubeadmConfigSpec"]
    assert kubeadm["clusterConfiguration"] == {
        "apiServer": {
            "extraArgs": {
                "feature-gates": (
                    "GenericWorkload=true,WorkloadWithJob=true,"
                    "CompositePodGroup=true,TopologyAwareWorkloadScheduling=true"
                ),
                "runtime-config": (
                    "scheduling.k8s.io/v1beta1=true,scheduling.k8s.io/v1alpha3=true"
                ),
            }
        },
        "controllerManager": {
            "extraArgs": {
                "allocate-node-cidrs": "false",
                "cloud-provider": "external",
                "cluster-name": "caps-self",
                "feature-gates": (
                    "GenericWorkload=true,WorkloadWithJob=true,"
                    "CompositePodGroup=true,TopologyAwareWorkloadScheduling=true"
                ),
            }
        },
        "scheduler": {
            "extraArgs": {
                "feature-gates": "GenericWorkload=true,WorkloadWithJob=true",
            }
        },
    }
    assert kubeadm["files"][0]["contentFrom"]["secret"] == {
        "name": "caps-self-control-plane-azure-json",
        "key": "control-plane-azure.json",
    }
    assert kubeadm["initConfiguration"]["nodeRegistration"]["kubeletExtraArgs"] == {
        "cloud-provider": "external",
    }
    assert kubeadm["joinConfiguration"]["nodeRegistration"]["kubeletExtraArgs"] == {
        "cloud-provider": "external",
    }
    assert "127.0.0.1 apiserver.caps-self.capz.io" in kubeadm[
        "preKubeadmCommands"
    ][0]


@pytest.mark.parametrize("control_plane", [True, False])
def test_acr_provider_is_installed_before_kubeadm_for_all_nodes(control_plane):
    server = "ephemeral.azurecr.io"
    if control_plane:
        spec = _kubeadm_control_plane_spec(
            node=_controller_node(), cluster_name="caps-self", control_plane_name="caps-self-control-plane",
            kubernetes_version="v1.36.1", acr_server=server,
        )["kubeadmConfigSpec"]
        registrations = [spec["initConfiguration"], spec["joinConfiguration"]]
    else:
        spec = _kubeadm_config_template_spec(
            node=_compute_node(), worker_name="caps-self-compute", kubernetes_version="v1.37.4",
            acr_server=server,
        )["template"]["spec"]
        registrations = [spec["joinConfiguration"]]
    provider_file = next(item for item in spec["files"] if "credential-provider-config" in item["path"])
    config = json.loads(provider_file["content"])
    assert config["apiVersion"] == "kubelet.config.k8s.io/v1"
    assert config["providers"] == [{
        "name": "acr-credential-provider", "matchImages": [server], "defaultCacheDuration": "10m",
        "apiVersion": "credentialprovider.kubelet.k8s.io/v1", "args": ["/etc/kubernetes/azure.json"],
    }]
    for registration in registrations:
        flags = registration["nodeRegistration"]["kubeletExtraArgs"]
        assert flags["image-credential-provider-config"] == provider_file["path"]
        assert flags["image-credential-provider-bin-dir"] == "/var/lib/kubelet/credential-provider"
        assert flags["cloud-provider"] == "external"
    installer = spec["preKubeadmCommands"][-1]
    assert "v1.37.6/azure-acr-credential-provider-linux-$arch" in installer
    assert "sha256sum -c -" in installer
    assert installer.index("sha256sum") < installer.index("install -D")
    assert "arch=amd64" in installer and "arch=arm64" in installer
    subprocess.run(["sh", "-n"], input=installer, text=True, capture_output=True, check=True)


def test_kubeadm_control_plane_adds_ssh_authorized_keys() -> None:
    keys = (
        "ssh-rsa AAAAfirst first@example.invalid",
        "ssh-ed25519 AAAAsecond second@example.invalid",
    )

    spec = _kubeadm_control_plane_spec(
        node=_controller_node(),
        cluster_name="caps-self",
        control_plane_name="caps-self-control-plane",
        kubernetes_version="v1.36.1",
        ssh_username="debugger",
        ssh_authorized_keys=keys,
    )

    kubeadm_config_spec = cast(dict[str, Any], spec["kubeadmConfigSpec"])

    assert kubeadm_config_spec["users"] == [
        {
            "name": "debugger",
            "sshAuthorizedKeys": list(keys),
        }
    ]


def test_compute_machine_deployment_references_flex_worker_templates() -> None:
    spec = _machine_deployment_spec(
        node=_compute_node(),
        cluster_name="caps-self",
        worker_name="caps-self-compute",
        kubernetes_version="v1.36.1",
    )

    assert spec["replicas"] == 1
    assert spec["template"]["metadata"]["annotations"] == {
        "cluster.x-k8s.io/cluster-api-autoscaler-node-group-min-size": "1",
        "cluster.x-k8s.io/cluster-api-autoscaler-node-group-max-size": "10",
    }
    assert spec["selector"]["matchLabels"] == {
        "cluster.x-k8s.io/cluster-name": "caps-self",
        "slinky.slurm.net/node-type": "compute",
        "caps-self.worker": "compute",
    }
    assert "failureDomain" not in spec["template"]["spec"]
    assert spec["template"]["metadata"]["labels"][
        "slinky.slurm.net/node-type"
    ] == "compute"
    assert spec["template"]["spec"]["infrastructureRef"] == {
        "apiVersion": "infrastructure.cluster.x-k8s.io/v1beta1",
        "kind": "AzureMachineTemplate",
        "name": "caps-self-compute",
    }


def test_worker_kubeadm_template_mounts_azure_config_and_labels_node() -> None:
    spec = _kubeadm_config_template_spec(
        node=_compute_node(),
        worker_name="caps-self-compute",
        kubernetes_version="v1.37.4",
        ssh_username="debugger",
        ssh_authorized_keys=(
            "ssh-rsa AAAAfirst first@example.invalid",
            "ssh-ed25519 AAAAsecond second@example.invalid",
        ),
    )

    template = cast(dict[str, Any], cast(dict[str, Any], spec["template"])["spec"])
    assert template["files"][0]["contentFrom"]["secret"] == {
        "name": "caps-self-compute-azure-json",
        "key": "worker-node-azure.json",
    }
    assert template["joinConfiguration"]["nodeRegistration"]["kubeletExtraArgs"] == {
        "cloud-provider": "external",
        "node-labels": "slinky.slurm.net/node-type=compute",
    }
    assert template["users"] == [
        {
            "name": "debugger",
            "sshAuthorizedKeys": [
                "ssh-rsa AAAAfirst first@example.invalid",
                "ssh-ed25519 AAAAsecond second@example.invalid",
            ],
        }
    ]


def test_controller_worker_kubeadm_template_adds_critical_addons_taint() -> None:
    spec = _kubeadm_config_template_spec(
        node=_head_node(),
        worker_name="caps-self-head",
        kubernetes_version="v1.37.4",
    )

    template = cast(dict[str, Any], cast(dict[str, Any], spec["template"])["spec"])
    registration = template["joinConfiguration"]["nodeRegistration"]
    assert registration["taints"] == [controller_taint()]
    assert registration["kubeletExtraArgs"]["node-labels"] == (
        "slinky.slurm.net/node-type=controller"
    )


_GALLERY_IMAGE_ID = (
    f"/subscriptions/{_OTHER_SUBSCRIPTION_ID}/resourceGroups/images-rg"
    "/providers/Microsoft.Compute/galleries/HPC/images/Ubuntu-HPC-24.04/versions/2026.12.22"
)
_MANAGED_IMAGE_ID = (
    f"/subscriptions/{_SUBSCRIPTION_ID}/resourceGroups/images-rg"
    "/providers/Microsoft.Compute/images/ubuntu-hpc"
)


def _workload_spec(**overrides: object) -> AzureBYOWorkloadSpec:
    return AzureBYOWorkloadSpec.model_validate(
        {"subscriptionId": _SUBSCRIPTION_ID, "location": "westus2", **overrides}
    )


@pytest.mark.parametrize("image_id", [_GALLERY_IMAGE_ID, _MANAGED_IMAGE_ID])
def test_worker_image_and_security_type_reach_only_the_compute_template(image_id) -> None:
    parameters = _workload_spec(workerImageId=image_id, workerSecurityType="TrustedLaunch")
    round_tripped = AzureBYOWorkloadSpec.model_validate(parameters.to_config())

    specs = {
        node.name: _machine_template_spec(
            node=node, subnet_name="default", node_identity_provider_ids=("azure:///identity",),
            additional_tags={},
        )["template"]["spec"]
        for node in _default_node_pools(round_tripped)
    }

    assert specs["compute"]["image"] == {"id": image_id}
    assert specs["compute"]["securityProfile"] == {
        "securityType": "TrustedLaunch",
        "uefiSettings": {"secureBootEnabled": True, "vTpmEnabled": True},
    }
    for name in ("control-plane", "head"):
        assert not {"image", "securityProfile"} & specs[name].keys()


@pytest.mark.parametrize(
    "image_id",
    [
        "https://account.blob.core.windows.net/vhds/image.vhd",
        _GALLERY_IMAGE_ID.rsplit("/versions/", 1)[0],
        _GALLERY_IMAGE_ID.replace("2026.12.22", "latest"),
    ],
)
def test_worker_image_must_be_an_exact_bootable_image(image_id) -> None:
    with pytest.raises(ValueError, match="worker_image_id must be"):
        _workload_spec(workerImageId=image_id)


def test_worker_image_requires_pinned_kubernetes_binaries() -> None:
    _workload_spec(kubernetesVersion="v1.37.99")
    with pytest.raises(ValueError, match="no pinned kubelet/kubeadm checksums for v1.37.99"):
        _workload_spec(workerImageId=_GALLERY_IMAGE_ID, kubernetesVersion="v1.37.99")


def test_custom_image_installs_kubernetes_before_acr_provider() -> None:
    *_, compute = _default_node_pools(_workload_spec(workerImageId=_GALLERY_IMAGE_ID))
    spec = _kubeadm_config_template_spec(
        node=compute, worker_name="caps-self-compute", kubernetes_version="1.37.4",
        acr_server="ephemeral.azurecr.io",
    )["template"]["spec"]

    install, acr = spec["preKubeadmCommands"]
    assert install == (
        "bash /opt/ca4s/install_kubernetes.sh v1.37.4 /opt/ca4s/kubernetes.sha256 || exit 1"
    )
    assert "acr-credential-provider" in acr
    files = {item["path"]: item for item in spec["files"]}
    script = files["/opt/ca4s/install_kubernetes.sh"]["content"]
    subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True, check=True)
    # CAPI has cloud-init render the bootstrap data as a Jinja template.
    assert not [token for token in ("{{", "{%", "{#") if token in script]
    assert len(files["/opt/ca4s/kubernetes.sha256"]["content"].splitlines()) == 4


def test_default_image_does_not_install_kubernetes() -> None:
    spec = _kubeadm_config_template_spec(
        node=_compute_node(), worker_name="caps-self-compute", kubernetes_version="v1.37.4",
    )["template"]["spec"]

    assert "preKubeadmCommands" not in spec
    assert len(spec["files"]) == 1


def test_worker_zone_pins_only_the_flex_pool() -> None:
    pools = _default_node_pools(_workload_spec(workerZone="3"))

    assert {node.name: node.failure_domain for node in pools} == {
        "control-plane": None,
        "head": None,
        "compute": "3",
    }
    deployment = _machine_deployment_spec(
        node=pools[-1], cluster_name="caps-self", worker_name="caps-self-compute",
        kubernetes_version="v1.37.4",
    )
    assert deployment["template"]["spec"]["failureDomain"] == "3"
    assert _vmss_flex_args(
        instance="caps-self", location="westus2", resource_group="rg", additional_tags={}, zone="3",
    ).zones == ["3"]


def test_worker_replica_bounds_drive_nodes_and_slurm_together() -> None:
    parameters = _workload_spec(workerMinReplicas=2, workerMaxReplicas=5)

    *_, compute = _default_node_pools(parameters)
    assert (compute.replicas, compute.autoscaler_bounds) == (2, (2, 5))
    assert [node_set.replicas for node_set in _default_slurm_node_sets(parameters)] == [2]
    assert _default_keda_scaled_node_sets(parameters) == (
        KEDANodeSetScalerSpec(node_set_name="compute", min_replicas=2, max_replicas=5),
    )


def test_equal_worker_replica_bounds_disable_autoscaling() -> None:
    parameters = _workload_spec(workerMinReplicas=2, workerMaxReplicas=2)

    *_, compute = _default_node_pools(parameters)
    assert (compute.replicas, compute.autoscaler_bounds) == (2, None)
    node_sets = _default_slurm_node_sets(parameters)
    scaled = _default_keda_scaled_node_sets(parameters)
    assert scaled == ()
    values = _slurm_values(node_sets, scaled)
    assert values["nodesets"]["compute"]["replicas"] == 2
    assert "extraObjects" not in values


def test_worker_replica_bounds_must_be_ordered() -> None:
    with pytest.raises(ValueError, match="must not exceed"):
        _workload_spec(workerMinReplicas=11)


def _peered_spec() -> AzureBYOWorkloadSpec:
    return _workload_spec(
        location="southcentralus",
        vnet={
            "name": "gpu-vnet",
            "resourceGroup": "gpu-rg",
            "subnet": {"name": "cluster", "addressPrefix": "10.120.0.0/24"},
            "peerWithHostVnet": True,
        },
    )


def _peer_host_network(**overrides: str) -> AzureHostNetwork:
    vnet_id = (
        f"/subscriptions/{_SUBSCRIPTION_ID}/resourceGroups/host-rg"
        "/providers/Microsoft.Network/virtualNetworks/host-vnet"
    )
    values = {
        "subscription_id": _SUBSCRIPTION_ID,
        "location": "westus2",
        "vnet_id": vnet_id,
        "vnet_name": "host-vnet",
        "vnet_resource_group": "host-rg",
        "subnet_id": f"{vnet_id}/subnets/default",
        "subnet_name": "default",
        "subnet_address_prefix": "10.0.0.0/24",
    }
    return AzureHostNetwork.model_validate({**values, **overrides})


def test_explicit_vnet_in_another_region_can_peer_with_host_vnet(monkeypatch) -> None:
    monkeypatch.setattr(
        azure_byo_module, "discover_azure_host_network", lambda **_: _peer_host_network()
    )
    subnet = _resolve_byo_subnet(_peered_spec())
    assert subnet is not None

    spec = _azure_cluster_spec(
        cluster_name="caps-self", identity_name="identity", identity_namespace="default",
        location="southcentralus", resource_group="rg", subscription_id=_SUBSCRIPTION_ID,
        subnet=subnet, additional_tags={},
    )

    assert spec["networkSpec"]["vnet"] == {
        "name": "gpu-vnet",
        "resourceGroup": "gpu-rg",
        "cidrBlocks": ["10.120.0.0/24"],
        "peerings": [
            {
                "remoteVnetName": "host-vnet",
                "resourceGroup": "host-rg",
                "forwardPeeringProperties": {"allowVirtualNetworkAccess": True},
                "reversePeeringProperties": {"allowVirtualNetworkAccess": True},
            }
        ],
    }


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"subscription_id": _OTHER_SUBSCRIPTION_ID}, "one subscription"),
        (
            {
                "vnet_id": (
                    f"/subscriptions/{_SUBSCRIPTION_ID}/resourceGroups/gpu-rg"
                    "/providers/Microsoft.Network/virtualNetworks/gpu-vnet"
                )
            },
            "other than the host VNet",
        ),
    ],
)
def test_host_vnet_peering_rejects_unusable_networks(monkeypatch, overrides, message) -> None:
    monkeypatch.setattr(
        azure_byo_module, "discover_azure_host_network", lambda **_: _peer_host_network(**overrides)
    )
    with pytest.raises(ValueError, match=message):
        _resolve_byo_subnet(_peered_spec())


@pytest.mark.parametrize(
    ("address_prefix", "expected"),
    [("10.0.0.0/24", "10.0.0.100"), ("10.120.4.0/22", "10.120.4.100"), ("10.1.2.64/27", "10.1.2.94")],
)
def test_api_server_ip_is_a_usable_address_in_the_cluster_subnet(address_prefix, expected) -> None:
    assert _api_server_private_ip(address_prefix) == expected


def test_host_vnet_peering_requires_the_subnet_range() -> None:
    with pytest.raises(ValueError, match="requires subnet.address_prefix"):
        _workload_spec(
            vnet={
                "name": "gpu-vnet", "resourceGroup": "gpu-rg",
                "subnet": {"name": "cluster"}, "peerWithHostVnet": True,
            },
        )


def test_control_plane_image_also_covers_the_head_node_and_installs_kubernetes() -> None:
    control_plane, head, compute = _default_node_pools(
        _workload_spec(controlPlaneImageId=_GALLERY_IMAGE_ID)
    )
    assert (control_plane.image_id, head.image_id, compute.image_id) == (
        _GALLERY_IMAGE_ID, _GALLERY_IMAGE_ID, None,
    )

    spec = _kubeadm_control_plane_spec(
        node=control_plane, cluster_name="caps-self",
        control_plane_name="caps-self-control-plane", kubernetes_version="v1.37.4",
        acr_server="ephemeral.azurecr.io",
    )["kubeadmConfigSpec"]

    hosts, install, acr = spec["preKubeadmCommands"]
    assert "/etc/hosts" in hosts
    assert install.startswith("bash /opt/ca4s/install_kubernetes.sh v1.37.4 ")
    assert "acr-credential-provider" in acr
    assert "/opt/ca4s/install_kubernetes.sh" in {item["path"] for item in spec["files"]}


def test_control_plane_image_is_validated_like_the_worker_image() -> None:
    with pytest.raises(ValueError, match="control_plane_image_id must be"):
        _workload_spec(controlPlaneImageId="https://account.blob.core.windows.net/vhds/image.vhd")
    with pytest.raises(ValueError, match="no pinned kubelet/kubeadm checksums"):
        _workload_spec(controlPlaneImageId=_GALLERY_IMAGE_ID, kubernetesVersion="v1.37.99")


def test_create_subnet_mode_serializes_and_defaults_name_and_prefix_length(monkeypatch) -> None:
    monkeypatch.setattr(
        azure_byo_module, "discover_azure_host_network", lambda **_: _peer_host_network()
    )
    parameters = _workload_spec(
        location="southcentralus",
        vnet={
            "name": "southcentralus-vnet",
            "resourceGroup": "1ES-peered-vnets",
            "subnet": {"mode": "create"},
            "peerWithHostVnet": True,
        },
    )
    dumped = parameters.to_config()
    assert dumped["vnet"]["subnet"] == {"mode": "create"}
    round_tripped = AzureBYOWorkloadSpec.model_validate(dumped)

    subnet = _resolve_byo_subnet(round_tripped, instance="caps-run-42")
    assert subnet is not None
    assert subnet.create is True
    assert subnet.subnet_name == "caps-run-42-subnet"
    assert subnet.subnet_id.endswith("/virtualNetworks/southcentralus-vnet/subnets/caps-run-42-subnet")
    assert subnet.address_prefix is None
    assert subnet.prefix_length == 24
    assert subnet.peer_vnet is not None


@pytest.mark.parametrize(
    ("subnet_payload", "match"),
    [
        ({"mode": "create", "addressPrefix": "10.0.1.0/24", "prefixLength": 24}, "not both"),
        ({"mode": "create", "addressPrefix": "10.0.1.5/24"}, "valid IPv4 CIDR"),
        ({"mode": "create", "addressPrefix": "10.0.1.0/29"}, "/28 or larger"),
        ({"mode": "create", "prefixLength": 29}, "less than or equal to 28"),
        ({"name": "default", "prefixLength": 24}, "Extra inputs are not permitted"),
    ],
)
def test_subnet_mode_validation_rejects_invalid_combinations(subnet_payload, match) -> None:
    with pytest.raises(ValueError, match=match):
        _workload_spec(
            vnet={
                "name": "gpu-vnet",
                "resourceGroup": "gpu-rg",
                "subnet": subnet_payload,
            }
        )


def test_byo_infrastructure_allocates_created_subnet_before_cluster_and_feeds_cidr(
    monkeypatch,
) -> None:
    resources: dict[str, Any] = {}
    options: dict[str, Any] = {}

    class Mocks(pulumi.runtime.Mocks):
        def new_resource(self, args):
            resources[args.name] = args
            outputs = dict(args.inputs)
            outputs.setdefault("name", args.name)
            if args.name == "cluster-subnet":
                outputs["subnet_id"] = (
                    f"/subscriptions/{_SUBSCRIPTION_ID}/resourceGroups/1ES-peered-vnets"
                    "/providers/Microsoft.Network/virtualNetworks/southcentralus-vnet"
                    "/subnets/caps-self-subnet"
                )
                outputs["address_prefix"] = "10.0.42.0/24"
            elif args.typ == "kubernetes:core/v1:Secret":
                outputs["data"] = {"value": base64.b64encode(b"{}").decode()}
            return args.name, outputs

        def call(self, args):
            raise AssertionError(f"unexpected invoke: {args.token}")

    def record(args):
        options[args.name] = args.opts

    class Addon(pulumi.ComponentResource):
        def __init__(self, name, **kwargs):
            super().__init__("test:Addon", name, opts=kwargs.get("opts"))
            self.chart_version = pulumi.Output.from_input("test")
            self.version = pulumi.Output.from_input("test")
            self.status = pulumi.Output.from_input("ready")
            self.storage_class_name = pulumi.Output.from_input("local-path")

    for component in ("AzureCloudProvider", "CalicoCNI", "LocalPathStorage"):
        monkeypatch.setattr(infrastructure_module, component, Addon)
    pulumi.runtime.set_mocks(Mocks())

    created_subnet = _resolve_byo_subnet(
        _workload_spec(
            location="southcentralus",
            vnet={
                "name": "southcentralus-vnet",
                "resourceGroup": "1ES-peered-vnets",
                "subnet": {"mode": "create"},
            },
        ),
        instance="caps-self",
    )

    @pulumi.runtime.test
    def check():
        infrastructure = infrastructure_module.AzureBYOWorkloadClusterInfrastructure(
            "infrastructure",
            instance="caps-self",
            subscription_id=_SUBSCRIPTION_ID,
            tenant_id="tenant",
            client_id="client",
            node_identity_resource_id="/identities/nodes",
            identity_name="identity",
            identity_namespace="default",
            location="southcentralus",
            additional_tags={},
            byo_subnet=created_subnet,
            kubernetes_version="v1.37.4",
            node_pools=(
                _controller_node(),
                _head_node(),
                _compute_node().model_copy(update={"autoscaler_bounds": None}),
            ),
            opts=pulumi.ResourceOptions(transformations=[record]),
        )
        return infrastructure.byo_subnet.apply(
            lambda value: assert_allocated_subnet(value)
        )

    def assert_allocated_subnet(value: AzureBYOSubnet) -> str:
        assert value.address_prefix == "10.0.42.0/24"
        assert value.subnet_name == "caps-self-subnet"
        return value.subnet_id

    check()
    assert "cluster-subnet" in resources
    assert resources["cluster-subnet"].inputs["reserved_prefixes"] == [
        "192.168.0.0/16",
        "10.96.0.0/12",
    ]
    # Cluster depends on resource group, allocated subnet, and Flex VMSS so destroy
    # waits for CAPI to release all NICs and LBs before deleting the subnet.
    assert len(options["cluster"].depends_on) == 3
    azure_cluster_spec = resources["azure-cluster"].inputs["spec"]
    assert azure_cluster_spec["networkSpec"]["subnets"][0]["cidrBlocks"] == ["10.0.42.0/24"]
    assert azure_cluster_spec["networkSpec"]["apiServerLB"]["frontendIPs"] == [
        {"name": "caps-self-internal-lb-frontEnd", "privateIP": "10.0.42.100"}
    ]


_CP_UAMI = (
    f"/subscriptions/{_SUBSCRIPTION_ID}/resourceGroups/identities-rg"
    "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/ca4s-cp-mi"
)
_WORKER_UAMI = (
    f"/subscriptions/{_SUBSCRIPTION_ID}/resourceGroups/identities-rg"
    "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/ca4s-worker-mi"
)
_GHR_UAMI = (
    f"/subscriptions/{_OTHER_SUBSCRIPTION_ID}/resourceGroups/1ES-hosted-pool"
    "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/GHRMI"
)


def test_byo_pool_identities_serialize_and_attach_per_pool(monkeypatch) -> None:
    parameters = _workload_spec(
        controlPlaneIdentityResourceIds=(_CP_UAMI,),
        workerIdentityResourceIds=(_WORKER_UAMI, _GHR_UAMI),
    )
    round_tripped = AzureBYOWorkloadSpec.model_validate(parameters.to_config())
    pools = _default_node_pools(round_tripped)
    assert {pool.name: pool.identity_resource_ids for pool in pools} == {
        "control-plane": (_CP_UAMI,),
        "head": (_CP_UAMI,),
        "compute": (_WORKER_UAMI, _GHR_UAMI),
    }

    resources: dict[str, Any] = {}

    class Mocks(pulumi.runtime.Mocks):
        def new_resource(self, args):
            resources[args.name] = args
            outputs = dict(args.inputs)
            outputs.setdefault("name", args.name)
            if args.typ == "kubernetes:core/v1:Secret":
                outputs["data"] = {"value": base64.b64encode(b"{}").decode()}
            return args.name, outputs

        def call(self, args):
            raise AssertionError(f"unexpected invoke: {args.token}")

    class Addon(pulumi.ComponentResource):
        def __init__(self, name, **kwargs):
            super().__init__("test:Addon", name, opts=kwargs.get("opts"))
            self.chart_version = pulumi.Output.from_input("test")
            self.version = pulumi.Output.from_input("test")
            self.status = pulumi.Output.from_input("ready")
            self.storage_class_name = pulumi.Output.from_input("local-path")

    for component in ("AzureCloudProvider", "CalicoCNI", "LocalPathStorage"):
        monkeypatch.setattr(infrastructure_module, component, Addon)
    pulumi.runtime.set_mocks(Mocks())

    @pulumi.runtime.test
    def check():
        infrastructure = infrastructure_module.AzureBYOWorkloadClusterInfrastructure(
            "infrastructure",
            instance="caps-self",
            subscription_id=_SUBSCRIPTION_ID,
            tenant_id="tenant",
            client_id="client",
            node_identity_resource_id=None,
            identity_name="identity",
            identity_namespace="default",
            location="westus2",
            additional_tags={},
            byo_subnet=AzureBYOSubnet.from_host_network(_host_network()),
            kubernetes_version="v1.37.4",
            node_pools=(
                pools[0],
                pools[1],
                pools[2].model_copy(update={"autoscaler_bounds": None}),
            ),
        )
        return infrastructure.workload_provider.urn

    check()
    assert resources["control-plane-machine-template"].inputs["spec"]["template"]["spec"][
        "userAssignedIdentities"
    ] == [{"providerID": f"azure://{_CP_UAMI}"}]
    assert resources["head-machine-template"].inputs["spec"]["template"]["spec"][
        "userAssignedIdentities"
    ] == [{"providerID": f"azure://{_CP_UAMI}"}]
    assert resources["compute-machine-template"].inputs["spec"]["template"]["spec"][
        "userAssignedIdentities"
    ] == [
        {"providerID": f"azure://{_WORKER_UAMI}"},
        {"providerID": f"azure://{_GHR_UAMI}"},
    ]


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"workerIdentityResourceIds": ("/not/a/uami",)}, "ARM resource IDs"),
        ({"controlPlaneIdentityResourceIds": (_CP_UAMI, _CP_UAMI.upper())}, "duplicate IDs"),
    ],
)
def test_byo_pool_identity_validation_rejects_bad_or_duplicate_ids(overrides, match) -> None:
    with pytest.raises(ValueError, match=match):
        _workload_spec(**overrides)


def test_byo_machine_health_check_config_validation() -> None:
    from stacks.workload_cluster.workload_cluster_infrastructure_azure_byo import (
        AzureBYOMachineHealthCheckConfig,
    )

    default = AzureBYOMachineHealthCheckConfig(enabled=True)
    assert default.node_startup_timeout == "15m"
    assert default.max_unhealthy == 1

    pct = AzureBYOMachineHealthCheckConfig(enabled=True, max_unhealthy="50%")
    assert pct.max_unhealthy == "50%"

    with pytest.raises(ValueError, match="duration must use positive"):
        AzureBYOMachineHealthCheckConfig(enabled=True, node_startup_timeout="0m")

    with pytest.raises(ValueError, match="percentage between 1% and 100%"):
        AzureBYOMachineHealthCheckConfig(enabled=True, max_unhealthy="150%")


def test_byo_machine_health_check_targets_only_compute_pool(monkeypatch) -> None:
    from stacks.workload_cluster.workload_cluster_infrastructure_azure_byo import (
        AzureBYOMachineHealthCheckConfig,
    )

    resources: dict[str, Any] = {}

    class Mocks(pulumi.runtime.Mocks):
        def new_resource(self, args):
            resources[args.name] = args
            outputs = dict(args.inputs)
            outputs.setdefault("name", args.name)
            if args.typ == "kubernetes:core/v1:Secret":
                outputs["data"] = {"value": base64.b64encode(b"{}").decode()}
            return args.name, outputs

        def call(self, args):
            raise AssertionError(f"unexpected invoke: {args.token}")

    class Addon(pulumi.ComponentResource):
        def __init__(self, name, **kwargs):
            super().__init__("test:Addon", name, opts=kwargs.get("opts"))
            self.chart_version = pulumi.Output.from_input("test")
            self.version = pulumi.Output.from_input("test")
            self.status = pulumi.Output.from_input("deployed")
            self.storage_class_name = pulumi.Output.from_input("local-path")

    for component in ("AzureCloudProvider", "CalicoCNI", "LocalPathStorage"):
        monkeypatch.setattr(infrastructure_module, component, Addon)
    pulumi.runtime.set_mocks(Mocks())

    subnet = AzureBYOSubnet(
        subscription_id=_SUBSCRIPTION_ID,
        location="southcentralus",
        vnet_id="/vnet",
        vnet_name="vnet",
        vnet_resource_group="rg",
        subnet_id="/vnet/subnets/s1",
        subnet_name="s1",
        address_prefix="172.16.10.0/24",
    )

    @pulumi.runtime.test
    def check():
        infra = infrastructure_module.AzureBYOWorkloadClusterInfrastructure(
            "infrastructure",
            instance="caps-self",
            subscription_id=_SUBSCRIPTION_ID,
            tenant_id="tenant",
            client_id="client",
            node_identity_resource_id="/identities/nodes",
            identity_name="identity",
            identity_namespace="default",
            location="southcentralus",
            additional_tags={},
            byo_subnet=subnet,
            kubernetes_version="v1.37.4",
            node_pools=(
                _controller_node(),
                _head_node(),
                _compute_node().model_copy(update={"autoscaler_bounds": None}),
            ),
            machine_health_check=AzureBYOMachineHealthCheckConfig(
                enabled=True,
                max_unhealthy="50%",
                node_drain_timeout="3m",
            ),
        )
        return infra.workload_provider.urn

    check()
    assert "compute-machine-health-check" in resources
    assert "head-machine-health-check" not in resources
    mhc_spec = resources["compute-machine-health-check"].inputs["spec"]
    compute_md_spec = resources["compute-machine-deployment"].inputs["spec"]
    head_md_spec = resources["head-machine-deployment"].inputs["spec"]

    assert mhc_spec["selector"] == compute_md_spec["selector"]
    assert mhc_spec["maxUnhealthy"] == "50%"
    assert mhc_spec["nodeStartupTimeout"] == "15m"
    assert mhc_spec["unhealthyConditions"] == [
        {"type": "Ready", "status": "False", "timeout": "5m"},
        {"type": "Ready", "status": "Unknown", "timeout": "5m"},
        {"type": "CA4SNodeHealthy", "status": "False", "timeout": "2m"},
    ]
    assert compute_md_spec["template"]["spec"]["nodeDrainTimeout"] == "3m"
    assert "nodeDrainTimeout" not in head_md_spec["template"]["spec"]


def test_byo_additional_acr_servers_configure_kubelet_credential_provider() -> None:
    from stacks.workload_cluster.workload_cluster_infrastructure_azure_byo import (
        _kubeadm_config_template_spec,
        _kubeadm_control_plane_spec,
    )

    spec = _workload_spec(
        additionalAcrServers=("hpcimageacr.azurecr.io", "*.azurecr.io"),
    )
    assert spec.additional_acr_servers == ("hpcimageacr.azurecr.io", "*.azurecr.io")

    # Merges ephemeral ACR + additional servers (case-insensitively deduplicated).
    worker_with_both = _kubeadm_config_template_spec(
        node=_compute_node(),
        worker_name="caps-self-compute",
        kubernetes_version="v1.37.4",
        acr_server="ephemeral.azurecr.io",
        additional_acr_servers=("EPHEMERAL.azurecr.io", "hpcimageacr.azurecr.io"),
    )["template"]["spec"]
    cred_file = next(
        f for f in worker_with_both["files"]
        if f["path"] == "/var/lib/kubelet/credential-provider-config.yaml"
    )
    assert json.loads(cred_file["content"])["providers"][0]["matchImages"] == [
        "ephemeral.azurecr.io",
        "hpcimageacr.azurecr.io",
    ]

    # Works even without an ephemeral ACR (e.g. released Slinky charts + internal workload ACR).
    cp_only_extra = _kubeadm_control_plane_spec(
        node=_controller_node(),
        cluster_name="caps-self",
        control_plane_name="caps-self-control-plane",
        kubernetes_version="v1.37.4",
        acr_server=None,
        additional_acr_servers=("hpcimageacr.azurecr.io",),
    )["kubeadmConfigSpec"]
    cp_cred_file = next(
        f for f in cp_only_extra["files"]
        if f["path"] == "/var/lib/kubelet/credential-provider-config.yaml"
    )
    assert json.loads(cp_cred_file["content"])["providers"][0]["matchImages"] == [
        "hpcimageacr.azurecr.io",
    ]
    assert (
        cp_only_extra["initConfiguration"]["nodeRegistration"]["kubeletExtraArgs"][
            "image-credential-provider-config"
        ]
        == "/var/lib/kubelet/credential-provider-config.yaml"
    )
    assert any("acr-credential-provider" in cmd for cmd in cp_only_extra["preKubeadmCommands"])


@pytest.mark.parametrize(
    ("servers", "match"),
    [
        (("https://hpcimageacr.azurecr.io",), "registry hostnames"),
        (("hpcimageacr.azurecr.io/repo",), "registry hostnames"),
        (("hpcimageacr.azurecr.io", "HPCIMAGEACR.azurecr.io"), "duplicate"),
    ],
)
def test_byo_additional_acr_servers_validation(servers, match) -> None:
    with pytest.raises(ValueError, match=match):
        _workload_spec(additionalAcrServers=servers)
