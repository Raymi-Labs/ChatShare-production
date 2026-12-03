#!/usr/bin/env python3
"""Start an isolated fixture, run its real browser script, stop owned processes."""
import argparse
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[3]
CASES={
 'import':('tests/pool_import_browser_server.py','tests/pool_import_browser.cjs',8798),
 'announcements':('tests/announcement_badge_server.py','tests/announcement_badge_browser.cjs',8897),
 'benefits':('scripts/e2e/benefits_server.py','scripts/e2e/benefits.cjs',8877),
 'history':('tests/history_continuity_server.py','tests/history_continuity_browser.cjs',8856),
 'referrals':('tests/referral_browser_server.py','scripts/e2e/referrals.cjs',8896),
 'pool':('tests/pool_workspace_server.py','tests/pool_workspace_browser.cjs',8799),
 'proxy':('tests/proxy_workspace_server.py','tests/proxy_workspace_browser.cjs',8846),
}

def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('scenario',choices=CASES);p.add_argument('--source-root',type=Path,default=ROOT);p.add_argument('--output',type=Path,required=True);a=p.parse_args()
 out=a.output.resolve();out.mkdir(parents=True,exist_ok=True,mode=0o700)
 server,script,port=CASES[a.scenario]
 with socket.socket() as s:
  if s.connect_ex(('127.0.0.1',port))==0:raise SystemExit('Fixture port already used; will not stop an unknown service: '+str(port))
 env={**os.environ,'PYTHON_DOTENV_DISABLED':'1','CHATSHARE_E2E_SOURCE':str(a.source_root.resolve()),'CHATSHARE_E2E_SITE':'http://127.0.0.1:'+str(port),'CHATSHARE_E2E_OUTPUT':str(out),'POOL_TEST_WORK':str(out),'POOL_TEST_OUTPUT':str(out),'PROXY_TEST_OUTPUT':str(out),'NODE_OPTIONS':'--require='+str(Path(__file__).with_name('teardown.cjs'))}
 with (out/'server.log').open('w') as log:
  proc=subprocess.Popen([str(ROOT/'.venv/bin/python'),server],cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT)
  browser=None
  try:
   end=time.monotonic()+40
   while time.monotonic()<end:
    if proc.poll() is not None:raise RuntimeError('Fixture exited before listening; inspect '+str(out/'server.log'))
    with socket.socket() as s:
     if s.connect_ex(('127.0.0.1',port))==0:break
    time.sleep(.2)
   else:raise RuntimeError('Fixture readiness timeout')
   browser=subprocess.Popen(['node',script],cwd=ROOT,env=env)
   try:return browser.wait(timeout=900)
   except subprocess.TimeoutExpired:raise RuntimeError('Fixture browser deadline exceeded')
  finally:
   if browser and browser.poll() is None:
    browser.terminate()
    try:browser.wait(timeout=15)
    except subprocess.TimeoutExpired:browser.kill();browser.wait()
   proc.terminate()
   try:proc.wait(timeout=10)
   except subprocess.TimeoutExpired:proc.kill();proc.wait()
if __name__=='__main__':sys.exit(main())
