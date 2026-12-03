"""Run checked mutation catalogues in an isolated worktree, never in the caller tree.

Artifacts are retained under work/mutations-* for diagnosis. No cleanup deletes
files. MUTATION_PYTHON may select an existing project virtualenv in mutate.sh.
"""
from __future__ import annotations

import argparse
import ast
import io
import os
import signal
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path


def cases(script: Path):
    body=script.read_text().split("<<'MUTATIONS'\n",1)[1].split('\nMUTATIONS',1)[0]
    return [line.split('|',2) for line in body.splitlines() if line and '|' in line]


def changed(source: str, code: str) -> str:
    scope={'s':source}
    exec(code,{},scope)
    result=scope['s']
    if result==source:raise ValueError('mutation did not match')
    return result


def run_tests(where: Path, log: Path, command=None) -> int:
    env=dict(os.environ,PYTHON_DOTENV_DISABLED='1',PYTHONDONTWRITEBYTECODE='1',PYTHONPATH=os.pathsep.join((str(where), str(Path(__file__).resolve().parent))))
    junit = log.with_suffix('.xml')
    infra = log.with_suffix('.infra.jsonl')
    infra.write_text('')
    env['MUTATION_INFRA_REPORT'] = str(infra)
    native = command is None
    command=command or [sys.executable,'-B','-m','pytest','-q','-p','no:cacheprovider','-p','mutation_infra','-x', '--junitxml='+str(junit), *os.environ.get('MUTATION_TESTS','').split()]
    with log.open('w') as output:
        process=subprocess.Popen(command,cwd=where,env=env,stdout=output,stderr=subprocess.STDOUT,start_new_session=True)
        try:
            result = process.wait(timeout=300)
            if native and infra.stat().st_size:
                return 2
            if native and result == 1:
                try:
                    report = ET.parse(junit)
                    if report.findall('.//error') or not report.findall('.//failure'):
                        return 2
                except (OSError, ET.ParseError):
                    return 2
            return result
        except subprocess.TimeoutExpired:
            os.killpg(process.pid,signal.SIGTERM)
            try: process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid,signal.SIGKILL)
                process.wait()
            return 2
        except BaseException:
            os.killpg(process.pid,signal.SIGTERM)
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid,signal.SIGKILL)
                process.wait()
            raise


def check(script: Path, preflight=False, labels=(), snapshot=False) -> int:
    script=script.resolve()
    project=script.parent
    root=Path(subprocess.check_output(['git','rev-parse','--show-toplevel'],cwd=project,text=True).strip())
    rows=cases(script)
    stale=[]
    for label,path,code in rows:
        try:
            mutant = changed((project/path).read_text(),code)
            if path.endswith('.py'):
                ast.parse(mutant)
        except (OSError,ValueError,SyntaxError):stale.append(label.split(' ',1)[0])
    if stale:
        print('invalid mutations: '+', '.join(stale))
        return 2
    if preflight:
        print(f'{len(rows)} mutations valid; zero stale entries')
        return 0
    if labels:
        rows = [r for r in rows if r[0].split()[0] in labels]
        if len(rows) != len(set(labels)):
            raise ValueError('unknown mutation labels')
    if subprocess.check_output(['git','status','--porcelain'],cwd=root,text=True).strip():
        print('Commit or isolate current changes before mutation testing.')
        return 2
    artifacts=root/'work';artifacts.mkdir(exist_ok=True)
    destination=Path(tempfile.mkdtemp(prefix='mutations-',dir=artifacts))
    worktree=destination/'tree'
    if snapshot:
        worktree.mkdir()
        archive = subprocess.check_output(['git','archive','--format=tar','HEAD'],cwd=root)
        with tarfile.open(fileobj=io.BytesIO(archive)) as source:
            source.extractall(worktree,filter='data')
    else:
        subprocess.run(['git','worktree','add','--detach',str(worktree),'HEAD'],cwd=root,check=True,capture_output=True)
    target=worktree/project.relative_to(root)
    if run_tests(target,destination/'baseline.log')!=0:
        print('baseline failed; no mutations ran')
        return 2
    killed = 0
    for index,(label,path,code) in enumerate(rows):
        file=target/path
        original=file.read_text()
        try:
            file.write_text(changed(original,code))
            result=run_tests(target,destination/f'mutant-{index}.log')
        finally:
            file.write_text(original)
        if result!=1:
            print(label.split(' ',1)[0]+(': survived' if result==0 else ': test infrastructure failed'))
            print(f'killed={killed} infra={int(result != 0)} survived={int(result == 0)}')
            return 1 if result == 0 else 2
        killed += 1
    print(f'{len(rows)} mutations caught; artifacts: {destination}')
    return 0


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('script',type=Path)
    parser.add_argument('--preflight',action='store_true')
    parser.add_argument('--labels',default='')
    parser.add_argument('--snapshot',action='store_true',help='isolate git archive HEAD without writing common Git metadata')
    args=parser.parse_args()
    try:raise SystemExit(check(args.script,args.preflight,tuple(filter(None,args.labels.split(','))),args.snapshot))
    except KeyboardInterrupt:raise SystemExit(130)
