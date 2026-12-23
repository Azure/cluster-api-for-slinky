#!/bin/bash
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
#
# Usage: install_kubernetes.sh VERSION CHECKSUMS
#
# Installs kubelet and kubeadm on an image that ships neither. The image is under
# test, so container runtime, cgroup, and swap problems are reported, not repaired.
#
# CAPI renders this file as a Jinja template: never open a brace directly before
# another brace, a percent sign, or a hash.

set -euo pipefail

version=$1
checksums=$(realpath "$2")

fail() {
    echo "install-kubernetes: $*" >&2
    exit 1
}

[ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ] || fail "image must use cgroup v2"
[ -z "$(swapon --show --noheadings)" ] || fail "image must not enable swap"
systemctl start containerd || fail "containerd did not start"
[ -S /run/containerd/containerd.sock ] || fail "containerd socket is missing"

kubelet_version=$(if command -v kubelet >/dev/null; then kubelet --version | cut -d' ' -f2; fi)
kubeadm_version=$(if command -v kubeadm >/dev/null; then kubeadm version -o short; fi)

if [ "$kubelet_version" = "$version" ] && [ "$kubeadm_version" = "$version" ]; then
    echo "install-kubernetes: image already provides $version"
    exit 0
fi
if [ -n "$kubelet_version$kubeadm_version" ]; then
    fail "image has kubelet '$kubelet_version' and kubeadm '$kubeadm_version'; expected both at $version or neither"
fi

case "$(uname -m)" in
    x86_64) arch=amd64 ;;
    aarch64) arch=arm64 ;;
    *) fail "unsupported architecture $(uname -m)" ;;
esac

download=$(mktemp -d)
trap 'rm -rf "$download"' EXIT
mkdir "$download/$arch"
for binary in kubelet kubeadm; do
    curl -fsSL --connect-timeout 10 --retry 30 --retry-delay 10 --retry-connrefused \
        -o "$download/$arch/$binary" \
        "https://dl.k8s.io/release/$version/bin/linux/$arch/$binary" ||
        fail "could not download $binary; check the node's outbound internet access"
done
(cd "$download" && grep " $arch/" "$checksums" | sha256sum -c -)
install -m 0755 "$download/$arch/kubelet" "$download/$arch/kubeadm" /usr/bin/
if command -v restorecon >/dev/null; then
    restorecon /usr/bin/kubelet /usr/bin/kubeadm
fi

printf '%s\n' overlay br_netfilter > /etc/modules-load.d/ca4s-kubernetes.conf
modprobe -a overlay br_netfilter
echo 'net.ipv4.ip_forward = 1' > /etc/sysctl.d/99-ca4s-kubernetes.conf
sysctl -q -p /etc/sysctl.d/99-ca4s-kubernetes.conf

# Units from https://github.com/kubernetes/release/tree/master/cmd/krel/templates/latest
cat > /etc/systemd/system/kubelet.service <<'UNIT'
[Unit]
Description=kubelet: The Kubernetes Node Agent
Documentation=https://kubernetes.io/docs/
Wants=network-online.target
After=network-online.target

[Service]
ExecStart=/usr/bin/kubelet
Restart=always
StartLimitInterval=0
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
mkdir -p /etc/systemd/system/kubelet.service.d
cat > /etc/systemd/system/kubelet.service.d/10-kubeadm.conf <<'UNIT'
[Service]
Environment="KUBELET_KUBECONFIG_ARGS=--bootstrap-kubeconfig=/etc/kubernetes/bootstrap-kubelet.conf --kubeconfig=/etc/kubernetes/kubelet.conf"
Environment="KUBELET_CONFIG_ARGS=--config=/var/lib/kubelet/config.yaml"
EnvironmentFile=-/var/lib/kubelet/kubeadm-flags.env
EnvironmentFile=-/etc/sysconfig/kubelet
ExecStart=
ExecStart=/usr/bin/kubelet $KUBELET_KUBECONFIG_ARGS $KUBELET_CONFIG_ARGS $KUBELET_KUBEADM_ARGS $KUBELET_EXTRA_ARGS
UNIT
systemctl daemon-reload
systemctl enable kubelet
echo "install-kubernetes: installed $version"
