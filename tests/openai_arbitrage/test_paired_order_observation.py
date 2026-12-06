from decimal import Decimal
from types import SimpleNamespace
import unittest

from nautilus_trader.model.enums import OrderSide, OrderStatus
from nautilus_trader.model.objects import Quantity

from experiments.openai_arbitrage.paired_workflow import ORIGINAL_DISPLAY_MS, _progress, original_observation
from experiments.openai_arbitrage.production_run import ProductionExecution
from experiments.openai_arbitrage.venue_execution import SYMBOLS


class PairedOrderObservationTests(unittest.TestCase):
    def setUp(self):
        self.now=1_800_000_000_000
        self.identity=dict(strategyId='ls-'+'a'*32,strategyRevision=2)
        self.bound=dict(spec=dict(id=self.identity['strategyId'],revision=2),decision='1'*32)
        self.plan=dict(group='2'*32,strategyVersion=self.bound['decision'],ids=['first','hedge'],
                       firstVenue='gate',buy='gate',sell='bitget')
        self.orders=[]
        for venue,cid,status,quantity,side in (
                ('gate','first',OrderStatus.FILLED,'0.02',OrderSide.BUY),
                ('bitget','hedge',OrderStatus.ACCEPTED,'0.00',OrderSide.SELL)):
            self.orders.append(SimpleNamespace(client_order_id=cid,venue_order_id=venue+'-original',
                instrument_id=SYMBOLS[venue],status=status,side=side,filled_qty=Quantity.from_str(quantity),
                is_open=status==OrderStatus.ACCEPTED))
        self.engine=SimpleNamespace(journal=SimpleNamespace(recovery_orders=lambda:self.orders),reason=None,
            clock=lambda:self.now,state='HEDGE_WORKING',last_recovery_at=self.now,account_at=self.now,
            orders_uncertain=True,display_original_check=True,exposure=Decimal('.03'),
            paired_balance=dict(group=self.plan['group'],secondRemaining=Decimal('.03'),firstRemaining=Decimal('.02')))
        self.engine.display_last_originals=original_observation(self.engine,self.bound,self.plan,
            list(zip(('gate','bitget'),self.orders)),{'gate':{},'bitget':{}})

    def progress(self,plan=None,identity=None,halt=None):
        return _progress(self.engine,plan or self.plan,halt,identity or self.identity)

    def test_in_flight_original_refresh_publishes_dated_same_scope_evidence_until_its_actual_deadline(self):
        self.engine.display_original_check=False
        def pending(_):
            self.assertTrue(self.engine.display_original_check)
            group,stage,_=self.progress()
            self.assertEqual((stage,group['refreshStatus'],group['firstFilled'],group['remaining']),
                             ('HEDGING','UPDATING','0.02','0.03'))
            self.assertEqual(group['observedAtMs'],self.now)
            self.now+=ORIGINAL_DISPLAY_MS
            self.assertEqual(self.progress()[1],'CHECKING_ORDER')
        self.engine._reconcile_original_group=pending
        ProductionExecution._recover(self.engine)
        self.assertFalse(self.engine.display_original_check)

    def test_real_failure_cannot_reuse_a_recent_result_on_the_next_read(self):
        def failed(_):
            raise RuntimeError('ORIGINAL_ORDER_UNVERIFIED')
        self.engine._reconcile_original_group=failed
        with self.assertRaisesRegex(RuntimeError,'ORIGINAL_ORDER_UNVERIFIED'):
            ProductionExecution._recover(self.engine)
        self.assertIsNone(self.engine.display_last_originals)
        self.engine.display_original_check=True
        self.assertEqual(self.progress()[1],'CHECKING_ORDER')

    def test_other_groups_revisions_order_ids_changed_fills_and_recovery_never_inherit_a_hedge(self):
        for key,value in (('group','3'*32),('strategyVersion','4'*32),('ids',['first','replacement'])):
            self.assertEqual(self.progress(plan=dict(self.plan,**{key:value}))[1],'CHECKING_ORDER')
        self.assertEqual(self.progress(identity=dict(self.identity,strategyRevision=3))[1],'CHECKING_ORDER')
        self.assertEqual(self.progress(identity=dict(self.identity,strategyId='ls-'+'b'*32))[1],'CHECKING_ORDER')
        self.assertEqual(self.progress(halt='ORIGINAL_MISMATCH')[1],'NEEDS_OWNER')
        self.engine.state='ORDER_RECOVERY'
        self.assertEqual(self.progress()[1],'CHECKING_ORDER')
        self.engine.state='HEDGE_WORKING'
        self.orders[1].filled_qty=Quantity.from_str('0.01')
        self.assertEqual(self.progress()[1],'CHECKING_ORDER')
        self.orders[1].venue_order_id=None
        self.assertEqual(self.progress()[1],'CHECKING_ORDER')
