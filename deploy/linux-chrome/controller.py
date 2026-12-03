"""Private, fixed-action host controller. No arbitrary commands or caller paths."""
import asyncio
import fcntl
import hmac
import json
import os
import pwd
import re
import secrets
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Request


def atomic(path,data,uid=None,gid=None):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(path.suffix+'.next');tmp.write_text(json.dumps(data));tmp.chmod(0o600)
    if uid is not None:os.chown(tmp,uid,gid)
    tmp.replace(path)


class Controller:
    def __init__(self,cfg):
        self.cfg=cfg;self.root=Path(cfg['state_dir']);self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.lock=open(self.root/'lock','a');fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        self.registry=self.root/'registry.json';self.entries=json.loads(self.registry.read_text()) if self.registry.exists() else {}

    def run(self,*args):
        subprocess.run(args,check=True,timeout=55,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

    def checkpoint(self, sid):
        paths = [Path('/etc/chatshare-linux-chrome')/(sid+'.json'),
                 Path('/etc/systemd/system')/('chatshare-linux-chrome@'+sid+'.service.d')/'public-fleet.conf']
        return {'entry': json.loads(json.dumps(self.entries.get(sid))),
                'files': {str(p): p.read_text() if p.exists() else None for p in paths}}

    def restore(self, sid, saved):
        # Never restart a potentially unverified configuration automatically.
        self.run('systemctl', 'stop', 'chatshare-linux-chrome@'+sid+'.service')
        for name, content in saved['files'].items():
            path = Path(name)
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
                path.chmod(0o600)
        if saved['entry'] is not None:
            self.entries[sid] = saved['entry']
        elif sid in self.entries:
            # Keep allocated IDs for safe retries, but clear uncommitted config.
            old_config = saved['files'].get(str(Path('/etc/chatshare-linux-chrome')/(sid+'.json')))
            if old_config is not None:
                self.entries[sid]['config'] = json.loads(old_config)
            else:
                self.entries[sid]['config']['slots'] = {}
        atomic(self.registry, self.entries)
        self.run('systemctl', 'daemon-reload')

    def execute(self, data):
        sid = data.get('slot_id', '')
        if not re.fullmatch(r'(?:pb-slot-[a-f0-9]{16}|vm-plus-pool-[1-4]|vm-pro-dual)', sid):
            raise ValueError('slot_invalid')
        if data.get('action') != 'ensure':
            return self._execute(data)
        saved = self.checkpoint(sid)
        try:
            result = self._execute(data)
            if not result.get('ready'):
                raise ValueError('runtime_not_ready')
            return result
        except Exception:
            self.restore(sid, saved)
            raise

    def _execute(self,data):
        sid=data.get('slot_id','');action=data.get('action')
        if not re.fullmatch(r'(?:pb-slot-[a-f0-9]{16}|vm-plus-pool-[1-4]|vm-pro-dual)',sid):raise ValueError('slot_invalid')
        if action not in ('ensure','pause','delete','inspect'):raise ValueError('action_invalid')
        existing=sid in self.cfg.get('existing_slots',[])
        if not existing and not sid.startswith('pb-slot-'):raise ValueError('slot_forbidden')
        config_path=Path('/etc/chatshare-linux-chrome')/(sid+'.json')
        unit='chatshare-linux-chrome@'+sid+'.service'
        entry=self.entries.get(sid)
        if not entry:
            if existing:
                runtime=json.loads(config_path.read_text())
                entry={'config':runtime,'owned':False,'deleted':False}
            else:
                if action!='ensure':raise ValueError('slot_missing')
                # Bounded allocation, checked before any persistent side effects.
                memory=dict((x.split(':')[0],int(x.split()[1])) for x in Path('/proc/meminfo').read_text().splitlines())
                if memory['MemAvailable']<1024*1024 or shutil.disk_usage('/var/lib/chatshare-linux-chrome').free<2*1024**3:raise ValueError('resources_low')
                used={e['config']['port'] for e in self.entries.values() if not e.get('deleted')}
                import socket
                index=None
                for candidate in range(64):
                    if 20000+candidate*10 in used or Path('/tmp/.X11-unix/X'+str(200+candidate)).exists():
                        continue
                    try:
                        for port in range(20000+candidate*10,20000+candidate*10+5):
                            with socket.socket() as sock:sock.bind(('127.0.0.1',port))
                    except OSError:
                        continue
                    index=candidate
                    break
                if index is None:raise ValueError('resources_full')
                runtime=dict(self.cfg['template'])
                runtime.update(api_key=secrets.token_urlsafe(40),port=20000+index*10,cdp_port=20001+index*10,
                    vnc_port=20002+index*10,websockify_port=20003+index*10,bridge_port=20004+index*10,
                    display=200+index,profiles_dir='/var/lib/chatshare-linux-chrome/'+sid+'/profiles')
                entry={'config':runtime,'owned':True,'deleted':False}
            self.entries[sid]=entry;atomic(self.registry,self.entries)
        if entry.get('deleted'):
            if action!='delete':raise ValueError('slot_deleted')
            # A worker retry must finish publication after a lost response or crash.
            self.remove_route(sid)
            return {'deleted':True}
        runtime=entry['config']
        if action=='delete':
            # Business preconditions are fenced by worker; only exact managed roots.
            self.run('systemctl','stop',unit)
            root=Path('/var/lib/chatshare-linux-chrome')/sid
            if root.is_symlink():raise ValueError('path_invalid')
            if root.exists():shutil.rmtree(root)
            config_path.unlink(missing_ok=True)
            override=Path('/etc/systemd/system')/(unit+'.d')/'public-fleet.conf';override.unlink(missing_ok=True)
            self.run('systemctl','daemon-reload')
            entry['deleted']=True;atomic(self.registry,self.entries);self.remove_route(sid)
            return {'deleted':True}
        if action=='pause':
            self.run('systemctl','stop',unit)
            return {'paused':True}
        if action=='ensure':
            timezone=data.get('timezone','');ZoneInfo(timezone)
            proxy_id=data.get('proxy_id','public-'+sid)
            if not re.fullmatch(r'[A-Za-z0-9_.-]{0,100}',proxy_id):raise ValueError('proxy_invalid')
            # Original operator-installed loopback upstream is retained only for
            # unchanged legacy relay; managed browser requests use supplied proxy.
            prior_slot=runtime.get('slots',{}).get(sid,{})
            slot={'timezone':timezone,'proxy_id':proxy_id,'allow_public_noauth':True}
            if existing and prior_slot.get('upstream') and data.get('preserve_upstream') is True:
                slot['upstream']=prior_slot['upstream'];slot['proxy_id']=''
            trusted=data.get('trusted_proxy_url','')
            if trusted:
                p=urlsplit(trusted)
                if not p.username and p.hostname in self.cfg.get('trusted_relay_hosts',[]) and p.port in self.cfg.get('trusted_relay_ports',[]):
                    slot['proxy_id']=''
                    slot['upstream']={'host':'127.0.0.1','port':self.cfg.get('relay_port_map',{}).get(str(p.port),p.port),'allow_loopback_noauth':True}
            runtime['slots']={sid:slot}
            user=pwd.getpwnam('chatshare-chrome')
            root=Path(runtime['profiles_dir']);root.mkdir(parents=True,exist_ok=True,mode=0o700)
            os.chown(root,user.pw_uid,user.pw_gid);root.chmod(0o700);os.chown(root.parent,user.pw_uid,user.pw_gid)
            if root.is_symlink() or root.parent.is_symlink() or config_path.is_symlink():raise ValueError('path_invalid')
            current=json.loads(config_path.read_text()) if config_path.exists() else None
            atomic(config_path,runtime,user.pw_uid,user.pw_gid)
            override=Path('/etc/systemd/system')/(unit+'.d')/'public-fleet.conf';override.parent.mkdir(parents=True,exist_ok=True)
            text='[Service]\nStandardError=journal\nWorkingDirectory='+self.cfg['runtime_dir']+'\nExecStart=\nExecStart='+self.cfg['python']+' service.py --config '+str(config_path)+' --apply --safe-diagnostics\n'
            changed=not override.exists() or override.read_text()!=text or current!=runtime
            override.write_text(text)
            atomic(self.registry,self.entries);self.relay_ports();self.run('systemctl','daemon-reload')
            active=subprocess.run(['systemctl','is-active','--quiet',unit]).returncode==0
            if changed or not active:self.run('systemctl','restart',unit)
        ready=False
        for _ in range(20):
            try:
                r=httpx.get('http://127.0.0.1:'+str(runtime['port'])+'/health',headers={'Authorization':'Bearer '+runtime['api_key']},timeout=2,trust_env=False)
                ready=r.status_code==200 and r.json().get('ready') is True
                if ready:break
            except (httpx.HTTPError,ValueError):pass
            time.sleep(.5)
        slot=runtime['slots'][sid]
        route={'base_url':'http://'+self.cfg['bridge_host']+':'+str(runtime['port']),
            'bridge_host':self.cfg['bridge_host'],'api_key':runtime['api_key'],'timezone':slot['timezone']}
        if ready:
            routes_path=Path(self.cfg['routes_file'])
            routes=json.loads(routes_path.read_text())
            routes.setdefault('slots',{})[sid]=route
            atomic(routes_path,routes)
        return {'ready':ready}


    def remove_route(self, sid):
        self.relay_ports()
        routes_path=Path(self.cfg['routes_file'])
        routes=json.loads(routes_path.read_text())
        routes.get('slots',{}).pop(sid,None)
        atomic(routes_path,routes)

    def relay_ports(self):
        ports=set(self.cfg.get('base_ports',[8787,8793,8794,8795,8796,8797]))
        ports.update(e['config']['port'] for e in self.entries.values() if not e.get('deleted'))
        atomic(self.cfg['ports_file'],sorted(ports))


def build(cfg):
    controller=Controller(cfg);lock=asyncio.Lock();app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
    @app.post('/slots')
    async def slots(request:Request):
        if not hmac.compare_digest(request.headers.get('authorization',''),'Bearer '+cfg['api_key']):raise HTTPException(401)
        raw=bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw)>8192:raise HTTPException(413)
        try:
            data=json.loads(raw)
            if not isinstance(data,dict):raise ValueError()
            async with lock:return await asyncio.to_thread(controller.execute,data)
        except Exception:raise HTTPException(409,'slot_operation_failed') from None
    return app

if __name__=='__main__':
    import argparse

    import uvicorn
    p=argparse.ArgumentParser();p.add_argument('--config',required=True);a=p.parse_args()
    cfg=json.loads(Path(a.config).read_text());uvicorn.run(build(cfg),host=cfg['bridge_host'],port=cfg.get('port',8898),access_log=False,log_level='critical')
