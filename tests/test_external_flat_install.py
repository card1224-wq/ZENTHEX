"""Offline pinned-installer checks. Never invokes AWS, systemd or exchange APIs."""
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]


class PinnedInstallerTests(unittest.TestCase):
    def setUp(self):
        spec=importlib.util.spec_from_file_location('flat_installer',ROOT/getattr(self,'INSTALLER_PATH','deploy/install_external_flat_recovery.py'))
        self.mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.mod)
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.app=self.root/'app';self.app.mkdir()
        self.baseline=set(getattr(self.mod,'BASELINE_FILES',['trading/router.py','trading/recovery.py','static/recovery.html','static/recovery.js','tests/test_order_recovery.py']))
        for name in self.mod.FILES:
            target=self.app/name;target.parent.mkdir(parents=True,exist_ok=True)
            if name in self.baseline:target.write_bytes(b'baseline')
        (self.app/'RELEASE').write_text(self.mod.BASE+'\n')
        self.guard=self.root/'state/live-position.json';self.guard.parent.mkdir()
        self.raw=json.dumps({'event':'buy_pending','ticker':'KRW-TRUMP','owner_user_id':1,
                             'prior_quantity':0,'order_uuid':'saved-order'}).encode()
        self.guard.write_bytes(self.raw);self.revision='a'*40;self.commands=[]
        def run(args,**kwargs):
            self.commands.append(args)
            output=b''
            if 'rev-parse' in args:output=(self.mod.PARENT+'\n').encode()
            elif 'diff-tree' in args:output='\n'.join(self.mod.FILES).encode()
            elif 'show' in args:output=b'baseline' if args[-1].startswith(self.mod.BASE+':') else b'patched'
            return SimpleNamespace(stdout=output,returncode=0)
        def get(route):
            if route.endswith('health'):return {'release':(self.app/'RELEASE').read_text().strip()}
            return {'deployment':{'engineState':'STOPPED','engineTaskActive':False,'hasPosition':False,'studioBusy':False},
                    'trading':{'recoveryRequired':True,'liveEnabled':True}}
        self.patches=[patch.object(self.mod,'APP',self.app),patch.object(self.mod,'BACKUPS',self.root/'backups'),
            patch.object(self.mod,'get',side_effect=get),patch.object(self.mod,'config',return_value={'ZENTHEX_TRADING_STATE_DIR':str(self.guard.parent)}),
            patch.object(self.mod.subprocess,'run',side_effect=run),patch.object(self.mod.os,'geteuid',return_value=0),
            patch.object(self.mod.os,'chown'),patch.object(self.mod.pwd,'getpwnam',return_value=SimpleNamespace(pw_gid=1000)),
            patch.object(self.mod.time,'sleep')]
        for item in self.patches:item.start()
    def tearDown(self):
        for item in reversed(self.patches):item.stop()
        self.tmp.cleanup()
    def test_install_preserves_guard_and_changes_only_approved_files(self):
        self.mod.main('/repo',self.revision)
        self.assertEqual(self.guard.read_bytes(),self.raw)
        self.assertEqual((self.app/'RELEASE').read_text().strip(),self.revision)
        for name in self.mod.FILES:self.assertEqual((self.app/name).read_bytes(),b'patched')
        self.assertEqual(len(list((self.root/'backups').glob('*/live-position.json'))),1)
    def test_failed_health_restores_old_code_and_guard(self):
        original_get=self.mod.get.side_effect
        self.mod.get.side_effect=lambda route: {'release':self.mod.BASE} if route.endswith('health') else original_get(route)
        with self.assertRaises(RuntimeError):self.mod.main('/repo',self.revision)
        self.assertEqual(self.guard.read_bytes(),self.raw)
        for name in self.mod.FILES:
            target=self.app/name
            if name in self.baseline:self.assertEqual(target.read_bytes(),b'baseline')
            else:self.assertFalse(target.exists())
    def test_existing_local_modification_blocks_before_service_stop(self):
        (self.app/'trading/recovery.py').write_bytes(b'local changes')
        with self.assertRaises(RuntimeError):self.mod.main('/repo',self.revision)
        self.assertNotIn(['systemctl','stop','zenthex'],self.commands)
    def test_unexpected_guard_blocks_before_service_stop(self):
        self.guard.write_text('{"event":"sell_pending"}')
        with self.assertRaises(RuntimeError):self.mod.main('/repo',self.revision)
        self.assertNotIn(['systemctl','stop','zenthex'],self.commands)
    def test_symlink_target_blocks_before_service_stop(self):
        target=self.app/'trading/recovery.py';target.unlink();target.symlink_to(self.guard)
        with self.assertRaises(RuntimeError):self.mod.main('/repo',self.revision)
        self.assertEqual(self.guard.read_bytes(),self.raw)
        self.assertNotIn(['systemctl','stop','zenthex'],self.commands)
    def test_maintenance_parameters_cannot_select_a_different_revision(self):
        spec=importlib.util.spec_from_file_location('flat_request',ROOT/'deploy/prepare_external_flat_patch.py')
        helper=importlib.util.module_from_spec(spec);spec.loader.exec_module(helper)
        parameters=helper.parameters()
        self.assertEqual(set(parameters),{'commands','executionTimeout'})
        self.assertIn(helper.REVISION,parameters['commands'][0])
        self.assertIn(helper.INSTALLER_SHA256,parameters['commands'][0])
        for forbidden in ['clear_guard','buy_market_order','sell_market_order','create_policy','ssm:SendCommand']:
            self.assertNotIn(forbidden,helper.SCRIPT)
        compile(helper.SCRIPT.split("<<'ZENTHEX_PATCH'\n",1)[1].rsplit('\nZENTHEX_PATCH',1)[0],'<ssm-patch>','exec')
