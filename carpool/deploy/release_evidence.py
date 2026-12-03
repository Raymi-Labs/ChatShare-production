"""Verify GitHub's actual full-suite jobs and sign an exact-SHA release receipt.

The local signing key is never uploaded to the server or committed. Production
only receives the public key, the signed receipt and signature. This gate does
not claim browser acceptance; keep that evidence in the release record.
"""
import argparse
import json
import re
import subprocess
from pathlib import Path

REPO='hotsu32/chat-mirror'
WORKFLOW='.github/workflows/public-benefit-tests.yml'


def validate(run,jobs,sha):
    if not re.fullmatch(r'[a-f0-9]{40}',sha):raise ValueError('invalid_sha')
    if (run.get('head_sha')!=sha or run.get('status')!='completed'
            or run.get('conclusion')!='success' or run.get('path')!=WORKFLOW
            or run.get('repository',{}).get('full_name')!=REPO):
        raise ValueError('missing_or_mismatched_passing_ci')
    by_name={job['name']:job for job in jobs}
    for name in ['test-carpool','test-mirror-mvp']:
        job=by_name.get(name,{})
        if job.get('conclusion')!='success':raise ValueError('required_suite_not_passed')
        for step_name in ['Full component suite','Retain JUnit evidence in logs']:
            step=next((s for s in job.get('steps',[]) if s['name']==step_name),{})
            if step.get('conclusion')!='success':raise ValueError('suite_step_not_passed')
    return {'version':1,'sha':sha,'repository':REPO,'workflow':WORKFLOW,
            'run_id':run['id'],'run_attempt':run['run_attempt'],
            'url':run['html_url'],'suites':['carpool','mirror-mvp'],'result':'passed'}


def create(run_id,sha,key,dest):
    if not str(run_id).isdigit():raise ValueError('invalid_run_id')
    def api(path):return json.loads(subprocess.check_output(['gh','api',f'repos/{REPO}/'+path]))
    run=api(f'actions/runs/{run_id}')
    jobs=api(f'actions/runs/{run_id}/attempts/{run["run_attempt"]}/jobs?per_page=100')['jobs']
    receipt=validate(run,jobs,sha)
    dest=Path(dest);dest.mkdir(mode=0o700,parents=True,exist_ok=False)
    payload=dest/'tests.json';payload.write_text(json.dumps(receipt,sort_keys=True))
    subprocess.run(['openssl','dgst','-sha256','-sign',str(key),'-out',str(dest/'tests.sig'),str(payload)],check=True,capture_output=True)
    return receipt


def verify(directory,sha,public_key):
    directory=Path(directory)
    result=subprocess.run(['openssl','dgst','-sha256','-verify',str(public_key),'-signature',str(directory/'tests.sig'),str(directory/'tests.json')],capture_output=True)
    if result.returncode:raise ValueError('invalid_test_receipt_signature')
    receipt=json.loads((directory/'tests.json').read_text())
    if receipt.get('sha')!=sha or receipt.get('result')!='passed' or receipt.get('workflow')!=WORKFLOW or receipt.get('suites')!=['carpool','mirror-mvp']:
        raise ValueError('test_receipt_mismatch')
    return receipt


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--run-id',required=True);p.add_argument('--sha',required=True)
    p.add_argument('--signing-key',required=True);p.add_argument('--destination',required=True)
    a=p.parse_args();print(json.dumps(create(a.run_id,a.sha,a.signing_key,a.destination)))
