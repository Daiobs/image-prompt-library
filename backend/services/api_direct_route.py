"""Resolve a Windows source address for an explicitly requested direct API call.

No routes, adapters or proxy settings are changed. Other platforms keep their
normal routing. Windows results expire after ten seconds; source binding must
still be performed by the caller before connecting. This does not override
packet-filter drivers or prove the public IP seen by an upstream service.
"""

from __future__ import annotations

import base64
from collections import OrderedDict
import ipaddress
import json
import math
import os
import re
from pathlib import Path
import subprocess
import sys
from sys import executable as _PYTHON
import threading
import time
from urllib.parse import urlsplit


class DirectRouteError(ValueError):
    """A direct route could not be established from safe local evidence."""


_INVALID_URL = "API 地址无效，无法确认直连出口。"
_NO_ROUTE = "无法确认 Windows 物理直连出口，请改用“跟随环境”或检查网络后重试。"
_DNS_FAILED = "无法解析 API 地址，无法确认直连出口，请改用“跟随环境”或检查网络后重试。"
_FAKE_IP = "API 地址解析为代理 Fake-IP，无法确认直连出口，请改用“跟随环境”或检查网络后重试。"
_CACHE_TTL_SECONDS = 10.0
_CACHE_LIMIT = 64
_QUERY_TIMEOUT_SECONDS = 5.0
_Route = tuple[str | None, str | None]  # source binding, optional numeric TCP destination
_cache: OrderedDict[tuple[str, bool], tuple[float, _Route]] = OrderedDict()
_cache_lock = threading.Lock()
_FAKE_NETWORKS = (ipaddress.ip_network("198.18.0.0/15"), ipaddress.ip_network("2001:2::/48"))
_LOCAL_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7",
))

# The hostname is encoded separately, never interpreted as PowerShell source.
# DNS shares the subprocess deadline; no unbounded resolver thread is left behind.
# A local destination can still use normal routing if inventory access fails.
_POWERSHELL_QUERY = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$targetName = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__HOST__'))
$result = [ordered]@{ targetAddresses = @(); adapters = @(); routes = @(); addresses = @(); inventoryAvailable = $false }
try {
    $result.targetAddresses = @([Net.Dns]::GetHostAddresses($targetName) | ForEach-Object { $_.IPAddressToString })
} catch {
    $result | ConvertTo-Json -Depth 5 -Compress
    exit 0
}
try {
    $result.adapters = @(Get-NetAdapter -Physical -ErrorAction Stop | ForEach-Object {
        @{ index = $_.InterfaceIndex; hardware = $_.HardwareInterface; virtual = $_.Virtual; up = ($_.Status -eq 'Up') }
    })
    $result.routes = @(Get-NetRoute -PolicyStore ActiveStore -ErrorAction Stop |
        Where-Object { $_.DestinationPrefix -in @('0.0.0.0/0', '::/0') -and $_.State.ToString() -eq 'Alive' } |
        ForEach-Object {
            @{ index = $_.InterfaceIndex; prefix = $_.DestinationPrefix; nextHop = $_.NextHop;
               routeMetric = $_.RouteMetric; interfaceMetric = $_.InterfaceMetric }
        })
    $result.addresses = @(Get-NetIPAddress -PolicyStore ActiveStore -ErrorAction Stop | ForEach-Object {
        @{ index = $_.InterfaceIndex; address = $_.IPAddress; prefixLength = $_.PrefixLength;
           preferred = ($_.AddressState.ToString() -eq 'Preferred'); skipAsSource = $_.SkipAsSource;
           preferredLifetime = $_.PreferredLifetime.TotalSeconds; suffixOrigin = $_.SuffixOrigin.ToString() }
    })
    $result.inventoryAvailable = $true
} catch { }
$result | ConvertTo-Json -Depth 5 -Compress
"""


# Only ask the selected interface's own DNS for this exact name. Supplying
# -Server and -TcpOnly avoids reusing the default TUN resolver in common setups.
_ADAPTER_QUERY = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$targetName = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__HOST__'))
$source = [Net.IPAddress]::Parse('__SOURCE__')
$interfaces = @([Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | Where-Object {
    $_.OperationalStatus -eq 'Up' -and $_.GetIPProperties().UnicastAddresses.Address -contains $source
})
if ($interfaces.Count -ne 1) { exit 1 }
$props = $interfaces[0].GetIPProperties()
$index = if ($source.AddressFamily -eq 'InterNetwork') {
    $props.GetIPv4Properties().Index
} else { $props.GetIPv6Properties().Index }
if ($index -ne __INDEX__) { exit 1 }
$server = $props.DnsAddresses | Where-Object {
    $_.AddressFamily -eq $source.AddressFamily -and ![Net.IPAddress]::IsLoopback($_) -and
    $_.IPAddressToString -notmatch '^(198\.(18|19)\.|2001:2:|0\.0\.0\.0$|::$)'
} | Select-Object -First 1
if (!$server) { exit 1 }
$answers = @(Resolve-DnsName -Name ($targetName + '.') -Type __TYPE__ -Server $server.IPAddressToString -DnsOnly -NoHostsFile -QuickTimeout -TcpOnly |
    Where-Object { $_.Section -eq 'Answer' -and $_.Type -eq '__TYPE__' } |
    ForEach-Object { $_.IPAddress })
ConvertTo-Json -InputObject $answers -Compress
"""


def _address(value: object) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if not isinstance(value, str) or len(value) > 100:
        raise DirectRouteError(_NO_ROUTE)
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        raise DirectRouteError(_NO_ROUTE) from None


def _is_fake(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    checked = getattr(address, "ipv4_mapped", None) or address
    return any(checked.version == net.version and checked in net for net in _FAKE_NETWORKS)


def _is_local(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    checked = getattr(address, "ipv4_mapped", None) or address
    return (checked.is_loopback or checked.is_link_local or checked.is_unspecified
            or any(checked.version == net.version and checked in net for net in _LOCAL_NETWORKS))


def _integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 0xFFFFFFFF


def _rows(payload: dict, name: str) -> list[dict]:
    values = payload.get(name)
    if not isinstance(values, list) or len(values) > 4096 or any(not isinstance(row, dict) for row in values):
        raise DirectRouteError(_NO_ROUTE)
    return values


def _source_for_route(route: dict, rows: list[dict], family: int) -> str | None:
    try:
        gateway = _address(route.get("nextHop"))
    except DirectRouteError:
        return None
    if gateway.version != family or gateway.is_unspecified or gateway.is_loopback or gateway.is_multicast or _is_fake(gateway):
        return None
    candidates = []
    for row in rows:
        lifetime = row.get("preferredLifetime")
        if (row.get("index") != route["index"] or row.get("preferred") is not True
                or row.get("skipAsSource") is not False or isinstance(lifetime, bool)
                or not isinstance(lifetime, (int, float)) or not math.isfinite(lifetime) or lifetime <= 0):
            continue
        try:
            address = _address(row.get("address"))
        except DirectRouteError:
            continue
        if (address.version != family or address.is_unspecified or address.is_loopback
                or address.is_link_local or address.is_multicast or _is_fake(address)):
            continue
        if not address.is_global and not _is_local(address):
            continue
        if family == 6 and (not address.is_global or address.ipv4_mapped is not None):
            continue
        if family == 4:
            prefix = row.get("prefixLength")
            if not _integer(prefix) or prefix > 32 or gateway not in ipaddress.ip_network(f"{address}/{prefix}", strict=False):
                continue
        # All candidates belong to the same verified interface. Prefer a privacy
        # IPv6 address when available, then use a deterministic preferred address.
        candidates.append((row.get("suffixOrigin") != "Random", int(address), str(address)))
    return min(candidates)[2] if candidates else None


def _select_source(payload: object) -> str | None:
    if not isinstance(payload, dict):
        raise DirectRouteError(_NO_ROUTE)
    resolved = payload.get("targetAddresses")
    if not isinstance(resolved, list) or not resolved or len(resolved) > 128:
        raise DirectRouteError(_DNS_FAILED)
    targets = [_address(value) for value in resolved]
    if any(_is_fake(address) for address in targets):
        raise DirectRouteError(_FAKE_IP)
    if all(_is_local(address) for address in targets):
        return None
    if any(_is_local(address) or not address.is_global or getattr(address, "ipv4_mapped", None) is not None for address in targets):
        raise DirectRouteError(_NO_ROUTE)
    return _physical_source(payload, [address.version for address in targets])[1]


def _physical_source(payload: dict, families: list[int]) -> tuple[int, str]:
    if payload.get("inventoryAvailable") is not True:
        raise DirectRouteError(_NO_ROUTE)
    adapters, routes, addresses = (_rows(payload, name) for name in ("adapters", "routes", "addresses"))
    physical = {row["index"] for row in adapters
                if _integer(row.get("index")) and row["index"] > 0 and row.get("hardware") is True
                and row.get("virtual") is False and row.get("up") is True}
    # Preserve the resolver's family preference, but require a usable physical
    # source. A tied exit is ambiguous, even if another family would be usable.
    for family in dict.fromkeys(families):
        candidates = []
        for route in routes:
            index = route.get("index")
            if (not _integer(index) or index not in physical
                    or route.get("prefix") != ("0.0.0.0/0" if family == 4 else "::/0")
                    or not _integer(route.get("routeMetric")) or not _integer(route.get("interfaceMetric"))):
                continue
            source = _source_for_route(route, addresses, family)
            if source is not None:
                candidates.append((route["routeMetric"] + route["interfaceMetric"], index, route["nextHop"], source))
        if candidates:
            best_metric = min(row[0] for row in candidates)
            best = {row[1:] for row in candidates if row[0] == best_metric}
            if len(best) != 1:
                raise DirectRouteError(_NO_ROUTE)
            index, _, source = best.pop()
            return index, source
    raise DirectRouteError(_NO_ROUTE)


def _powershell(script: str, host: str) -> list[str]:
    encoded_host = base64.b64encode(host.encode("utf-8")).decode("ascii")
    encoded_script = base64.b64encode(script.replace("__HOST__", encoded_host).encode("utf-16-le")).decode("ascii")
    executable = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return [str(executable), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded_script]


def _query(args: list[str], timeout: float):
    try:
        result = subprocess.run(args, capture_output=True, timeout=timeout, check=False,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        if result.returncode == 0 and len(result.stdout) <= 512 * 1024:
            return json.loads(result.stdout.decode("utf-8-sig"))
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        pass
    raise DirectRouteError(_NO_ROUTE)


def _adapter_target(host: str, payload: dict, deadline: float) -> _Route:
    index, source = _physical_source(payload, [4, 6])
    if "%" in source:
        raise DirectRouteError(_NO_ROUTE)
    family = _address(source).version
    script = (_ADAPTER_QUERY.replace("__SOURCE__", source).replace("__INDEX__", str(index))
              .replace("__TYPE__", "A" if family == 4 else "AAAA"))
    try:
        answers = _query(_powershell(script, host), _remaining(deadline))
        if isinstance(answers, list) and 0 < len(answers) <= 128:
            targets = [_address(value) for value in answers]
            if all(ip.version == family and ip.is_global and not ip.is_multicast and not ip.is_reserved
                   and not _is_local(ip) and not _is_fake(ip) and not getattr(ip, "ipv4_mapped", None)
                   and "%" not in str(ip) for ip in targets):
                return source, str(targets[0])
    except DirectRouteError:
        pass
    raise DirectRouteError(_FAKE_IP)


def _eligible_name(host: str) -> bool:
    # Do not expand search suffixes or send local names to a different resolver.
    labels = host.split(".")
    return (len(labels) >= 2 and labels[-1] not in {"local", "localdomain", "internal", "lan", "home",
                                               "corp", "intranet", "arpa", "onion"}
            and not labels[-1].isdigit()
            and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels))


def _probe_windows(host: str, *, timeout: float, allow_pin: bool) -> _Route:
    deadline = time.monotonic() + timeout
    payload = _query(_powershell(_POWERSHELL_QUERY, host), timeout)
    resolved = payload.get("targetAddresses") if isinstance(payload, dict) else None
    if isinstance(resolved, list) and 0 < len(resolved) <= 128:
        targets = [_address(value) for value in resolved]
        fallback = allow_pin and all(map(_is_fake, targets)) and _eligible_name(host)
        public = all(ip.is_global and not _is_fake(ip) and not _is_local(ip)
                     and getattr(ip, "ipv4_mapped", None) is None for ip in targets)
        # Only replace missing inventory. A conflicting WMI result is final.
        if payload.get("inventoryAvailable") is False and (fallback or public):
            helper = Path(__file__).with_name("api_windows_inventory.py")
            payload = _query([_PYTHON, "-I", "-B", str(helper), json.dumps(resolved)], _remaining(deadline))
            if not isinstance(payload, dict) or payload.get("targetAddresses") != resolved:
                raise DirectRouteError(_NO_ROUTE)
        if fallback:
            return _adapter_target(host, payload, deadline)
    return _select_source(payload), None


def _remaining(deadline: float, *, cap: float = _QUERY_TIMEOUT_SECONDS) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DirectRouteError(_NO_ROUTE)
    return min(_QUERY_TIMEOUT_SECONDS, cap, remaining)


def direct_local_address(url: str, *, timeout: float | None = None) -> str | None:
    """Source-only callers must never authorize a second DNS lookup of a Fake-IP."""
    return direct_route(url, timeout=timeout, pin_https=False)[0]


def direct_route(url: str, *, timeout: float | None, pin_https: bool) -> _Route:
    """Return the source binding and any mandatory pinned destination.

    Only Windows needs this workaround for system-wide TUN routes. Container,
    Linux and macOS network namespaces/routing are left to their host settings.
    Errors are fixed text and contain neither the URL nor subprocess output.
    ``timeout`` bounds route lookup including cache-lock waits. The caller must
    subtract elapsed lookup time from its remaining network timeout.
    """
    if sys.platform != "win32":
        return None, None
    if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                or not math.isfinite(timeout) or timeout <= 0):
        raise DirectRouteError(_NO_ROUTE)
    budget = min(_QUERY_TIMEOUT_SECONDS, timeout if timeout is not None else _QUERY_TIMEOUT_SECONDS)
    deadline = time.monotonic() + budget
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".").lower()
        if (parsed.scheme not in ("http", "https") or not host or len(host) > 253
                or parsed.username is not None or parsed.password is not None
                or any(char.isspace() for char in host)):
            raise ValueError
        _ = parsed.port
    except (TypeError, ValueError):
        raise DirectRouteError(_INVALID_URL) from None
    if host == "localhost" or host.endswith(".localhost"):
        return None, None
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_fake(literal):
            raise DirectRouteError(_FAKE_IP)
        if _is_local(literal):
            return None, None
    allow_pin = pin_https and parsed.scheme == "https" and literal is None
    key = (host, allow_pin)
    if not _cache_lock.acquire(timeout=_remaining(deadline, cap=budget)):
        raise DirectRouteError(_NO_ROUTE)
    try:
        _remaining(deadline)
        now = time.monotonic()
        cached = _cache.get(key)
        if cached is not None and cached[0] > now:
            _cache.move_to_end(key)
            return cached[1]
    finally:
        _cache_lock.release()
    # Do not serialize slow subprocesses behind the cache lock. Concurrent
    # misses may perform duplicate read-only probes, each with its own deadline.
    value = _probe_windows(host, timeout=_remaining(deadline, cap=budget), allow_pin=allow_pin)
    if not _cache_lock.acquire(timeout=_remaining(deadline, cap=budget)):
        raise DirectRouteError(_NO_ROUTE)
    try:
        _remaining(deadline)
        _cache[key] = (time.monotonic() + _CACHE_TTL_SECONDS, value)
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_LIMIT:
            _cache.popitem(last=False)
    finally:
        _cache_lock.release()
    return value
