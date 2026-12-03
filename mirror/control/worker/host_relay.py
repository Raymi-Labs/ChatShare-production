#!/usr/bin/env python3
"""Bridge-only TCP forwarding to fixed host loopback ports. No protocol/body logs."""
import argparse
import asyncio
import json
from pathlib import Path
import ipaddress

PORTS = (8787, 8793, 8794, 8795, 8796, 8797)


def validate(bind, subnet):
    network = ipaddress.ip_network(subnet, strict=True)
    address = ipaddress.ip_address(bind)
    if address not in network or not any(network.subnet_of(ipaddress.ip_network(n)) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')):
        raise ValueError('private_bridge_required')
    return network


async def forward(reader, writer, port, network):
    remote = None
    try:
        if ipaddress.ip_address(writer.get_extra_info('peername')[0]) not in network:
            return
        rr, remote = await asyncio.wait_for(asyncio.open_connection('127.0.0.1', port), 5)
        async def pump(source, target):
            while data := await source.read(65536):
                target.write(data)
                await target.drain()
        tasks = [asyncio.create_task(pump(reader, remote)), asyncio.create_task(pump(rr, writer))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except (OSError, TimeoutError):
        pass
    finally:
        if remote:
            remote.close()
        writer.close()
        await writer.wait_closed()


async def serve(bind, subnet, ports_file=''):
    network = validate(bind, subnet)
    servers = {}
    try:
        while True:
            desired=set(PORTS)
            if ports_file and Path(ports_file).exists():
                values=json.loads(Path(ports_file).read_text())
                if not isinstance(values,list) or any(type(p)!=int or p not in PORTS and not 20000<=p<20640 for p in values):
                    raise ValueError('relay_ports_invalid')
                desired.update(values)
            for port in desired-servers.keys():
                servers[port]=await asyncio.start_server(lambda r,w,p=port:forward(r,w,p,network),bind,port)
            for port in set(servers)-desired:
                servers.pop(port).close()
            await asyncio.sleep(1)
    finally:
        for server in servers.values():server.close()
        await asyncio.gather(*(s.wait_closed() for s in servers.values()))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--bind', default='172.30.0.1')
    parser.add_argument('--subnet', default='172.30.0.0/24')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--ports-file', default='')
    args=parser.parse_args()
    validate(args.bind,args.subnet)
    if args.apply:
        asyncio.run(serve(args.bind, args.subnet, args.ports_file))
    else:
        print('dry-run: bridge-only relay for panel and five Chrome API ports; no listeners opened')
