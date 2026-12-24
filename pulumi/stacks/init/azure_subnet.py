# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Cluster-owned Azure subnet allocator importable from the init project root.

Allocates a subnet inside an existing VNet and persists its CIDR in Pulumi state
so subsequent updates see no drift and concurrent runs can retry on CIDR overlap
or shared-VNet lock contention.

PKO does not extract the Git source tree into ``/share/source`` during
``pulumi destroy``—only the virtualenv PVC at ``/share/source/.venv`` is present.
The dynamic provider is therefore constructed inside a factory with no references
to repo-level module globals so ``dill`` embeds its code inline in Pulumi state.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import ipaddress
import random
from typing import Any

import pulumi
from pulumi.dynamic import Resource, ResourceProvider


def _make_provider_class() -> type[ResourceProvider]:
    class _Provider(ResourceProvider):
        _ARM_MANAGEMENT_URL = "https://management.azure.com"
        _ARM_MANAGEMENT_SCOPE = "https://management.azure.com/.default"
        _ARM_NETWORK_API_VERSION = "2024-05-01"
        _REQUEST_TIMEOUT_SECONDS = 30
        _LRO_TIMEOUT_SECONDS = 300
        _LRO_POLL_INTERVAL_SECONDS = 3
        _MAX_CREATE_ATTEMPTS = 12
        _DELETE_TIMEOUT_SECONDS = 600
        _INITIAL_BACKOFF_SECONDS = 2.0
        _MAX_BACKOFF_SECONDS = 30.0
        _TRANSIENT_HTTP_STATUSES = frozenset({409, 429, 500, 502, 503, 504})
        _TRANSIENT_ARM_CODES = frozenset({
            "anotheroperationinprogress",
            "operationpreempted",
            "retryableerror",
            "toomanyrequests",
            "conflict",
        })
        _DELETE_RETRYABLE_ARM_CODES = _TRANSIENT_ARM_CODES | frozenset({
            "inusesubnetcannotbedeleted",
            "subnetinuse",
        })
        _CIDR_CONFLICT_ARM_CODES = frozenset({
            "netcfginvalidsubnet",
            "invalidaddressprefix",
            "subnetaddressprefixoverlap",
        })

        @classmethod
        def _parse_ipv4_networks(cls, prefixes: Sequence[str]) -> list[Any]:
            import ipaddress as _ip

            networks = []
            for prefix in prefixes:
                try:
                    network = _ip.ip_network(prefix, strict=True)
                except ValueError:
                    continue
                if isinstance(network, _ip.IPv4Network):
                    networks.append(network)
            return networks

        @classmethod
        def _subtract_used(
            cls,
            candidate: Any,
            used: Sequence[Any],
            *,
            max_prefix_length: int,
        ) -> list[Any]:
            overlapping = [item for item in used if candidate.overlaps(item)]
            if not overlapping:
                return [candidate]
            if candidate.prefixlen >= max_prefix_length:
                return []
            if any(item.supernet_of(candidate) for item in overlapping):
                return []
            left, right = candidate.subnets(prefixlen_diff=1)
            return cls._subtract_used(
                left, overlapping, max_prefix_length=max_prefix_length
            ) + cls._subtract_used(
                right, overlapping, max_prefix_length=max_prefix_length
            )

        @classmethod
        def free_subnet_blocks(
            cls,
            vnet_prefixes: Sequence[str],
            existing_prefixes: Sequence[str],
            *,
            prefix_length: int,
            reserved_prefixes: Sequence[str] = (),
        ) -> list[Any]:
            used = cls._parse_ipv4_networks([*existing_prefixes, *reserved_prefixes])
            blocks = []
            for vnet_network in cls._parse_ipv4_networks(vnet_prefixes):
                if vnet_network.prefixlen > prefix_length:
                    continue
                blocks.extend(
                    cls._subtract_used(
                        vnet_network, used, max_prefix_length=prefix_length
                    )
                )
            return blocks

        @classmethod
        def pick_free_subnet(
            cls,
            vnet_prefixes: Sequence[str],
            existing_prefixes: Sequence[str],
            *,
            prefix_length: int,
            reserved_prefixes: Sequence[str] = (),
            rng: Any = None,
        ) -> str:
            import ipaddress as _ip
            import random as _random

            blocks = cls.free_subnet_blocks(
                vnet_prefixes,
                existing_prefixes,
                prefix_length=prefix_length,
                reserved_prefixes=reserved_prefixes,
            )
            total = sum(1 << (prefix_length - block.prefixlen) for block in blocks)
            if total == 0:
                raise RuntimeError(
                    f"no free /{prefix_length} subnet available in VNet address space "
                    f"{list(vnet_prefixes)}"
                )
            chooser = rng if rng is not None else _random.SystemRandom()
            index = chooser.randrange(total)
            block_size = 1 << (32 - prefix_length)
            for block in blocks:
                count = 1 << (prefix_length - block.prefixlen)
                if index < count:
                    address = int(block.network_address) + index * block_size
                    return str(_ip.IPv4Network((address, prefix_length)))
                index -= count
            raise AssertionError("unreachable")

        @staticmethod
        def _extract_subnet_prefixes(subnet_payload: Any) -> list[str]:
            from collections.abc import Mapping as _Mapping

            properties = subnet_payload.get("properties")
            if not isinstance(properties, _Mapping):
                return []
            prefixes: list[str] = []
            single = properties.get("addressPrefix")
            if isinstance(single, str) and single:
                prefixes.append(single)
            multiple = properties.get("addressPrefixes")
            if isinstance(multiple, list):
                for item in multiple:
                    if isinstance(item, str) and item and item not in prefixes:
                        prefixes.append(item)
            return prefixes

        @staticmethod
        def _vnet_address_prefixes(vnet_payload: Any) -> list[str]:
            from collections.abc import Mapping as _Mapping

            properties = vnet_payload.get("properties")
            address_space = (
                properties.get("addressSpace")
                if isinstance(properties, _Mapping)
                else None
            )
            prefixes = (
                address_space.get("addressPrefixes")
                if isinstance(address_space, _Mapping)
                else None
            )
            if not isinstance(prefixes, list):
                return []
            return [item for item in prefixes if isinstance(item, str) and item]

        @classmethod
        def _vnet_subnet_prefixes(cls, vnet_payload: Any) -> list[str]:
            from collections.abc import Mapping as _Mapping

            properties = vnet_payload.get("properties")
            subnets = (
                properties.get("subnets")
                if isinstance(properties, _Mapping)
                else None
            )
            if not isinstance(subnets, list):
                return []
            prefixes: list[str] = []
            for subnet in subnets:
                if isinstance(subnet, _Mapping):
                    prefixes.extend(cls._extract_subnet_prefixes(subnet))
            return prefixes

        @staticmethod
        def _vnet_has_subnet(vnet_payload: Any, subnet_name: str) -> bool:
            from collections.abc import Mapping as _Mapping

            properties = vnet_payload.get("properties")
            subnets = (
                properties.get("subnets")
                if isinstance(properties, _Mapping)
                else None
            )
            if not isinstance(subnets, list):
                return False
            target = subnet_name.casefold()
            return any(
                isinstance(subnet, _Mapping)
                and isinstance(subnet.get("name"), str)
                and subnet["name"].casefold() == target
                for subnet in subnets
            )

        @staticmethod
        def _arm_error(response: Any) -> tuple[str, str]:
            from collections.abc import Mapping as _Mapping

            try:
                payload = response.json()
            except ValueError:
                return "", response.text[:500]
            if isinstance(payload, _Mapping):
                error = payload.get("error")
                if isinstance(error, _Mapping):
                    return str(error.get("code") or ""), str(error.get("message") or "")
            return "", response.text[:500]

        @classmethod
        def _is_transient_error(
            cls,
            status_code: int,
            error_code: str,
            *,
            for_delete: bool = False,
        ) -> bool:
            if status_code in cls._TRANSIENT_HTTP_STATUSES:
                return True
            codes = (
                cls._DELETE_RETRYABLE_ARM_CODES
                if for_delete
                else cls._TRANSIENT_ARM_CODES
            )
            return error_code.casefold() in codes

        @classmethod
        def _is_cidr_conflict(
            cls,
            status_code: int,
            error_code: str,
            message: str,
        ) -> bool:
            if status_code != 400:
                return False
            if error_code.casefold() in cls._CIDR_CONFLICT_ARM_CODES:
                return True
            lowered = message.casefold()
            return "overlap" in lowered or "already in use" in lowered

        def _access_token(self, client_id: str | None) -> str:
            from azure.identity import ManagedIdentityCredential

            credential = (
                ManagedIdentityCredential(client_id=client_id)
                if client_id
                else ManagedIdentityCredential()
            )
            return credential.get_token(self._ARM_MANAGEMENT_SCOPE).token

        def _headers(self, client_id: str | None) -> dict[str, str]:
            return {
                "Authorization": f"Bearer {self._access_token(client_id)}",
                "Content-Type": "application/json",
            }

        def _request(
            self,
            method: str,
            url: str,
            *,
            client_id: str | None,
            params: dict[str, str] | None = None,
            json_body: dict[str, Any] | None = None,
        ) -> Any:
            import requests

            return requests.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=self._headers(client_id),
                timeout=self._REQUEST_TIMEOUT_SECONDS,
            )

        def _sleep(self, seconds: float) -> None:
            import time

            time.sleep(seconds)

        def _backoff(self, attempt: int) -> float:
            import random as _random

            base = min(
                self._INITIAL_BACKOFF_SECONDS * (2**attempt),
                self._MAX_BACKOFF_SECONDS,
            )
            return base * _random.uniform(0.75, 1.25)

        def _vnet_url(self, props: Mapping[str, Any]) -> str:
            return (
                f"{self._ARM_MANAGEMENT_URL}/subscriptions/{props['subscription_id']}"
                f"/resourceGroups/{props['vnet_resource_group']}"
                f"/providers/Microsoft.Network/virtualNetworks/{props['vnet_name']}"
            )

        def _subnet_id(self, props: Mapping[str, Any]) -> str:
            return (
                f"/subscriptions/{props['subscription_id']}"
                f"/resourceGroups/{props['vnet_resource_group']}"
                f"/providers/Microsoft.Network/virtualNetworks/{props['vnet_name']}"
                f"/subnets/{props['subnet_name']}"
            )

        def _get_vnet(self, props: Mapping[str, Any]) -> dict[str, Any]:
            response = self._request(
                "GET",
                self._vnet_url(props),
                client_id=props.get("client_id"),
                params={"api-version": self._ARM_NETWORK_API_VERSION},
            )
            if response.status_code != 200:
                code, message = self._arm_error(response)
                raise RuntimeError(
                    f"failed to read VNet {props['vnet_name']!r}: "
                    f"HTTP {response.status_code} {code}: {message}"
                )
            payload = response.json()
            if not isinstance(payload, dict):
                raise RuntimeError("VNet ARM response must be a JSON object")
            return payload

        def _poll_async_operation(
            self,
            async_url: str,
            *,
            client_id: str | None,
        ) -> tuple[bool, str, str]:
            from collections.abc import Mapping as _Mapping
            import time

            deadline = time.monotonic() + self._LRO_TIMEOUT_SECONDS
            while True:
                response = self._request("GET", async_url, client_id=client_id)
                if response.status_code in self._TRANSIENT_HTTP_STATUSES:
                    if time.monotonic() >= deadline:
                        code, message = self._arm_error(response)
                        return False, code, message
                    self._sleep(self._LRO_POLL_INTERVAL_SECONDS)
                    continue
                if response.status_code != 200:
                    code, message = self._arm_error(response)
                    return False, code, message
                payload = response.json()
                status = str(payload.get("status") or "").casefold()
                if status == "succeeded":
                    return True, "", ""
                if status in {"failed", "canceled"}:
                    error = payload.get("error")
                    if isinstance(error, _Mapping):
                        return (
                            False,
                            str(error.get("code") or status),
                            str(error.get("message") or ""),
                        )
                    return False, status, ""
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"timed out waiting for Azure network operation {async_url}"
                    )
                self._sleep(self._LRO_POLL_INTERVAL_SECONDS)

        def _wait_subnet_ready(
            self,
            subnet_url: str,
            *,
            client_id: str | None,
        ) -> None:
            import time

            deadline = time.monotonic() + self._LRO_TIMEOUT_SECONDS
            while True:
                response = self._request(
                    "GET",
                    subnet_url,
                    client_id=client_id,
                    params={"api-version": self._ARM_NETWORK_API_VERSION},
                )
                if response.status_code == 200:
                    state = str(
                        (response.json().get("properties") or {}).get(
                            "provisioningState"
                        )
                        or ""
                    ).casefold()
                    if state == "succeeded":
                        return
                    if state == "failed":
                        raise RuntimeError(
                            f"subnet provisioning failed for {subnet_url}"
                        )
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out waiting for subnet {subnet_url}")
                self._sleep(self._LRO_POLL_INTERVAL_SECONDS)

        def _wait_subnet_deleted(
            self,
            subnet_url: str,
            *,
            client_id: str | None,
        ) -> None:
            import time

            deadline = time.monotonic() + self._LRO_TIMEOUT_SECONDS
            while True:
                response = self._request(
                    "GET",
                    subnet_url,
                    client_id=client_id,
                    params={"api-version": self._ARM_NETWORK_API_VERSION},
                )
                if response.status_code == 404:
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"timed out waiting for deletion of {subnet_url}"
                    )
                self._sleep(self._LRO_POLL_INTERVAL_SECONDS)

        def create(self, props: dict[str, Any]) -> Any:
            from pulumi.dynamic import CreateResult

            client_id = props.get("client_id")
            subnet_id = self._subnet_id(props)
            subnet_url = f"{self._ARM_MANAGEMENT_URL}{subnet_id}"
            requested_prefix = props.get("requested_address_prefix")
            prefix_length = int(props["prefix_length"])
            reserved_prefixes = list(props.get("reserved_prefixes") or ())
            tried_prefixes: list[str] = []
            put_attempted = False

            for attempt in range(self._MAX_CREATE_ATTEMPTS):
                vnet = self._get_vnet(props)
                if not put_attempted and self._vnet_has_subnet(
                    vnet, str(props["subnet_name"])
                ):
                    raise RuntimeError(
                        f"subnet {props['subnet_name']!r} already exists in VNet "
                        f"{props['vnet_name']!r}; use mode='existing' to reuse it"
                    )

                if requested_prefix is not None:
                    candidate = str(requested_prefix)
                else:
                    candidate = self.pick_free_subnet(
                        self._vnet_address_prefixes(vnet),
                        self._vnet_subnet_prefixes(vnet),
                        prefix_length=prefix_length,
                        reserved_prefixes=[*reserved_prefixes, *tried_prefixes],
                    )

                put_attempted = True
                response = self._request(
                    "PUT",
                    subnet_url,
                    client_id=client_id,
                    params={"api-version": self._ARM_NETWORK_API_VERSION},
                    json_body={
                        "properties": {
                            "addressPrefix": candidate,
                            "defaultOutboundAccess": False,
                        }
                    },
                )

                if response.status_code in {200, 201, 202}:
                    async_url = response.headers.get("Azure-AsyncOperation")
                    if async_url:
                        ok, code, message = self._poll_async_operation(
                            async_url, client_id=client_id
                        )
                        if ok:
                            return CreateResult(
                                id_=subnet_id,
                                outs={
                                    **props,
                                    "subnet_id": subnet_id,
                                    "address_prefix": candidate,
                                },
                            )
                        if self._is_transient_error(0, code):
                            self._sleep(self._backoff(attempt))
                            continue
                        if requested_prefix is None and self._is_cidr_conflict(
                            400, code, message
                        ):
                            tried_prefixes.append(candidate)
                            self._sleep(self._backoff(attempt))
                            continue
                        raise RuntimeError(
                            f"failed to create subnet {props['subnet_name']!r} "
                            f"({candidate}): {code}: {message}"
                        )

                    self._wait_subnet_ready(subnet_url, client_id=client_id)
                    return CreateResult(
                        id_=subnet_id,
                        outs={
                            **props,
                            "subnet_id": subnet_id,
                            "address_prefix": candidate,
                        },
                    )

                code, message = self._arm_error(response)
                if self._is_transient_error(response.status_code, code):
                    self._sleep(self._backoff(attempt))
                    continue
                if requested_prefix is None and self._is_cidr_conflict(
                    response.status_code, code, message
                ):
                    tried_prefixes.append(candidate)
                    self._sleep(self._backoff(attempt))
                    continue
                raise RuntimeError(
                    f"failed to create subnet {props['subnet_name']!r} ({candidate}): "
                    f"HTTP {response.status_code} {code}: {message}"
                )

            raise RuntimeError(
                f"failed to create subnet {props['subnet_name']!r} in VNet "
                f"{props['vnet_name']!r} after {self._MAX_CREATE_ATTEMPTS} attempts"
            )

        def read(self, id_: str, props: dict[str, Any]) -> Any:
            from pulumi.dynamic import ReadResult

            response = self._request(
                "GET",
                f"{self._ARM_MANAGEMENT_URL}{id_}",
                client_id=props.get("client_id"),
                params={"api-version": self._ARM_NETWORK_API_VERSION},
            )
            if response.status_code == 404:
                return ReadResult(id_="", outs={})
            if response.status_code != 200:
                code, message = self._arm_error(response)
                raise RuntimeError(
                    f"failed to read subnet {id_}: "
                    f"HTTP {response.status_code} {code}: {message}"
                )
            prefixes = self._extract_subnet_prefixes(response.json())
            address_prefix = prefixes[0] if prefixes else props.get("address_prefix")
            return ReadResult(
                id_=id_,
                outs={
                    **props,
                    "subnet_id": id_,
                    "address_prefix": address_prefix,
                },
            )

        def diff(self, _id: str, old: dict[str, Any], new: dict[str, Any]) -> Any:
            from pulumi.dynamic import DiffResult

            immutable = (
                "subscription_id",
                "vnet_resource_group",
                "vnet_name",
                "subnet_name",
                "requested_address_prefix",
                "prefix_length",
                "reserved_prefixes",
            )
            replaces = [key for key in immutable if old.get(key) != new.get(key)]
            changes = bool(replaces) or old.get("client_id") != new.get("client_id")
            return DiffResult(
                changes=changes,
                replaces=replaces,
                delete_before_replace=bool(replaces),
            )

        def update(self, _id: str, old: dict[str, Any], new: dict[str, Any]) -> Any:
            from pulumi.dynamic import UpdateResult

            return UpdateResult(outs={**old, "client_id": new.get("client_id")})

        def delete(self, id_: str, props: dict[str, Any]) -> None:
            import time

            client_id = props.get("client_id")
            subnet_url = f"{self._ARM_MANAGEMENT_URL}{id_}"
            deadline = time.monotonic() + self._DELETE_TIMEOUT_SECONDS
            attempt = 0

            while True:
                response = self._request(
                    "DELETE",
                    subnet_url,
                    client_id=client_id,
                    params={"api-version": self._ARM_NETWORK_API_VERSION},
                )
                if response.status_code == 404:
                    return
                if response.status_code in {200, 202, 204}:
                    async_url = response.headers.get("Azure-AsyncOperation")
                    if async_url:
                        ok, code, message = self._poll_async_operation(
                            async_url, client_id=client_id
                        )
                        if ok:
                            return
                        if (
                            self._is_transient_error(0, code, for_delete=True)
                            and time.monotonic() < deadline
                        ):
                            self._sleep(self._backoff(attempt))
                            attempt += 1
                            continue
                        raise RuntimeError(
                            f"failed to delete subnet {id_}: {code}: {message}"
                        )
                    self._wait_subnet_deleted(subnet_url, client_id=client_id)
                    return

                code, message = self._arm_error(response)
                if (
                    self._is_transient_error(
                        response.status_code, code, for_delete=True
                    )
                    and time.monotonic() < deadline
                ):
                    self._sleep(self._backoff(attempt))
                    attempt += 1
                    continue
                raise RuntimeError(
                    f"failed to delete subnet {id_}: "
                    f"HTTP {response.status_code} {code}: {message}"
                )

    _Provider.__module__ = "__main__"
    return _Provider


_AllocatedAzureSubnetProvider = _make_provider_class()


def free_subnet_blocks(
    vnet_prefixes: Sequence[str],
    existing_prefixes: Sequence[str],
    *,
    prefix_length: int,
    reserved_prefixes: Sequence[str] = (),
) -> list[ipaddress.IPv4Network]:
    """Return maximal unused IPv4 blocks of size ``<= prefix_length`` in the VNet."""
    return _AllocatedAzureSubnetProvider.free_subnet_blocks(
        vnet_prefixes,
        existing_prefixes,
        prefix_length=prefix_length,
        reserved_prefixes=reserved_prefixes,
    )


def pick_free_subnet(
    vnet_prefixes: Sequence[str],
    existing_prefixes: Sequence[str],
    *,
    prefix_length: int,
    reserved_prefixes: Sequence[str] = (),
    rng: random.Random | None = None,
) -> str:
    """Pick a uniformly random unused IPv4 CIDR of ``prefix_length`` from the VNet."""
    return _AllocatedAzureSubnetProvider.pick_free_subnet(
        vnet_prefixes,
        existing_prefixes,
        prefix_length=prefix_length,
        reserved_prefixes=reserved_prefixes,
        rng=rng,
    )


class AllocatedAzureSubnet(Resource):
    """Cluster-owned subnet allocated inside an existing Azure VNet."""

    subnet_id: pulumi.Output[str]
    address_prefix: pulumi.Output[str]

    def __init__(
        self,
        name: str,
        *,
        subscription_id: pulumi.Input[str],
        vnet_resource_group: pulumi.Input[str],
        vnet_name: pulumi.Input[str],
        subnet_name: pulumi.Input[str],
        prefix_length: pulumi.Input[int] = 24,
        requested_address_prefix: pulumi.Input[str | None] = None,
        reserved_prefixes: pulumi.Input[Sequence[str]] = (),
        client_id: pulumi.Input[str | None] = None,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            _make_provider_class()(),
            name,
            props={
                "subscription_id": subscription_id,
                "vnet_resource_group": vnet_resource_group,
                "vnet_name": vnet_name,
                "subnet_name": subnet_name,
                "prefix_length": prefix_length,
                "requested_address_prefix": requested_address_prefix,
                "reserved_prefixes": list(reserved_prefixes)
                if isinstance(reserved_prefixes, (list, tuple))
                else reserved_prefixes,
                "client_id": client_id,
                "subnet_id": None,
                "address_prefix": None,
            },
            opts=opts,
        )
