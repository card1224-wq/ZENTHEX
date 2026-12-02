"""External disposal reconciliation: no real exchange requests or orders."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from fastapi import HTTPException
from trading import orders, recovery, engine
from trading import router as routes


def terminal_buy():
    return {'uuid':'buy-1', 'market':'KRW-TRUMP','side':'bid','state':'done',
            'remaining_volume':'0','executed_volume':'2','paid_fee':'.1',
            'trades':[{'volume':'2','funds':'200'}]}


class ExternalFlatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.env=patch.dict(os.environ,{'ZENTHEX_TRADING_STATE_DIR':self.tmp.name})
        self.env.start()
        self.previous=engine.bot_state.__dict__.copy()
        engine.bot_state.__dict__.clear();engine.bot_state.__dict__.update(engine.BotState().__dict__)
        routes.ENGINE_TASK=None
        self.owner=SimpleNamespace(id=1,role='owner',is_active=True,approval_status='approved')
        orders.save_guard('buy_pending',ticker='KRW-TRUMP',owner_user_id=1,
                          prior_quantity=0,order_uuid='buy-1')
        self.raw=orders.guard_path().read_bytes()
        self.client=Mock()
        self.client.get_order.side_effect=lambda order_id,**kw: [] if kw else terminal_buy()
        self.client.get_balances.return_value=[{'currency':'KRW','balance':'1000','locked':'0'}]
    def tearDown(self):
        engine.bot_state.__dict__.clear();engine.bot_state.__dict__.update(self.previous)
        self.env.stop();self.tmp.cleanup()
    async def test_inspection_preserves_guard_and_does_not_invent_profit(self):
        snapshot,_=await recovery.reconcile_flat(self.client,1)
        self.assertEqual(snapshot['quantity'],0);self.assertIsNone(snapshot['realizedPnl'])
        self.assertEqual(orders.guard_path().read_bytes(),self.raw)
        self.assertEqual([c.kwargs.get('state') for c in self.client.get_order.call_args_list],[None,'wait','watch'])
        self.client.buy_market_order.assert_not_called();self.client.sell_market_order.assert_not_called()
    async def test_wrong_owner_never_queries_exchange(self):
        with self.assertRaises(PermissionError):await recovery.reconcile_flat(self.client,2)
        self.client.get_order.assert_not_called()
    async def test_any_remaining_or_locked_quantity_blocks_cleanup(self):
        for balance,locked in [('0.00000001','0'),('0','1'),('nan','0')]:
            self.client.get_balances.return_value=[{'currency':'TRUMP','balance':balance,'locked':locked}]
            with self.assertRaises(ValueError):await recovery.reconcile_flat(self.client,1)
            self.assertTrue(orders.recovery_required())
    async def test_open_or_conditional_orders_block_cleanup(self):
        for pending_state in ('wait','watch'):
            self.client.get_order.side_effect=lambda oid,**kw: ([{'state':pending_state}] if kw.get('state')==pending_state else []) if kw else terminal_buy()
            with self.assertRaises(ValueError):await recovery.reconcile_flat(self.client,1)
            self.assertTrue(orders.recovery_required())
    async def test_nonterminal_wrong_order_or_missing_remainder_is_rejected(self):
        for change in [{'state':'wait'},{'market':'KRW-BTC'},{'side':'ask'},{'uuid':'other'}]:
            self.client.get_order.side_effect=lambda oid,**kw: [] if kw else {**terminal_buy(),**change}
            with self.assertRaises((ValueError,TypeError)):await recovery.reconcile_flat(self.client,1)
    async def test_terminal_market_buy_uses_current_flat_proof_not_historical_remainder(self):
        for state in ('done','cancel'):
            for remainder in (None, '0', '0.00000001', 'missing'):
                data={**terminal_buy(),'state':state,'ord_type':'price','remaining_volume':remainder}
                if remainder=='missing':data.pop('remaining_volume')
                self.client.get_order.side_effect=lambda oid,**kw: [] if kw else data
                result,_=await recovery.reconcile_flat(self.client,1)
                self.assertEqual(result['quantity'],0)
                self.assertEqual(orders.guard_path().read_bytes(),self.raw)
    async def test_missing_remainder_never_bypasses_nonterminal_or_current_holdings(self):
        data={**terminal_buy(),'ord_type':'price','state':'wait'}
        data.pop('remaining_volume')
        self.client.get_order.side_effect=lambda oid,**kw: [] if kw else data
        with self.assertRaises(ValueError):await recovery.reconcile_flat(self.client,1)
        data['state']='cancel'
        self.client.get_balances.return_value=[{'currency':'KRW','balance':'1000'},
            {'currency':'TRUMP','balance':'0.00000001','locked':'0'}]
        with self.assertRaises(ValueError):await recovery.reconcile_flat(self.client,1)
        self.assertTrue(orders.recovery_required())
    async def test_confirm_rechecks_archive_stops_and_records_no_trade(self):
        snapshot,_=await recovery.reconcile_flat(self.client,1)
        config=routes.RecoveryConfig(accessKey='test',secretKey='test',accepted=True,inspectionId=snapshot['inspectionId'])
        with patch.object(routes,'require_trading_permission',return_value=self.owner),patch.object(routes,'UpbitClient',return_value=self.client):
            response=await routes.close_flat_recovery(config,'Bearer test',None)
        self.assertFalse(orders.recovery_required())
        archive=list(Path(self.tmp.name).glob('external-flat-*.json'))
        self.assertEqual(len(archive),1);self.assertEqual(archive[0].read_bytes(),self.raw)
        self.assertEqual(engine.bot_state.state,'STOPPED');self.assertEqual(engine.bot_state.closed_trades,[])
        self.assertFalse(json.loads(response.body)['ordersSubmitted'])
        self.client.buy_market_order.assert_not_called();self.client.sell_market_order.assert_not_called()
    async def test_stale_confirmation_keeps_guard(self):
        config=routes.RecoveryConfig(accessKey='test',secretKey='test',accepted=True,inspectionId='stale')
        with patch.object(routes,'require_trading_permission',return_value=self.owner),patch.object(routes,'UpbitClient',return_value=self.client):
            with self.assertRaises(HTTPException):await routes.close_flat_recovery(config,'Bearer test',None)
        self.assertEqual(orders.guard_path().read_bytes(),self.raw)
    async def test_archive_failure_keeps_active_guard(self):
        snapshot,_=await recovery.reconcile_flat(self.client,1)
        config=routes.RecoveryConfig(accessKey='test',secretKey='test',accepted=True,inspectionId=snapshot['inspectionId'])
        with patch.object(routes,'require_trading_permission',return_value=self.owner),patch.object(routes,'UpbitClient',return_value=self.client),patch.object(routes.os,'rename',side_effect=OSError('disk full')):
            with self.assertRaises(OSError):await routes.close_flat_recovery(config,'Bearer test',None)
        self.assertEqual(orders.guard_path().read_bytes(),self.raw)
