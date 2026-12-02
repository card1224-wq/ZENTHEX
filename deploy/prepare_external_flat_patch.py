"""Print a single approved SSM maintenance command; no AWS calls or credentials.

Executed by the account owner in CloudShell, using the owner's existing rights.
Does not add a daemon, IAM policy, arbitrary GitHub command or trading action.
"""
import json

REVISION = '4431529524f9f3f7dab6078521c9bbf9fe033043'
INSTALLER_SHA256 = 'b6b01085bd2806e7f1dbc23c7470ee315886058b02bdffbb9f78f7973ea5b9b2'
SCRIPT = r'''/usr/bin/python3 - <<'ZENTHEX_PATCH'
import hashlib, json, os, subprocess, tempfile, time, urllib.request
from pathlib import Path
revision = '4431529524f9f3f7dab6078521c9bbf9fe033043'
baseline = '94d3bed04df2aa212634a4fb958031d552e0bd7c'
repository = '/home/ubuntu/zenthex-deploy-20261121'
def get(route):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open('http://127.0.0.1:8000'+route, timeout=10) as response:
        return json.loads(response.read(65536))
def git(*args):
    result = subprocess.run(['runuser','-u','ubuntu','--','env','-i',
        'PATH=/usr/bin:/bin','HOME=/home/ubuntu','GIT_TERMINAL_PROMPT=0',
        'git','--no-pager','-C',repository,*args],capture_output=True,timeout=60)
    if result.returncode:
        raise RuntimeError('Pinned repository operation failed')
    return result.stdout
health = get('/api/health')
if health.get('release') == revision:
    print('PATCH_ALREADY_INSTALLED: no changes')
    raise SystemExit(0)
if health.get('release') != baseline:
    raise SystemExit('PATCH_BLOCKED: unexpected release')
modules = get('/api/modules/status')
d, t = modules.get('deployment',{}), modules.get('trading',{})
if (d.get('engineState') not in {'STOPPED','ERROR'}
    or any(d.get(k) is not False for k in ['engineTaskActive','hasPosition','studioBusy'])
    or t.get('recoveryRequired') is not True):
    raise SystemExit('PATCH_BLOCKED: stopped recovery state required')
origin = git('config','--get','remote.origin.url').decode().strip()
if origin not in {'https://github.com/card1224-wq/ZENTHEX', 'https://github.com/card1224-wq/ZENTHEX.git'}:
    raise SystemExit('PATCH_BLOCKED: repository origin mismatch')
git('-c','core.hooksPath=/dev/null','fetch','--no-tags','origin',revision)
installer = git('show',revision+':deploy/install_external_flat_recovery.py')
if hashlib.sha256(installer).hexdigest() != 'b6b01085bd2806e7f1dbc23c7470ee315886058b02bdffbb9f78f7973ea5b9b2':
    raise SystemExit('PATCH_BLOCKED: installer hash mismatch')
with tempfile.TemporaryDirectory(prefix='zenthex-approved-patch-') as temporary:
    path = Path(temporary)/'install.py'
    path.write_bytes(installer); os.chmod(path,0o600)
    result = subprocess.run(['/usr/bin/python3',str(path),'--repository',repository,
        '--revision',revision],capture_output=True,timeout=150)
    if result.returncode:
        raise SystemExit('PATCH_FAILED: no orders submitted; inspect maintenance result')
health = get('/api/health'); modules = get('/api/modules/status')
d, t = modules.get('deployment',{}), modules.get('trading',{})
if (health.get('release') != revision or d.get('engineState') != 'STOPPED'
    or any(d.get(k) is not False for k in ['engineTaskActive','hasPosition','studioBusy'])
    or t.get('recoveryRequired') is not True):
    raise SystemExit('PATCH_VERIFICATION_FAILED')
print('PATCH_INSTALLED: engine STOPPED; guard PRESERVED; orders NONE')
ZENTHEX_PATCH'''


def parameters():
    return {'commands':[SCRIPT], 'executionTimeout':['240']}


if __name__ == '__main__':
    print(json.dumps(parameters()))
