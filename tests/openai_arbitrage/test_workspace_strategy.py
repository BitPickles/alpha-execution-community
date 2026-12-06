"""New selected accounts, a fresh protected worker journal, genuine operator decisions, captured exchange I/O."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from copy import deepcopy
import json
from pathlib import Path
from secrets import token_hex
import socket
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import time_ns
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from experiments.dashboard_v2.live_strategy_driver import LiveStrategyDriver, UnavailableLiveDriver
from experiments.openai_arbitrage.production_controls import OperatorControls, read_control, canonical, RECEIPT
from experiments.openai_arbitrage.production_journal import COMPLETED
from experiments.openai_arbitrage.production_policy import MARKETS
from experiments.openai_arbitrage.production_risk import ProductionBlocked
from experiments.openai_arbitrage.venue_execution import SignedSpotBridge
from experiments.openai_arbitrage.workspace_binding import NativeSigner, challenge, specification
from experiments.openai_arbitrage import workspace_channel
from monitoring.contracts import Problem
from scripts import run_openai_operator_m4 as broker
from tests.account_center import test_live_evidence as accounts
import test_production_service as native


class SelectedExchange(native.CapturedExchange):
    def __init__(self, saved):
        super().__init__()
        self.saved = saved

    def bridges(self, authority=None):
        bridges = super().bridges(authority)
        for venue, previous in list(bridges.items()):
            row = self.saved[venue]
            keys = dict(api_key=row['apiKey'],api_secret=row['secret'])
            if venue == 'bitget':
                keys['passphrase'] = row['passphrase']
            bridges[venue] = SignedSpotBridge(venue,previous.exchange,keys,authority=authority,
                                               capture=previous.capture,production=True)
        return bridges

    def respond(self, venue, wire):
        response = super().respond(venue,wire)
        if venue == 'gate' and '/account/main_keys' in wire.url:
            response[0]['key'] = self.saved['gate']['apiKey']
        if wire.url.endswith('/spot/fee') or '/spot/fee?' in wire.url:
            response['maker_fee'] = '0'
        if '/account/fee-rate' in wire.url:
            response['data']['makerFeeRate'] = '0'
        return response


class WorkspaceStrategyTests(unittest.TestCase):
    @contextmanager
    def scenario(self):
        book = accounts.LiveEvidenceTests()
        book.setUp()
        self.addCleanup(book.doCleanups)
        for leg in book.legs:
            leg['symbol'] = MARKETS[leg['venue']]
        book.data['gate']['verification_checks']['live_scope']['pairs'] = [MARKETS['gate']]
        with book.center.store.connect(write=True) as db:
            db.execute('UPDATE credentials SET next_verify_at=0')
        for leg in book.legs:
            book.retest(leg)
        spec = specification(dict(id='ls-'+token_hex(16),name='新建现货策略',revision=1,templateId='openai-spot-inventory',
                        legs=book.legs, settings=dict(buyOn=['gate'],maxLegUsdt='18', totalCapitalUsdt='1000',
                        quoteByVenue={'bitget':'285','gate':'250'},riskLimits=dict(
                        maxExposureUsdt='180',maxRoundLossUsdt='5',maxDailyLossUsdt='20'))))
        ids = {v:row['identity']['uid'] for v,row in book.data.items()}
        markets, exchange = native.CapturedMarkets(), SelectedExchange(book.keys)
        service = native.ContinuousServiceTests()
        with TemporaryDirectory() as name, patch.object(native,'IDS',ids), service._authorized_runtime(
                name,exchange,markets) as (store,engine):
            service._managed_runtime(engine)
            authority = engine.authority
            authority.grant.update(source=token_hex(32),revision=token_hex(20),runtime=token_hex(32))
            authority.workspace_install = dict(strategyId=spec['id'],strategyRevision=1,scopeDigest=challenge(spec))
            from experiments.openai_arbitrage.workspace_signing import SignerLease,issue
            authority.signing_lease = SignerLease(challenge(spec),ids,{v:b.workspace_signer for v,b in engine.bridges.items()},
                                                 lambda row:issue(book.center,spec,row))
            authority.owner_grant = None
            grant = Path(name) / 'synthetic-owner-grant'
            def load_grant():
                if not grant.exists():
                    raise ProductionBlocked('PRODUCTION_MANAGED_GRANT_UNVERIFIED')
                authority.owner_grant = json.loads(grant.read_text())
            authority.load_managed_grant = load_grant
            def permit(review, identifier):
                return dict(action='workspace-grant-check', id=identifier, review=review,
                            **{key:authority.grant[key] for key in ('source','revision','runtime')})
            def authorize(review,identifier):
                with engine.operator.workspace.grant_permit(permit(review,identifier)):
                    grant.write_text(json.dumps(dict(review=review,id=identifier)))
                return dict(status='AUTHORIZED')
            request = lambda row: engine.operator.workspace.request(row)
            driver = LiveStrategyDriver(book.center,request,authorize,lambda _:dict(code='INSTALLED'),lambda _:None)
            engine.startup()
            self.assertEqual(engine.operator.preference(), 'PAUSED')
            self.assertEqual(exchange.count_writes(),0)
            self.assertFalse(grant.exists())
            self.assertEqual(engine.native_startup,'SEEDED_FROM_SIGNED_GET')
            yield SimpleNamespace(driver=driver, engine=engine, store=store, spec=spec, book=book, grant=grant,
                                  market=markets, exchange=exchange,permit=permit)

    def test_new_strategy_real_native_receipt_replay_restart_and_two_guarded_writes(self):
        with self.scenario() as s:
            driver, engine, spec = s.driver,s.engine,s.spec
            identifier = token_hex(16)
            review = driver.inspect(spec)
            self.assertEqual(review['state'],'READY',review)
            self.assertIsNone(driver.lookup(identifier))
            self.assertEqual(engine.operator.request(dict(action='continue',id=token_hex(16)))[0],409)
            self.assertEqual(driver.confirm(spec,identifier,review['scopeToken'])['status'],'PENDING')
            self.assertEqual(driver.confirm(spec,identifier,review['scopeToken']),driver.lookup(identifier))
            self.assertFalse(s.grant.exists())
            self.assertEqual(s.exchange.count_writes(),0)
            # Recreate both the ordinary product coordinator and native operator after the accepted reply was lost.
            engine.operator = OperatorControls(engine)
            engine.authority.bind_operator(engine.operator)
            self.assertTrue(driver.renew())
            self.assertTrue(s.grant.exists())
            engine.tick(s.market.read())
            self.assertEqual(driver.lookup(identifier)['status'],'ACTIVE',driver.lookup(identifier))
            self.assertEqual(driver.confirm(spec,identifier,review['scopeToken']),driver.lookup(identifier))
            self.assertEqual(engine.operator.configured()['version'],identifier)
            self.assertEqual(engine.operator.preference(),'RUN')
            self.assertTrue(driver.renew())
            engine.tick(s.market.read())
            self.assertEqual(s.exchange.count_writes(),2,engine.projection()['executionReason'])
            settled = [json.loads(raw) for key,raw in s.store.load().items() if key.startswith(COMPLETED)]
            self.assertEqual([row['outcome'] for row in settled],['PAIRED'])
            self.assertEqual(settled[0]['strategyVersion'],identifier)
            public = json.dumps([driver.lookup(identifier),engine.operator.status()])
            for value in [*s.book.keys['bitget'].values(),*s.book.keys['gate'].values()]:
                self.assertNotIn(value, public)
            self.assertEqual(s.exchange.count_writes(),2)

    def test_recorded_receipt_is_readable_while_an_operator_command_holds_the_lock(self):
        with self.scenario() as scene, ThreadPoolExecutor(1) as reader:
            identifier = token_hex(16)
            review = scene.driver.inspect(scene.spec)
            pending = scene.driver.confirm(scene.spec, identifier, review['scopeToken'])
            with scene.engine.operator.lock:
                receipt = reader.submit(scene.driver.lookup, identifier).result(timeout=5)
            self.assertEqual(receipt, pending)
            self.assertEqual(scene.exchange.count_writes(), 0)

    def test_receipt_with_correct_nonce_but_another_strategy_or_revision_is_never_active(self):
        with self.scenario() as s:
            command = token_hex(16)
            token = s.driver.inspect(s.spec)['scopeToken']
            s.driver.confirm(s.spec,command,token)
            s.driver.renew()
            s.engine.tick(s.market.read())
            saved = read_control(s.store.load(),RECEIPT+command)
            for changed in (dict(strategyId='ls-'+token_hex(16)),dict(strategyRevision=s.spec['revision']+1)):
                other = deepcopy(saved)
                other['result']['evidence'].update(changed)
                s.store.add(RECEIPT+command,canonical(other))
                with self.assertRaises(ValueError):
                    s.driver.lookup(command)
                with self.assertRaises(ValueError):
                    s.driver.confirm(s.spec,command,token)
            self.assertEqual(s.exchange.count_writes(),0)

    def test_changed_signer_scope_generation_and_wrong_once_refused(self):
        with self.scenario() as s:
            review = s.driver.inspect(s.spec)
            self.assertEqual(review['state'],'READY')
            old = s.engine.bridges['gate'].workspace_signer
            s.engine.bridges['gate'].workspace_signer = NativeSigner('gate',dict(api_key='different',api_secret='material'))
            self.assertEqual(s.driver.inspect(s.spec)['code'],'WORKSPACE_SIGNER_MISMATCH')
            denied = s.driver.confirm(s.spec,token_hex(16),review['scopeToken'])
            self.assertEqual(denied['status'],'BLOCKED')
            self.assertEqual(s.driver.lookup(denied['id']),denied)
            s.engine.bridges['gate'].workspace_signer = old
            wrong = deepcopy(s.spec)
            wrong['legs'][0]['generation'] += 1
            with self.assertRaises(Problem):
                s.driver.confirm(wrong,token_hex(16),review['scopeToken'])
            wrong = deepcopy(s.spec)
            wrong['settings']['totalCapitalUsdt'] = '99999'
            self.assertEqual(s.driver.inspect(wrong)['state'],'BLOCKED')
            with patch.object(s.driver,'request',return_value=(200,dict(id=token_hex(16),state='NOT_FOUND',receipt=None))):
                with self.assertRaises(ValueError):
                    s.driver.lookup(token_hex(16))
            self.assertFalse(s.grant.exists())
            self.assertEqual(s.exchange.count_writes(),0)

    def test_pause_outstanding_seal_and_revoked_lease_before_first_send(self):
        with self.scenario() as s:
            review = s.driver.inspect(s.spec)
            identifier = token_hex(16)
            s.driver.confirm(s.spec,identifier,review['scopeToken'])
            with patch.object(s.driver,'authorize',return_value=dict(status='BLOCKED')):
                s.driver.renew()
            owner_review = s.engine.operator.workspace.current(s.store.load())['review']
            wrong = s.permit(owner_review,token_hex(16))
            with self.assertRaises(ProductionBlocked), s.engine.operator.workspace.grant_permit(wrong):
                self.fail('other origin')
            self.assertEqual(s.engine.operator.request(dict(action='pause',id=token_hex(16)))[0],200)
            with self.assertRaises(ProductionBlocked), s.engine.operator.workspace.grant_permit(s.permit(owner_review,identifier)):
                self.fail('late approval')
            self.assertEqual(s.driver.lookup(identifier)['status'],'BLOCKED')
            self.assertFalse(s.grant.exists())
            identifier = token_hex(16)
            s.driver.confirm(s.spec,identifier,review['scopeToken'])
            s.driver.renew()
            s.engine.tick(s.market.read())
            self.assertEqual(s.driver.lookup(identifier)['status'],'ACTIVE')
            gate = next(row for row in s.spec['legs'] if row['venue']=='gate')
            s.book.center.change_credential(accounts.OWNER,gate['accountId'],gate['credentialId'],'disable',{})
            with self.assertRaises(Problem):
                s.driver.renew()
            s.engine.tick(s.market.read())
            self.assertEqual(s.engine.reason,'WORKSPACE_LEASE_EXPIRED')
            self.assertIsNone(s.engine.journal.active())
            self.assertEqual(s.exchange.count_writes(),0)

    def test_unavailable_installation_never_claims_absent_receipt(self):
        driver = UnavailableLiveDriver()
        self.assertEqual(driver.inspect({})['code'],'INSTALL_PACKAGE_MISSING')
        self.assertNotIn('actionHref',driver.inspect({}))
        with self.assertRaises(RuntimeError):
            driver.lookup(token_hex(16))

    def test_prepared_draft_edited_before_first_activation_needs_new_review_within_sealed_limits(self):
        with self.scenario() as s:
            initial = s.driver.inspect(s.spec)
            edited = deepcopy(s.spec)
            edited['name'] = '重新核对的策略'
            self.assertEqual(s.driver.inspect(edited)['code'],'WORKSPACE_BINDING_CHANGED')
            edited['revision'] += 1
            edited['settings']['maxLegUsdt'] = '12'
            current = s.driver.inspect(edited)
            self.assertEqual(current['state'],'READY')
            self.assertNotEqual(current['scopeToken'],initial['scopeToken'])
            too_large = deepcopy(edited)
            too_large['settings']['quoteByVenue']['gate'] = '321'
            self.assertEqual(s.driver.inspect(too_large)['code'],'PRODUCTION_STRATEGY_SETTINGS_OUTSIDE_SCOPE')
            too_large = deepcopy(edited)
            too_large['settings']['riskLimits']['maxDailyLossUsdt'] = '21'
            self.assertEqual(s.driver.inspect(too_large)['code'],'WORKSPACE_SEALED_LIMITS_CHANGED')
            denied = s.driver.confirm(edited,token_hex(16),initial['scopeToken'])
            self.assertEqual(denied['status'],'BLOCKED')
            self.assertFalse(s.grant.exists())
            accepted = s.driver.confirm(edited,token_hex(16),current['scopeToken'])
            s.driver.renew()
            s.engine.tick(s.market.read())
            self.assertEqual(s.driver.lookup(accepted['id'])['status'],'ACTIVE')
            self.assertEqual(s.engine.operator.configured()['settings']['maxLegUsdt'],'12')

    def test_expiry_inside_final_native_commit_distinguishes_unsent_from_original_hedge(self):
        for expires_on in (1,2):
            with self.subTest(expires_on=expires_on), self.scenario() as s:
                decision = token_hex(16)
                review = s.driver.inspect(s.spec)
                s.driver.confirm(s.spec,decision,review['scopeToken'])
                s.driver.renew()
                s.engine.tick(s.market.read())
                dispatch = s.store.mark_dispatch_attempt
                def interrupt(identifier, **guards):
                    dispatch(identifier, **guards)
                    if s.exchange.count_writes() + 1 == expires_on:
                        s.engine.operator.workspace.lease = (decision,s.engine.clock()-1)
                with patch.object(s.store,'mark_dispatch_attempt',side_effect=interrupt):
                    s.engine.tick(s.market.read())
                self.assertIsNone(s.engine.journal.active())
                self.assertEqual(s.exchange.count_writes(),0 if expires_on==1 else 2)
                if expires_on==1:
                    self.assertEqual(s.engine.reason,'WORKSPACE_LEASE_EXPIRED')
                    self.assertFalse(any(row['dispatch_attempted'] for row in s.store.intentions()))
                else:
                    self.assertEqual(s.engine.exposure,0)

    def test_queued_order_uses_the_workspace_binding_and_settings_at_dispatch_commit(self):
        from experiments.openai_arbitrage.workspace_operator import BINDING
        for change,reason in (('binding','WORKSPACE_BINDING_CHANGED'),('hedge-binding','WORKSPACE_BINDING_CHANGED'),
                              ('version','PRODUCTION_STRATEGY_SETTINGS_CHANGED'),('settings','PRODUCTION_STRATEGY_SETTINGS_CHANGED')):
            with self.subTest(change=change),self.scenario() as s:
                review=s.driver.inspect(s.spec)
                s.driver.confirm(s.spec,token_hex(16),review['scopeToken'])
                s.driver.renew()
                s.engine.tick(s.market.read())
                operator=s.engine.operator
                record=s.engine.journal.record_wire_attempt
                def commit_after_change(order,**options):
                    if change=='hedge-binding' and s.exchange.count_writes()==0:
                        return record(order,**options)
                    if change in ('binding','hedge-binding'):
                        current=operator.workspace.current(s.store.load())
                        s.store.add(BINDING,canonical(dict(current,decision=token_hex(16))))
                    else:
                        settings=operator.configured()
                        if change=='version':
                            settings['version']=token_hex(16)
                        else:
                            settings['settings']['maxLegUsdt']='11'
                        operator.save_settings(settings['version'],settings['scope'],settings['settings'])
                    return record(order,**options)
                with patch.object(s.engine.journal,'record_wire_attempt',side_effect=commit_after_change) as attempt:
                    s.engine.tick(s.market.read())
                self.assertTrue(attempt.called)
                sent_before_change = 1 if change=='hedge-binding' else 0
                self.assertEqual(s.exchange.count_writes(),sent_before_change)
                self.assertEqual(sum(row['dispatch_attempted'] for row in s.store.intentions()),sent_before_change)
                self.assertEqual(s.engine.journal.halt_reason() if sent_before_change else s.engine.reason,reason)

    def test_replacement_signer_cannot_be_used_for_second_leg_of_confirmed_original(self):
        with self.scenario() as s:
            decision = token_hex(16)
            s.driver.confirm(s.spec,decision,s.driver.inspect(s.spec)['scopeToken'])
            s.driver.renew()
            s.engine.tick(s.market.read())
            send = s.engine._dispatch
            def change_signer(order, check):
                if s.exchange.count_writes()==1:
                    s.engine.bridges['gate'].workspace_signer = NativeSigner('gate',dict(api_key='wrong',api_secret='signer'))
                send(order,check)
            with patch.object(s.engine,'_dispatch',side_effect=change_signer):
                s.engine.tick(s.market.read())
            self.assertEqual(s.exchange.count_writes(),1)
            self.assertEqual(s.engine.journal.active()['strategyVersion'],decision)
            self.assertEqual(s.engine.journal.halt_reason(),'WORKSPACE_SIGNER_MISMATCH')

    def test_account_revocation_after_first_fill_blocks_old_key_before_hedge_or_original_get(self):
        from experiments.openai_arbitrage.venue_execution import Route
        for action in ('disable','replace'):
            with self.subTest(action=action),self.scenario() as s:
                decision = token_hex(16)
                s.driver.confirm(s.spec,decision,s.driver.inspect(s.spec)['scopeToken'])
                s.driver.renew()
                s.engine.tick(s.market.read())
                sent_at_revoke = []
                dispatch = s.engine._dispatch
                def change(order,check):
                    result = dispatch(order,check)
                    if s.exchange.count_writes()==1 and not sent_at_revoke:
                        leg = next(row for row in s.spec['legs'] if row['venue']=='gate')
                        materials = {'materials':{'apiKey':token_hex(16),'secret':token_hex(24)}} if action=='replace' else {}
                        s.book.center.change_credential(accounts.OWNER,leg['accountId'],leg['credentialId'],action,materials)
                        sent_at_revoke.append(len(s.exchange.calls))
                    return result
                with patch.object(s.engine,'_dispatch',side_effect=change):
                    s.engine.tick(s.market.read())
                self.assertEqual(s.exchange.count_writes(),1)
                self.assertEqual(s.engine.journal.active()['strategyVersion'],decision)
                self.assertIsNone(s.engine.journal.halt_reason())
                with self.assertRaisesRegex(ProductionBlocked,'WORKSPACE_CREDENTIAL_SIGNING_REQUIRED'):
                    s.engine.bridges['gate']._call(Route('GET','/spot/fee',{'currency_pair':MARKETS['gate']}))
                self.assertEqual(len(s.exchange.calls),sent_at_revoke[0])

    def test_scope_specific_local_signing_proof_rejects_stale_replies_other_operators_and_expired_dispatch(self):
        from experiments.openai_arbitrage import workspace_signing as signing
        from experiments.openai_arbitrage.production_local import send_json,receive_json
        with self.scenario() as s,closing(socket.socket()) as server:
            server.bind(('127.0.0.1',0))
            server.listen(4)
            server.settimeout(.1)
            scope=challenge(s.spec)
            done, allowed=Event(),Event()
            replies=[]
            def call(row):
                with closing(socket.create_connection(server.getsockname(),timeout=1)) as stream:
                    send_json(stream,row)
                    response=receive_json(stream,1024)
                    replies.append(response)
                    return response
            with patch.object(signing,'_worker',side_effect=lambda _:allowed.is_set()):
                worker=Thread(target=signing._serve,args=(server,done,s.book.center,lambda:s.spec,scope))
                worker.start()
                try:
                    lease=signing.SignerLease(scope,s.engine.ids,{v:b.workspace_signer for v,b in s.engine.bridges.items()},call)
                    with self.assertRaisesRegex(ProductionBlocked,signing.SIGNING_REQUIRED):
                        lease.check()
                    allowed.set()
                    lease.check()
                    lease.at_dispatch()
                    self.assertEqual(set(replies[0]),{'nonce','expiresAtMs','scope','proofs'})
                    self.assertEqual(set(replies[0]['proofs']),{'gate','bitget'})
                    lease.until=0
                    with self.assertRaisesRegex(ProductionBlocked,signing.SIGNING_REQUIRED):
                        lease.at_dispatch()
                    self.assertEqual(len(replies),1)
                    lease.exchange=lambda _:replies[0]
                    with self.assertRaisesRegex(ProductionBlocked,signing.SIGNING_REQUIRED):
                        lease.check()
                    lease.scope=token_hex(32)
                    lease.exchange=call
                    with self.assertRaisesRegex(ProductionBlocked,signing.SIGNING_REQUIRED):
                        lease.check()
                    self.assertEqual(len(replies),1)
                finally:
                    done.set()
                    worker.join(2)
                self.assertFalse(worker.is_alive())

    def test_local_root_grant_socket_requires_origin_pending_receipt_and_preserves_old_behavior(self):
        with self.scenario() as s, TemporaryDirectory() as area, closing(socket.socket()) as server:
            decision = token_hex(16)
            authority = s.engine.authority
            root = Path(area)
            grant = dict(authority.grant,scope=MARKETS)
            op = s.engine.operator.workspace
            server.bind(('127.0.0.1',0))
            server.listen(8)
            server.settimeout(.1)
            stop = Event()
            worker=Thread(target=workspace_channel._serve,args=(server, stop, op.request, lambda _:'broker',op.grant_permit))
            worker.start()
            self.addCleanup(worker.join,2)
            self.addCleanup(stop.set)
            @contextmanager
            def connected(_channel):
                with closing(socket.create_connection(server.getsockname(),timeout=1)) as stream:
                    yield stream
            def write(file,data,*_):
                with file.open('xb') as opened:
                    opened.write(data)
            deploy = SimpleNamespace(installation=lambda _:(511,515,{}),sealed=SimpleNamespace(write_file=write),
                   STATE=root,_control_lock=nullcontext,_once_stopped=lambda:None,_stopped=lambda:None,
                   _verified_daemon=lambda _:(None,None,grant),encode=lambda row:json.dumps(row).encode(),
                   read_file=lambda *a,**k:json.dumps(dict(sourceRevision=grant['revision'],gateKeyScope='VERIFIED',
                     writeEnabled=False,lastSampleAtMs=time_ns()//1_000_000)).encode())
            (root/'technical-evidence.json').write_text(json.dumps(dict(source=grant['source'],runtime=grant['runtime'])))
            (root/'operator-limits.json').write_text(json.dumps(authority.operating_limits))
            (root/'workspace-install.json').write_text('{}')
            with patch.object(workspace_channel.WorkerChannel,'connected',connected),patch.object(broker,'ROOT',root), \
                    patch.object(broker,'BASE',root),patch.object(broker,'load_deploy',return_value=deploy), \
                    patch.object(broker,'root_file',side_effect=lambda path,_:path.read_bytes()):
                raw_review = s.driver.inspect(s.spec)
                s.driver.confirm(s.spec,decision,raw_review['scopeToken'])
                native_review = op.current(s.store.load())['review']
                call = dict(action='workspace-authorize',review=native_review,id=decision)
                self.assertEqual(broker._activation(dict(action='authorize',review=native_review))['status'],'BLOCKED')
                self.assertEqual(broker._activation(call)['status'],'BLOCKED')  # No active account reservation.
                with patch.object(s.driver,'authorize',return_value=dict(status='BLOCKED')):
                    s.driver.renew()
                self.assertEqual(broker._activation(dict(call,id=token_hex(16)))['status'],'BLOCKED')
                self.assertFalse((root/'owner-grant.json').exists())
                self.assertEqual(broker._activation(call)['status'],'AUTHORIZED')
                saved=(root/'owner-grant.json').read_bytes()
                self.assertEqual(broker._activation(call)['status'],'AUTHORIZED')
                self.assertEqual(s.engine.operator.request(dict(action='pause',id=token_hex(16)))[0],200)
                self.assertEqual(broker._activation(call)['status'],'BLOCKED')
                self.assertEqual((root/'owner-grant.json').read_bytes(),saved)
