"""Outer-stack AKS identities and their resource-scoped permissions."""

from uuid import NAMESPACE_URL, uuid5

import pulumi
import pulumi_azure_native as azure_native
from azure.mgmt.core.tools import parse_resource_id

from lib.config import NonEmptyStr, PulumiConfigModel


_MANAGED_IDENTITY_OPERATOR_ROLE_ID = "f1a07417-d97a-45cb-824c-7a7467783830"
_NETWORK_CONTRIBUTOR_ROLE_ID = "4d97b98b-1d4f-4787-a291-c67834d212e7"
_AKS_RBAC_CLUSTER_ADMIN_ROLE_ID = "b1ff04bb-8a4e-4dc4-8eb5-8693973ce19b"


class AKSIdentityConfig(PulumiConfigModel):
    control_plane_resource_id: NonEmptyStr
    kubelet_resource_id: NonEmptyStr


class AKSWorkloadResourceGroup(pulumi.ComponentResource):
    """Outer-stack-owned resource group when pre-baked AKS identities are supplied."""

    workload_resource_group: pulumi.Output[str]

    def __init__(
        self,
        name: str,
        *,
        subscription_id: str,
        location: str,
        tags: dict[str, str],
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__("ca4s:azure:AKSWorkloadResourceGroup", name, props={}, opts=opts)
        provider = azure_native.Provider(
            f"{name}-provider",
            subscription_id=subscription_id,
            opts=pulumi.ResourceOptions(parent=self),
        )
        group = azure_native.resources.ResourceGroup(
            f"{name}-rg",
            location=location,
            tags=tags,
            opts=pulumi.ResourceOptions(parent=self, provider=provider),
        )
        self.workload_resource_group = group.name
        self.register_outputs({"workload_resource_group": self.workload_resource_group})


class AKSClusterIdentities(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        *,
        subscription_id: str,
        location: str,
        workload_resource_group: str | None,
        tags: dict[str, str],
        cluster_admin_identity_resource_id: pulumi.Input[str] | None = None,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__("ca4s:azure:AKSClusterIdentities", name, props={}, opts=opts)
        provider = azure_native.Provider(
            f"{name}-provider", subscription_id=subscription_id,
            opts=pulumi.ResourceOptions(parent=self),
        )
        resource_options = pulumi.ResourceOptions(parent=self, provider=provider)
        group = azure_native.resources.ResourceGroup(
            f"{name}-rg", location=location, tags=tags, opts=resource_options,
        )
        self.workload_resource_group = pulumi.Output.from_input(workload_resource_group or group.name)
        workload_group_scope = pulumi.Output.concat(
            f"/subscriptions/{subscription_id}/resourceGroups/", self.workload_resource_group,
        )
        control_plane = azure_native.managedidentity.UserAssignedIdentity(
            f"{name}-control-plane", resource_group_name=group.name,
            location=location, tags=tags, opts=resource_options,
        )
        kubelet = azure_native.managedidentity.UserAssignedIdentity(
            f"{name}-kubelet", resource_group_name=group.name,
            location=location, tags=tags, opts=resource_options,
        )
        role_bindings: list[tuple[str, str, pulumi.Input[str], pulumi.Input[str]]] = [
            ("kubelet-operator", _MANAGED_IDENTITY_OPERATOR_ROLE_ID, kubelet.id, control_plane.principal_id),
            ("network", _NETWORK_CONTRIBUTOR_ROLE_ID, workload_group_scope, control_plane.principal_id),
        ]
        if cluster_admin_identity_resource_id is not None:
            admin_parts = pulumi.Output.from_input(cluster_admin_identity_resource_id).apply(
                parse_resource_id
            )
            admin_provider = azure_native.Provider(
                f"{name}-admin-identity-provider",
                subscription_id=admin_parts.apply(lambda parts: parts["subscription"]),
                opts=pulumi.ResourceOptions(parent=self),
            )
            admin_identity = azure_native.managedidentity.get_user_assigned_identity_output(
                resource_group_name=admin_parts.apply(lambda parts: parts["resource_group"]),
                resource_name=admin_parts.apply(lambda parts: parts["name"]),
                opts=pulumi.InvokeOutputOptions(provider=admin_provider, parent=self),
            )
            role_bindings.append((
                "rbac-cluster-admin",
                _AKS_RBAC_CLUSTER_ADMIN_ROLE_ID,
                workload_group_scope,
                admin_identity.principal_id,
            ))
        grants = []
        for suffix, role_id, scope, principal_id in role_bindings:
            assignment_name = pulumi.Output.all(scope, principal_id).apply(
                lambda values, role_id=role_id: str(uuid5(
                    NAMESPACE_URL, f"{values[0].casefold()}:{values[1].casefold()}:{role_id}",
                ))
            )
            grants.append(azure_native.authorization.RoleAssignment(
                f"{name}-{suffix}", scope=scope,
                principal_id=principal_id, principal_type="ServicePrincipal",
                role_assignment_name=assignment_name,
                role_definition_id=(
                    f"/subscriptions/{subscription_id}/providers/Microsoft.Authorization/roleDefinitions/{role_id}"
                ),
                opts=resource_options,
            ))
        self.kubelet_principal_id = kubelet.principal_id
        self.config = pulumi.Output.all(
            control_plane.id, kubelet.id, *[grant.id for grant in grants],
        ).apply(lambda values: AKSIdentityConfig(
            control_plane_resource_id=values[0], kubelet_resource_id=values[1],
        ))
        self.register_outputs({
            "config": self.config.apply(lambda config: config.to_config()),
            "kubelet_principal_id": self.kubelet_principal_id,
            "workload_resource_group": self.workload_resource_group,
        })