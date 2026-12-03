"""Bound only new anonymous identities; existing visitor cookies bypass limits."""
import hashlib
import hmac
import ipaddress

from . import public_benefit as pb
from .public_queue import rate_on


def create_on(c, source, key, at):
    # ASGI already applies its configured trusted-proxy policy. Do not read XFF.
    try:
        address=ipaddress.ip_address(source)
        source=str(ipaddress.ip_network(f'{address}/64',strict=False)) if address.version==6 else str(address)
    except ValueError:
        source='unknown'
    bucket=hmac.new(key.encode(),source.encode(),hashlib.sha256).hexdigest()
    rate_on(c,'identity-global',at,600,3600)
    rate_on(c,'identity-source:'+bucket,at,120,3600)
    # Same lifetime as the cookie. Only empty, unreferenced identities may go;
    # never touch owners, history, leases, feedback or the independent mail archive.
    c.execute('''DELETE FROM pb_visitors WHERE visitor_hash IN (
        SELECT v.visitor_hash FROM pb_visitors v WHERE v.created_at<?
        AND NOT EXISTS(SELECT 1 FROM pb_owners o WHERE o.visitor_hash=v.visitor_hash)
        AND NOT EXISTS(SELECT 1 FROM pb_leases l WHERE l.visitor_hash=v.visitor_hash)
        AND NOT EXISTS(SELECT 1 FROM pb_feedback f WHERE f.visitor_hash=v.visitor_hash)
        LIMIT 100)''',(at-365*86400,))
    return pb.create_visitor_on(c,at)
