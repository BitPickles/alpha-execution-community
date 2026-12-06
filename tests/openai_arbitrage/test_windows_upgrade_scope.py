"""Preserve confirmed scopes and original orders across verified Windows releases."""
from contextlib import closing, contextmanager
from copy import deepcopy
from decimal import Decimal
import os
from secrets import token_hex
from threading import Event
from time import monotonic,sleep
import unittest
from unittest.mock import patch

from experiments.openai_arbitrage.production_controls import RECEIPT, STRATEGY_SETTINGS, canonical, group_alias, read_control
from experiments.openai_arbitrage.production_risk import ProductionBlocked
from experiments.openai_arbitrage.windows_authority import INSTALL, WINDOWS_GRANT, build_identity
from tests.openai_arbitrage.release_fixtures import PRODUCT_129, PRODUCT_130, PRODUCT_131, PRODUCT_132, PRODUCT_133, PRODUCT_134, PRODUCT_135, PRODUCT_136, PRODUCT_137, PRODUCT_138
from experiments.openai_arbitrage.windows_upgrade_scope import accepts_previous_build
from experiments.dashboard_v2.paired_driver import PairedStrategyDriver
from experiments.openai_arbitrage.workspace_binding import specification
from experiments.openai_arbitrage.windows_workspace import DATABASE
from experiments.openai_arbitrage.windows_workspaces import WindowsWorkspaces
from integrations.nautilus.phase2.persistence import DurableNativeStore
from tests.openai_arbitrage import test_windows_workspace as native
from tests.openai_arbitrage.test_windows_signed_transport import PackageFixture


@unittest.skipUnless(os.name=='nt','Windows DPAPI, native ledger and isolated signed transport')
class PreviousReleaseTests(unittest.TestCase):
    def setUp(self):
        from tests.openai_arbitrage.release_fixtures import PREVIOUS_BUILDS, PAIRED_BUILDS
        self.enterContext(patch('experiments.openai_arbitrage.windows_upgrade_scope.PREVIOUS_BUILDS', PREVIOUS_BUILDS))
        self.enterContext(patch('experiments.openai_arbitrage.windows_upgrade_scope.PAIRED_BUILDS', PAIRED_BUILDS))
        self.harness = native.WindowsWorkspaceTests()
        self.addCleanup(self.harness.doCleanups)

    @contextmanager
    def old_scope(self, *, build=PRODUCT_129, **options):
        with self.harness.setup_service(**options) as scene:
            previous = scene.package
            previous.revision,previous.source_digest = build['revision'],build['source']
            previous.runtime_digest,previous.technical_digest = build['runtime'],build['technical']
            yield scene

    @contextmanager
    def upgrade(self,scene,*,runtime=PRODUCT_129['runtime'],ready=True):
        scene.service.close()
        successor = PackageFixture()
        successor.runtime_digest = runtime
        scene.network.package = successor
        with closing(WindowsWorkspaces(scene.directory,scene.book.center,successor)) as pool:
            scene.owner = pool.primary
            pool.start()
            if ready:
                self.harness.wait(lambda:pool.primary.installation_id and pool.primary.engine and pool.primary.engine.startup_complete,
                                  service=pool.primary,limit=45)
            yield pool

    def ready(self,scene):
        service=scene.service
        self.assertEqual(service.driver.inspect(scene.spec)['code'],'INSTALL_REQUIRED')
        self.assertEqual(service.driver.prepare(scene.spec)['status'],'PREPARING')
        self.harness.wait(lambda:service.engine and service.engine.startup_complete,service=service,limit=45)
        self.assertIn(b'CURRENT_AUTHENTICATED_GET',service.engine.store.load()['openai:opening'])
        self.assertIsNone(service.engine.authority.owner_grant)
        self.assertEqual(service.engine.operator.preference(),'PAUSED')
        self.assertEqual(scene.world.count_writes(),0)
        return service.driver.inspect(scene.spec)

    def activate(self,scene,*,prepared=False):
        review=scene.service.driver.inspect(scene.spec) if prepared else self.ready(scene)
        self.assertEqual(review['state'],'READY',review)
        command=token_hex(16)
        self.assertEqual(scene.service.driver.confirm(scene.spec,command,review['scopeToken'])['status'],'PENDING')
        end=monotonic()+55
        result=None
        while monotonic()<end:
            try:
                result=scene.service.driver.lookup(command)
            except ValueError as error:
                if str(error)!='WORKSPACE_RECEIPT_UNVERIFIED':
                    raise
            if result and result['status']!='PENDING':
                break
            sleep(.6)
        self.assertIsNotNone(result)
        self.assertEqual(result['status'],'ACTIVE',result)
        return command

    def test_130_custom_pair_retains_original_approval_and_owner_pause_on_upgrade(self):
        self.assert_pair_upgrade(PRODUCT_130)

    def test_138_custom_pair_retains_original_approval_and_owner_pause_on_upgrade(self):
        self.assert_pair_upgrade(PRODUCT_138)

    def test_fill_hedge_upgrade_keeps_existing_strategy_and_pause(self):
        from tests.openai_arbitrage.release_fixtures import FILL_HEDGE_RC1
        self.assert_pair_upgrade(FILL_HEDGE_RC1)

    def test_owner_balance_upgrade_keeps_existing_strategy_and_pause(self):
        from tests.openai_arbitrage.release_fixtures import OWNER_BALANCE_RELEASE
        self.assert_pair_upgrade(OWNER_BALANCE_RELEASE)

    def test_1316_upgrade_preserves_existing_strategy_and_pause(self):
        from tests.openai_arbitrage.release_fixtures import LIFECYCLE_1316
        self.assert_pair_upgrade(LIFECYCLE_1316)

    def test_1317_upgrade_preserves_existing_strategy_and_pause(self):
        from tests.openai_arbitrage.release_fixtures import LIFECYCLE_1317
        self.assert_pair_upgrade(LIFECYCLE_1317)

    def test_1318_upgrade_preserves_finished_round_and_its_opening(self):
        from tests.openai_arbitrage.release_fixtures import ROUND_OPENING_1318
        self.assert_pair_upgrade(ROUND_OPENING_1318,operation='FINISH')

    def assert_pair_upgrade(self,build,*,operation='PAUSE'):
        from experiments.openai_arbitrage.owner_exposure import ROUND_OPENING
        with self.old_scope(build=build,resting=True) as scene:
            legs = [dict(l, marketId=l['venue']+'/SPOT/'+l['symbol'],
                         side='BUY' if l['venue']=='gate' else 'SELL') for l in scene.spec['legs']]
            spec = specification(dict(id=scene.spec['id'], revision=1, templateId='custom-two-leg',
                name='双腿策略', legs=legs, settings=dict(executionMode='ONE_SHOT',
                    sizing=dict(mode='QUANTITY_RATIO',firstQuantity='0.02',secondPerFirst='1'),
                    entry=dict(mode='FIXED_BP',minNetBp='900'),hedge={'minNetBp':'13'},
                    limits={'firstLegUsdt':'30','secondLegUsdt':'30'})))
            worker = scene.service
            driver = PairedStrategyDriver(scene.book.center,worker.driver)
            self.assertEqual(driver.prepare(spec)['status'],'PREPARING')
            self.harness.wait(lambda:worker.installation_state(spec)['code']=='INSTALLED',service=worker)
            review = driver.inspect(spec)
            self.assertEqual(review['state'],'READY',review)
            command = token_hex(16)
            self.assertEqual(driver.confirm(spec,command,review['scopeToken'])['status'],'PENDING')
            self.harness.wait(lambda:(driver.lookup(command) or {}).get('status')=='ACTIVE',service=worker)
            control=token_hex(16)
            self.assertEqual(driver.control(spec,operation,control)['status'],'COMPLETED')
            if operation=='FINISH':
                opening=worker.engine.store.load()[ROUND_OPENING]
            with self.upgrade(scene) as pool:
                current = pool.primary
                self.assertEqual(current.engine.authority.owner_grant['decision'],command)
                self.assertEqual(current.engine.operator.preference(),'PAUSED')
                self.assertIsNone(current.engine.journal.active())
                if operation=='FINISH':
                    run=PairedStrategyDriver(scene.book.center,current.driver).execution_for(spec)
                    self.assertEqual((run['state'],run['lifecycle']['id'],run['lifecycle']['phase']),('STOPPED',control,'DONE'))
                    self.assertEqual(current.engine.store.load()[ROUND_OPENING],opening)
                self.assertEqual(scene.world.count_writes(),0)

    def test_interrupted_preparation_can_only_seed_the_same_empty_ledger(self):
        with self.old_scope(resting=True) as scene:
            waiting=Event()
            def interrupted(resources,stop):
                waiting.set()
                stop.wait(8)
                raise ProductionBlocked('PRODUCTION_WORKER_STOPPING')
            with patch.object(native.runtime,'_markets',interrupted):
                self.assertEqual(scene.service.prepare(scene.spec)['status'],'PREPARING')
                self.assertTrue(waiting.wait(4))
                scene.service.close()
            with closing(DurableNativeStore(scene.directory/DATABASE,read_only=True)) as store:
                self.assertNotIn('openai:opening',store.load())
                self.assertEqual(store.intentions(),[])
            identity=scene.service.marker['id']
            with self.upgrade(scene) as pool:
                self.assertEqual(pool.primary.installation_id,identity)
                self.assertEqual(pool.primary.engine.native_startup,'SEEDED_FROM_SIGNED_GET')
                self.assertIsNone(pool.primary.engine.authority.owner_grant)
                self.assertEqual(scene.world.count_writes(),0)

    def test_prepared_scope_retains_accounts_and_journal_without_consent_or_an_order(self):
        with self.old_scope(resting=True) as scene:
            self.ready(scene)
            identity=scene.service.installation_id
            blob=(scene.directory/INSTALL).read_bytes()
            db=scene.directory/DATABASE
            inode=db.stat().st_ino
            scene.book.offset+=600_000
            try:
                self.assertTrue(all(scene.book.evidence(l)['ready'] for l in scene.book.legs))
            finally:
                scene.book.offset=0
            refreshes=len(scene.book.calls)
            with self.upgrade(scene) as pool:
                current=pool.primary
                self.assertEqual((current.installation_id,(scene.directory/INSTALL).read_bytes(),db.stat().st_ino),
                                 (identity,blob,inode))
                self.assertEqual(current.installation_state(scene.spec)['code'],'INSTALLED')
                self.assertEqual(pool.driver.inspect(scene.spec)['state'],'READY')
                self.assertIsNone(current.engine.authority.owner_grant)
                self.assertEqual(current.engine.operator.preference(),'PAUSED')
                self.assertIsNone(current.driver.lookup(token_hex(16)))
                self.assertEqual((len(scene.book.calls),scene.world.count_writes()),(refreshes,0))

    def test_active_partial_pair_reconciles_exact_originals_and_charges_the_prior_decision(self):
        with self.old_scope(resting=True) as scene:
            decision=self.activate(scene)
            old=scene.service.engine
            self.harness.wait(lambda:len(scene.world.operations)==2,service=scene.service)
            group=group_alias(old.journal.active()['group'])
            oid,row=next((i,r) for i,r in scene.world.live_orders.items() if scene.world._open(r))
            amount=scene.world._remaining(row)
            scene.world.fill(oid,amount/2)
            self.harness.wait(lambda:Decimal((old.hedge_progress or {}).get('confirmedHedgeFill','0'))==amount/2,service=scene.service)
            originals=[i['client_order_id'] for i in old.store.intentions()]
            approval=old.store.load()[WINDOWS_GRANT]
            at=len(scene.network.paths)
            with self.upgrade(scene) as pool:
                current=pool.group_workspace(group)
                self.assertIs(current,pool.primary)
                engine=current.engine
                self.assertEqual(engine.native_startup,'RESTORED_NATIVE_LEDGER')
                self.assertEqual(engine.authority.owner_grant['decision'],decision)
                self.assertEqual((engine.authority.owner_grant['build'],engine.store.load()[WINDOWS_GRANT]),(PRODUCT_129,approval))
                self.assertEqual(current.driver.lookup(decision)['strategyId'],scene.spec['id'])
                self.harness.wait(lambda:Decimal((engine.hedge_progress or {}).get('confirmedHedgeFill','0'))==amount/2,service=current)
                gets=scene.network.paths[at:]
                self.assertIn(('bitget','GET','/api/v3/trade/order-info'),gets)
                self.assertIn(('bitget','GET','/api/v3/trade/fills'),gets)
                self.assertIn(('gate','GET','/api/v4/spot/orders/'+oid),gets)
                self.assertIn(('gate','GET','/api/v4/spot/my_trades'),gets)
                self.assertEqual(engine.journal.active()['strategyVersion'],decision)
                scene.market.live=False
                scene.world.fill(oid,scene.world._remaining(row))
                self.harness.wait(lambda:not engine.journal.active(),service=current)
                product=current.ledger()['production']
                self.assertEqual([(g['id'],g['status']) for g in product['groups']],[(group,'PAIRED')])
                self.assertEqual(sum(len(r['fills']) for r in product['orders']),3)
                history=pool.trade_history(scene.spec['id'],group=group)
                self.assertEqual([(r['id'],r['strategyId']) for r in history['rows']],[(group,scene.spec['id'])])
                self.assertEqual([r['client_order_id'] for r in engine.store.intentions()],originals)
                self.assertEqual(len(scene.world.operations),2)

    def test_unknown_original_remains_unknown_and_never_replays_the_wire(self):
        with self.old_scope(lost=True) as scene:
            decision=self.activate(scene)
            self.harness.wait(lambda:scene.service.status().get('unfinishedPair'),service=scene.service)
            first=scene.service.engine.store.intentions()[0]['client_order_id']
            group=group_alias(scene.service.engine.journal.active()['group'])
            with self.upgrade(scene) as pool:
                current=pool.group_workspace(group)
                self.harness.wait(lambda:current.status().get('unfinishedPair'),service=current)
                observed=current.original_read(group,pool.package.revision)
                self.assertEqual(observed['status'],'OBSERVED',observed)
                self.assertNotEqual(observed['venues']['bitget']['orders'][0]['order']['state'],'VERIFIED')
                self.assertIsNone(current.status()['exposureUsdt'])
                self.assertEqual(current.engine.journal.active()['strategyVersion'],decision)
                self.assertEqual([r['client_order_id'] for r in current.engine.store.intentions()],[first])
                self.assertEqual(scene.world.count_writes(),1)

    def test_previous_stage_fingerprints_runtime_and_final_consent_are_independent_gates(self):
        with self.old_scope(resting=True) as scene:
            scene.market.low_edge='800.00'
            decision=self.activate(scene)
            with self.upgrade(scene,runtime='0'*64,ready=False) as unsupported:
                self.assertIsNone(unsupported.primary.engine)
                self.assertEqual(unsupported.driver.inspect(scene.spec)['code'],'WINDOWS_WORKSPACE_BUILD_CHANGED')
            new_package=PackageFixture()
            new_package.runtime_digest=PRODUCT_129['runtime']
            self.assertTrue(accepts_previous_build(PRODUCT_129,new_package))
            self.assertTrue(accepts_previous_build(PRODUCT_131,new_package))
            self.assertTrue(accepts_previous_build(PRODUCT_132,new_package))
            self.assertTrue(accepts_previous_build(PRODUCT_133,new_package))
            self.assertTrue(accepts_previous_build(PRODUCT_134,new_package))
            self.assertTrue(accepts_previous_build(PRODUCT_135,new_package))
            self.assertTrue(accepts_previous_build(PRODUCT_136,new_package))
            self.assertTrue(accepts_previous_build(PRODUCT_137,new_package))
            self.assertTrue(accepts_previous_build(PRODUCT_138,new_package))
            for field in PRODUCT_129:
                changed=dict(PRODUCT_129)
                changed[field]='0'*len(changed[field])
                self.assertFalse(accepts_previous_build(changed,new_package),field)
            with closing(DurableNativeStore(scene.directory/DATABASE)) as store:
                row=read_control(store.load(),RECEIPT+decision)
                row['result']['status']='WAITING'
                store.add(RECEIPT+decision,canonical(row))
            with self.upgrade(scene) as pool:
                current=pool.primary
                self.assertEqual(current.installation_state(scene.spec)['code'],'WORKSPACE_ORIGINAL_APPROVAL_UNVERIFIED')
                self.assertIsNone(current.engine.authority.owner_grant)
                with self.assertRaisesRegex(ProductionBlocked,'PRODUCTION_MANAGED_GRANT_UNVERIFIED'):
                    current.engine.authority.check_managed_build(require_grant=True)
                self.assertEqual(scene.world.count_writes(),0)

    def test_another_account_and_higher_budget_cannot_reuse_the_old_key_proofs(self):
        from experiments.openai_arbitrage.windows_upgrade_scope import original_approval
        from experiments.openai_arbitrage.workspace_binding import BINDING
        with self.old_scope(resting=True) as scene:
            scene.market.low_edge='800.00'
            self.ready(scene)
            scene.spec=dict(scene.spec,revision=2,name='本人在同一准备范围确认的下一版本')
            decision=self.activate(scene,prepared=True)
            with self.upgrade(scene) as pool:
                authority=pool.primary.engine.authority
                fields=pool.primary.engine.store.load()
                original=read_control(fields,BINDING)
                self.assertIsNotNone(authority.owner_grant)
                self.assertEqual((authority.spec['revision'],authority.owner_grant['revision']),(1,2))
                configured=read_control(fields,STRATEGY_SETTINGS)
                configured['settings']['buyOn']=['bitget','gate']
                self.assertFalse(original_approval(authority,fields|{STRATEGY_SETTINGS:canonical(configured)},original))
                for changed_field in ('accountId','totalCapitalUsdt','ownerProof'):
                    bound=deepcopy(original)
                    request=read_control(fields,RECEIPT+decision)
                    if changed_field=='accountId':
                        bound['spec']['legs'][0]['accountId']='ac-'+token_hex(16)
                    elif changed_field=='totalCapitalUsdt':
                        bound['spec']['settings']['totalCapitalUsdt']='1000000'
                    else:
                        request['request']['proofs']['gate']='0'*64
                    request['request']['spec']=bound['spec']
                    self.assertFalse(original_approval(authority,fields|{RECEIPT+decision:canonical(request)},bound),changed_field)
                self.assertEqual(build_identity(pool.package)['runtime'],PRODUCT_129['runtime'])
                self.assertEqual(scene.world.count_writes(),0)

    def test_old_incomplete_confirmation_requires_a_new_owner_review(self):
        with self.old_scope(resting=True) as scene:
            old=scene.service
            review=self.ready(scene)
            decision=token_hex(16)
            with patch.object(old.engine.operator.workspace,'run',side_effect=ProductionBlocked('WORKSPACE_AWAITING_OWNER_GRANT')):
                self.assertEqual(old.driver.confirm(scene.spec,decision,review['scopeToken'])['status'],'PENDING')
                old.close()
            with self.upgrade(scene) as pool:
                current=pool.primary
                def recorded_failure():
                    row=current.driver.lookup(decision)
                    return row if row and row['status']=='BLOCKED' else None
                receipt=self.harness.wait(recorded_failure,service=current,limit=35)
                self.assertIn(receipt['code'],('WORKSPACE_BINDING_CHANGED','PRODUCTION_START_REQUEST_EXPIRED'))
                self.assertIsNone(current.engine.authority.owner_grant)
                self.assertEqual(current.engine.operator.preference(),'PAUSED')
                self.assertEqual(scene.world.count_writes(),0)

    def test_disabled_original_credential_keeps_the_ledger_but_stops_all_signing(self):
        from tests.account_center.test_live_evidence import OWNER
        with self.old_scope(resting=True) as scene:
            scene.market.low_edge='800.00'
            self.activate(scene)
            scene.service.close()
            leg=next(l for l in scene.spec['legs'] if l['venue']=='gate')
            scene.book.center.change_credential(OWNER,leg['accountId'],leg['credentialId'],'disable',{})
            n=len(scene.network.paths)
            with self.upgrade(scene,ready=False) as pool:
                current=pool.primary
                self.harness.wait(lambda:current.failure=='WORKSPACE_PERMISSION_UNVERIFIED',service=current)
                self.assertIsNone(current.engine)
                self.assertTrue(current.private.file(DATABASE).is_file())
                self.assertIn('账户',current.installation_state(scene.spec)['message'])
                self.assertEqual((len(scene.network.paths),scene.world.count_writes()),(n,0))
