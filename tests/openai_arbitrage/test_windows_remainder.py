"""Use the Windows workspace, two selected synthetic accounts and the captured final signed transport."""
from contextlib import contextmanager
from decimal import Decimal
import json
import os
from secrets import token_hex
from threading import Event
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from experiments.openai_arbitrage.production_journal import COMPLETED
from tests.openai_arbitrage import test_windows_workspace as native


def recovery_plan(service):
    return (service.status().get('operator') or {}).get('recovery') or {}


@contextmanager
def partial_pair(case, *, small=False,reverse=False):
    with case.setup_service() as scene:
        if small:
            scene.spec['settings']['maxLegUsdt'] = '8'
        if reverse:
            scene.spec['settings']['buyOn'] = ['bitget']
            scene.market.reverse = True
            scene.world.balances['bitget']['PREOPAI'] = Decimal('0.05')
            scene.world.balances['gate']['OPENAI'] = Decimal('0.3')
        scene.world.second_partial = True
        decision, _ = case.activate(scene)
        case.wait(lambda: scene.world.count_writes()==2 and
                  (recovery_plan(scene.service).get('minLegUsdt') if small else recovery_plan(scene.service).get('review')),
                  service=scene.service)
        yield scene, decision


@contextmanager
def reversed_base_fee_pair(case):
    with case.setup_service() as scene:
        scene.spec['settings']['buyOn'] = ['bitget']
        scene.market.reverse = scene.world.second_partial = True
        scene.world.balances['bitget']['PREOPAI'] = Decimal('0.05')
        scene.world.balances['gate']['OPENAI'] = Decimal('0.3')
        scene.world.gate_fee = Decimal('0.003')
        transport = scene.network.respond
        def fill_with_base_fee(venue,wire):
            response = transport(venue,wire)
            if venue=='bitget' and wire.method=='POST':
                order_id = response[1]['data']['orderId']
                scene.world.orders[order_id][1][0]['feeDetail'] = [dict(feeCoin='PREOPAI',fee='0.00003')]
                scene.world.balances[venue]['PREOPAI'] -= Decimal('0.00003')
            return response
        with patch.object(scene.network,'respond',side_effect=fill_with_base_fee):
            decision,_ = case.activate(scene)
            case.wait(lambda:recovery_plan(scene.service).get('reason')=='PRODUCTION_REMAINDER_NO_EXACT_QUANTITY',
                      service=scene.service)
            yield scene,decision


@unittest.skipUnless(os.name=='nt','Windows owner and signing protection')
class RemainderRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.case = native.WindowsWorkspaceTests()
        self.addCleanup(self.case.doCleanups)

    def test_owner_takes_fill_and_total_tracks_external_manual_hedge_after_restart(self):
        from types import SimpleNamespace
        from experiments.openai_arbitrage.windows_workspaces import StrategyDrivers
        for partial in (False,True):
            with self.subTest(partial=partial), self.case.setup_service() as scene:
                scene.world.gate_no_fill=not partial
                scene.world.second_partial=partial
                self.case.activate(scene)
                service=scene.service
                driver=StrategyDrivers(SimpleNamespace(for_strategy=lambda _:service))
                def status():
                    return driver.strategy_balance(scene.spec)
                def ready():
                    state=status()
                    return state if (scene.world.count_writes()==2 and (state['handoff'] or {}).get('review')
                        and state['netExposure'] and service.engine.journal.halt_reason()) else None
                original=self.case.wait(ready,service=service)
                handoff=original['handoff']
                qty=Decimal(handoff['quantity'])
                self.assertLess(qty,0)
                self.assertEqual(Decimal(original['netExposure']['quantity']),qty)
                writes=scene.world.count_writes()
                job=dict(action='retain-exposure',id=token_hex(16),strategy=scene.spec['id'],
                         revision=scene.spec['revision'],review=handoff['review'])
                self.assertEqual(driver.strategy_balance(scene.spec,dict(job,review='f'*64))[0],409)
                self.assertEqual(driver.strategy_balance(scene.spec,job)[0],202)
                result=self.finish(service,job)
                self.assertEqual(result['status'],'DONE',result)
                self.assertIsNone(service.engine.journal.active())
                self.assertEqual(driver.strategy_balance(scene.spec,job)[0],200)
                self.assertEqual(Decimal(status()['netExposure']['quantity']),qty)
                scene.service.close()
                scene.world.balances['gate']['OPENAI']-=qty
                scene.world.balances['gate']['USDT']+=qty*Decimal(750)
                service=scene.open()
                self.case.wait(lambda:service.engine and service.engine.startup_complete,service=service)
                self.assertIsNone(status()['handoff'])
                self.assertEqual(Decimal(status()['netExposure']['quantity']),0)
                self.assertEqual(scene.world.count_writes(),writes)

    def finish(self, service, request):
        def final():
            receipt = service.receipt(request['id']).get('receipt') or {}
            return receipt if receipt.get('status') in ('DONE','BLOCKED') else None
        return self.case.wait(final,service=service)

    def submit_when_idle(self, service, request):
        def submit():
            response = service.operator(request)
            return None if response[0]==409 and response[1].get('reason')=='ACTION_IN_PROGRESS' else response
        return self.case.wait(submit,service=service)

    @staticmethod
    def request(plan):
        return dict(action='recover',id=token_hex(16),group=plan['group'],review=plan['review'])

    def test_only_owner_reviewed_verified_remainder_survives_restart_and_duplicate_decisions(self):
        with partial_pair(self.case) as (scene,decision):
            plan = recovery_plan(scene.service)
            request = self.request(plan)
            self.assertEqual((plan['firstFilled'],plan['secondFilled'],plan['quantity']),('0.0230','0.0115','0.0115'))
            scene.service.close()
            scene.known = False
            service = scene.open()
            self.case.wait(lambda:service.engine and service.engine.startup_complete,service=service)
            self.case.wait(lambda:recovery_plan(service).get('group')==plan['group'],service=service)
            self.assertFalse(recovery_plan(service).get('review'))
            self.assertIsNone(service.status()['exposureQuantity'])
            self.assertEqual(service.operator(request)[0],409)
            self.assertEqual(scene.world.count_writes(),2)
            scene.known = True
            checked = dict(action='check-original',group=plan['group'],id=token_hex(16))
            accepted = self.submit_when_idle(service,checked)
            self.assertEqual(accepted[0],202,accepted)
            self.assertEqual(self.finish(service,checked)['status'],'DONE')
            latest = self.case.wait(lambda:recovery_plan(service) if recovery_plan(service).get('review') else None,
                                    service=service)
            self.assertEqual(latest['review'],request['review'])
            for changed in (dict(request,group='grp-'+'a'*20),dict(request,review='0'*64),
                            {k:v for k,v in request.items() if k!='review'}):
                self.assertEqual(service.operator(changed)[0],409)
            native_settled, publish_job = Event(),Event()
            finish = service.engine.finish_gate_buy_recovery
            def after_settlement(approval):
                facts = finish(approval)
                native_settled.set()
                if not publish_job.wait(10):
                    raise AssertionError('test did not release the settlement capture')
                return facts
            with patch.object(service.engine,'finish_gate_buy_recovery',side_effect=after_settlement):
                try:
                    self.assertEqual(service.operator(request)[0],202)
                    self.assertEqual(service.operator(request)[0],200)
                    self.assertEqual(service.operator(dict(request,review='1'*64))[1]['reason'],'ACTION_ID_CONFLICT')
                    self.case.wait(native_settled.is_set,service=service)
                    earliest = service.receipt(request['id'])['receipt']
                    self.assertEqual(earliest['status'],'DONE')
                    self.assertEqual(service.operator(request),(200,earliest))
                finally:
                    publish_job.set()
                self.case.wait(lambda:not service.engine.operator.busy,service=service)
            final = self.finish(service,request)
            self.assertEqual(final['status'],'DONE',final)
            self.assertEqual(earliest,final)
            self.assertTrue({'depth','maxNotionalUsdt','feeCurrency','takerRate'} <= final['evidence'].keys())
            self.assertEqual(final['evidence']['exposureQuantity'],'0')
            with service.engine.operator.lock:
                self.assertEqual(service.operator(request),(200,final))
            service.close()
            service = scene.open()
            self.case.wait(lambda:(service.status().get('operator') or {}).get('preference')=='PAUSED',service=service)
            self.assertEqual(service.operator(request)[1],service.receipt(request['id'])['receipt'])
            self.assertEqual(service.receipt(request['id'])['receipt'],earliest)
            self.assertEqual(service.status()['operator']['preference'],'PAUSED')
            self.assertEqual(service.driver.lookup(decision)['status'],'ACTIVE')
            ledger = service.ledger()['production']
            self.assertEqual((len(ledger['groups']),ledger['groups'][0]['status'],ledger['totalOrders']),(1,'PAIRED',3))
            self.assertEqual(sorted(row['filledQty'] for row in ledger['orders']),['0.0115','0.0115','0.0230'])
            self.assertEqual(scene.world.count_writes(),3)

    def test_lost_remainder_ack_is_only_reconciled_by_original_id_after_restart(self):
        with partial_pair(self.case) as (scene,_):
            service = scene.service
            request = self.request(recovery_plan(service))
            sent = Event()
            looked_up = []
            transport = scene.world.respond
            def lose_last_ack(venue,wire):
                path = urlsplit(wire.url).path
                if venue=='gate' and wire.method=='GET' and '/spot/orders/t-' in path:
                    token = path.split('/')[-1]
                    record, = [row for row in scene.world.orders.values() if row[2]==token]
                    looked_up.append(record[0]['id'])
                    return record[0]
                reply = transport(venue,wire)
                if wire.method=='POST' and scene.world.count_writes()==3:
                    scene.known = False
                    sent.set()
                    raise TimeoutError()
                return reply
            with (patch.object(scene.world,'respond',side_effect=lose_last_ack),
                  patch('experiments.openai_arbitrage.production_run.RECOVERY_RETRY_MS',0)):
                self.assertEqual(service.operator(request)[0],202)
                self.case.wait(sent.is_set,service=service)
                service.close()
                service = scene.open()
                self.case.wait(lambda:service.engine and service.engine.startup_complete,service=service)
                self.assertFalse(recovery_plan(service).get('review'))
                self.assertEqual(service.operator(request)[0],200)
                self.assertEqual(service.operator(dict(request,id=token_hex(16)))[0],409)
                self.assertEqual(scene.world.count_writes(),3)
                scene.known = True
                final = self.finish(service,request)
                self.assertEqual(final['status'],'DONE',final)
                self.assertEqual((final['evidence']['originalSecondFilled'],final['evidence']['quantity']),
                                 ('0.0115','0.0115'))
                self.assertIsNone(service.engine.journal.active())
                self.assertEqual(scene.world.count_writes(),3)
                self.assertEqual(set(looked_up),{'1003'})

    def test_expired_consent_and_price_each_stop_writes_before_transport(self):
        with partial_pair(self.case) as (scene,_):
            service = scene.service
            terms = recovery_plan(service)
            expired = self.request(terms)
            original = service.engine._operator_recover
            def resume_after_expiry(job):
                with patch.object(service.engine,'clock',return_value=job['createdAtMs']+60_000):
                    return original(job)
            with patch.object(service.engine,'_operator_recover',side_effect=resume_after_expiry):
                accepted = self.submit_when_idle(service,expired)
                self.assertEqual(accepted[0],202,accepted)
                self.assertEqual(self.finish(service,expired)['reason'],'PRODUCTION_REMAINDER_CONFIRMATION_EXPIRED')
            self.assertEqual(scene.world.count_writes(),2)
            scene.market.low_edge = '799.00'  # Buy side is now 800, above the owner's original cap of 750.
            request = self.request(terms)
            accepted = self.submit_when_idle(service,request)
            self.assertEqual(accepted[0],202,accepted)
            self.assertEqual(self.finish(service,request)['reason'],'PRODUCTION_RECOVERY_BUY_DEPTH_INSUFFICIENT')
            self.assertEqual(scene.world.count_writes(),2)
    def test_key_revoked_after_consent_stops_recovery_before_transport(self):
        with partial_pair(self.case) as (scene,_):
            service = scene.service
            request = self.request(recovery_plan(service))
            leg = next(row for row in scene.spec['legs'] if row['venue']=='gate')
            recover = service.engine._operator_recover
            def revoke_before_dispatch(job):
                scene.book.center.change_credential(native.accounts.OWNER,leg['accountId'],leg['credentialId'],'disable',{})
                return recover(job)
            with patch.object(service.engine,'_operator_recover',side_effect=revoke_before_dispatch):
                accepted = self.submit_when_idle(service,request)
                self.assertEqual(accepted[0],202,accepted)
                self.assertEqual(self.finish(service,request)['reason'],'WORKSPACE_CREDENTIAL_SIGNING_REQUIRED')
            self.assertEqual(scene.world.count_writes(),2)

    def test_terminal_unfilled_remainder_consumes_the_only_additional_attempt(self):
        with partial_pair(self.case) as (scene,_):
            service = scene.service
            request = self.request(recovery_plan(service))
            scene.world.gate_no_fill = True
            self.assertEqual(service.operator(request)[0],202)
            self.assertEqual(self.finish(service,request)['reason'],'PRODUCTION_RECOVERY_BUY_EXPOSURE_REMAINS')
            self.case.wait(lambda:recovery_plan(service).get('action')=='ATTEMPT_CONSUMED',service=service)
            self.assertEqual(service.operator(dict(request,id=token_hex(16)))[0],409)
            self.assertEqual(service.operator(request)[0],200)
            self.assertEqual(scene.world.count_writes(),3)
            self.assertLess(service.engine.exposure,0)

    def test_verified_residual_below_minimum_is_disclosed_without_an_approval(self):
        with self.case.setup_service() as scene:
            scene.spec['settings']['maxLegUsdt']='8'
            scene.world.second_partial=True
            self.case.activate(scene)
            service=scene.service
            def insufficient():
                plan = recovery_plan(service)
                return plan if plan.get('reason')=='PRODUCTION_REMAINDER_BELOW_MINIMUM' else None
            plan = self.case.wait(insufficient,service=service)
            self.assertEqual(Decimal(plan['notionalUsdt']),Decimal(plan['quantity'])*Decimal(plan['limit']))
            self.assertEqual(plan['minLegUsdt'],'5')
            self.assertFalse(plan['canTakeOver'])
            self.assertLess(Decimal(plan['notionalUsdt']),Decimal(plan['minLegUsdt']))
            self.assertEqual(Decimal(service.status()['exposureQuantity']),-Decimal(plan['quantity']))
            self.assertNotIn('review',plan)
            refused = service.operator(dict(action='recover',id=token_hex(16),group=plan['group']))
            self.assertEqual((refused[0],refused[1]['reason']),(409,plan['reason']))
            self.assertEqual(scene.world.count_writes(),2)
            scene.known = False
            read = dict(action='check-original',group=plan['group'],id=token_hex(16))
            self.assertEqual(service.operator(read)[0],202)
            self.case.wait(lambda:recovery_plan(service).get('action')=='QUERY_ONLY',service=service)
            stale = recovery_plan(service)
            self.assertFalse(any(key in stale for key in ('reason','minLegUsdt','notionalUsdt','review')))
            self.assertIsNone(service.status()['exposureQuantity'])
            self.assertEqual(scene.world.count_writes(),2)

    def test_signed_reverse_base_fee_keeps_exact_exposure_without_rounding_or_expanding(self):
        with reversed_base_fee_pair(self.case) as (scene,_):
            service = scene.service
            plan = recovery_plan(service)
            self.assertEqual({key:Decimal(plan[key]) for key in ('firstFilled','secondFilled','originalRemainingCap',
                              'quantityGrid','netBuyFactor','netRemaining','sellBaseFee','buyBaseFee')},
                             {key:Decimal(value) for key,value in dict(firstFilled='0.0230',secondFilled='0.0115',
                              originalRemainingCap='0.0115',quantityGrid='0.0001',netBuyFactor='1',
                              netRemaining='0.01153',sellBaseFee='0',buyBaseFee='0.00003').items()})
            self.assertNotIn('quantity',plan)
            self.assertNotIn('review',plan)
            for action in ('recover','take-over'):
                response = service.operator(dict(group=plan['group'],id=token_hex(16),action=action))
                self.assertEqual((response[0],response[1]['reason']),(409,plan['reason']))
            self.assertEqual(service.status()['exposureQuantity'],'-0.01153')
            transport = scene.network.respond
            def conflicting_fee(venue,wire):
                status,data = transport(venue,wire)
                if venue=='bitget' and urlsplit(wire.url).path.endswith('/fills'):
                    page=data['data']
                    rows=[dict(row,feeDetail=[dict(feeCoin='PREOPAI',fee='0.00004')]) for row in page['list']]
                    data=dict(data,data=dict(page,list=rows))
                return status,data
            with patch.object(scene.network,'respond',side_effect=conflicting_fee):
                check = dict(action='check-original',group=plan['group'],id=token_hex(16))
                self.assertEqual(service.operator(check)[0],202)
                self.case.wait(lambda:recovery_plan(service).get('action')=='QUERY_ONLY',service=service)
            stale = recovery_plan(service)
            self.assertFalse(any(key in stale for key in ('reason','netRemaining','quantity','buyBaseFee','review')))
            self.assertIsNone(service.status()['exposureQuantity'])
            self.assertEqual(scene.world.count_writes(),2)

    def test_final_windows_dispatch_checks_consent_and_selected_key_after_the_durable_attempt(self):
        for interruption in ('deadline','revocation'):
            with self.subTest(interruption=interruption), partial_pair(self.case) as (scene,_):
                service = scene.service
                engine = service.engine
                request = self.request(recovery_plan(service))
                auth = engine.authority
                issued = auth.remainder_transport_diagnostics
                def at_process_launch():
                    transport = issued()
                    final = transport.diagnostics.before_send
                    def interrupt():
                        record = engine.journal.active()['recoveryBuy']
                        self.assertEqual((record['requestId'],len(engine.journal.recovery_orders())),(request['id'],3))
                        if interruption=='deadline':
                            when = auth.recovery_buy['acceptedAtMs']+60_000
                            with patch.object(engine,'clock',return_value=when):
                                final()
                        else:
                            leg = next(row for row in scene.spec['legs'] if row['venue']=='gate')
                            scene.book.center.change_credential(native.accounts.OWNER,leg['accountId'],leg['credentialId'],
                                                                'disable',{})
                            # Isolate revocation from expiry of the separately tested market-data lease.
                            with patch.object(engine,'clock',return_value=auth.recovery_buy['dispatchWindow'][0]):
                                final()
                    transport.diagnostics.before_send = interrupt
                    return transport
                with patch.object(auth,'remainder_transport_diagnostics',side_effect=at_process_launch):
                    self.assertEqual(service.operator(request)[0],202)
                    result = self.finish(service,request)
                self.assertEqual(result['reason'],'PRODUCTION_REMAINDER_DISPATCH_STOPPED',result)
                blocked = self.case.wait(lambda:recovery_plan(service).get('remainderDispatchBlocked'),service=service)
                expected = ('PRODUCTION_REMAINDER_CONFIRMATION_EXPIRED' if interruption=='deadline'
                            else 'WORKSPACE_CREDENTIAL_SIGNING_REQUIRED')
                self.assertEqual(blocked,expected)
                self.assertFalse(recovery_plan(service).get('remainderSubmitted'))
                self.assertEqual(scene.world.count_writes(),2)
                self.assertEqual(service.operator(dict(request,id=token_hex(16)))[0],409)
                self.assertEqual(service.operator(request),(200,result))
                if interruption=='revocation':
                    self.assertFalse(recovery_plan(service).get('review'))
                    continue
                # A confirmed pre-process stop keeps a single native order and its wire body across restart.
                retained = engine.journal.active()['recoveryBuy']
                service.close()
                service = scene.open()
                def rereviewed():
                    plan = recovery_plan(service)
                    return plan if plan.get('review') and plan['review']!=request['review'] else None
                refreshed = self.case.wait(rereviewed,service=service)
                self.assertEqual((refreshed['quantity'],refreshed['limit']),('0.0115','750'))
                self.assertEqual(service.operator(dict(request,id=token_hex(16)))[0],409)
                renewed = self.request(refreshed)
                self.assertEqual(service.operator(renewed)[0],202)
                self.assertEqual(service.operator(renewed)[0],200)
                self.assertEqual(self.finish(service,renewed)['status'],'DONE')
                self.assertEqual(service.receipt(request['id'])['receipt'],result)
                closed = next(value for key,value in service.engine.store.load().items() if key.startswith(COMPLETED))
                final_order = json.loads(closed)['recoveryBuy']
                self.assertEqual((final_order['orderId'],final_order['wireSha256']),(retained['orderId'],retained['wireSha256']))
                self.assertEqual(final_order['requestId'],renewed['id'])
                self.assertEqual((scene.world.count_writes(),len(service.engine.store.intentions())),(3,3))

    def test_reversed_pair_rejects_conflicting_fills_and_counts_identical_replays_once(self):
        with self.case.setup_service() as scene:
            service = scene.service
            scene.spec['settings']['buyOn'] = ['bitget']
            scene.market.reverse = scene.world.second_partial = True
            scene.world.balances['bitget']['PREOPAI'],scene.world.balances['gate']['OPENAI'] = Decimal('0.05'),Decimal('0.3')
            self.case.activate(scene)
            self.case.wait(lambda:scene.world.count_writes()==2 and recovery_plan(service).get('review'),service=service)
            plan = recovery_plan(service)
            self.assertEqual(plan['venue'],'bitget')
            transport = scene.world.respond
            consistent = False
            def duplicate(venue,wire):
                data = transport(venue,wire)
                if venue=='bitget' and urlsplit(wire.url).path.endswith('/fills'):
                    page = data['data']
                    duplicate = [dict(row) if consistent else dict(row,execQty='0.0001') for row in page['list']]
                    return dict(data,data=dict(page,list=page['list']+duplicate))
                return data
            with patch.object(scene.world,'respond',side_effect=duplicate):
                request = self.request(plan)
                self.assertEqual(service.operator(request)[0],202)
                rejected = self.finish(service,request)
                self.assertEqual((rejected['status'],rejected['reason']),('BLOCKED','DUPLICATE_FILL_CONFLICT'))
                self.assertEqual(scene.world.count_writes(),2)
                consistent = True
                checked = dict(action='check-original',group=plan['group'],id=token_hex(16))
                self.assertEqual(service.operator(checked)[0],202)
                self.assertEqual(self.finish(service,checked)['status'],'DONE')
                request = self.request(plan)
                self.assertEqual(service.operator(request)[0],202)
                self.assertEqual(self.finish(service,request)['status'],'DONE')
            self.assertEqual(scene.world.count_writes(),3)
            self.assertEqual(service.ledger()['production']['groups'][0]['status'],'PAIRED')
