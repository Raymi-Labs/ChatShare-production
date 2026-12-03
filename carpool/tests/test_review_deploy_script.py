import re
import subprocess
from pathlib import Path

import pytest

SCRIPT=Path(__file__).parents[2]/'deploy/remote-deploy.sh'

@pytest.mark.parametrize('exitcode,status,ok',[(0,'200',True),(0,'303',True),(0,'500',False),(7,'000',False),(28,'000',False)])
def test_health_probe_checks_curl_status_and_http(exitcode,status,ok):
    code=re.search(r'check_http\(\) \{.*?\n\}',SCRIPT.read_text(),re.S).group()
    harness=f'curl() {{ printf %s {status}; return {exitcode}; }}\nerr() {{ :; }}\nok() {{ :; }}\nHEALTH_URL=http://synthetic\n'+code+'\ncheck_http\n'
    assert (subprocess.run(['bash','-c',harness],capture_output=True).returncode==0)==ok


def test_rollback_failure_is_never_labelled_success():
    body=SCRIPT.read_text()
    assert 'rollback_to "$prev_tag" || true' not in body
    assert body.count('record "rollback-failed"')>=3
    assert subprocess.run(['bash','-n',str(SCRIPT)],capture_output=True).returncode==0


@pytest.mark.parametrize('failure',['inspect','tag','compose','health','http','running','none'])
def test_rollback_condition_requires_the_requested_image(failure):
    code=re.search(r'rollback_to\(\) \{.*?\n\}',SCRIPT.read_text(),re.S).group()
    harness='''set -euo pipefail
IMAGE=app:local
IMAGE_NAME=app
require_compose() { :; }
log() { :; }; ok() { :; }; warn() { :; }; err() { :; }
utc() { echo fixture; }
image_id() { echo sha256:new; }
image_stamp() { echo fixture; }
list_rollback_tags() { :; }
running_image_id() { if [ "$FAIL" = running ]; then echo sha256:new; else echo sha256:old; fi; }
compose_up() { [ "$FAIL" != compose ]; }
wait_healthy() { [ "$FAIL" != health ]; }
check_http() { [ "$FAIL" != http ]; }
record() { echo "record=$1"; }
docker() {
 if [ "$1" = image ]; then [ "$FAIL" != inspect ] || return 1; echo sha256:old; fi
 if [ "$1" = tag ] && [ "$2" = sha256:old ]; then [ "$FAIL" != tag ] || return 1; fi
 return 0
}
'''+ 'FAIL='+failure+'\n'+code+'\nif rollback_to app:old; then echo SUCCESS; else exit 1; fi\n'
    result=subprocess.run(['bash','-c',harness],capture_output=True,text=True,timeout=5)
    assert (result.returncode==0)==(failure=='none')
    assert ('record=rolled-back' in result.stdout)==(failure=='none')
    assert ('SUCCESS' in result.stdout)==(failure=='none')
