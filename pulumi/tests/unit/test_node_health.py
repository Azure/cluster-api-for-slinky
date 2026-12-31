# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from stacks.workload_cluster.node_health import (
    INJECT_FAILURE_ANNOTATION,
    HealthCheckSpec,
    HealthEvaluation,
    build_condition_patch,
    check_amd_gpus,
    check_aznhc_result,
    check_nvidia_gpus,
    check_rdma_links,
    check_slurm_gres_condition,
    check_unhealthy_node_conditions,
    evaluate_node_health,
)


def _setup_nvidia_host(tmp_path: Path, *, dev_count: int, pci_count: int) -> tuple[Path, Path]:
    dev = tmp_path / "dev"
    sys = tmp_path / "sys"
    dev.mkdir(parents=True)
    (sys / "module" / "nvidia").mkdir(parents=True)
    pci_dir = sys / "bus" / "pci" / "drivers" / "nvidia"
    pci_dir.mkdir(parents=True)
    for i in range(dev_count):
        (dev / f"nvidia{i}").touch()
    (dev / "nvidiactl").touch()
    for i in range(pci_count):
        (pci_dir / f"000{i + 1}:00:00.0").mkdir()
    return dev, sys


def _setup_amd_host(tmp_path: Path, *, pci_count: int, has_kfd: bool = True) -> tuple[Path, Path]:
    dev = tmp_path / "dev"
    sys = tmp_path / "sys"
    dev.mkdir(parents=True)
    (sys / "module" / "amdgpu" / "drivers").mkdir(parents=True)
    pci_dir = sys / "bus" / "pci" / "drivers" / "amdgpu"
    pci_dir.mkdir(parents=True)
    if has_kfd:
        (dev / "kfd").touch()
    for i in range(pci_count):
        (pci_dir / f"000{i + 2}:00:00.0").mkdir()
    return dev, sys


def _add_ib_hca(
    host_sys: Path,
    name: str,
    *,
    state: str = "4: ACTIVE",
    phys_state: str = "5: LinkUp",
    rate: str = "400 Gb/sec (4X NDR)",
) -> None:
    port = host_sys / "class" / "infiniband" / name / "ports" / "1"
    port.mkdir(parents=True)
    (port / "state").write_text(state + "\n", encoding="utf-8")
    (port / "phys_state").write_text(phys_state + "\n", encoding="utf-8")
    (port / "rate").write_text(rate + "\n", encoding="utf-8")


def test_nvidia_gpu_check_detects_missing_devices_or_pci_drop(tmp_path: Path) -> None:
    dev, sys = _setup_nvidia_host(tmp_path, dev_count=8, pci_count=8)
    assert check_nvidia_gpus(dev, sys, 8) == []

    # One GPU dropped off the PCI bus.
    (sys / "bus" / "pci" / "drivers" / "nvidia" / "0008:00:00.0").rmdir()
    failures = check_nvidia_gpus(dev, sys, 8)
    assert failures == ["nvidia PCI-bound GPUs 7 < expected 8"]


def test_amd_gpu_check_uses_pci_vf_count_and_kfd(tmp_path: Path) -> None:
    dev, sys = _setup_amd_host(tmp_path, pci_count=8, has_kfd=True)
    assert check_amd_gpus(dev, sys, 8) == []

    (dev / "kfd").unlink()
    assert check_amd_gpus(dev, sys, 8) == ["/dev/kfd missing"]


def test_rdma_check_ignores_accel_net_and_detects_down_ib_port(tmp_path: Path) -> None:
    sys = tmp_path / "sys"
    _add_ib_hca(sys, "mlx5_an0", state="4: ACTIVE", phys_state="5: LinkUp", rate="100 Gb/sec")
    _add_ib_hca(sys, "mlx5_ib0")
    _add_ib_hca(sys, "mlx5_ib1", state="1: DOWN", phys_state="3: Disabled", rate="0 Gb/sec")

    assert check_rdma_links(sys, 1) == []
    failures = check_rdma_links(sys, 2)
    assert len(failures) == 1
    assert "RDMA active HCAs 1 < expected 2" in failures[0]
    assert "mlx5_ib1" in failures[0]
    assert "mlx5_an0" not in failures[0]


def test_slurm_gres_condition_check() -> None:
    assert check_slurm_gres_condition([{"type": "SlinkySlurmGRESCompatible", "status": "True"}]) == []
    assert check_slurm_gres_condition([]) == ["SlinkySlurmGRESCompatible condition missing"]
    failures = check_slurm_gres_condition([
        {
            "type": "SlinkySlurmGRESCompatible",
            "status": "False",
            "reason": "IncompatibleGRES",
            "message": "missing gpu:gpu.amd.com:8",
        }
    ])
    assert failures == ["SlinkySlurmGRESCompatible=False (IncompatibleGRES): missing gpu:gpu.amd.com:8"]


def test_evaluate_node_health_respects_startup_grace_period(tmp_path: Path) -> None:
    dev, sys = _setup_amd_host(tmp_path, pci_count=0, has_kfd=False)
    spec = HealthCheckSpec(
        gpu_vendor="amd",
        expected_gpus=8,
        expected_rdma_nics=8,
        check_slurm_gres=True,
        startup_grace_seconds=300,
        host_dev=dev,
        host_sys=sys,
    )

    during_grace = evaluate_node_health(spec, node_conditions=[], uptime_seconds=120.0)
    assert during_grace.status == "Unknown"
    assert during_grace.reason == "StartupGrace"
    assert "180s" in during_grace.message

    after_grace = evaluate_node_health(spec, node_conditions=[], uptime_seconds=301.0)
    assert after_grace.status == "False"
    assert after_grace.reason == "HardwareCheckFailed"
    assert "/dev/kfd missing" in after_grace.message
    assert "SlinkySlurmGRESCompatible condition missing" in after_grace.message

    # Healthy nodes report True immediately even inside the startup grace window.
    ok_dev, ok_sys = _setup_amd_host(tmp_path / "ok", pci_count=8, has_kfd=True)
    for i in range(8):
        _add_ib_hca(ok_sys, f"mlx5_ib{i}")
    ok_spec = HealthCheckSpec(
        gpu_vendor="amd",
        expected_gpus=8,
        expected_rdma_nics=8,
        check_slurm_gres=True,
        startup_grace_seconds=300,
        host_dev=ok_dev,
        host_sys=ok_sys,
    )
    healthy = evaluate_node_health(
        ok_spec,
        node_conditions=[{"type": "SlinkySlurmGRESCompatible", "status": "True"}],
        uptime_seconds=60.0,
    )
    assert healthy.status == "True"
    assert healthy.reason == "AllChecksPassed"


def test_build_condition_patch_dedupes_and_tracks_transitions() -> None:
    t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    healthy = HealthEvaluation(status="True", reason="AllChecksPassed", message="ok")
    unhealthy = HealthEvaluation(status="False", reason="HardwareCheckFailed", message="bad")

    first = build_condition_patch(
        condition_type="CA4SNodeHealthy",
        evaluation=healthy,
        existing_conditions=[],
        now=t0,
    )
    assert first is not None
    cond = first["status"]["conditions"][0]
    assert cond["status"] == "True"
    assert cond["lastTransitionTime"] == "2026-12-30T12:00:00Z"

    # Unchanged within heartbeat window -> no API patch.
    assert build_condition_patch(
        condition_type="CA4SNodeHealthy",
        evaluation=healthy,
        existing_conditions=[cond],
        now=t0 + timedelta(seconds=60),
    ) is None

    # Heartbeat refresh preserves lastTransitionTime.
    refreshed = build_condition_patch(
        condition_type="CA4SNodeHealthy",
        evaluation=healthy,
        existing_conditions=[cond],
        now=t0 + timedelta(seconds=305),
    )
    assert refreshed is not None
    assert refreshed["status"]["conditions"][0]["lastTransitionTime"] == "2026-12-30T12:00:00Z"
    assert refreshed["status"]["conditions"][0]["lastHeartbeatTime"] == "2026-12-30T12:05:05Z"

    # Status transition updates lastTransitionTime immediately.
    failed = build_condition_patch(
        condition_type="CA4SNodeHealthy",
        evaluation=unhealthy,
        existing_conditions=[cond],
        now=t0 + timedelta(seconds=70),
    )
    assert failed is not None
    assert failed["status"]["conditions"][0]["status"] == "False"
    assert failed["status"]["conditions"][0]["lastTransitionTime"] == "2026-12-30T12:01:10Z"


def test_synthetic_failure_annotation_forces_false_even_during_grace() -> None:
    result = evaluate_node_health(
        HealthCheckSpec(startup_grace_seconds=300),
        node_conditions=[],
        uptime_seconds=10.0,
        node_annotations={INJECT_FAILURE_ANNOTATION: "simulated IB drop"},
    )
    assert result.status == "False"
    assert result.reason == "InjectedFailure"
    assert "simulated IB drop" in result.message

    # Blank annotation is ignored.
    healthy = evaluate_node_health(
        HealthCheckSpec(startup_grace_seconds=300),
        node_conditions=[],
        uptime_seconds=10.0,
        node_annotations={INJECT_FAILURE_ANNOTATION: "   "},
    )
    assert healthy.status == "True"


def test_nvsentinel_fatal_conditions_and_aznhc_failures_bypass_grace(tmp_path: Path) -> None:
    conditions = [
        {"type": "Ready", "status": "True"},
        {"type": "CA4SNodeHealthy", "status": "True"},
        {"type": "GpuMemWatch", "status": "False"},
        {
            "type": "SysLogsXIDError",
            "status": "True",
            "reason": "Xid79",
            "message": "GPU has fallen off the bus",
        },
    ]
    assert check_unhealthy_node_conditions(conditions, ("Gpu", "SysLogs")) == [
        "SysLogsXIDError=True (Xid79): GPU has fallen off the bus"
    ]

    ev = evaluate_node_health(
        HealthCheckSpec(
            unhealthy_condition_prefixes=("Gpu", "SysLogs"),
            startup_grace_seconds=300,
        ),
        node_conditions=conditions,
        uptime_seconds=30.0,
    )
    assert ev.status == "False"
    assert ev.reason == "UnhealthyNodeCondition"
    assert "SysLogsXIDError=True" in ev.message

    # AZNHC pass vs fail.
    result_file = tmp_path / "result.json"
    result_file.write_text('{"passed":true,"exit_code":0,"summary":"AZNHC passed"}\n', encoding="utf-8")
    assert check_aznhc_result(result_file) == []

    result_file.write_text(
        '{"passed":false,"exit_code":1,"summary":"ERROR: check_ib_bw_non_gdr failed (7 Gb/s < 78)"}\n',
        encoding="utf-8",
    )
    aznhc_ev = evaluate_node_health(
        HealthCheckSpec(aznhc_result_file=result_file, startup_grace_seconds=300),
        node_conditions=[],
        uptime_seconds=20.0,
    )
    assert aznhc_ev.status == "False"
    assert aznhc_ev.reason == "AZNHCFailed"
    assert "check_ib_bw_non_gdr" in aznhc_ev.message
