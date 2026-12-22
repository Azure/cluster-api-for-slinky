# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Boot-time kubelet and kubeadm installation for images that ship neither."""

from __future__ import annotations

from pathlib import Path


_INSTALLER_PATH = "/opt/ca4s/install_kubernetes.sh"
_CHECKSUMS_PATH = "/opt/ca4s/kubernetes.sha256"

# From https://dl.k8s.io/release/<version>/bin/linux/<arch>/<binary>.sha256
_CHECKSUMS = {
    "v1.37.4": {
        "amd64/kubelet": "a5ff029af81e589483737d40bf1e1a755bdee0cc84eebddcb270999cfbe209cf",
        "amd64/kubeadm": "f1f1220ac7efed54cae24a273207986317677c086f45c0ef95e4359b20bd7acd",
        "arm64/kubelet": "de1384450c1fb83199883eedfbd747d7722c88d3ba6ea78251cdb606bc1b4fbc",
        "arm64/kubeadm": "ca49dc50d601a6bce96417140d8fdd48d6bdadaf8a685c714bd2d8e0221fcc32",
    },
}


def _checksums(kubernetes_version: str) -> tuple[str, dict[str, str]]:
    version = f"v{kubernetes_version.removeprefix('v')}"
    if version not in _CHECKSUMS:
        raise ValueError(
            f"no pinned kubelet/kubeadm checksums for {version}; "
            f"available: {', '.join(_CHECKSUMS)}"
        )
    return version, _CHECKSUMS[version]


def validate_kubernetes_install_version(kubernetes_version: str) -> None:
    """Reject versions whose binaries cannot be verified on the node."""
    _checksums(kubernetes_version)


def kubernetes_install_files(kubernetes_version: str) -> list[dict[str, object]]:
    _, checksums = _checksums(kubernetes_version)
    return [
        {
            "path": _INSTALLER_PATH,
            "owner": "root:root",
            "permissions": "0755",
            "content": Path(__file__).with_name("install_kubernetes.sh").read_text(),
        },
        {
            "path": _CHECKSUMS_PATH,
            "owner": "root:root",
            "permissions": "0644",
            "content": "".join(
                f"{checksum}  {binary}\n" for binary, checksum in checksums.items()
            ),
        },
    ]


def kubernetes_install_command(kubernetes_version: str) -> str:
    """Command that aborts cloud-init's script, and so the join, on failure."""
    version, _ = _checksums(kubernetes_version)
    return f"bash {_INSTALLER_PATH} {version} {_CHECKSUMS_PATH} || exit 1"
