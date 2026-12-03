"""Explicit private bridge endpoints; never permit wildcard/public HTTP listeners."""
import ipaddress
from urllib.parse import urlsplit


def allowed(base, bridge_host='', trusted_authorities=()):
    try:
        url = urlsplit(base)
        if not url.hostname or url.username or url.password or url.path not in ('', '/') or url.query or url.fragment:
            return False
        if url.scheme not in ('http', 'https') or not url.port:
            return False
        if url.scheme == 'https' and url.netloc in trusted_authorities:
            return True
        if url.hostname in ('127.0.0.1', '::1', 'localhost'):
            return True
        host = ipaddress.ip_address(bridge_host)
        networks = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')
        return url.hostname == bridge_host and any(host in ipaddress.ip_network(n) for n in networks)
    except ValueError:
        return False
