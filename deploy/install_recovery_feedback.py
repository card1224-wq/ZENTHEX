#!/usr/bin/env python3
"""Explicit, narrow repair for 4431529's stopped buy_pending state. No orders/keys/auth calls.

Automatic deployments remain blocked by the guard. This operator-run repair preserves it.
Read code from the pinned commit as ubuntu; never build or execute repository hooks as root.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request

BASE = '4431529524f9f3f7dab6078521c9bbf9fe033043'
PARENT = 'c18064d1b70918f5b710bcf0ce10022475611140'
FILES = ['trading/recovery.py', 'static/recovery.html', 'static/recovery.js',
         'tests/test_external_flat.py', 'tests/test_external_flat_install.py',
         'tests/test_recovery_feedback.py', 'tests/recovery_feedback_check.cjs',
         'deploy/install_recovery_feedback.py', 'RECOVERY_FEEDBACK_REVIEW_20261202.md']
BASELINE_FILES = ['trading/recovery.py','static/recovery.html','static/recovery.js','tests/test_external_flat.py']
APP = Path('/opt/zenthex/app')
BACKUPS = Path('/var/backups/zenthex-security')


def config():
    return {k.strip():v.strip().strip('\"\'') for line in Path('/etc/zenthex/zenthex.env').read_text().splitlines()
            if line.strip() and not line.lstrip().startswith('#') and '=' in line
            for k,v in [line.split('=',1)]}


def get(route):
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open('http://127.0.0.1:8000'+route, timeout=10) as response:
        return json.load(response)


def idle():
    m=get('/api/modules/status'); d=m.get('deployment',{});t=m.get('trading',{})
    if (d.get('engineState') not in {'ERROR','STOPPED'}
        or any(d.get(k) is not False for k in ['engineTaskActive','hasPosition','studioBusy'])
        or t.get('recoveryRequired') is not True):
        raise RuntimeError('복구 대기·완전 정지 상태가 아닙니다. 변경하지 않습니다.')
    return t.get('liveEnabled')


def main(repository,revision):
    if os.geteuid()!=0: raise RuntimeError('sudo로 실행하세요.')
    if not re.fullmatch('[0-9a-f]{40}',revision): raise ValueError('커밋 ID 오류')
    def git(*args):
        return subprocess.run(['runuser','-u','ubuntu','--','env','-i','PATH=/usr/bin:/bin','HOME=/home/ubuntu',
                               'git','--no-pager','-C',repository,*args],check=True,stdout=subprocess.PIPE,timeout=30).stdout
    if git('rev-parse',revision+'^').decode().strip()!=PARENT:
        raise RuntimeError('전용 복구 수정본의 기준 커밋이 다릅니다.')
    changed=git('diff-tree','--no-commit-id','--name-only','-r',revision).decode().splitlines()
    if set(changed)!=set(FILES):raise RuntimeError('예상하지 않은 변경 파일입니다.')
    contents={name:git('show',revision+':'+name) for name in FILES}
    release=APP/'RELEASE'
    if release.read_text().strip()!=BASE or get('/api/health').get('release')!=BASE:
        raise RuntimeError('현재 실행 버전이 전용 복구 대상과 다릅니다.')
    env=config(); live=idle()
    guard_dir=Path(env.get('ZENTHEX_TRADING_STATE_DIR','runtime-state'))
    if not guard_dir.is_absolute():guard_dir=APP/guard_dir
    guard=guard_dir/'live-position.json'
    if guard.is_symlink():raise RuntimeError('복구 기록 링크를 지원하지 않습니다.')
    raw=guard.read_bytes(); data=json.loads(raw)
    if (data.get('event')!='buy_pending' or not data.get('order_uuid')
        or data.get('ticker')!='KRW-TRUMP' or data.get('prior_quantity')!=0
        or not isinstance(data.get('owner_user_id'),int)):
        raise RuntimeError('확인한 TRUMP 첫 매수 대기 기록과 다릅니다.')
    app=APP.resolve(); gid=pwd.getpwnam('zenthex').pw_gid
    for name in FILES:
        target=app/name
        if any(p.is_symlink() for p in [target,*target.parents] if p!=app and app in [p,*p.parents]):
            raise RuntimeError('수정 대상에 링크가 있습니다.')
    baseline_files=set(BASELINE_FILES)
    for name in FILES:
        target=app/name
        if name in baseline_files:
            if not target.is_file() or target.read_bytes()!=git('show',BASE+':'+name):
                raise RuntimeError('실행 파일에 별도 수정이 있어 덮어쓰지 않습니다: '+name)
        elif target.exists():
            raise RuntimeError('새 파일 경로에 기존 파일이 있습니다: '+name)
    backup=BACKUPS/('recovery-hotfix-'+str(time.time_ns()))
    backup.mkdir(parents=True,mode=0o700)
    (backup/'live-position.json').write_bytes(raw);os.chmod(backup/'live-position.json',0o600)
    original={name:(app/name).read_bytes() if (app/name).exists() else None for name in [*FILES,'RELEASE']}
    for name,blob in original.items():
        if blob is not None:
            dst=backup/name;dst.parent.mkdir(parents=True,exist_ok=True,mode=0o700);dst.write_bytes(blob);os.chmod(dst,0o600)
    def write(name,blob):
        target=app/name
        fd,tmp=tempfile.mkstemp(dir=target.parent,prefix='.recovery-')
        try:
            with os.fdopen(fd,'wb') as out:out.write(blob);out.flush();os.fsync(out.fileno())
            os.chown(tmp,0,gid);os.chmod(tmp,0o640);os.replace(tmp,target)
        finally:Path(tmp).unlink(missing_ok=True)
    idle()
    if guard.read_bytes()!=raw:raise RuntimeError('복구 기록 변경: 중단')
    subprocess.run(['systemctl','stop','zenthex'],check=True,timeout=30)
    try:
        if guard.read_bytes()!=raw:raise RuntimeError('정지 중 복구 기록 변경: 중단')
        for name,blob in contents.items():write(name,blob)
        write('RELEASE',(revision+'\n').encode())
        subprocess.run(['systemctl','start','zenthex'],check=True,timeout=30)
        for _ in range(30):
            try:
                if get('/api/health').get('release')==revision:
                    m=get('/api/modules/status');d=m['deployment'];t=m['trading']
                    if (d['engineState']=='STOPPED' and d['engineTaskActive'] is False
                        and d['hasPosition'] is False and t['recoveryRequired'] is True
                        and t['liveEnabled'] is live and guard.read_bytes()==raw):
                        print('RECOVERY_PATCH: INSTALLED')
                        print('ENGINE: STOPPED / GUARD: PRESERVED / ORDERS: NONE')
                        print('복구 화면의 외부 정리 대조가 필요합니다. 새 매매는 시작하지 않았습니다.')
                        return
            except (OSError,ValueError,KeyError):pass
            time.sleep(1)
        raise RuntimeError('수정 후 상태 확인 실패')
    except BaseException:
        subprocess.run(['systemctl','stop','zenthex'],check=False,timeout=30)
        for name,blob in original.items():
            if blob is None:(app/name).unlink(missing_ok=True)
            else:write(name,blob)
        subprocess.run(['systemctl','start','zenthex'],check=False,timeout=30)
        raise

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--repository',required=True);p.add_argument('--revision',required=True);args=p.parse_args()
    try:
        with open('/run/zenthex-deploy.lock','a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            main(args.repository,args.revision)
    except BlockingIOError:raise SystemExit('다른 배포 작업 중입니다. 나중에 다시 실행하세요.')
    except Exception as error:raise SystemExit('중단: '+str(error))
