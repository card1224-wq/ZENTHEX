"""Execute the inline workflow only with mocked OIDC/AWS/network responses."""
import contextlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import yaml


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow=yaml.safe_load(Path('.github/workflows/zenthex-aws-operations.yml').read_text())
        self.job=self.workflow['jobs']['operation']
        self.code=self.job['steps'][0]['run'].split("<<'PY'\n",1)[1].rsplit('\nPY',1)[0]
        compile(self.code,'github-operations','exec')
        self.env={'OPS_EVENT':'workflow_dispatch','OPS_INPUT':'status','OPS_COMMIT':'b'*40,
            'ACTIONS_ID_TOKEN_REQUEST_URL':'https://oidc.invalid/request?run=1',
            'ACTIONS_ID_TOKEN_REQUEST_TOKEN':'fake-request-token','GITHUB_RUN_ID':'1'}
    def test_fixed_venue_document_and_no_persistent_or_general_shell_credentials(self):
        self.assertEqual(self.job['environment'],'zenthex-ops')
        self.assertEqual(self.job['permissions'],{'id-token':'write','contents':'read'})
        self.assertIn("'ZenthexRestrictedOperations'",self.code)
        for forbidden in ['AWS-RunShellScript','ssm:StartSession','GITHUB_ENV','buy_market_order','clear_guard']:
            self.assertNotIn(forbidden,self.code)
        trigger=self.workflow.get('on',self.workflow.get(True))
        self.assertEqual(trigger['push']['branches'],['main'])
        self.assertEqual(trigger['push']['paths'],['.github/zenthex-ops-request.json'])
    def execute(self,action,status,release=None):
        self.env['OPS_INPUT']=action
        def network(request,**kwargs):
            url=request.full_url
            if url.startswith('https://oidc.invalid/'):
                value={'value':'fake-oidc-token'}
            elif '/git/ref/heads/main' in url:
                value={'object':{'sha':self.env['OPS_COMMIT']}}
            elif '/static/ops-result.json' in url:
                value={'requestId':'a'*32,'action':action,'status':status,'release':'c'*40,'engineState':'STOPPED'}
            elif '/api/health' in url:
                value={'release':release or 'c'*40}
            else:raise AssertionError('Unexpected request')
            return io.BytesIO(json.dumps(value).encode())
        def command(args,**kwargs):
            if args[1]=='sts':data={'Credentials':{'AccessKeyId':'fake-access','SecretAccessKey':'fake-secret','SessionToken':'fake-session'}}
            else:data={'Command':{'CommandId':'test'}}
            return SimpleNamespace(returncode=0,stdout=json.dumps(data))
        self.output=io.StringIO()
        with patch.dict(os.environ,self.env),patch('urllib.request.urlopen',side_effect=network),patch('subprocess.run',side_effect=command) as aws,patch('uuid.uuid4',return_value=SimpleNamespace(hex='a'*32)),patch('time.sleep'),contextlib.redirect_stdout(self.output):
            self.aws=aws
            exec(self.code,{})
    def test_invalid_operation_never_requests_oidc_or_aws(self):
        with self.assertRaises(SystemExit):self.execute('shell','completed')
        self.aws.assert_not_called()
    def test_status_round_trip_checks_matching_nonce(self):
        self.execute('status','completed')
        self.assertEqual(self.aws.call_count,2)
        params=self.aws.call_args.args[0]
        self.assertEqual(json.loads(params[params.index('--parameters')+1])['Action'],['status'])
    def test_server_rejection_is_not_reported_as_deployment_success(self):
        with self.assertRaises(SystemExit) as error:self.execute('deploy','blocked')
        self.assertIn('blocked',str(error.exception))
        self.assertNotIn('DEPLOYMENT_VERIFIED',self.output.getvalue())
    def test_queued_is_not_success_until_release_matches(self):
        with self.assertRaises(SystemExit) as error:self.execute('deploy','queued')
        self.assertIn('not verified',str(error.exception))
        self.assertNotIn('DEPLOYMENT_VERIFIED',self.output.getvalue())
    def test_expected_release_is_required_for_deployment_success(self):
        self.execute('deploy','queued',release='b'*40)
        self.assertIn('DEPLOYMENT_VERIFIED: '+'b'*40,self.output.getvalue())
