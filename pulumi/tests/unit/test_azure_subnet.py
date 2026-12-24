# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Unit tests for the dynamic Azure subnet allocator."""

from __future__ import annotations

import ipaddress
import json
import random
from typing import Any

import pytest
import requests

from stacks.init.azure_subnet import (
    _AllocatedAzureSubnetProvider,
    free_subnet_blocks,
    pick_free_subnet,
)


def _response(
    status_code: int,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    if payload is not None:
        response._content = json.dumps(payload).encode("utf-8")
    else:
        response._content = b""
    return response


def _vnet_payload(
    address_prefixes: list[str],
    subnets: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "properties": {
            "addressSpace": {"addressPrefixes": address_prefixes},
            "subnets": subnets,
        }
    }


def _base_props(**overrides: Any) -> dict[str, Any]:
    props: dict[str, Any] = {
        "subscription_id": "44444444-4444-4444-4444-444444444444",
        "vnet_resource_group": "1ES-peered-vnets",
        "vnet_name": "southcentralus-vnet",
        "subnet_name": "caps-self-subnet",
        "prefix_length": 24,
        "requested_address_prefix": None,
        "reserved_prefixes": ["192.168.0.0/16", "10.96.0.0/12"],
        "client_id": "55555555-5555-5555-5555-555555555555",
    }
    props.update(overrides)
    return props


def test_pick_free_subnet_skips_used_plural_and_reserved_ranges() -> None:
    # Only 10.96.0.0/23 has room, except 10.96.0.0/12 is reserved; 10.0.0.0/23 has
    # 10.0.0.0/24 occupied, leaving solely 10.0.1.0/24.
    chosen = pick_free_subnet(
        vnet_prefixes=["10.0.0.0/23", "10.96.0.0/23", "fd00::/48"],
        existing_prefixes=["10.0.0.0/24"],
        prefix_length=24,
        reserved_prefixes=["10.96.0.0/12"],
        rng=random.Random(7),
    )
    assert chosen == "10.0.1.0/24"


def test_free_subnet_blocks_handles_large_vnet_without_enumerating_all_subnets() -> None:
    blocks = free_subnet_blocks(
        vnet_prefixes=["10.0.0.0/16"],
        existing_prefixes=["10.0.0.0/24", "10.0.201.0/24"],
        prefix_length=24,
    )
    total = sum(1 << (24 - block.prefixlen) for block in blocks)
    assert total == 254
    for seed in range(5):
        chosen = ipaddress.IPv4Network(
            pick_free_subnet(
                ["10.0.0.0/16"],
                ["10.0.0.0/24", "10.0.201.0/24"],
                prefix_length=24,
                rng=random.Random(seed),
            )
        )
        assert chosen.prefixlen == 24
        assert chosen != ipaddress.IPv4Network("10.0.0.0/24")
        assert chosen != ipaddress.IPv4Network("10.0.201.0/24")


def test_pick_free_subnet_raises_when_vnet_is_full() -> None:
    with pytest.raises(RuntimeError, match="no free /24 subnet available"):
        pick_free_subnet(["10.0.0.0/24"], ["10.0.0.0/24"], prefix_length=24)


def test_provider_create_refuses_existing_subnet_name(monkeypatch) -> None:
    provider = _AllocatedAzureSubnetProvider()
    vnet = _vnet_payload(
        ["10.0.0.0/16"],
        [{"name": "Caps-Self-Subnet", "properties": {"addressPrefix": "10.0.0.0/24"}}],
    )
    monkeypatch.setattr(provider, "_request", lambda *a, **kw: _response(200, vnet))

    with pytest.raises(RuntimeError, match="already exists"):
        provider.create(_base_props())


def test_provider_create_retries_cidr_overlap_and_lock_then_persists_cidr(monkeypatch) -> None:
    provider = _AllocatedAzureSubnetProvider()
    monkeypatch.setattr(provider, "_sleep", lambda _: None)
    vnet = _vnet_payload(
        ["10.0.0.0/22"],
        [{"name": "default", "properties": {"addressPrefixes": ["10.0.0.0/24"]}}],
    )
    attempted_cidrs: list[str] = []
    put_responses = [
        _response(
            400,
            {"error": {"code": "NetcfgInvalidSubnet", "message": "Subnet overlaps existing"}},
        ),
        _response(
            409,
            {"error": {"code": "AnotherOperationInProgress", "message": "Busy"}},
        ),
        _response(
            201,
            {"properties": {"provisioningState": "Updating"}},
            headers={"Azure-AsyncOperation": "https://management.azure.com/ops/1"},
        ),
    ]

    def fake_request(method, url, *, client_id, params=None, json_body=None):
        if method == "GET" and "/ops/1" in url:
            return _response(200, {"status": "Succeeded"})
        if method == "GET":
            return _response(200, vnet)
        if method == "PUT":
            assert json_body["properties"]["defaultOutboundAccess"] is False
            attempted_cidrs.append(json_body["properties"]["addressPrefix"])
            return put_responses.pop(0)
        raise AssertionError(f"unexpected {method} {url}")

    monkeypatch.setattr(provider, "_request", fake_request)

    result = provider.create(_base_props())

    assert result.id.endswith("/subnets/caps-self-subnet")
    assert result.outs["address_prefix"] == attempted_cidrs[-1]
    # Failed CIDR on attempt 0 must not be reused on later attempts.
    assert attempted_cidrs[0] not in attempted_cidrs[1:]
    assert attempted_cidrs[-1] != "10.0.0.0/24"


def test_provider_create_does_not_substitute_explicit_cidr_on_overlap(monkeypatch) -> None:
    provider = _AllocatedAzureSubnetProvider()
    vnet = _vnet_payload(["10.0.0.0/16"], [])

    def fake_request(method, url, *, client_id, params=None, json_body=None):
        if method == "GET":
            return _response(200, vnet)
        return _response(
            400,
            {"error": {"code": "NetcfgInvalidSubnet", "message": "Subnet overlaps existing"}},
        )

    monkeypatch.setattr(provider, "_request", fake_request)

    with pytest.raises(RuntimeError, match="NetcfgInvalidSubnet"):
        provider.create(_base_props(requested_address_prefix="10.0.0.0/24"))


def test_provider_diff_avoids_drift_and_only_replaces_on_immutable_changes() -> None:
    provider = _AllocatedAzureSubnetProvider()
    old = {**_base_props(), "subnet_id": "/sub/id", "address_prefix": "10.0.42.0/24"}

    assert provider.diff("/sub/id", old, _base_props()).changes is False

    client_diff = provider.diff("/sub/id", old, _base_props(client_id="new-client"))
    assert client_diff.changes is True
    assert client_diff.replaces == []

    name_diff = provider.diff("/sub/id", old, _base_props(subnet_name="other"))
    assert name_diff.changes is True
    assert name_diff.replaces == ["subnet_name"]
    assert name_diff.delete_before_replace is True


def test_provider_delete_is_idempotent_and_retries_in_use(monkeypatch) -> None:
    provider = _AllocatedAzureSubnetProvider()
    monkeypatch.setattr(provider, "_sleep", lambda _: None)
    responses = [
        _response(
            400,
            {"error": {"code": "InUseSubnetCannotBeDeleted", "message": "NIC releasing"}},
        ),
        _response(
            202,
            None,
            headers={"Azure-AsyncOperation": "https://management.azure.com/ops/del"},
        ),
    ]

    def fake_request(method, url, *, client_id, params=None, json_body=None):
        if method == "DELETE":
            return responses.pop(0)
        if method == "GET" and "/ops/del" in url:
            return _response(200, {"status": "Succeeded"})
        raise AssertionError(f"unexpected {method} {url}")

    monkeypatch.setattr(provider, "_request", fake_request)
    provider.delete("/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Network/virtualNetworks/v/subnets/s", _base_props())
    assert responses == []

    monkeypatch.setattr(provider, "_request", lambda *a, **kw: _response(404))
    provider.delete("/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Network/virtualNetworks/v/subnets/s", _base_props())


def test_provider_unpickles_without_repo_on_sys_path() -> None:
    import subprocess
    import sys

    from pulumi.dynamic.dynamic import serialize_provider

    from stacks.init.azure_subnet import _make_provider_class

    blob = serialize_provider(_make_provider_class()())
    # PKO omits /share/source during destroy; only the virtualenv exists.
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import base64, dill, sys\n"
                "sys.path = [p for p in sys.path if 'cluster-api-provider-slinky/pulumi' not in p]\n"
                "p = dill.loads(base64.b64decode(sys.stdin.read()))\n"
                "d = p.diff('/id', {'subnet_name': 'a'}, {'subnet_name': 'a'})\n"
                "c = p.pick_free_subnet(['10.0.0.0/23'], ['10.0.0.0/24'], prefix_length=24)\n"
                "print(d.changes, c)\n"
            ),
        ],
        input=blob,
        cwd="/tmp",
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout.strip() == "False 10.0.1.0/24"
