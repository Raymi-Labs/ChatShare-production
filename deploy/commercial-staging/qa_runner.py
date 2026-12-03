"""Fixed-purpose QA handoff on the owner host. Never returns a ticket."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from uuid import UUID

SOCKET = Path('/opt/chatshare-qa-runner/runner.sock')
CONFIG = Path('/opt/chatshare-qa-runner/config.json')
DOCKER = '/usr/bin/docker'
TOKEN = re.compile(rb'[A-Za-z0-9_-]{43}\n')
ID = re.compile(r'[a-f0-9]{64}')
ACTOR = re.compile(r'admin:[A-Za-z0-9_-]{1,80}')
ACCOUNT = re.compile(r'[A-Za-z0-9_-]{1,80}')


def config_from(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != 0 or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
            raise ValueError('unsafe_config')
        cfg = json.loads(stream.read(4096))
    if (set(cfg) != {'control_container','acceptance_container','control_db','operators'}
            or any(not ID.fullmatch(cfg[k]) for k in ('control_container','acceptance_container'))
            or cfg['control_container'] == cfg['acceptance_container']
            or not re.fullmatch(r'/state/[A-Za-z0-9_-]+\.(?:db|sqlite3?)', cfg['control_db'])
            or not isinstance(cfg['operators'],list) or not cfg['operators']
            or any(not ACTOR.fullmatch(actor) for actor in cfg['operators'])):
        raise ValueError('invalid_config')
    return cfg


def docker(container, args, *, pipe=None):
    return subprocess.run([DOCKER,'exec',*(['-i'] if pipe is not None else []),container,*args],
                          input=pipe,capture_output=True,timeout=8,check=True).stdout


def command(cfg, data):
    if not isinstance(data,dict) or data.get('actor') not in cfg['operators']:
        return {'error':'forbidden'}
    op, run = data.get('op'), data.get('run_id')
    if (op not in ('open','close','status') or not isinstance(run,str)
            or not re.fullmatch(r'[a-f0-9-]{36}',run) or UUID(run).version!=4 or str(UUID(run))!=run
            or set(data) != ({'op','run_id','actor','account_id'} if op=='open' else {'op','run_id','actor'})
            or (op=='open' and not ACCOUNT.fullmatch(data['account_id']))):
        return {'error':'invalid_qa_request'}
    control, acceptance = cfg['control_container'], cfg['acceptance_container']
    base = ['python','-m','mirror_control.qa_seat','--db',cfg['control_db'],'--actor',data['actor']]

    def run_control(*args):
        return docker(control,[*base,*args])

    if op=='status':
        return {'result':json.loads(run_control('status',run))}
    if op=='close':
        run_control('close',run)
        return {'result':json.loads(run_control('status',run))}
    try:
        if docker(acceptance,['python','-m','chatshare_site.qa_bridge','--check']) != b'acceptance_subject_ready\n':
            return {'error':'qa_acceptance_unavailable'}
    except (OSError, subprocess.SubprocessError):
        return {'error':'qa_acceptance_unavailable'}
    try:
        ticket = run_control('open',run,data['account_id'],'current','--once','--ticket-stdout')
    except subprocess.CalledProcessError as exc:
        if exc.stderr in {b'qa_account_not_eligible\n', b'qa_run_active\n', b'qa_account_full\n',
                          b'qa_offer_already_issued\n', b'invalid or changed QA run\n'}:
            return {'error':'qa_borrow_rejected'}
        return {'error':'qa_result_unknown'}
    try:
        if not TOKEN.fullmatch(ticket):
            raise ValueError('invalid_ticket_output')
        if docker(acceptance,['python','-m','chatshare_site.qa_bridge'],pipe=ticket) != b'acceptance_offer_staged\n':
            raise ValueError('offer_unconfirmed')
    except (OSError, ValueError, subprocess.SubprocessError):
        # A disconnected/late acceptance pipe cannot leave a useful old offer.
        closed = run_control('close',run)
        return {'error':'qa_offer_failed_returned' if closed==b'released\n' else 'qa_result_unknown'}
    return {'result':{'run_id':run,'state':'offered'}}


async def serve(cfg, path):
    lock = asyncio.Lock()

    async def connection(reader,writer):
        try:
            async with asyncio.timeout(2):
                raw=await reader.readline()
            if not raw.endswith(b'\n') or len(raw)>1024:
                raise ValueError()
            async with asyncio.timeout(2):
                await lock.acquire()
            try:
                result=await asyncio.to_thread(command,cfg,json.loads(raw))
            finally:
                lock.release()
        except (OSError, ValueError, KeyError, AttributeError, TypeError, subprocess.SubprocessError):
            result={'error':'qa_result_unknown'}
        try:
            writer.write(json.dumps(result,separators=(',',':')).encode()+b'\n')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server=await asyncio.start_unix_server(connection,path,limit=1024)
    # The parent directory must be private and root-owned; only the deployed
    # commercial site UID/GID is granted access to the fixed-purpose socket.
    os.chown(path,0,10001)
    os.chmod(path,0o660)
    async with server:
        await server.serve_forever()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    if os.geteuid()!=0 or SOCKET.parent.stat().st_uid!=0 or SOCKET.parent.stat().st_mode&0o022:
        parser.error('root-owned runner directory required')
    os.umask(0o077)
    asyncio.run(serve(config_from(CONFIG),SOCKET))
