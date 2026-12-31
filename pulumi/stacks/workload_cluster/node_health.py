# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Lightweight passive node hardware/DRA health checker for compute workers.

Runs as a DaemonSet on compute nodes, evaluates passive GPU, InfiniBand/RDMA,
and Slurm Bridge GRES checks against read-only host ``/dev`` and ``/sys``
mounts plus the node's own Kubernetes status, and patches a single Node
condition (default ``CA4SNodeHealthy``) that CAPI ``MachineHealthCheck`` can
watch for remediation.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import ssl
import time
from typing import Any
import urllib.error
import urllib.request


_LOG = logging.getLogger(__name__)
_NVIDIA_DEV_PATTERN = re.compile(r"^nvidia(\d+)$")
_PCI_ADDRESS_PATTERN = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]$")
_RATE_PATTERN = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*Gb/sec")
_AZURE_ACCEL_NET_PREFIX = "mlx5_an"
_SLURM_GRES_CONDITION = "SlinkySlurmGRESCompatible"
INJECT_FAILURE_ANNOTATION = "ca4s.azure.com/inject-health-failure"
_SERVICE_ACCOUNT_TOKEN_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
_SERVICE_ACCOUNT_CA_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
_HEARTBEAT_REFRESH_SECONDS = 300.0


@dataclass(frozen=True)
class HealthCheckSpec:
    gpu_vendor: str = "none"
    expected_gpus: int | None = None
    expected_rdma_nics: int = 0
    check_slurm_gres: bool = False
    unhealthy_condition_prefixes: tuple[str, ...] = ()
    aznhc_result_file: Path | None = None
    startup_grace_seconds: int = 300
    host_dev: Path = Path("/host/dev")
    host_sys: Path = Path("/host/sys")


@dataclass(frozen=True)
class HealthEvaluation:
    status: str
    reason: str
    message: str


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _count_pci_driver_devices(host_sys: Path, driver: str) -> int:
    driver_dir = host_sys / "bus" / "pci" / "drivers" / driver
    if not driver_dir.is_dir():
        return 0
    return sum(
        1
        for entry in driver_dir.iterdir()
        if _PCI_ADDRESS_PATTERN.match(entry.name)
    )


def check_nvidia_gpus(
    host_dev: Path,
    host_sys: Path,
    expected_gpus: int | None,
) -> list[str]:
    failures: list[str] = []
    if not (host_sys / "module" / "nvidia").is_dir():
        failures.append("nvidia kernel module not loaded")
        return failures
    required = expected_gpus if expected_gpus is not None else 1
    dev_count = (
        sum(1 for entry in host_dev.iterdir() if _NVIDIA_DEV_PATTERN.match(entry.name))
        if host_dev.is_dir()
        else 0
    )
    pci_count = _count_pci_driver_devices(host_sys, "nvidia")
    if dev_count < required:
        failures.append(f"nvidia devices {dev_count} < expected {required}")
    if pci_count < required:
        failures.append(f"nvidia PCI-bound GPUs {pci_count} < expected {required}")
    return failures


def check_amd_gpus(
    host_dev: Path,
    host_sys: Path,
    expected_gpus: int | None,
) -> list[str]:
    failures: list[str] = []
    if not (host_sys / "module" / "amdgpu" / "drivers").is_dir():
        failures.append("amdgpu kernel driver not loaded")
    if not (host_dev / "kfd").exists():
        failures.append("/dev/kfd missing")
    if failures:
        return failures
    required = expected_gpus if expected_gpus is not None else 1
    # On MI300X, /dev/dri/renderD* pre-allocates 8 minors per GPU for XCD
    # partitions, while /sys/bus/pci/drivers/amdgpu lists one PCI VF per GPU.
    pci_count = _count_pci_driver_devices(host_sys, "amdgpu")
    if pci_count < required:
        failures.append(f"amdgpu PCI-bound GPUs {pci_count} < expected {required}")
    return failures


def check_rdma_links(host_sys: Path, expected_rdma_nics: int) -> list[str]:
    if expected_rdma_nics <= 0:
        return []
    ib_dir = host_sys / "class" / "infiniband"
    if not ib_dir.is_dir():
        return [f"RDMA active HCAs 0 < expected {expected_rdma_nics} (/sys/class/infiniband missing)"]

    active = 0
    unhealthy: list[str] = []
    for hca in sorted(ib_dir.iterdir(), key=lambda p: p.name):
        if hca.name.startswith(_AZURE_ACCEL_NET_PREFIX):
            continue
        port = hca / "ports" / "1"
        if not port.is_dir():
            continue
        state = _read_text(port / "state") or ""
        phys_state = _read_text(port / "phys_state") or ""
        rate_text = _read_text(port / "rate") or ""
        rate_match = _RATE_PATTERN.search(rate_text)
        rate_gbps = float(rate_match.group(1)) if rate_match else 0.0
        if (
            state.startswith("4: ACTIVE")
            and phys_state.startswith("5: LinkUp")
            and rate_gbps > 0.0
        ):
            active += 1
        else:
            unhealthy.append(
                f"{hca.name}(state={state or 'unknown'},phys={phys_state or 'unknown'},rate={rate_text or 'unknown'})"
            )

    if active < expected_rdma_nics:
        detail = f"; non-active: {', '.join(unhealthy)}" if unhealthy else ""
        return [f"RDMA active HCAs {active} < expected {expected_rdma_nics}{detail}"]
    return []


def check_slurm_gres_condition(node_conditions: list[dict[str, Any]]) -> list[str]:
    for condition in node_conditions:
        if condition.get("type") == _SLURM_GRES_CONDITION:
            if condition.get("status") == "True":
                return []
            reason = condition.get("reason") or "Unknown"
            message = condition.get("message") or ""
            return [f"{_SLURM_GRES_CONDITION}={condition.get('status')} ({reason}): {message}".rstrip(": ")]
    return [f"{_SLURM_GRES_CONDITION} condition missing"]


def check_unhealthy_node_conditions(
    node_conditions: list[dict[str, Any]],
    prefixes: tuple[str, ...],
    *,
    self_condition_type: str = "CA4SNodeHealthy",
) -> list[str]:
    """Detect fatal Node conditions posted by external monitors (e.g. NVSentinel Gpu*/SysLogs*)."""
    if not prefixes:
        return []
    failures: list[str] = []
    for condition in node_conditions:
        cond_type = condition.get("type")
        if (
            not isinstance(cond_type, str)
            or cond_type in (self_condition_type, _SLURM_GRES_CONDITION)
            or not cond_type.startswith(prefixes)
        ):
            continue
        if condition.get("status") == "True":
            reason = condition.get("reason") or "Unhealthy"
            message = condition.get("message") or ""
            detail = f"{cond_type}=True ({reason}): {message}".rstrip(": ")
            failures.append(detail)
    return failures


def check_aznhc_result(result_file: Path | None) -> list[str]:
    """Read structured boot-time AZNHC gate output written by the ca4s-aznhc initContainer."""
    if result_file is None:
        return []
    text = _read_text(result_file)
    if not text:
        return [f"AZNHC result missing at {result_file}"]
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return [f"AZNHC result unreadable at {result_file}"]
    if not isinstance(payload, dict):
        return [f"AZNHC result invalid at {result_file}"]
    if payload.get("passed") is True:
        return []
    exit_code = payload.get("exit_code", "unknown")
    summary = str(payload.get("summary") or "health checks failed").strip()
    return [f"AZNHC failed (exit={exit_code}): {summary}"]


def read_host_uptime_seconds(proc_uptime: Path = Path("/proc/uptime")) -> float | None:
    text = _read_text(proc_uptime)
    if not text:
        return None
    try:
        return float(text.split()[0])
    except (ValueError, IndexError):
        return None


def evaluate_node_health(
    spec: HealthCheckSpec,
    *,
    node_conditions: list[dict[str, Any]],
    uptime_seconds: float | None,
    node_annotations: dict[str, str] | None = None,
    self_condition_type: str = "CA4SNodeHealthy",
) -> HealthEvaluation:
    injected = (node_annotations or {}).get(INJECT_FAILURE_ANNOTATION, "").strip()
    if injected:
        return HealthEvaluation(
            status="False",
            reason="InjectedFailure",
            message=f"Synthetic failure injected via {INJECT_FAILURE_ANNOTATION}: {injected}",
        )

    # Confirmed active/fatal failures bypass startup grace immediately.
    aznhc_failures = check_aznhc_result(spec.aznhc_result_file)
    if aznhc_failures:
        return HealthEvaluation(
            status="False",
            reason="AZNHCFailed",
            message="; ".join(aznhc_failures),
        )

    condition_failures = check_unhealthy_node_conditions(
        node_conditions,
        spec.unhealthy_condition_prefixes,
        self_condition_type=self_condition_type,
    )
    if condition_failures:
        return HealthEvaluation(
            status="False",
            reason="UnhealthyNodeCondition",
            message="; ".join(condition_failures),
        )

    failures: list[str] = []
    if spec.gpu_vendor == "nvidia":
        failures.extend(check_nvidia_gpus(spec.host_dev, spec.host_sys, spec.expected_gpus))
    elif spec.gpu_vendor == "amd":
        failures.extend(check_amd_gpus(spec.host_dev, spec.host_sys, spec.expected_gpus))
    if spec.expected_rdma_nics > 0:
        failures.extend(check_rdma_links(spec.host_sys, spec.expected_rdma_nics))
    if spec.check_slurm_gres:
        failures.extend(check_slurm_gres_condition(node_conditions))

    if not failures:
        return HealthEvaluation(
            status="True",
            reason="AllChecksPassed",
            message="Node GPU, RDMA, and Slurm GRES health checks passed.",
        )

    joined = "; ".join(failures)
    if uptime_seconds is not None and uptime_seconds < spec.startup_grace_seconds:
        remaining = int(spec.startup_grace_seconds - uptime_seconds)
        return HealthEvaluation(
            status="Unknown",
            reason="StartupGrace",
            message=f"Waiting {remaining}s in startup grace period: {joined}",
        )
    return HealthEvaluation(
        status="False",
        reason="HardwareCheckFailed",
        message=joined,
    )


def _format_rfc3339(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_rfc3339(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def build_condition_patch(
    *,
    condition_type: str,
    evaluation: HealthEvaluation,
    existing_conditions: list[dict[str, Any]],
    now: datetime,
    heartbeat_refresh_seconds: float = _HEARTBEAT_REFRESH_SECONDS,
) -> dict[str, Any] | None:
    existing = next(
        (c for c in existing_conditions if c.get("type") == condition_type),
        None,
    )
    now_str = _format_rfc3339(now)
    if existing is not None:
        same_status = existing.get("status") == evaluation.status
        same_details = (
            same_status
            and existing.get("reason") == evaluation.reason
            and existing.get("message") == evaluation.message
        )
        last_hb = _parse_rfc3339(existing.get("lastHeartbeatTime"))
        if (
            same_details
            and last_hb is not None
            and (now - last_hb).total_seconds() < heartbeat_refresh_seconds
        ):
            return None
        transition_time = (
            existing.get("lastTransitionTime") or now_str
            if same_status
            else now_str
        )
    else:
        transition_time = now_str

    return {
        "status": {
            "conditions": [
                {
                    "type": condition_type,
                    "status": evaluation.status,
                    "reason": evaluation.reason,
                    "message": evaluation.message,
                    "lastHeartbeatTime": now_str,
                    "lastTransitionTime": transition_time,
                }
            ]
        }
    }


class InClusterNodeClient:
    """Minimal stdlib Kubernetes API client for reading and patching one Node."""

    def __init__(self, node_name: str) -> None:
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        port = os.environ["KUBERNETES_SERVICE_PORT"]
        host_fmt = f"[{host}]" if ":" in host else host
        self._base_url = f"https://{host_fmt}:{port}/api/v1/nodes/{node_name}"
        self._ssl_ctx = ssl.create_default_context(cafile=str(_SERVICE_ACCOUNT_CA_PATH))

    def _headers(self, content_type: str | None = None) -> dict[str, str]:
        token = _SERVICE_ACCOUNT_TOKEN_PATH.read_text(encoding="utf-8").strip()
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        if content_type is not None:
            headers["Content-Type"] = content_type
        return headers

    def get_node_state(self) -> tuple[list[dict[str, Any]], dict[str, str]]:
        req = urllib.request.Request(self._base_url, headers=self._headers())
        with urllib.request.urlopen(req, context=self._ssl_ctx, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        conditions = payload.get("status", {}).get("conditions", [])
        annotations = payload.get("metadata", {}).get("annotations", {})
        return (
            conditions if isinstance(conditions, list) else [],
            annotations if isinstance(annotations, dict) else {},
        )

    def patch_status(self, patch: dict[str, Any]) -> None:
        body = json.dumps(patch).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base_url}/status",
            data=body,
            headers=self._headers("application/strategic-merge-patch+json"),
            method="PATCH",
        )
        with urllib.request.urlopen(req, context=self._ssl_ctx, timeout=15):
            return


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node-name", required=True)
    parser.add_argument("--condition-type", default="CA4SNodeHealthy")
    parser.add_argument("--gpu-vendor", choices=("none", "nvidia", "amd"), default="none")
    parser.add_argument("--expected-gpus", type=int, default=None)
    parser.add_argument("--expected-rdma-nics", type=int, default=0)
    parser.add_argument("--check-slurm-gres", action="store_true")
    parser.add_argument(
        "--unhealthy-condition-prefix",
        action="append",
        default=[],
        help="Node condition type prefix whose status=True marks the node unhealthy",
    )
    parser.add_argument("--aznhc-result-file", type=Path, default=None)
    parser.add_argument("--startup-grace-seconds", type=int, default=300)
    parser.add_argument("--interval-seconds", type=int, default=60)
    parser.add_argument("--host-dev", type=Path, default=Path("/host/dev"))
    parser.add_argument("--host-sys", type=Path, default=Path("/host/sys"))
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    spec = HealthCheckSpec(
        gpu_vendor=args.gpu_vendor,
        expected_gpus=args.expected_gpus,
        expected_rdma_nics=args.expected_rdma_nics,
        check_slurm_gres=args.check_slurm_gres,
        unhealthy_condition_prefixes=tuple(args.unhealthy_condition_prefix),
        aznhc_result_file=args.aznhc_result_file,
        startup_grace_seconds=args.startup_grace_seconds,
        host_dev=args.host_dev,
        host_sys=args.host_sys,
    )
    client = InClusterNodeClient(args.node_name)

    while True:
        try:
            conditions, annotations = client.get_node_state()
            uptime = read_host_uptime_seconds()
            evaluation = evaluate_node_health(
                spec,
                node_conditions=conditions,
                uptime_seconds=uptime,
                node_annotations=annotations,
                self_condition_type=args.condition_type,
            )
            patch = build_condition_patch(
                condition_type=args.condition_type,
                evaluation=evaluation,
                existing_conditions=conditions,
                now=datetime.now(timezone.utc),
            )
            if patch is not None:
                client.patch_status(patch)
                _LOG.info(
                    "Patched %s=%s (%s): %s",
                    args.condition_type,
                    evaluation.status,
                    evaluation.reason,
                    evaluation.message,
                )
        except (OSError, urllib.error.URLError, ValueError):
            _LOG.exception("Node health check cycle failed")
        time.sleep(args.interval_seconds)


if __name__ == "__main__":
    main()
