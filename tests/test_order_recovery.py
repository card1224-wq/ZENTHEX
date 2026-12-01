"""Offline recovery regressions. Exchange clients and all order methods are mocks."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch, AsyncMock
from fastapi import HTTPException
from trading import orders, recovery, engine
from trading import router as routes


def fixture_order():
    return {'uuid':'saved-order', 'market':'KRW-TRUMP', 'side':'bid', 'state':'done',
            'paid_fee':'0.1', 'executed_volume':'2', 'remaining_volume':'0',
            'trades':[{'volume':'2', 'funds':'200'}]}

class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.env=patch.dict(os.environ,{'ZENTHEX_TRADING_STATE_DIR':self.temp.name,'ZENTHEX_ENABLE_LIVE_TRADING':'true'})
        self.env.start()
        self.original=engine.bot_state.__dict__.copy()
        engine.bot_state.__dict__.clear();engine.bot_state.__dict__.update(engine.BotState().__dict__)
        engine.admin_state.global_kill_switch=False
        routes.ENGINE_TASK=None
        orders.save_guard('buy_pending',ticker='KRW-TRUMP',owner_user_id=1,order_uuid='saved-order',prior_quantity=0)
        self.owner=SimpleNamespace(id=1,role='owner',is_active=True,approval_status='approved')
        self.client=Mock()
        self.client.get_order.side_effect=lambda order_id,**kw: [] if kw else fixture_order()
        self.client.get_balances.return_value=[{'currency':'TRUMP','balance':'2','locked':'0'},{'currency':'KRW','balance':'100'}]
        self.config=routes.RecoveryConfig(accessKey='test-access',secretKey='test-secret',expectedQuantity=2)
    def tearDown(self):
        engine.bot_state.__dict__.clear();engine.bot_state.__dict__.update(self.original)
        routes.ENGINE_TASK=None
        self.env.stop();self.temp.cleanup()
    async def test_inspection_is_read_only_and_has_confirmed_cost(self):
        raw=orders.guard_path().read_bytes()
        report,_=await recovery.reconcile(self.client,1)
        self.assertEqual(report['entryCost'],200.1)
        self.assertEqual(orders.guard_path().read_bytes(),raw)
        self.client.buy_market_order.assert_not_called();self.client.sell_market_order.assert_not_called()
        self.assertNotIn('uuid',json.dumps(report));self.assertNotIn('secret',json.dumps(report))
    async def test_other_owner_is_rejected_before_exchange_access(self):
        with self.assertRaises(PermissionError): await recovery.reconcile(self.client,2)
        self.client.get_order.assert_not_called()
    async def test_pending_order_is_not_assumed_filled(self):
        self.client.get_order.side_effect=None;self.client.get_order.return_value={**fixture_order(),'state':'wait'}
        with self.assertRaises(ValueError): await recovery.reconcile(self.client,1)
    async def test_market_side_and_uuid_must_match(self):
        for key,value in [('market','KRW-BTC'),('side','ask'),('uuid','different')]:
            self.client.get_order.side_effect=None;self.client.get_order.return_value={**fixture_order(),key:value}
            with self.assertRaises(ValueError):await recovery.reconcile(self.client,1)
    async def test_missing_fee_and_nan_rejected(self):
        for change in [{'paid_fee':None},{'paid_fee':'nan'},{'executed_volume':'1'}]:
            self.client.get_order.side_effect=None;self.client.get_order.return_value={**fixture_order(),**change}
            with self.assertRaises(RuntimeError):await recovery.reconcile(self.client,1)
    async def test_external_sell_and_locked_balances_block_recovery(self):
        for qty,locked in [('1','0'),('2','1')]:
            self.client.get_balances.return_value=[{'currency':'TRUMP','balance':qty,'locked':locked}]
            with self.assertRaises(ValueError):await recovery.reconcile(self.client,1)
    async def test_open_orders_block_recovery(self):
        self.client.get_order.side_effect=lambda order_id,**kw:[{'state':'wait'}] if kw else fixture_order()
        with self.assertRaises(ValueError):await recovery.reconcile(self.client,1)
    async def test_get_retry_does_not_submit_order(self):
        self.client.get_order.side_effect=[ValueError('JSON'),None,fixture_order()]
        result=await orders.read_order_with_retry(self.client,'saved-order',pause=0)
        self.assertEqual(result['state'],'done');self.assertEqual(self.client.get_order.call_count,3)
        self.client.buy_market_order.assert_not_called()
    async def test_read_failures_keep_guard(self):
        self.client.get_order.side_effect=ValueError('JSON')
        raw=orders.guard_path().read_bytes()
        with self.assertRaises(RuntimeError):await orders.read_order_with_retry(self.client,'saved-order',pause=0)
        self.assertEqual(orders.guard_path().read_bytes(),raw)
    async def restore(self):
        snapshot,_=await recovery.reconcile(self.client,1)
        config=self.config.model_copy(update={'accepted':True,'inspectionId':snapshot['inspectionId']})
        with patch.object(routes,'require_trading_permission',return_value=self.owner),patch.object(routes.pyupbit,'Upbit',return_value=self.client):
            return await routes.restore_recovery(config,'Bearer test',None)
    async def test_restore_preserves_guard_and_stays_stopped_without_order(self):
        await self.restore()
        b=engine.bot_state
        self.assertEqual(b.state,'STOPPED');self.assertEqual(b.held_btc,2)
        self.assertEqual(b.entry_cost_krw,200.1);self.assertEqual(b.balance,100)
        self.assertTrue(b.recovery_manage_only);self.assertFalse(b.auto_restart_after_profit)
        self.assertEqual(json.loads(orders.guard_path().read_text())['event'],'holding')
        self.assertEqual(len(list(Path(self.temp.name).glob('recovery-backup-*'))),1)
        self.client.buy_market_order.assert_not_called();self.client.sell_market_order.assert_not_called()
    async def test_wrong_quantity_and_stale_inspection_keep_pending(self):
        for change in [{'expectedQuantity':3},{'inspectionId':'stale'}]:
            config=self.config.model_copy(update={'accepted':True,'inspectionId':'stale',**change})
            with patch.object(routes,'require_trading_permission',return_value=self.owner),patch.object(routes.pyupbit,'Upbit',return_value=self.client):
                with self.assertRaises(HTTPException):await routes.restore_recovery(config,'Bearer test',None)
            self.assertEqual(json.loads(orders.guard_path().read_text())['event'],'buy_pending')
    async def test_subscriber_and_active_task_cannot_restore(self):
        with patch.object(routes,'require_trading_permission',return_value=SimpleNamespace(id=1,role='user')):
            with self.assertRaises(HTTPException):routes.recovery_owner('Bearer test',None)
        routes.ENGINE_TASK=Mock();routes.ENGINE_TASK.done.return_value=False
        with patch.object(routes,'require_trading_permission',return_value=self.owner):
            with self.assertRaises(HTTPException):routes.recovery_owner('Bearer test',None)
    async def test_recovered_state_cannot_buy_even_if_entry_called_directly(self):
        engine.bot_state.recovery_manage_only=True
        with self.assertRaises(RuntimeError):await engine.execute_entry_order(10000,100,'test')
        self.client.buy_market_order.assert_not_called()
    async def test_protect_requires_restore_and_explicit_acceptance(self):
        config=routes.RecoveryProtection(trailingStartYield=1.01,trailingDropPct=.003,stopLossYield=.99)
        with patch.object(routes,'require_trading_permission',return_value=self.owner):
            with self.assertRaises(HTTPException):await routes.protect_recovery(config,'Bearer test',None)
    async def test_recovered_loop_keeps_holding_then_exits_without_new_buy(self):
        await self.restore()
        b=engine.bot_state;b.trailing_start_yield=1.01;b.trailing_drop_pct=.003;b.exit_mode='trailing';b.peak_yield=1.0
        async def sold(*args):
            b.held_btc=0;b.entry_cost_krw=0;b.avg_buy_price=0
            return True,8.0
        with patch.object(engine,'executable_exit_price',side_effect=[110,109]),patch.object(engine,'refresh_real_balances',AsyncMock()),patch.object(engine,'sell_current_position',AsyncMock(side_effect=sold)) as sell,patch.object(engine,'execute_entry_order',AsyncMock()) as buy,patch.object(engine,'position_momentum_is_weak',side_effect=AssertionError('weakness exit must not run')),patch.object(engine,'send_push_notification'),patch.object(engine.asyncio,'sleep',AsyncMock()):
            await engine.scalping_loop()
        sell.assert_awaited_once();buy.assert_not_awaited();self.assertEqual(b.state,'STOPPED')

    async def test_protect_sets_holding_without_submitting_in_request(self):
        await self.restore()
        config=routes.RecoveryProtection(trailingStartYield=1.01,trailingDropPct=.003,stopLossYield=.99,accepted=True)
        tasks=[]
        def capture(coroutine):
            coroutine.close();tasks.append(True)
            task=Mock();task.done.return_value=False;return task
        with patch.object(routes,'require_trading_permission',return_value=self.owner),patch.object(engine,'executable_exit_price',return_value=110),patch.object(routes.asyncio,'create_task',side_effect=capture):
            await routes.protect_recovery(config,'Bearer test',None)
        self.assertEqual(engine.bot_state.state,'HOLDING');self.assertEqual(tasks,[True])
        self.client.buy_market_order.assert_not_called();self.client.sell_market_order.assert_not_called()
    async def test_live_lock_and_kill_switch_block_protection(self):
        await self.restore()
        config=routes.RecoveryProtection(trailingStartYield=1.01,trailingDropPct=.003,stopLossYield=.99,accepted=True)
        with patch.object(routes,'require_trading_permission',return_value=self.owner),patch.dict(os.environ,{'ZENTHEX_ENABLE_LIVE_TRADING':'false'}):
            with self.assertRaises(HTTPException):await routes.protect_recovery(config,'Bearer test',None)
        engine.admin_state.global_kill_switch=True
        try:
            with patch.object(routes,'require_trading_permission',return_value=self.owner):
                with self.assertRaises(HTTPException):await routes.protect_recovery(config,'Bearer test',None)
        finally:engine.admin_state.global_kill_switch=False

    async def test_automatic_inspection_requires_no_manually_entered_quantity(self):
        config=routes.RecoveryConfig(accessKey='test-access',secretKey='test-secret')
        self.assertIsNone(config.expectedQuantity)
        raw=orders.guard_path().read_bytes()
        with patch.object(routes,'require_trading_permission',return_value=self.owner),patch.object(routes.pyupbit,'Upbit',return_value=self.client):
            response=await routes.inspect_recovery(config,'Bearer test',None)
        self.assertEqual(json.loads(response.body)['quantity'],2)
        self.assertEqual(orders.guard_path().read_bytes(),raw)
        self.client.buy_market_order.assert_not_called()
    async def test_automatic_restore_uses_exchange_quantity_and_stays_paused(self):
        snapshot,_=await recovery.reconcile(self.client,1)
        config=routes.RecoveryConfig(accessKey='test-access',secretKey='test-secret',accepted=True,inspectionId=snapshot['inspectionId'])
        with patch.object(routes,'require_trading_permission',return_value=self.owner),patch.object(routes.pyupbit,'Upbit',return_value=self.client):
            await routes.restore_recovery(config,'Bearer test',None)
        self.assertEqual(engine.bot_state.held_btc,2)
        self.assertEqual(engine.bot_state.state,'STOPPED')
        self.client.sell_market_order.assert_not_called()
    async def test_automatic_lookup_still_rejects_exchange_quantity_mismatch(self):
        self.client.get_balances.return_value=[{'currency':'TRUMP','balance':'1','locked':'0'}]
        config=routes.RecoveryConfig(accessKey='test-access',secretKey='test-secret')
        with patch.object(routes,'require_trading_permission',return_value=self.owner),patch.object(routes.pyupbit,'Upbit',return_value=self.client):
            with self.assertRaises(HTTPException):await routes.inspect_recovery(config,'Bearer test',None)
        self.assertEqual(json.loads(orders.guard_path().read_text())['event'],'buy_pending')

class RepairInstallerTests(unittest.TestCase):
    def setUp(self):
        import importlib.util
        source=Path(__file__).resolve().parents[1]/getattr(self,'INSTALLER_PATH','deploy/install_recovery_hotfix.py')
        spec=importlib.util.spec_from_file_location('repair_installer_test',source)
        self.mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.mod)
        self.temp=tempfile.TemporaryDirectory();root=Path(self.temp.name)
        self.app=root/'app';(self.app/'trading').mkdir(parents=True)
        (self.app/'trading/orders.py').write_bytes(b'old code')
        (self.app/'RELEASE').write_text(self.mod.BASE+'\n')
        self.guard=root/'state/live-position.json';self.guard.parent.mkdir()
        self.guard.write_text(json.dumps({'event':'buy_pending','order_uuid':'saved','ticker':'KRW-TRUMP','prior_quantity':0,'owner_user_id':1}))
        self.original=self.guard.read_bytes();self.revision='a'*40
        self.commands=[]
        def command(args,**kwargs):
            self.commands.append(args)
            output=b''
            if 'rev-parse' in args:output=(self.mod.BASE+'\n').encode()
            elif 'diff-tree' in args:output=b'trading/orders.py\n'
            elif 'show' in args:output=b'old code' if args[-1].startswith(self.mod.BASE+':') else b'new code'
            return SimpleNamespace(stdout=output)
        def get(route):
            if route.endswith('health'):return {'release':(self.app/'RELEASE').read_text().strip()}
            return {'deployment':{'engineState':'STOPPED','engineTaskActive':False,'hasPosition':False,'studioBusy':False},'trading':{'recoveryRequired':True,'liveEnabled':True}}
        self.patches=[patch.object(self.mod,'APP',self.app),patch.object(self.mod,'BACKUPS',root/'backups'),patch.object(self.mod,'FILES',['trading/orders.py']),patch.object(self.mod,'config',return_value={'ZENTHEX_TRADING_STATE_DIR':str(self.guard.parent)}),patch.object(self.mod,'get',side_effect=get),patch.object(self.mod.subprocess,'run',side_effect=command),patch.object(self.mod.os,'geteuid',return_value=0),patch.object(self.mod.os,'chown'),patch.object(self.mod.pwd,'getpwnam',return_value=SimpleNamespace(pw_gid=1000)),patch.object(self.mod.time,'sleep')]
        for p in self.patches:p.start()
    def tearDown(self):
        for p in reversed(self.patches):p.stop()
        self.temp.cleanup()
    def test_repair_preserves_guard_and_changes_only_pinned_file(self):
        self.mod.main('/repo',self.revision)
        self.assertEqual((self.app/'trading/orders.py').read_bytes(),b'new code')
        self.assertEqual(self.guard.read_bytes(),self.original)
        self.assertEqual((self.app/'RELEASE').read_text().strip(),self.revision)
        self.assertIn(['systemctl','stop','zenthex'],self.commands)
    def test_failed_health_rolls_back_without_deleting_guard(self):
        original_get=self.mod.get.side_effect
        def fail_health(route):
            if route.endswith('health'):return {'release':self.mod.BASE}
            return original_get(route)
        self.mod.get.side_effect=fail_health
        with self.assertRaises(RuntimeError):self.mod.main('/repo',self.revision)
        self.assertEqual((self.app/'trading/orders.py').read_bytes(),b'old code')
        self.assertEqual((self.app/'RELEASE').read_text().strip(),self.mod.BASE)
        self.assertEqual(self.guard.read_bytes(),self.original)
    def test_changed_guard_shape_never_stops_service(self):
        self.guard.write_text(json.dumps({'event':'sell_pending'}))
        with self.assertRaises(RuntimeError):self.mod.main('/repo',self.revision)
        self.assertNotIn(['systemctl','stop','zenthex'],self.commands)

class RepairAutoQuantityInstallerTests(RepairInstallerTests):
    INSTALLER_PATH='deploy/install_recovery_auto_quantity.py'

class RecoveryBrowserFlowTests(unittest.TestCase):
    def test_inspect_and_restore_do_not_require_quantity_input(self):
        import shutil,subprocess
        if not shutil.which('node'):self.skipTest('Node required')
        script=r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const nodes={},calls=[];
const context={console,Number,Error,JSON,localStorage:{getItem:()=> 'test-session'},window:{addEventListener:()=>{}},confirm:()=>true,
 document:{getElementById(id){if(id==='quantity')throw Error('manual quantity input must not be used');return nodes[id]??=( {value:id==='access'?'test-access':id==='secret'?'test-secret':'',disabled:false,textContent:'',addEventListener:()=>{}});}},
 fetch:async(url,options)=>{calls.push({url,body:JSON.parse(options.body)});return {ok:true,json:async()=>({quantity:2,ticker:'KRW-TRUMP',inspectionId:'test-digest',funds:200,buyFee:.1,entryCost:200.1,averagePrice:100,orderState:'done'})};}};
vm.createContext(context);vm.runInContext(fs.readFileSync('static/recovery.js','utf8'),context);
(async()=>{await nodes.inspect.onclick();assert.equal(nodes.restore.disabled,false);await nodes.restore.onclick();assert.equal(nodes.protect.disabled,false);assert.equal(calls.length,2);for(const c of calls)assert.equal('expectedQuantity' in c.body,false);assert(calls[0].url.endsWith('/inspect'));assert(calls[1].url.endsWith('/restore'));})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        subprocess.run(['node','-e',script],cwd=Path(__file__).resolve().parents[1],check=True,capture_output=True,text=True)
