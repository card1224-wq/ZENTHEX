"""Render a review-only AWS template. Does not create AWS resources or execute commands.

Unlike a public-repository root poller, AWS IAM authenticates every request and
allows only one immutable command document on one pre-registered managed node.
"""
import json

DOCUMENT='ZenthexRestrictedOperations'
SCRIPT=r'''/usr/bin/python3 - '{{ Action }}' '{{ RequestId }}' <<'ZENTHEX_PY'
import json, os, re, subprocess, sys, time, urllib.request
from pathlib import Path
action, nonce=sys.argv[1:]
if action not in {'status','deploy'} or not re.fullmatch('[0-9a-f]{32}',nonce):
    raise SystemExit('invalid operation')
report={'requestId':nonce,'action':action,'status':'blocked','updatedAt':int(time.time())}
try:
    def get(route):
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open('http://127.0.0.1:8000'+route,timeout=10) as response:
            return json.loads(response.read(65536))
    health=get('/api/health');modules=get('/api/modules/status')
    d=modules.get('deployment',{});t=modules.get('trading',{})
    report['release']=health.get('release') if re.fullmatch('[0-9a-f]{40}',str(health.get('release',''))) else 'unknown'
    state=d.get('engineState')
    report['engineState']=state if state in ['STOPPED','ERROR','IDLE','SCANNING','BUYING','HOLDING','SELLING'] else 'unknown'
    report['status']='completed'
    if action=='deploy':
        if (d.get('engineState')!='STOPPED'
            or any(d.get(k) is not False for k in ['engineTaskActive','hasPosition','studioBusy'])
            or t.get('liveEnabled') is not False or t.get('recoveryRequired') is not False):
            report['status']='blocked'
            report['reason']='engine_or_live_permission_blocks_deployment'
        else:
            # Existing root-owned updater applies its full idle check again.
            subprocess.run(['/usr/bin/systemctl','start','--no-block','zenthex-auto-update.service'],
                           check=True,timeout=15,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            report['status']='queued'
except Exception:
    report['status']='blocked';report['reason']='state_or_service_check_failed'
# Publish only a nonce and sanitized operational metadata, never logs or financial records.
path=Path('/opt/zenthex/app/static/ops-result.json')
if path.is_symlink():raise SystemExit('unexpected output link')
tmp=path.with_name('.ops-result-'+nonce+'.tmp')
fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o644)
try:
    with os.fdopen(fd,'w') as out:json.dump(report,out);out.flush();os.fsync(out.fileno())
    os.chmod(tmp,0o644);os.replace(tmp,path)
finally:tmp.unlink(missing_ok=True)
ZENTHEX_PY'''


def template():
    """All placeholders are CloudFormation parameters, not credentials."""
    return {
      'AWSTemplateFormatVersion':'2010-09-09',
      'Description':'REVIEW ONLY: single-node fixed status/deploy commands; no public root polling agent.',
      'Parameters':{
        'ManagedNodeId':{'Type':'String','AllowedPattern':'^mi-[0-9a-f]{17}$','Description':'Only the registered zenthex managed node'},
        'GitHubOidcProviderArn':{'Type':'String','AllowedPattern':'^arn:aws:iam::[0-9]{12}:oidc-provider/token.actions.githubusercontent.com$'},
      },
      'Resources':{
        'RestrictedDocument':{'Type':'AWS::SSM::Document','Properties':{
          'Name':DOCUMENT,'DocumentType':'Command','DocumentFormat':'JSON',
          'Content':{'schemaVersion':'2.2','description':'Fixed operations; no arbitrary command/source parameter.',
            'parameters':{'Action':{'type':'String','allowedValues':['status','deploy']},
                          'RequestId':{'type':'String','allowedPattern':'^[0-9a-f]{32}$'}},
            'mainSteps':[{'action':'aws:runShellScript','name':'restrictedOperations',
                          'inputs':{'timeoutSeconds':'60','runCommand':[SCRIPT]}}]}}},
        'GitHubOperationsRole':{'Type':'AWS::IAM::Role','Properties':{
          'MaxSessionDuration':3600,
          'AssumeRolePolicyDocument':{'Version':'2012-10-17','Statement':[{
            'Effect':'Allow','Principal':{'Federated':{'Ref':'GitHubOidcProviderArn'}},
            'Action':'sts:AssumeRoleWithWebIdentity',
            'Condition':{'StringEquals':{
              'token.actions.githubusercontent.com:aud':'sts.amazonaws.com',
              'token.actions.githubusercontent.com:sub':'repo:card1224-wq/ZENTHEX:environment:zenthex-ops'}}}]},
          'Policies':[{'PolicyName':'OnlyZenthexFixedOperations','PolicyDocument':{
            'Version':'2012-10-17','Statement':[{
              'Effect':'Allow','Action':['ssm:SendCommand'],'Resource':[
                {'Fn::Sub':'arn:aws:ssm:${AWS::Region}:${AWS::AccountId}:managed-instance/${ManagedNodeId}'},
                {'Fn::Sub':'arn:aws:ssm:${AWS::Region}:${AWS::AccountId}:document/'+DOCUMENT}]}]}}]}},
      },
      'Outputs':{'OperationsRoleArn':{'Value':{'Fn::GetAtt':['GitHubOperationsRole','Arn']}},
                 'DocumentName':{'Value':DOCUMENT}}
    }

if __name__=='__main__':
    print(json.dumps(template(),ensure_ascii=False,indent=2))
