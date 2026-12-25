"""Validate the operator-selected origin before presenting a phone handoff."""
import ipaddress
from urllib.parse import urlsplit


_PRIVATE = tuple(ipaddress.ip_network(prefix) for prefix in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))


def private_address(host: str | None) -> bool:
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return any(address in network for network in _PRIVATE)


def phone_origin(value: str | None) -> str | None:
    """Only an explicitly configured service origin can be used across devices."""
    if not isinstance(value, str) or not value or any(ord(c) <= 32 or ord(c) == 127 or c in "\\?#@" for c in value):
        return None
    try:
        parsed = urlsplit(value)
        if (not parsed.hostname or parsed.path not in ("", "/") or parsed.port == 0
                or parsed.hostname.lower().rstrip(".").split(".")[-1] == "localhost"):
            return None
        try:
            ip = ipaddress.ip_address(parsed.hostname)
            ip = getattr(ip, "ipv4_mapped", None) or ip
        except ValueError:
            ip = None
        if ip and (ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local):
            return None
        if parsed.scheme == "https" or (parsed.scheme == "http" and private_address(parsed.hostname)):
            return value.rstrip("/")
    except ValueError:
        return None
    return None
