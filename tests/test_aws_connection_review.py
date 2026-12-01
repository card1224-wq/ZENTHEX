"""Review-only policy checks. Never connects to AWS or runs the command document."""
import importlib.util
from pathlib import Path
import unittest
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('aws_review',ROOT/'deploy/aws_ops_permissions.py')
mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)

class AWSReviewTests(unittest.TestCase):
    def test_role_only_sends_fixed_commands_to_one_node(self):
        t=mod.template();role=t['Resources']['GitHubOperationsRole']['Properties']
        policy=role['Policies'][0]['PolicyDocument']['Statement']
        self.assertEqual(len(policy),1);self.assertEqual(policy[0]['Action'],['ssm:SendCommand'])
        resources=policy[0]['Resource'];self.assertEqual(len(resources),2)
        self.assertTrue(any('${ManagedNodeId}' in r['Fn::Sub'] for r in resources))
        self.assertFalse(any('*' in r['Fn::Sub'] for r in resources))
    def test_oidc_identity_is_exact_repository_environment(self):
        s=mod.template()['Resources']['GitHubOperationsRole']['Properties']['AssumeRolePolicyDocument']['Statement'][0]
        conditions=s['Condition']['StringEquals']
        self.assertEqual(conditions['token.actions.githubusercontent.com:sub'],'repo:card1224-wq/ZENTHEX:environment:zenthex-ops')
        self.assertEqual(conditions['token.actions.githubusercontent.com:aud'],'sts.amazonaws.com')
    def test_no_arbitrary_command_or_unvalidated_nonce_parameter(self):
        d=mod.template()['Resources']['RestrictedDocument']['Properties']['Content']
        self.assertEqual(set(d['parameters']),{'Action','RequestId'})
        self.assertEqual(d['parameters']['Action']['allowedValues'],['status','deploy'])
        self.assertEqual(d['parameters']['RequestId']['allowedPattern'],'^[0-9a-f]{32}$')
    def test_rendered_document_keeps_existing_idle_guard(self):
        script=mod.SCRIPT
        for guard in ['engineTaskActive','hasPosition','studioBusy','liveEnabled','recoveryRequired']:
            self.assertIn(guard,script)
        self.assertIn("['/usr/bin/systemctl','start','--no-block','zenthex-auto-update.service']",script)
        for forbidden in ['sell_market_order','buy_market_order','clear_guard','git clone','eval(']:
            self.assertNotIn(forbidden,script)
        # Syntax-check the inline Python only; never execute it.
        code=script.split("<<'ZENTHEX_PY'\n",1)[1].rsplit('\nZENTHEX_PY',1)[0]
        compile(code,'reviewed_ssm_document','exec')
