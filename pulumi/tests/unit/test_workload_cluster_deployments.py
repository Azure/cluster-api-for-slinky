# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from __future__ import annotations

import pytest
import pulumi
import pulumi_kubernetes as k8s

from stacks.workload_cluster.workload_cluster_deployments import (
    _cert_manager_values,
    _coredns_controller_placement_spec,
    _keda_release_name,
    _keda_scaled_object_name,
    _keda_scaled_object_spec,
    _keda_values,
    _prometheus_server_address,
    _prometheus_service_name,
    _prometheus_values,
    _SLINKY_CHART_VERSION,
    _slurm_operator_values,
    _slurm_bridge_token_spec,
    _slurm_bridge_toleration,
    _slurm_bridge_values,
    _slurm_nodeset_name,
    _slurm_nodeset_values,
    _slurm_values,
    SlinkyDeploymentConfig,
    SlinkyImageConfig,
    SlurmNodeSetSpec,
    WorkloadClusterDeployments,
)
from stacks.workload_cluster.workload_cluster_infrastructure import (
    controller_node_affinity,
    controller_pod_spec,
    controller_taint,
    controller_tolerations,
)


def test_controller_pool_uses_critical_addons_only_taint() -> None:
    assert controller_taint() == {
        "key": "CriticalAddonsOnly",
        "value": "true",
        "effect": "NoSchedule",
    }
    assert controller_tolerations() == [
        {
            "key": "CriticalAddonsOnly",
            "operator": "Exists",
            "effect": "NoSchedule",
        }
    ]


def test_prometheus_values_pin_components_to_controller_node() -> None:
    values = _prometheus_values()
    expected_affinity = controller_node_affinity()
    expected_tolerations = controller_tolerations()

    assert values["prometheus"]["prometheusSpec"] == {
        "serviceMonitorSelectorNilUsesHelmValues": False,
        "podMonitorSelectorNilUsesHelmValues": False,
        "affinity": expected_affinity,
        "tolerations": expected_tolerations,
    }
    assert values["alertmanager"]["alertmanagerSpec"] == {
        "affinity": expected_affinity,
        "tolerations": expected_tolerations,
    }
    assert values["prometheusOperator"]["affinity"] == expected_affinity
    assert values["prometheusOperator"]["tolerations"] == expected_tolerations
    assert values["grafana"] == {
        "affinity": expected_affinity,
        "tolerations": expected_tolerations,
    }
    assert values["kube-state-metrics"] == {
        "affinity": expected_affinity,
        "tolerations": expected_tolerations,
    }


def test_keda_names_are_instance_scoped() -> None:
    assert _keda_release_name("local") == "local-keda"
    assert _keda_scaled_object_name("local", "compute") == "local-compute-nodeset-scaler"


def test_keda_values_pin_components_to_controller_node() -> None:
    values = _keda_values()
    expected_tolerations = controller_tolerations()
    expected_placement = {
        "affinity": controller_node_affinity(),
        "tolerations": expected_tolerations,
    }

    assert values["affinity"] == controller_node_affinity()
    assert values["tolerations"] == expected_tolerations
    assert values["metricsServer"] == expected_placement
    assert values["webhooks"] == expected_placement


def test_cert_manager_values_pin_every_chart_pod_to_controller_node() -> None:
    values = _cert_manager_values()
    expected_placement = {
        "affinity": controller_node_affinity(),
        "tolerations": controller_tolerations(),
    }

    assert values["affinity"] == expected_placement["affinity"]
    assert values["tolerations"] == expected_placement["tolerations"]
    assert values["webhook"] == expected_placement
    assert values["cainjector"] == expected_placement
    assert values["startupapicheck"] == expected_placement


def test_slinky_deployment_config_preserves_published_defaults() -> None:
    config = SlinkyDeploymentConfig()

    assert config.chart("slurm-operator-crds") == (
        "oci://ghcr.io/slinkyproject/charts/slurm-operator-crds"
    )
    assert config.operator_crds_chart_version == _SLINKY_CHART_VERSION
    assert config.operator_chart_version == _SLINKY_CHART_VERSION
    assert config.slurm_chart_version == _SLINKY_CHART_VERSION
    assert config.chart_plain_http is False
    assert "image" not in _slurm_operator_values(config)["operator"]
    assert "image" not in _slurm_operator_values(config)["webhook"]


def test_slurm_operator_values_apply_custom_images_and_pull_secrets() -> None:
    config = SlinkyDeploymentConfig(
        chart_oci_prefix="oci://registry.example/charts/",
        operator_crds_chart_version="1.3.0-dev.1",
        operator_chart_version="1.3.0-dev.2",
        slurm_chart_version="1.3.0-dev.3",
        operator_image=SlinkyImageConfig(
            repository="registry.example/slurm-operator",
            tag="feature",
        ),
        webhook_image=SlinkyImageConfig(
            repository="registry.example/slurm-operator-webhook",
            digest="sha256:abc123",
        ),
        image_pull_secrets=("registry-credentials",),
    )

    assert config.chart("slurm-operator") == (
        "oci://registry.example/charts/slurm-operator"
    )
    assert _slurm_operator_values(config) == {
        "operator": {
            **controller_pod_spec(),
            "image": {
                "repository": "registry.example/slurm-operator",
                "tag": "feature",
            },
        },
        "webhook": {
            **controller_pod_spec(),
            "podsBinding": True,
            "mutating": {"failurePolicy": "Fail"},
            "image": {
                "repository": "registry.example/slurm-operator-webhook",
                "digest": "sha256:abc123",
            },
        },
        "imagePullSecrets": [{"name": "registry-credentials"}],
    }


@pytest.mark.parametrize(
    "image",
    [
        {"repository": "registry.example/slurm-operator"},
        {
            "repository": "registry.example/slurm-operator",
            "tag": "feature",
            "digest": "sha256:abc123",
        },
    ],
)
def test_slinky_image_requires_exactly_one_version_selector(
    image: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match="exactly one of tag or digest"):
        SlinkyImageConfig.model_validate(image)


def test_plain_http_requires_oci_chart_source() -> None:
    with pytest.raises(ValueError, match="oci://"):
        SlinkyDeploymentConfig(
            chart_oci_prefix="http://registry.example/charts",
            chart_plain_http=True,
        )


def test_coredns_patch_pins_to_controller_node() -> None:
    assert _coredns_controller_placement_spec() == {
        "template": {
            "spec": {
                "affinity": controller_node_affinity(),
                "tolerations": controller_tolerations(),
            }
        }
    }


def test_slurm_nodeset_values_pin_pods_to_initial_node() -> None:
    values = _slurm_nodeset_values(
        SlurmNodeSetSpec(name="compute", node_type="compute", replicas=1)
    )

    assert values["scaleStrategy"] == {"statefulset": {"pinToNode": True}}
    assert "pinToNode" not in values
    assert values["preferKubernetesNodeName"] is True
    assert values["pruneSlurmNodeRecords"] == "Auto"
    assert values["oversubscribeNode"] is False
    assert values["slurmd"]["image"] == {
        "repository": "ghcr.io/slinkyproject/slurmd",
        "tag": "26.05-ubuntu26.04",
    }
    assert values["podSpec"]["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"][0]["matchExpressions"][0] == {
        "key": "slinky.slurm.net/node-type",
        "operator": "In",
        "values": ["compute"],
    }
    assert "podAntiAffinity" not in values["podSpec"]["affinity"]
    assert values["podSpec"]["tolerations"] == [_slurm_bridge_toleration()]


def test_slurm_bridge_uses_compute_partition_and_controller_placement() -> None:
    placement = controller_pod_spec()
    assert _slurm_bridge_values() == {
        "schedulerConfig": {"partition": "compute"},
        "sharedConfig": {
            "slurmJwtSecret": {
                "name": "slurm-bridge-token",
                "key": "auth-token",
            },
        },
        "upgradeHook": {
            "nodeSelector": {"slinky.slurm.net/node-type": "controller"},
            "tolerations": placement["tolerations"],
        },
        "admission": placement,
        "scheduler": placement,
    }


def test_slurm_bridge_token_uses_slurm_chart_jwt_key() -> None:
    assert _slurm_bridge_token_spec() == {
        "jwtKeyRef": {"name": "slurm-auth-jwt", "key": "jwt.key"},
        "secretRef": {"name": "slurm-bridge-token", "key": "auth-token"},
        "username": "slurm",
        "refresh": True,
        "lifetime": "8760h",
    }


@pytest.mark.parametrize("plain_http", [False, True])
def test_bridge_resources_and_readiness_in_both_chart_paths(plain_http: bool) -> None:
    resources = {}
    options = {}

    class DeploymentMocks(pulumi.runtime.Mocks):
        def new_resource(self, args):
            resources[args.name] = args
            outputs = dict(args.inputs)
            if args.typ == "kubernetes:helm.sh/v3:Release":
                outputs["status"] = {
                    "name": args.name,
                    "namespace": args.inputs["namespace"],
                    "version": args.inputs["version"],
                    "status": "deployed",
                }
            elif args.typ == "kubernetes:helm.sh/v4:Chart":
                outputs["resources"] = []
            return args.name, outputs

        def call(self, args):
            raise AssertionError(f"unexpected provider invoke: {args.token}")

    def record_options(args):
        options[args.name] = args.opts
        return None

    pulumi.runtime.set_mocks(DeploymentMocks())

    @pulumi.runtime.test
    def check():
        provider = k8s.Provider("workload", kubeconfig="{}")
        deployments = WorkloadClusterDeployments(
            "deployments",
            instance="test",
            slurm_node_sets=(SlurmNodeSetSpec(name="compute", node_type="compute", replicas=1),),
            slinky=SlinkyDeploymentConfig(
                chart_plain_http=plain_http,
                operator_image=SlinkyImageConfig(repository="registry.example/operator", tag="custom"),
            ),
            workload_provider=provider,
            opts=pulumi.ResourceOptions(transformations=[record_options]),
        )

        def verify(values):
            version, status, ready, ready_dependencies, token_dependencies, bridge_dependencies = values
            assert version == "1.3.1"
            assert status["name"] == "slurm-bridge"
            assert ready is True
            bridge = resources["slurm-bridge"]
            token = resources["slurm-bridge-token"]
            assert bridge.typ == "kubernetes:helm.sh/v3:Release"
            assert bridge.inputs["chart"] == "oci://ghcr.io/slinkyproject/charts/slurm-bridge"
            assert bridge.inputs["version"] == version
            assert bridge.inputs["namespace"] == token.inputs["metadata"]["namespace"] == "slurm"
            assert bridge.inputs["values"] == _slurm_bridge_values()
            assert token.typ == "kubernetes:slinky.slurm.net/v1beta1:Token"
            assert token.inputs["spec"] == _slurm_bridge_token_spec()
            assert token.inputs["metadata"]["annotations"]["pulumi.com/waitFor"] == "jsonpath={.status.issuedAt}"
            assert {urn.rsplit("::", 1)[-1] for urn in token_dependencies} == {"slurm", "slurm-operator"}
            assert {urn.rsplit("::", 1)[-1] for urn in bridge_dependencies} == {
                "slurm-bridge-namespace", "slurm-bridge-token", "slurm", "workload-cert-manager",
            }
            assert any(urn.endswith("::slurm-bridge") for urn in ready_dependencies)
            assert options["slurm-bridge"].provider is provider
            assert options["slurm-bridge-token"].provider is provider
            expected_type = "kubernetes:helm.sh/v4:Chart" if plain_http else "kubernetes:helm.sh/v3:Release"
            assert resources["slurm"].typ == expected_type
            assert resources["slurm"].inputs["values"]["nodesets"]["compute"]["podSpec"]["tolerations"] == [{
                "key": "slinky.slurm.net/managed-node",
                "operator": "Equal",
                "value": "slurm-bridge-scheduler",
                "effect": "NoExecute",
            }]
            assert resources["slurm-operator"].inputs["values"]["operator"]["image"] == {
                "repository": "registry.example/operator", "tag": "custom",
            }

        return pulumi.Output.all(
            deployments.slurm_bridge_chart_version,
            deployments.slurm_bridge_status,
            deployments.workload_cluster_ready,
            pulumi.Output.from_input(deployments.workload_cluster_ready.resources()).apply(
                lambda dependencies: pulumi.Output.all(*[resource.urn for resource in dependencies])
            ),
            pulumi.Output.all(*[resource.urn for resource in options["slurm-bridge-token"].depends_on]),
            pulumi.Output.all(*[resource.urn for resource in options["slurm-bridge"].depends_on]),
        ).apply(verify)

    check()


def test_slurm_values_use_container_compatible_cgroups() -> None:
    values = _slurm_values(())

    assert values["controller"]["extraConfMap"]["ReturnToService"] == "2"
    assert values["configFiles"]["cgroup.conf"] == (
        "CgroupPlugin=cgroup/v2\nIgnoreSystemd=yes\n"
    )


def test_slinky_chart_supports_nodeset_oversubscription_control() -> None:
    assert _SLINKY_CHART_VERSION == "1.3.1"


def test_prometheus_server_address_uses_helm_release_name() -> None:
    assert (
        _prometheus_service_name("prometheus-a9b5a75d")
        == "prometheus-a9b5a75d-kube-p-prometheus"
    )
    assert _prometheus_server_address("prometheus-a9b5a75d") == (
        "http://prometheus-a9b5a75d-kube-p-prometheus."
        "prometheus.svc.cluster.local:9090"
    )


@pytest.mark.parametrize("partition_name", ["compute", "gpu"])
@pytest.mark.parametrize("min_replicas", [0, 1])
def test_keda_scaled_object_targets_slurm_nodeset(
    partition_name: str, min_replicas: int,
) -> None:
    assert _slurm_nodeset_name("slurm-87aab368", partition_name) == (
        f"slurm-87aab368-worker-{partition_name}"
    )

    spec = _keda_scaled_object_spec(
        node_set_name=f"slurm-87aab368-worker-{partition_name}",
        partition_name=partition_name,
        min_replicas=min_replicas,
        max_replicas=10,
        prometheus_server_address=(
            "http://prometheus-a9b5a75d-kube-p-prometheus."
            "prometheus.svc.cluster.local:9090"
        ),
    )

    assert spec == {
        "scaleTargetRef": {
            "apiVersion": "slinky.slurm.net/v1beta1",
            "kind": "NodeSet",
            "name": f"slurm-87aab368-worker-{partition_name}",
        },
        "minReplicaCount": min_replicas,
        "maxReplicaCount": 10,
        "triggers": [
            {
                "type": "prometheus",
                "metadata": {
                    "serverAddress": (
                        "http://prometheus-a9b5a75d-kube-p-prometheus."
                        "prometheus.svc.cluster.local:9090"
                    ),
                    "query": (
                        f'max(ca4s_slurm_worker_demand{{namespace="slurm",partition="{partition_name}"}} '
                        'and on (job, instance) '
                        '(up{namespace="slurm",service="slurm-capacity-metrics"} == 1))'
                    ),
                    "threshold": "1",
                    "ignoreNullValues": "false",
                    "unsafeSsl": "true",
                },
            }
        ],
    }


def test_slurm_capacity_collector_is_wired_to_scaled_partitions() -> None:
    from stacks.workload_cluster.workload_cluster_deployments import KEDANodeSetScalerSpec

    values = _slurm_values(
        (SlurmNodeSetSpec(name="compute", node_type="compute", replicas=1),),
        (KEDANodeSetScalerSpec(node_set_name="compute", min_replicas=1, max_replicas=10),),
    )
    name = "slurm-capacity-metrics"
    controller = values["controller"]
    sidecar = controller["podSpec"]["containers"][0]
    assert sidecar["name"] == name
    assert sidecar["command"] == ["python3", "/opt/ca4s/slurm_capacity.py", "--limits", '{"compute": 10}']
    assert sidecar["volumeMounts"] == [
        {"name": name, "mountPath": "/opt/ca4s", "readOnly": True},
        {"name": "slurm-etc", "mountPath": "/etc/slurm", "readOnly": True},
        {"name": "slurm-authsocket", "mountPath": "/run/slurmctld", "readOnly": True},
    ]
    assert len(controller["metadata"]["annotations"]["checksum/ca4s-slurm-capacity"]) == 64
    objects = {resource["kind"]: resource for resource in values["extraObjects"]}
    assert objects["ConfigMap"]["metadata"]["annotations"] == {"pulumi.com/patchForce": "true"}
    assert "def calculate_demand(" in objects["ConfigMap"]["data"]["slurm_capacity.py"]
    assert "{{" not in objects["ConfigMap"]["data"]["slurm_capacity.py"]
    assert objects["Service"]["spec"]["selector"] == controller["metadata"]["labels"]
    assert objects["ServiceMonitor"]["spec"]["selector"]["matchLabels"] == objects["Service"]["metadata"]["labels"]
    assert objects["ServiceMonitor"]["spec"]["endpoints"][0]["port"] == sidecar["ports"][0]["name"]
    assert "extraObjects" not in _slurm_values(())


def test_jobset_and_dra_configs_default_disabled_and_round_trip() -> None:
    from stacks.workload_cluster.workload_cluster_class_azure_byo import (
        AzureBYOWorkloadClusterConfig,
        AzureBYOWorkloadSpec,
    )
    from stacks.workload_cluster.workload_cluster_deployments import (
        DRADeploymentConfig,
        DRANETConfig,
        JobSetDeploymentConfig,
        NvidiaGpuDRAConfig,
        _dranet_device_class_specs,
        _dranet_values,
        _jobset_values,
        _nvidia_dra_values,
    )

    default_cluster = AzureBYOWorkloadClusterConfig(
        parameters=AzureBYOWorkloadSpec(
            subscription_id="44444444-4444-4444-4444-444444444444",
            location="westus2",
        )
    )
    dumped_default = default_cluster.to_config()
    assert "jobset" not in dumped_default
    assert "dra" not in dumped_default

    enabled_cluster = AzureBYOWorkloadClusterConfig.model_validate(
        {
            "className": "azure-byo",
            "parameters": {
                "subscriptionId": "44444444-4444-4444-4444-444444444444",
                "location": "southcentralus",
            },
            "jobset": {"enabled": True},
            "dra": {
                "nvidiaGpu": {"enabled": True, "computeDomainsEnabled": True},
                "dranet": {"enabled": True},
            },
        }
    )
    round_tripped = AzureBYOWorkloadClusterConfig.model_validate(enabled_cluster.to_config())
    assert round_tripped.jobset == JobSetDeploymentConfig(enabled=True)
    assert round_tripped.dra == DRADeploymentConfig(
        nvidia_gpu=NvidiaGpuDRAConfig(enabled=True, compute_domains_enabled=True),
        dranet=DRANETConfig(enabled=True),
    )

    jobset_vals = _jobset_values()
    assert jobset_vals["certManager"] == {"enable": False}
    assert jobset_vals["controller"]["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"][0]["matchExpressions"][0]["values"] == ["controller"]

    nvidia_vals = _nvidia_dra_values(NvidiaGpuDRAConfig(enabled=True))
    assert nvidia_vals["gpuResourcesEnabledOverride"] is True
    assert nvidia_vals["nvidiaDriverRoot"] == "/run/nvidia/driver"
    assert nvidia_vals["resources"] == {
        "gpus": {"enabled": True},
        "computeDomains": {"enabled": False},
    }
    assert nvidia_vals["kubeletPlugin"]["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"][0]["matchExpressions"] == [
        {"key": "slinky.slurm.net/node-type", "operator": "In", "values": ["compute"]},
        {
            "key": "feature.node.kubernetes.io/pci-10de.present",
            "operator": "In",
            "values": ["true"],
        },
    ]

    dranet_vals = _dranet_values(DRANETConfig(enabled=True))
    assert dranet_vals["args"] == {
        "moveIBInterfaces": False,
        "featureGates": "PersistentResourceSliceAttributes=true",
    }
    assert dranet_vals["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"][0]["matchExpressions"][0]["values"] == ["compute"]

    classes = _dranet_device_class_specs()
    assert set(classes) == {"dra.net", "rdma.dra.net"}
    assert classes["dra.net"]["selectors"][0]["cel"]["expression"] == (
        "device.driver == 'dra.net'"
    )
    assert classes["rdma.dra.net"]["selectors"][0]["cel"]["expression"] == (
        "device.driver == 'dra.net' && "
        "has(device.attributes['dra.net'].pciAddress) && "
        "has(device.attributes['dra.net'].rdma) && "
        "device.attributes['dra.net'].rdma == true"
    )


def test_dra_slurm_gres_count_requires_enabled() -> None:
    from stacks.workload_cluster.workload_cluster_deployments import (
        AmdGpuDRAConfig,
        DRANETConfig,
        NvidiaGpuDRAConfig,
    )

    with pytest.raises(ValueError, match="slurmGresCount requires enabled: true"):
        NvidiaGpuDRAConfig(enabled=False, slurm_gres_count=8)

    with pytest.raises(ValueError, match="slurmGresCount requires enabled: true"):
        AmdGpuDRAConfig(enabled=False, slurm_gres_count=8)

    with pytest.raises(ValueError, match="slurmGresCount requires enabled: true"):
        DRANETConfig(enabled=False, slurm_gres_count=1)


def test_amd_gpu_dra_values_gres_and_bridge_device_profiles() -> None:
    from stacks.workload_cluster.workload_cluster_deployments import (
        AmdGpuDRAConfig,
        DRADeploymentConfig,
        DRANETConfig,
        _amd_dra_values,
    )

    amd_vals = _amd_dra_values(AmdGpuDRAConfig(enabled=True))
    assert amd_vals["kubeletPlugin"]["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"][0]["matchExpressions"][0]["values"] == ["compute"]
    assert amd_vals["kubeletPlugin"]["tolerations"] == [
        {"key": "amd.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
        _slurm_bridge_toleration(),
    ]

    dra = DRADeploymentConfig(
        amd_gpu=AmdGpuDRAConfig(enabled=True, slurm_gres_count=8),
        dranet=DRANETConfig(enabled=True, slurm_gres_count=8),
    )
    bridge_vals = _slurm_bridge_values(dra)
    profiles = bridge_vals["sharedConfig"]["deviceProfiles"]
    assert [p["name"] for p in profiles] == [
        "cpu",
        "gpu.nvidia.com",
        "dranet-rdma",
        "gpu.amd.com",
    ]
    assert profiles[-1] == {
        "name": "gpu.amd.com",
        "driver": "gpu.amd.com",
        "selector": "device.driver == 'gpu.amd.com'",
        "backend": {"type": "indexed-gres", "gresName": "gpu"},
    }
    assert "deviceProfiles" not in _slurm_bridge_values(DRADeploymentConfig())["sharedConfig"]

    node_sets = (SlurmNodeSetSpec(name="compute", node_type="compute", replicas=2),)
    mi300x = _slurm_values(node_sets, dra=dra)
    assert mi300x["controller"]["extraConfMap"]["GresTypes"] == ["gpu", "nic"]
    assert mi300x["configFiles"]["gres.conf"] == (
        "Name=gpu Type=gpu.amd.com File=/dev/dri/renderD[128-135]\n"
        "Name=nic Type=dranet-rdma File=/dev/infiniband/uverbs[0-7]\n"
    )
    assert mi300x["nodesets"]["compute"]["extraConfMap"] == {
        "Gres": "gpu:gpu.amd.com:8,nic:dranet-rdma:8",
    }


def test_slurm_values_wire_mcs_and_dra_gres_for_hybrid_nodes() -> None:
    from stacks.workload_cluster.workload_cluster_deployments import (
        DRADeploymentConfig,
        DRANETConfig,
        NvidiaGpuDRAConfig,
    )

    node_sets = (SlurmNodeSetSpec(name="compute", node_type="compute", replicas=2),)

    base = _slurm_values(node_sets)
    assert base["controller"]["extraConfMap"] == {
        "ReturnToService": "2",
        "MCSPlugin": "mcs/label",
        "MCSParameters": ["ondemand", "ondemandselect"],
    }
    assert "gres.conf" not in base["configFiles"]
    assert "extraConfMap" not in base["nodesets"]["compute"]

    # Enabled without explicit counts declares GresTypes without static gres.conf.
    types_only = _slurm_values(
        node_sets,
        dra=DRADeploymentConfig(
            nvidia_gpu=NvidiaGpuDRAConfig(enabled=True),
            dranet=DRANETConfig(enabled=True),
        ),
    )
    assert types_only["controller"]["extraConfMap"]["GresTypes"] == ["gpu", "nic"]
    assert "gres.conf" not in types_only["configFiles"]
    assert "extraConfMap" not in types_only["nodesets"]["compute"]

    # V100-shaped node: 8 GPUs, 1 RDMA NIC.
    v100 = _slurm_values(
        node_sets,
        dra=DRADeploymentConfig(
            nvidia_gpu=NvidiaGpuDRAConfig(enabled=True, slurm_gres_count=8),
            dranet=DRANETConfig(enabled=True, slurm_gres_count=1),
        ),
    )
    assert v100["controller"]["extraConfMap"]["GresTypes"] == ["gpu", "nic"]
    assert v100["configFiles"]["gres.conf"] == (
        "Name=gpu Type=gpu.nvidia.com File=/dev/nvidia[0-7]\n"
        "Name=nic Type=dranet-rdma File=/dev/infiniband/uverbs0\n"
    )
    assert v100["nodesets"]["compute"]["extraConfMap"] == {
        "Gres": "gpu:gpu.nvidia.com:8,nic:dranet-rdma:1",
    }

    # >10 GPUs match slurm-bridge's lexicographic gpu-<n> device-name order,
    # and multi-NIC nodes expand into a single uverbs range.
    multi = _slurm_values(
        node_sets,
        dra=DRADeploymentConfig(
            nvidia_gpu=NvidiaGpuDRAConfig(enabled=True, slurm_gres_count=12),
            dranet=DRANETConfig(enabled=True, slurm_gres_count=8),
        ),
    )
    assert multi["configFiles"]["gres.conf"] == (
        "Name=gpu Type=gpu.nvidia.com File=/dev/nvidia[0-1]\n"
        "Name=gpu Type=gpu.nvidia.com File=/dev/nvidia[10-11]\n"
        "Name=gpu Type=gpu.nvidia.com File=/dev/nvidia[2-9]\n"
        "Name=nic Type=dranet-rdma File=/dev/infiniband/uverbs[0-7]\n"
    )
    assert multi["nodesets"]["compute"]["extraConfMap"] == {
        "Gres": "gpu:gpu.nvidia.com:12,nic:dranet-rdma:8",
    }


def test_workload_cluster_deployments_installs_jobset_and_dra_only_when_enabled() -> None:
    import pulumi
    from stacks.workload_cluster.workload_cluster_deployments import (
        AmdGpuDRAConfig,
        DRADeploymentConfig,
        DRANETConfig,
        JobSetDeploymentConfig,
        NvidiaGpuDRAConfig,
        WorkloadClusterDeployments,
    )

    def run_case(enabled: bool) -> list[Any]:
        resources: list[Any] = []

        class Mocks(pulumi.runtime.Mocks):
            def new_resource(self, args):
                resources.append(args)
                outputs = dict(args.inputs)
                outputs.setdefault("name", args.name)
                if args.typ == "kubernetes:helm.sh/v3:Release":
                    outputs["status"] = {"name": args.inputs.get("name", args.name), "status": "deployed"}
                return args.name, outputs

            def call(self, args):
                raise AssertionError(f"unexpected invoke: {args.token}")

        pulumi.runtime.set_mocks(Mocks())

        @pulumi.runtime.test
        def check():
            import pulumi_kubernetes as k8s

            deployments = WorkloadClusterDeployments(
                "deployments",
                instance="caps-self",
                slurm_node_sets=(SlurmNodeSetSpec(name="compute", node_type="compute", replicas=2),),
                jobset=JobSetDeploymentConfig(enabled=enabled),
                dra=DRADeploymentConfig(
                    nvidia_gpu=NvidiaGpuDRAConfig(
                        enabled=enabled,
                        slurm_gres_count=8 if enabled else None,
                    ),
                    amd_gpu=AmdGpuDRAConfig(enabled=enabled),
                    dranet=DRANETConfig(
                        enabled=enabled,
                        slurm_gres_count=1 if enabled else None,
                    ),
                ),
                workload_provider=k8s.Provider("workload", kubeconfig="{}"),
            )
            return deployments.workload_cluster_ready

        check()
        return resources

    disabled_names = {r.name for r in run_case(False)}
    assert not {"jobset", "gpu-operator", "dra-driver-nvidia-gpu", "k8s-gpu-dra-driver", "dranet"} & disabled_names

    enabled_resources = {r.name: r for r in run_case(True)}
    assert {"jobset", "gpu-operator", "dra-driver-nvidia-gpu", "k8s-gpu-dra-driver", "dranet"} <= set(enabled_resources)
    assert enabled_resources["gpu-operator"].inputs["version"] == "v26.7.3"
    assert enabled_resources["gpu-operator"].inputs["values"]["devicePlugin"] == {"enabled": False}
    assert "driver" not in enabled_resources["gpu-operator"].inputs["values"]
    assert "toolkit" not in enabled_resources["gpu-operator"].inputs["values"]
    assert enabled_resources["gpu-operator-namespace"].inputs["metadata"]["labels"][
        "pod-security.kubernetes.io/enforce"
    ] == "privileged"
    assert enabled_resources["dra-driver-nvidia-gpu"].inputs["version"] == "0.5.1"
    assert enabled_resources["k8s-gpu-dra-driver"].inputs["version"] == "v1.1.0"
    assert enabled_resources["dranet"].inputs["version"] == "v1.6.0"
    assert enabled_resources["jobset"].inputs["version"] == "0.13.1"
    assert {"dranet-device-class-dra-net", "dranet-device-class-rdma-dra-net"} <= set(enabled_resources)
    assert enabled_resources["nvidia-dra-namespace"].inputs["metadata"]["labels"][
        "pod-security.kubernetes.io/enforce"
    ] == "privileged"
    assert enabled_resources["amd-dra-namespace"].inputs["metadata"]["labels"][
        "pod-security.kubernetes.io/enforce"
    ] == "privileged"
    slurm_vals = enabled_resources["slurm"].inputs["values"]
    assert slurm_vals["controller"]["extraConfMap"]["GresTypes"] == ["gpu", "nic"]
    assert slurm_vals["nodesets"]["compute"]["extraConfMap"] == {
        "Gres": "gpu:gpu.nvidia.com:8,nic:dranet-rdma:1",
    }


def test_node_health_check_derives_dra_args_and_installs_only_when_enabled() -> None:
    from stacks.workload_cluster.workload_cluster_deployments import (
        AmdGpuDRAConfig,
        DRADeploymentConfig,
        DRANETConfig,
        NodeHealthCheckConfig,
        _node_health_args,
    )

    dra = DRADeploymentConfig(
        amd_gpu=AmdGpuDRAConfig(enabled=True, slurm_gres_count=8),
        dranet=DRANETConfig(enabled=True, slurm_gres_count=8),
    )
    args = _node_health_args(NodeHealthCheckConfig(enabled=True), dra)
    assert "--gpu-vendor=amd" in args
    assert "--expected-gpus=8" in args
    assert "--expected-rdma-nics=8" in args
    assert "--check-slurm-gres" in args
    assert "--condition-type=CA4SNodeHealthy" in args

    override_args = _node_health_args(
        NodeHealthCheckConfig(
            enabled=True,
            expected_gpus=4,
            expected_rdma_nics=0,
            check_slurm_gres=False,
        ),
        dra,
    )
    assert "--expected-gpus=4" in override_args
    assert "--expected-rdma-nics=0" in override_args
    assert "--check-slurm-gres" not in override_args

    def run_case(enabled: bool) -> dict[str, Any]:
        resources: dict[str, Any] = {}

        class Mocks(pulumi.runtime.Mocks):
            def new_resource(self, args):
                resources[args.name] = args
                outputs = dict(args.inputs)
                outputs.setdefault("name", args.name)
                if args.typ == "kubernetes:helm.sh/v3:Release":
                    outputs["status"] = {"name": args.inputs.get("name", args.name), "status": "deployed"}
                return args.name, outputs

            def call(self, args):
                raise AssertionError(f"unexpected invoke: {args.token}")

        pulumi.runtime.set_mocks(Mocks())

        @pulumi.runtime.test
        def check():
            deployments = WorkloadClusterDeployments(
                "deployments",
                instance="caps-self",
                slurm_node_sets=(SlurmNodeSetSpec(name="compute", node_type="compute", replicas=2),),
                dra=dra,
                health_check=NodeHealthCheckConfig(enabled=enabled),
                workload_provider=k8s.Provider("workload", kubeconfig="{}"),
            )
            return deployments.workload_cluster_ready

        check()
        return resources

    assert "node-health-daemonset" not in run_case(False)

    enabled_res = run_case(True)
    assert {
        "node-health-namespace",
        "node-health-service-account",
        "node-health-cluster-role",
        "node-health-cluster-role-binding",
        "node-health-script",
        "node-health-daemonset",
    } <= set(enabled_res)
    assert enabled_res["node-health-cluster-role"].inputs["rules"] == [
        {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get"]},
        {"apiGroups": [""], "resources": ["nodes/status"], "verbs": ["patch"]},
    ]
    ds_spec = enabled_res["node-health-daemonset"].inputs["spec"]["template"]["spec"]
    assert ds_spec["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"][0]["matchExpressions"][0]["values"] == ["compute"]
    assert _slurm_bridge_toleration() in ds_spec["tolerations"]


def test_nvidia_gpu_operator_adjusts_dra_and_validates_device_plugin_conflict() -> None:
    from stacks.workload_cluster.workload_cluster_deployments import (
        NvidiaGpuDRAConfig,
        NvidiaGpuOperatorConfig,
        _nvidia_dra_values,
        _nvidia_gpu_operator_values,
    )

    # Omitting options yields plain Helm chart defaults (only placement,
    # slurm-bridge tolerations, and DRA devicePlugin=false are injected).
    op_default = _nvidia_gpu_operator_values(
        NvidiaGpuOperatorConfig(),
        dra_enabled=True,
    )
    assert op_default["devicePlugin"] == {"enabled": False}
    for omitted in (
        "driver",
        "toolkit",
        "cdi",
        "dcgm",
        "dcgmExporter",
        "gfd",
        "migManager",
        "nfd",
        "hostPaths",
    ):
        assert omitted not in op_default
    assert _slurm_bridge_toleration() in op_default["daemonsets"]["tolerations"]
    assert _slurm_bridge_toleration() in op_default["node-feature-discovery"]["worker"]["tolerations"]
    assert op_default["operator"]["nodeSelector"]["slinky.slurm.net/node-type"] == "controller"

    # With default (chart-managed) driver, DRA points at /run/nvidia/driver.
    assert _nvidia_dra_values(
        NvidiaGpuDRAConfig(enabled=True),
        gpu_operator=NvidiaGpuOperatorConfig(),
    )["nvidiaDriverRoot"] == "/run/nvidia/driver"

    # Pre-baked host-driver overrides live on the outside and switch DRA root to "/".
    host_driver_op = NvidiaGpuOperatorConfig(
        driver_enabled=False,
        toolkit_enabled=False,
        dcgm_enabled=True,
        mig_manager_enabled=False,
        extra_values={"dcgmExporter": {"enablePodLabels": True}},
    )
    op_host = _nvidia_gpu_operator_values(host_driver_op, dra_enabled=True)
    assert op_host["driver"] == {"enabled": False}
    assert op_host["toolkit"] == {"enabled": False}
    assert op_host["dcgm"] == {"enabled": True}
    assert op_host["migManager"] == {"enabled": False}
    assert op_host["dcgmExporter"] == {"enablePodLabels": True}

    dra_host = _nvidia_dra_values(
        NvidiaGpuDRAConfig(enabled=True),
        gpu_operator=host_driver_op,
    )
    assert dra_host["nvidiaDriverRoot"] == "/"

    # Explicit nvidiaDriverRoot override still wins, and disabling NFD removes PCI affinity.
    dra_custom = _nvidia_dra_values(
        NvidiaGpuDRAConfig(enabled=True, nvidia_driver_root="/custom/driver"),
        gpu_operator=NvidiaGpuOperatorConfig(nfd_enabled=False, driver_enabled=True),
    )
    assert dra_custom["nvidiaDriverRoot"] == "/custom/driver"
    assert dra_custom["kubeletPlugin"]["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"][0]["matchExpressions"] == [
        {"key": "slinky.slurm.net/node-type", "operator": "In", "values": ["compute"]},
    ]

    # Standalone GPU Operator without DRA omits devicePlugin (plain chart default = true).
    assert "devicePlugin" not in _nvidia_gpu_operator_values(
        NvidiaGpuOperatorConfig(enabled=True),
        dra_enabled=False,
    )

    # Conflicting devicePlugin + DRA is rejected.
    with pytest.raises(ValueError, match="devicePluginEnabled cannot be true"):
        _nvidia_gpu_operator_values(
            NvidiaGpuOperatorConfig(device_plugin_enabled=True),
            dra_enabled=True,
        )


def test_nvsentinel_and_aznhc_wiring_in_health_check() -> None:
    from stacks.workload_cluster.workload_cluster_deployments import (
        AZNHCConfig,
        AmdGpuDRAConfig,
        DRADeploymentConfig,
        DRANETConfig,
        NVSentinelConfig,
        NodeHealthCheckConfig,
        NvidiaGpuDRAConfig,
        _node_health_args,
        _node_health_daemonset_spec,
        _nvsentinel_values,
        _resolve_aznhc_image,
    )

    nvs_vals = _nvsentinel_values(NVSentinelConfig(enabled=True))
    assert nvs_vals["global"]["systemNodeSelector"] == {
        "slinky.slurm.net/node-type": "controller",
    }
    assert nvs_vals["global"]["systemNodeTolerations"] == controller_tolerations()

    nv_dra = DRADeploymentConfig(
        nvidia_gpu=NvidiaGpuDRAConfig(enabled=True, slurm_gres_count=8),
        dranet=DRANETConfig(enabled=True, slurm_gres_count=1),
    )
    amd_dra = DRADeploymentConfig(
        amd_gpu=AmdGpuDRAConfig(enabled=True, slurm_gres_count=8),
        dranet=DRANETConfig(enabled=True, slurm_gres_count=8),
    )
    assert _resolve_aznhc_image(AZNHCConfig(enabled=True), nv_dra) == "mcr.microsoft.com/aznhc/aznhc-nv:1.3.0"
    assert _resolve_aznhc_image(AZNHCConfig(enabled=True), amd_dra) == "mcr.microsoft.com/aznhc/aznhc-rocm:1.1.0"

    hc = NodeHealthCheckConfig(
        nvsentinel=NVSentinelConfig(enabled=True),
        aznhc=AZNHCConfig(enabled=True, conf="* || check_gpu_count 8\n"),
    )
    args = _node_health_args(hc, nv_dra)
    assert "--unhealthy-condition-prefix=Gpu" in args
    assert "--unhealthy-condition-prefix=SysLogs" in args
    assert "--aznhc-result-file=/var/run/ca4s-aznhc/result.json" in args

    ds_spec = _node_health_daemonset_spec(
        config=hc,
        dra=nv_dra,
        script="# test",
        gpu_operator_installed=True,
    )["template"]["spec"]
    assert ds_spec["hostNetwork"] is True
    assert ds_spec["runtimeClassName"] == "nvidia"
    assert ds_spec["initContainers"][0]["name"] == "ca4s-aznhc"
    assert ds_spec["initContainers"][0]["image"] == "mcr.microsoft.com/aznhc/aznhc-nv:1.3.0"

    resources: dict[str, Any] = {}

    class Mocks(pulumi.runtime.Mocks):
        def new_resource(self, args):
            resources[args.name] = args
            outputs = dict(args.inputs)
            outputs.setdefault("name", args.name)
            if args.typ == "kubernetes:helm.sh/v3:Release":
                outputs["status"] = {"name": args.inputs.get("name", args.name), "status": "deployed"}
            return args.name, outputs

        def call(self, args):
            raise AssertionError(f"unexpected invoke: {args.token}")

    pulumi.runtime.set_mocks(Mocks())

    @pulumi.runtime.test
    def check():
        deployments = WorkloadClusterDeployments(
            "deployments",
            instance="caps-self",
            slurm_node_sets=(SlurmNodeSetSpec(name="compute", node_type="compute", replicas=2),),
            dra=nv_dra,
            health_check=hc,
            workload_provider=k8s.Provider("workload", kubeconfig="{}"),
        )
        return deployments.workload_cluster_ready

    check()
    assert {
        "nvsentinel-namespace",
        "nvsentinel",
        "node-health-aznhc-conf",
        "node-health-daemonset",
    } <= set(resources)
    assert resources["nvsentinel"].inputs["version"] == "v1.38.0"