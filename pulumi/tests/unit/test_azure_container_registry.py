# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from __future__ import annotations

import pytest
import pulumi
from pydantic import ValidationError

from azure_container_registry import (
    AzureContainerRegistryConfig,
    AzureContainerRegistryPullAccess,
    EphemeralAzureContainerRegistry,
)
from azure_aks_identity import AKSClusterIdentities, AKSWorkloadResourceGroup


@pytest.mark.parametrize("workload_group", [None, "workload"])
def test_aks_identities_have_only_scoped_network_and_identity_grants(workload_group) -> None:
    resources = []

    class Mocks(pulumi.runtime.Mocks):
        def new_resource(self, args):
            resources.append(args)
            outputs = dict(args.inputs)
            outputs.setdefault("name", args.name)
            outputs["principalId"] = f"{args.name}-principal"
            return f"/subscriptions/sub/resourceGroups/identities/providers/Microsoft.ManagedIdentity/userAssignedIdentities/{args.name}", outputs

        def call(self, args):
            raise AssertionError(f"unexpected invoke: {args.token}")

    pulumi.runtime.set_mocks(Mocks())

    @pulumi.runtime.test
    def check():
        identities = AKSClusterIdentities(
            "aks", subscription_id="sub", location="westus2",
            workload_resource_group=workload_group, tags={"Owner": "test"},
        )

        def verify(config):
            grants = {resource.name: resource.inputs for resource in resources
                      if resource.typ == "azure-native:authorization:RoleAssignment"}
            assert set(grants) == {"aks-kubelet-operator", "aks-network"}
            assert grants["aks-kubelet-operator"]["scope"] == config.kubelet_resource_id
            assert grants["aks-kubelet-operator"]["roleDefinitionId"].endswith("/f1a07417-d97a-45cb-824c-7a7467783830")
            assert grants["aks-network"]["scope"] == f"/subscriptions/sub/resourceGroups/{workload_group or 'aks-rg'}"
            assert grants["aks-network"]["roleDefinitionId"].endswith("/4d97b98b-1d4f-4787-a291-c67834d212e7")
            assert all(grant["principalId"] == "aks-control-plane-principal" for grant in grants.values())
            assert config.control_plane_resource_id != config.kubelet_resource_id

        return identities.config.apply(verify)

    check()


def test_aks_identities_grant_rbac_cluster_admin_to_cluster_admin_identity() -> None:
    resources = []
    invokes = []

    class Mocks(pulumi.runtime.Mocks):
        def new_resource(self, args):
            resources.append(args)
            outputs = dict(args.inputs)
            outputs.setdefault("name", args.name)
            outputs["principalId"] = f"{args.name}-principal"
            return f"/subscriptions/sub/resourceGroups/identities/providers/Microsoft.ManagedIdentity/userAssignedIdentities/{args.name}", outputs

        def call(self, args):
            invokes.append(args)
            assert args.token == "azure-native:managedidentity:getUserAssignedIdentity"
            return {"principalId": "runner-uami-principal"}

    pulumi.runtime.set_mocks(Mocks())

    @pulumi.runtime.test
    def check():
        identities = AKSClusterIdentities(
            "aks", subscription_id="sub", location="westus2",
            workload_resource_group=None, tags={"Owner": "test"},
            cluster_admin_identity_resource_id=(
                "/subscriptions/runner-sub/resourceGroups/runner-rg/"
                "providers/Microsoft.ManagedIdentity/userAssignedIdentities/runner-uami"
            ),
        )

        def verify(_config):
            grants = {resource.name: resource.inputs for resource in resources
                      if resource.typ == "azure-native:authorization:RoleAssignment"}
            assert set(grants) == {"aks-kubelet-operator", "aks-network", "aks-rbac-cluster-admin"}
            admin_grant = grants["aks-rbac-cluster-admin"]
            assert admin_grant["principalId"] == "runner-uami-principal"
            assert admin_grant["principalType"] == "ServicePrincipal"
            assert admin_grant["scope"] == "/subscriptions/sub/resourceGroups/aks-rg"
            assert admin_grant["roleDefinitionId"].endswith("/b1ff04bb-8a4e-4dc4-8eb5-8693973ce19b")
            assert len(invokes) == 1

        return identities.config.apply(verify)

    check()


def test_ephemeral_acr_provisions_registry_with_admin_disabled() -> None:
    resources: list[pulumi.runtime.MockResourceArgs] = []

    class RegistryMocks(pulumi.runtime.Mocks):
        def new_resource(self, args):
            resources.append(args)
            outputs = dict(args.inputs)
            outputs.setdefault("name", args.name)
            if args.typ == "azure-native:containerregistry:Registry":
                outputs["name"] = args.inputs["registryName"]
                outputs["loginServer"] = outputs["name"] + ".azurecr.io"
            return f"/subscriptions/sub/resourceGroups/{args.name}", outputs

        def call(self, args):
            raise AssertionError(f"unexpected provider invoke: {args.token}")

    pulumi.runtime.set_mocks(RegistryMocks())

    @pulumi.runtime.test
    def check():
        registry = EphemeralAzureContainerRegistry(
            "workload-registry", subscription_id="sub", location="westus2",
        )

        def verify(config):
            assert config.server.endswith(".azurecr.io")
            assert config.resource_id is not None
            resource = next(item for item in resources if item.typ == "azure-native:containerregistry:Registry")
            assert resource.inputs["sku"] == {"name": "Basic"}
            assert resource.inputs["adminUserEnabled"] is False
            assert resource.inputs["registryName"].isalnum()
            assert any(item.typ == "azure-native:resources:ResourceGroup" for item in resources)
            assignments = [item for item in resources if item.typ == "azure-native:authorization:RoleAssignment"]
            assert assignments == []

        return registry.config.apply(verify)

    check()


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"server": "https://registry.example"}, "without a scheme or path"),
        ({"server": "registry.example/path"}, "without a scheme or path"),
        ({"server": "ca4s.azurecr.io"}, "resourceId"),
    ],
)
def test_registry_rejects_invalid_transport_and_identity(
    data: dict[str, object],
    message: str,
) -> None:
    with pytest.raises(ValidationError, match=message):
        AzureContainerRegistryConfig.model_validate(data)


def test_resolved_registry_coordinates_round_trip_without_credentials() -> None:
    registry = AzureContainerRegistryConfig(
        server="images.azurecr.io",
        resource_id="/subscriptions/sub/resourceGroups/rg/providers/Microsoft.ContainerRegistry/registries/images",
    )
    assert AzureContainerRegistryConfig.model_validate(registry.to_config()) == registry
    assert set(registry.to_config()) == {"server", "resourceId"}


@pytest.mark.parametrize("identity_kind", ["aks", "azure-byo"])
def test_workload_pull_access_targets_managed_registry_and_node_identity(identity_kind):
    resources = []
    registry_id = "/subscriptions/registry-sub/resourceGroups/acr/providers/Microsoft.ContainerRegistry/registries/ephemeral"

    class AccessMocks(pulumi.runtime.Mocks):
        def new_resource(self, args):
            resources.append(args)
            return args.name, args.inputs

        def call(self, args):
            assert args.token == "azure-native:managedidentity:getUserAssignedIdentity"
            assert args.args["resourceGroupName"] == "nodes"
            assert args.args["resourceName"] == "node-identity"
            return {"principalId": "byo-node-principal"}

    pulumi.runtime.set_mocks(AccessMocks())

    @pulumi.runtime.test
    def check():
        identity = (
            {"principal_id": pulumi.Output.from_input("aks-kubelet-principal")}
            if identity_kind == "aks"
            else {"identity_resource_id": pulumi.Output.from_input(
                "/subscriptions/workload-sub/resourceGroups/nodes/providers/Microsoft.ManagedIdentity/userAssignedIdentities/node-identity"
            )}
        )
        access = AzureContainerRegistryPullAccess(
            "pull", registry=AzureContainerRegistryConfig(server="ephemeral.azurecr.io", resource_id=registry_id),
            **identity,
        )

        def verify(_):
            role = next(item for item in resources if item.typ == "azure-native:authorization:RoleAssignment")
            assert role.inputs["scope"] == registry_id
            assert role.inputs["principalId"] == ("aks-kubelet-principal" if identity_kind == "aks" else "byo-node-principal")
            assert role.inputs["roleDefinitionId"] == (
                "/subscriptions/registry-sub/providers/Microsoft.Authorization/"
                "roleDefinitions/7f951dda-4ed3-4680-a7ca-43fe172d538d"
            )
            providers = [item for item in resources if item.typ == "pulumi:providers:azure-native"]
            assert {item.inputs["subscriptionId"] for item in providers} == (
                {"registry-sub"} if identity_kind == "aks" else {"registry-sub", "workload-sub"}
            )
            assert all("clientId" not in item.inputs and "useMsi" not in item.inputs for item in providers)

        return access.role_assignment_id.apply(verify)

    check()


def test_aks_workload_resource_group_creates_only_group_without_uamis_or_roles() -> None:
    resources = []

    class Mocks(pulumi.runtime.Mocks):
        def new_resource(self, args):
            resources.append(args)
            outputs = dict(args.inputs)
            outputs.setdefault("name", args.name)
            return args.name, outputs

        def call(self, args):
            raise AssertionError(f"unexpected invoke: {args.token}")

    pulumi.runtime.set_mocks(Mocks())

    @pulumi.runtime.test
    def check():
        group = AKSWorkloadResourceGroup(
            "aks-workload", subscription_id="sub", location="westus2", tags={"Owner": "test"},
        )

        def verify(name):
            assert name == "aks-workload-rg"
            types = {item.typ for item in resources}
            assert "azure-native:resources:ResourceGroup" in types
            assert "azure-native:managedidentity:UserAssignedIdentity" not in types
            assert "azure-native:authorization:RoleAssignment" not in types

        return group.workload_resource_group.apply(verify)

    check()