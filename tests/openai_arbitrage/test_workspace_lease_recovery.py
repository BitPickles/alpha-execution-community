"""Original owner decisions and signed synthetic account reads across a native lease interruption."""
from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal
import os
from secrets import token_hex
import unittest
from unittest.mock import patch

from experiments.openai_arbitrage.production_controls import OperatorControls
from experiments.openai_arbitrage.production_journal import HALT, LEASE_TIMEOUT, VENUE_UNCONFIRMED
from experiments.openai_arbitrage.production_risk import ProductionBlocked
from experiments.openai_arbitrage.venue_execution import VenueRequestUnconfirmed
from experiments.openai_arbitrage.workspace_binding import challenge
from tests.openai_arbitrage import test_workspace_strategy as native


def fail_account_read(engine, market, venue):
    """Inject a failed authenticated read into a captured account snapshot, before any send."""
    bridge=engine.bridges[venue]
    read=bridge._call
    path='/api/v3/account/info' if venue=='bitget' else '/spot/accounts'
    def response(route, **opts):
        if route.method=='GET' and route.path==path:
            endpoint=path if venue=='bitget' else '/api/v4'+path
            raise VenueRequestUnconfirmed(venue,'GET',endpoint,ValueError('unverified test response'),())
        return read(route,**opts)
    with patch.object(bridge,'_call',side_effect=response),patch.object(engine,'step',side_effect=lambda _:engine._accounts()):
        engine._tick(market.read())


class WorkspaceLeaseRecoveryTests(unittest.TestCase):
    @contextmanager
    def active(self):
        fixture=native.WorkspaceStrategyTests()
        self.addCleanup(fixture.doCleanups)
        with fixture.scenario() as scene:
            scene.market.low_edge='800.01'
            scene.decision=token_hex(16)
            scene.driver.confirm(scene.spec,scene.decision,scene.driver.inspect(scene.spec)['scopeToken'])
            self.assertTrue(scene.driver.renew())
            scene.engine.tick(scene.market.read())
            self.assertEqual(scene.driver.lookup(scene.decision)['status'],'ACTIVE')
            yield scene

    def restart(self,s):
        s.engine.operator=OperatorControls(s.engine)
        s.engine.authority.bind_operator(s.engine.operator)
        s.engine.startup_complete=False
        s.engine.startup()

    def status(self,s):
        code,result=s.engine.operator.workspace.request(dict(action='paired-status',spec=s.spec))
        self.assertEqual(code,200,result)
        return result

    def control(self,s,operation,command=None,proof=True):
        row=dict(action='paired-control',spec=s.spec,id=command or token_hex(16),operation=operation)
        if operation not in ('CHECK_RESUME','RESUME') or not proof:
            return s.engine.operator.workspace.request(row)
        with s.book.center.hold_live_legs(s.spec['legs'],challenge=challenge(s.spec)) as proofs:
            return s.engine.operator.workspace.request(dict(row,proofs=proofs))

    def test_projection_survives_account_invalidation_during_ledger_read(self):
        with self.active() as scene:
            engine = scene.engine
            read_orders = engine.store.load_order_snapshot

            def invalidate_accounts():
                orders = read_orders()
                fail_account_read(engine, scene.market, 'gate')
                return orders

            with patch.object(engine.store, 'load_order_snapshot', side_effect=invalidate_accounts):
                status = engine.projection()
            self.assertIsNone(status['balances'])
            self.assertIsNone(status['accountObservedAtMs'])
            self.assertFalse(status['writeEnabled'])
            self.assertEqual(engine.journal.halt_reason(), VENUE_UNCONFIRMED)
            self.assertEqual(scene.exchange.count_writes(), 0)

    def test_pre_wire_lease_failure_retries_same_owner_without_recording_a_halt(self):
        with self.active() as s:
            with patch.object(s.engine,'_trade',side_effect=ProductionBlocked(LEASE_TIMEOUT)):
                s.engine.tick(s.market.read())
            self.assertIsNone(s.engine.journal.halt_reason())
            self.assertEqual(s.engine.operator.preference(),'RUN')
            result=self.status(s)
            self.assertEqual((result['runIntent'],result['canCheckResume'],result['progress']['stage'],result['progress']['reason']),
                             ('RUN',False,'WAITING_CONNECTION',LEASE_TIMEOUT))
            self.assertEqual(s.exchange.count_writes(),0)
            s.engine.account_retry_at=0
            s.driver.renew()
            s.engine.tick(s.market.read())
            self.assertEqual(self.status(s)['progress']['stage'],'WAITING_SPREAD')
            s.market.low_edge=None
            for _ in range(4):
                s.driver.renew()
                s.engine.tick(s.market.read())
                if s.exchange.count_writes():
                    break
            self.assertEqual(s.exchange.count_writes(),2,(s.engine.state,s.engine.reason,s.engine.write_alert.record))
            self.assertEqual(s.engine.operator.configured()['version'],s.decision)

    def test_latched_history_survives_restart_and_only_full_owner_check_releases_it(self):
        with self.active() as s:
            s.engine.freeze(LEASE_TIMEOUT)
            self.restart(s)
            for _ in range(2): s.engine.tick(s.market.read())
            snapshot=self.status(s)
            self.assertEqual((snapshot['runIntent'],snapshot['canCheckResume'],snapshot['progress']['stage']),('RUN',True,'NEEDS_OWNER'))
            self.assertEqual(s.engine.journal.halt_reason(),LEASE_TIMEOUT)
            self.assertEqual(s.exchange.count_writes(),0)
            self.assertEqual(self.control(s,'RESUME')[0],409)
            self.assertEqual(self.control(s,'CHECK_RESUME',proof=False)[0],409)
            raw=dict(action='continue',id=token_hex(16),strategyVersion=s.decision,previousJob=s.decision)
            self.assertEqual(s.engine.operator.request(raw)[0],409)
            command=token_hex(16)
            self.assertEqual(self.control(s,'CHECK_RESUME',command)[0],202)
            s.driver.renew()
            s.engine.tick(s.market.read())
            final=self.control(s,'CHECK_RESUME',command)[1]
            self.assertEqual(final['status'],'COMPLETED',final)
            self.assertIsNone(s.engine.journal.halt_reason())
            self.assertEqual((s.engine.operator.preference(),s.engine.operator.configured()['version']),('RUN',s.decision))
            self.assertEqual(s.exchange.count_writes(),0)

    def test_rejected_checks_leave_the_halt_and_concurrent_operator_decision_in_place(self):
        for change in ('balance','unknown-order','new-halt','pause','stop','native-pause'):
            with self.subTest(change=change),self.active() as s:
                s.engine.freeze(LEASE_TIMEOUT)
                command=token_hex(16)
                self.assertEqual(self.control(s,'CHECK_RESUME',command)[0],202)
                s.driver.renew()
                if change=='balance':
                    s.exchange.balances['gate']['USDT']+=Decimal('1')
                elif change=='new-halt':
                    s.engine.freeze('PRODUCTION_ACCOUNT_LEDGER_MISMATCH')
                elif change=='native-pause':
                    self.assertEqual(s.engine.operator.request(dict(action='pause',id=token_hex(16)))[0],200)
                elif change in ('pause','stop'):
                    self.assertEqual(self.control(s,change.upper())[0],200)
                if change=='unknown-order':
                    respond=s.exchange.respond
                    def exchange_reply(venue,wire):
                        if venue=='gate' and '/spot/open_orders' in wire.url:
                            return [{'currency_pair':'OPENAI_USDT','total':1,'orders':[{'id':'foreign-order'}]}]
                        return respond(venue,wire)
                    with patch.object(s.exchange,'respond',side_effect=exchange_reply):
                        s.engine.tick(s.market.read())
                else:
                    s.engine.tick(s.market.read())
                final=self.control(s,'CHECK_RESUME',command)[1]
                self.assertEqual(final['status'],'BLOCKED',final)
                expected='PRODUCTION_ACCOUNT_LEDGER_MISMATCH' if change=='new-halt' else LEASE_TIMEOUT
                self.assertEqual(s.engine.journal.halt_reason(),expected)
                self.assertEqual(s.engine.operator.preference(),'PAUSED')
                if change in ('pause','stop','native-pause','new-halt'):
                    self.restart(s)
                    observed=self.status(s)
                    self.assertFalse(observed['canCheckResume'])
                    if change!='new-halt':
                        self.assertEqual(observed['runIntent'],'STOPPED' if change=='stop' else 'PAUSED')
                self.assertEqual(s.exchange.count_writes(),0)

    def test_halt_name_without_authenticated_run_to_freeze_history_is_insufficient(self):
        with self.active() as s:
            self.control(s,'PAUSE')
            s.store.add(HALT,b'"WORKSPACE_LEASE_EXPIRED"')
            self.assertFalse(self.status(s)['canCheckResume'])
            self.assertEqual(self.control(s,'CHECK_RESUME')[0],409)

    def test_idle_account_read_failure_requires_owner_confirmation_and_fresh_reconciliation(self):
        for venue in ('bitget','gate'):
            with self.subTest(venue=venue),self.active() as s:
                fail_account_read(s.engine,s.market,venue)
                self.assertEqual(s.engine.journal.halt_reason(),VENUE_UNCONFIRMED)
                self.restart(s)
                before=self.status(s)
                self.assertEqual((before['runIntent'],before['canCheckResume'],before['progress']['checkResumeVenue']),
                                 ('RUN',True,venue))
                self.assertEqual((s.engine.operator.preference(),s.exchange.count_writes()),('PAUSED',0))
                self.assertEqual(self.control(s,'RESUME')[0],409)
                self.assertEqual(self.control(s,'CHECK_RESUME',proof=False)[0],409)
                s.exchange.balances['gate']['USDT']+=Decimal('1')
                first=token_hex(16)
                self.assertEqual(self.control(s,'CHECK_RESUME',first)[0],202)
                s.driver.renew()
                s.engine.tick(s.market.read())
                refused=self.control(s,'CHECK_RESUME',first)[1]
                self.assertEqual((refused['status'],refused['code']),('BLOCKED','PRODUCTION_ACCOUNT_LEDGER_MISMATCH'))
                self.assertEqual((s.engine.journal.halt_reason(),s.engine.operator.preference()),(VENUE_UNCONFIRMED,'PAUSED'))
                s.exchange.balances['gate']['USDT']-=Decimal('1')
                second=token_hex(16)
                self.assertEqual(self.control(s,'CHECK_RESUME',second)[0],202)
                s.driver.renew()
                s.engine.tick(s.market.read())
                self.assertEqual(self.control(s,'CHECK_RESUME',second)[1]['status'],'COMPLETED')
                self.assertEqual(self.control(s,'CHECK_RESUME',first)[1],refused)
                self.assertEqual((s.engine.journal.halt_reason(),s.engine.operator.preference(),s.exchange.count_writes()),(None,'RUN',0))

    def test_only_the_causal_idle_account_read_in_a_legacy_audit_can_be_reviewed(self):
        captured=dict(venue='bitget',endpoint='/api/v3/account/info',method='GET',accountSnapshot=True,
                      httpStatus=None,retryableRead=False,failure='UNVERIFIED_RESPONSE')
        for changes,eligible in [({},True),({'venue':'gate','endpoint':'/api/v4/spot/accounts'},True),
                                 ({'method':'POST'},False),({'accountSnapshot':False},False),
                                 ({'endpoint':'/api/v3/trade/order-info'},False),({'httpStatus':403},False)]:
            with self.subTest(changes=changes),self.active() as s:
                s.store.audit('production_request_failure',dict(captured,**changes))
                with s.store.transaction():
                    s.store.add(HALT,b'"VENUE_REQUEST_UNCONFIRMED"')
                    s.store.set_gate(False,VENUE_UNCONFIRMED)
                    s.store.audit('production_halt',dict(reason=VENUE_UNCONFIRMED,activeGroup=False))
                s.engine.operator.pause(VENUE_UNCONFIRMED)
                # A subsequent successful snapshot or an unrelated account failure cannot
                # change which operation caused the historical stop.
                s.store.audit('production_request_failure',captured)
                self.assertEqual(self.status(s)['canCheckResume'],eligible)
                self.assertEqual(self.control(s,'CHECK_RESUME')[0],202 if eligible else 409)
                if not eligible:
                    s.engine.freeze('PRODUCTION_ACCOUNT_LEDGER_MISMATCH')
                    self.assertEqual(s.engine.journal.halt_reason(),VENUE_UNCONFIRMED)
                self.assertEqual(s.exchange.count_writes(),0)

    def test_account_read_proof_cannot_override_a_later_owner_pause_or_harder_halt(self):
        for change in ('pause','loss'):
            with self.subTest(change=change),self.active() as s:
                fail_account_read(s.engine,s.market,'bitget')
                command=token_hex(16)
                self.assertEqual(self.control(s,'CHECK_RESUME',command)[0],202)
                s.driver.renew()
                if change=='pause':
                    self.assertEqual(self.control(s,'PAUSE')[0],200)
                else:
                    s.engine.freeze('PRODUCTION_LOSS_LIMIT')
                s.engine.tick(s.market.read())
                self.assertEqual(self.control(s,'CHECK_RESUME',command)[1]['status'],'BLOCKED')
                self.assertFalse(self.status(s)['canCheckResume'])
                self.assertEqual((s.engine.operator.preference(),s.exchange.count_writes()),('PAUSED',0))

    def test_resolved_failed_check_requires_a_new_command_and_keeps_preexisting_settled_orders(self):
        with self.active() as s:
            s.market.low_edge=None
            s.driver.renew()
            s.engine.tick(s.market.read())
            self.assertEqual(s.exchange.count_writes(),2)
            self.assertIsNone(s.engine.journal.active())
            s.market.low_edge='800.01'
            s.engine.freeze(LEASE_TIMEOUT)
            first=token_hex(16)
            self.assertEqual(self.control(s,'CHECK_RESUME',first)[0],202)
            s.driver.renew()
            s.exchange.balances['gate']['USDT']+=Decimal('1')
            s.engine.tick(s.market.read())
            s.exchange.balances['gate']['USDT']-=Decimal('1')
            refused=self.control(s,'CHECK_RESUME',first)[1]
            self.assertEqual((refused['status'],refused['code']),('BLOCKED','PRODUCTION_ACCOUNT_LEDGER_MISMATCH'),refused)
            self.assertEqual(s.engine.journal.halt_reason(),LEASE_TIMEOUT)
            second=token_hex(16)
            self.assertEqual(self.control(s,'CHECK_RESUME',second)[0],202)
            s.driver.renew()
            s.engine.tick(s.market.read())
            self.assertEqual(self.control(s,'CHECK_RESUME',second)[1]['status'],'COMPLETED')
            self.assertEqual(self.control(s,'CHECK_RESUME',first)[1],refused)
            self.assertEqual(s.exchange.count_writes(),2)

    def test_owner_pause_or_another_halt_at_final_commit_cannot_be_cleared(self):
        for action in ('pause','new-halt'):
            with self.subTest(action=action),self.active() as s:
                s.engine.freeze(LEASE_TIMEOUT)
                command=token_hex(16)
                self.assertEqual(self.control(s,'CHECK_RESUME',command)[0],202)
                s.driver.renew()
                check=s.engine._final_market
                def after_risk_read(*args,**kwargs):
                    seen=check(*args,**kwargs)
                    if action=='pause':
                        self.assertEqual(self.control(s,'PAUSE')[0],200)
                    else:
                        s.engine.freeze('PRODUCTION_ACCOUNT_LEDGER_MISMATCH')
                    return seen
                with patch.object(s.engine,'_final_market',side_effect=after_risk_read):
                    s.engine.tick(s.market.read())
                self.assertEqual(self.control(s,'CHECK_RESUME',command)[1]['status'],'BLOCKED')
                self.assertEqual(s.engine.journal.halt_reason(),LEASE_TIMEOUT if action=='pause' else 'PRODUCTION_ACCOUNT_LEDGER_MISMATCH')
                self.assertEqual((s.engine.operator.preference(),s.exchange.count_writes()),('PAUSED',0))

    def test_lease_loss_after_possible_first_dispatch_stays_with_the_original(self):
        with self.active() as s:
            s.exchange.lost_ack=True
            s.market.low_edge=None
            s.driver.renew()
            s.engine.tick(s.market.read())
            group=s.engine.journal.active()
            self.assertIsNotNone(group)
            self.assertEqual(s.exchange.count_writes(),1)
            original=tuple(row['client_order_id'] for row in s.store.intentions())
            with patch.object(s.engine,'step',side_effect=ProductionBlocked(LEASE_TIMEOUT)):
                s.engine.tick(s.market.read())
            self.assertEqual(s.engine.journal.active()['group'],group['group'])
            self.assertEqual(s.engine.state,'ORDER_RECOVERY')
            self.assertIsNone(s.engine.journal.halt_reason())
            self.assertFalse(self.status(s)['canCheckResume'])
            self.assertEqual(self.control(s,'CHECK_RESUME')[0],409)
            self.assertEqual(tuple(row['client_order_id'] for row in s.store.intentions()),original)
            self.assertEqual(s.exchange.count_writes(),1)

    @unittest.skipUnless(os.name=='nt','Windows protected local worker')
    def test_windows_protected_owner_checks_restored_ledger_without_replacing_grant(self):
        from tests.openai_arbitrage.test_windows_workspace import WindowsWorkspaceTests
        fixture=WindowsWorkspaceTests()
        self.addCleanup(fixture.doCleanups)
        with fixture.setup_service(resting=True) as s:
            s.market.low_edge='800.00'
            decision,_=fixture.activate(s)
            with s.service.engine._tick_lock:
                s.service.engine.freeze(LEASE_TIMEOUT)
            s.service.close()
            svc=s.open()
            fixture.wait(lambda:svc.engine and svc.engine.startup_complete,service=svc)
            status=lambda:svc.request(dict(action='paired-status',spec=s.spec))[1]
            self.assertEqual((status()['progress']['stage'],status()['canCheckResume']),('NEEDS_OWNER',True))
            before=svc.engine.authority.owner_grant
            self.assertEqual(before['decision'],decision)
            command=token_hex(16)
            with s.book.center.hold_live_legs(s.spec['legs'],challenge=challenge(s.spec)) as proofs:
                row=dict(action='paired-control',spec=s.spec,operation='CHECK_RESUME',proofs=proofs,id=command)
                self.assertEqual(svc.request(row)[0],202)
            svc.driver.wake.set()
            def done():
                reply=svc.request(dict(action='paired-control-receipt',id=command))[1]
                receipt=reply.get('receipt') or {}
                if receipt.get('status')=='BLOCKED':
                    self.fail(receipt)
                return receipt.get('status')=='COMPLETED'
            fixture.wait(done,service=svc,limit=42)
            self.assertEqual(svc.request(row)[1]['status'],'COMPLETED')
            self.assertEqual(svc.engine.authority.owner_grant,before)
            self.assertEqual((svc.engine.operator.preference(),s.world.count_writes()),('RUN',0))

    @unittest.skipUnless(os.name=='nt','Windows protected release upgrade')
    def test_prepared_v1_authorized_v3_upgrade_preserves_exact_legs_and_v3_receipt(self):
        from experiments.openai_arbitrage.paired_workflow import policy
        from experiments.openai_arbitrage.production_controls import RECEIPT, canonical, read_control
        from experiments.openai_arbitrage.workspace_lease_recovery import historical_run
        from tests.openai_arbitrage.test_windows_upgrade_scope import PreviousReleaseTests
        previous=PreviousReleaseTests()
        previous.setUp()
        self.addCleanup(previous.doCleanups)
        with previous.old_scope(resting=True) as s:
            s.market.low_edge='800.00'
            previous.ready(s)
            s.spec=dict(s.spec,revision=3,name='本地所有者确认的第三版')
            decision=previous.activate(s,prepared=True)
            with s.service.engine._tick_lock:
                s.service.engine.freeze(LEASE_TIMEOUT)
            with previous.upgrade(s) as pool:
                svc=pool.primary
                e=svc.engine
                grant=e.authority.owner_grant
                self.assertEqual((e.authority.spec['revision'],grant['revision'],grant['decision']),(1,3,decision))
                fields=e.store.load()
                bound=e.operator.workspace.current(fields)
                rule=policy(e.operator.workspace,fields,bound)
                self.assertTrue(historical_run(e,fields,bound,rule))
                for key,value in [('accountId','another-account'),('credentialId','another-key'),('generation',911),('symbol','another-market')]:
                    wrong=deepcopy(e.authority.spec)
                    wrong['legs'][0][key]=value
                    marker=dict(e.authority.workspace_install,scopeDigest=challenge(wrong))
                    with patch.object(e.authority,'spec',wrong),patch.object(e.authority,'workspace_install',marker):
                        self.assertFalse(historical_run(e,fields,bound,rule),key)
                altered=read_control(fields,RECEIPT+decision)
                altered['request']['proofs']['gate']='00'*32
                self.assertFalse(historical_run(e,dict(fields,**{RECEIPT+decision:canonical(altered)}),bound,rule))
                status=svc.request(dict(action='paired-status',spec=s.spec))[1]
                self.assertTrue(status['canCheckResume'])
                command=token_hex(16)
                with s.book.center.hold_live_legs(s.spec['legs'],challenge=challenge(s.spec)) as proofs:
                    request=dict(action='paired-control',spec=s.spec,id=command,operation='CHECK_RESUME',proofs=proofs)
                    self.assertEqual(pool.driver.for_strategy(s.spec).request(request)[0],202)
                previous.harness.wait(lambda:(svc.request(dict(action='paired-control-receipt',id=command))[1].get('receipt') or
                                               {}).get('status')=='COMPLETED',service=svc,limit=45)
                self.assertEqual(e.authority.owner_grant,grant)
                self.assertEqual((e.operator.preference(),s.world.count_writes()),('RUN',0))
