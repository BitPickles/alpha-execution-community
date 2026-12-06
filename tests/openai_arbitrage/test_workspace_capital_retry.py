"""Fresh selected accounts, native authorization and a price change between review and activation."""
from copy import deepcopy
from contextlib import ExitStack, closing
import ast
import json
import os
from pathlib import Path
from secrets import token_hex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments.openai_arbitrage.production_controls import RECEIPT, canonical, read_control
from experiments.openai_arbitrage.workspace_reconfiguration import preparation_state, replacement_state
from experiments.openai_arbitrage.workspace_binding import challenge
from integrations.nautilus.phase2.persistence import DurableNativeStore
from tests.openai_arbitrage import test_windows_workspace as fixtures


SOURCE = Path(__file__).resolve().parents[2]
DATABASE = 'openai-production-native.sqlite3'


def rejected_snapshot(case, path):
    with patch.object(sys,'path',[str(Path(__file__).parent), *sys.path]):
        from test_workspace_strategy import WorkspaceStrategyTests
    with WorkspaceStrategyTests.scenario(case) as s:
        prior = deepcopy(s.spec)
        prior['revision'] += 1
        prior['settings']['totalCapitalUsdt'] = '809'
        decision = token_hex(16)
        approval = s.driver.inspect(prior)
        case.assertEqual(approval['state'],'READY',approval)
        case.assertEqual(s.driver.confirm(prior,decision,approval['scopeToken'])['status'],'PENDING')
        s.driver.renew()
        s.market.low_edge = '799.00'
        s.engine.tick(s.market.read())
        case.assertEqual(s.driver.lookup(decision)['code'],'PRODUCTION_STRATEGY_CAPITAL_LIMIT')
        case.assertEqual(s.exchange.count_writes(),0)
        s.store.backup(path)
        return prior, decision, dict(s.engine.ids)


class NativeCapitalEvidenceTests(unittest.TestCase):

    def test_offline_service_preserves_denied_receipts_and_rejects_another_strategy(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            old, new = base/'original.sqlite3', base/'selected.sqlite3'
            prior, decision, accounts = rejected_snapshot(self,old)
            candidate = deepcopy(prior)
            candidate['revision'] += 1
            candidate['settings']['totalCapitalUsdt'] = ''
            with closing(DurableNativeStore(new,initialize=True)):
                pass
            script = Path(__file__).with_name('check_workspace_rotation.py')
            def check(spec, transfer, owners=accounts):
                cmd = [sys.executable,'-I','-B',str(script),str(SOURCE),str(old)]
                if transfer:
                    cmd.append(str(new))
                # The isolated Windows child also cold-loads the packaged native SDK.
                result = subprocess.run(cmd,input=canonical(dict(candidate=spec,scope=challenge(spec),
                                                                  accounts=owners,phase='DECLINED_EMPTY')),
                                        capture_output=True,timeout=45 if sys.platform=='win32' else 12,check=True)
                return json.loads(result.stdout)['ready']
            other = dict(candidate,id='ls-'+token_hex(16))
            self.assertFalse(check(other,True))
            self.assertFalse(check(candidate,True,dict(accounts,gate='00000000')))
            with closing(DurableNativeStore(new,read_only=True)) as fresh:
                self.assertEqual(fresh.load(),{})
            self.assertTrue(check(candidate,True))
            self.assertTrue(check(candidate,True))
            with closing(DurableNativeStore(old,read_only=True)) as archive, closing(DurableNativeStore(new,read_only=True)) as fresh:
                self.assertEqual(fresh.load()[RECEIPT+decision],archive.load()[RECEIPT+decision])
                self.assertFalse(fresh.intentions() or fresh.load_orders() or fresh.load_accounts())



@unittest.skipUnless(os.name=='nt', 'Windows current-user execution service')
class WorkspaceCapitalRetryTests(unittest.TestCase):
    wait = fixtures.WindowsWorkspaceTests.wait

    def open(self):
        return self.enterContext(fixtures.WindowsWorkspaceTests.setup_service(self))

    def prepare(self, scene, total):
        scene.spec['settings'].update(totalCapitalUsdt=total, quoteByVenue={'bitget':'40','gate':'30'},
                                      riskLimits=dict(maxExposureUsdt='50',maxRoundLossUsdt='2',maxDailyLossUsdt='5'))
        self.assertEqual(scene.service.driver.prepare(scene.spec)['status'],'PREPARING')
        self.wait(lambda:scene.service.installation_id and scene.service.engine and scene.service.engine.startup_complete,
                  service=scene.service)

    def declined(self, scene):
        self.prepare(scene,'345')
        service = scene.service
        accepted = self.wait(lambda: (r if (r:=service.driver.inspect(scene.spec))['state']=='READY' else None),service=service)
        before = service.engine.read_book
        def repriced():
            scene.market.low_edge = '799.00'
            return before()
        decision = token_hex(16)
        with patch.object(service.engine,'read_book',side_effect=repriced):
            self.assertEqual(service.driver.confirm(scene.spec,decision,accepted['scopeToken'])['status'],'PENDING')
            result = self.wait(lambda:(r if (r:=service.driver.lookup(decision))['status']=='BLOCKED' else None),service=service)
        self.assertEqual(result['code'],'PRODUCTION_STRATEGY_CAPITAL_LIMIT')
        self.assertEqual(scene.world.count_writes(),0)
        return decision, result

    def test_initial_review_prices_selected_pools_and_fails_closed_on_stale_marks(self):
        scene = self.open()
        self.prepare(scene,'100')
        service = scene.service
        result = self.wait(lambda:(r if (r:=service.driver.inspect(scene.spec))['code']=='PRODUCTION_STRATEGY_CAPITAL_LIMIT'
                                   else None),service=service)
        self.assertEqual(result['state'],'BLOCKED')
        self.assertIsNone(service.engine.authority.owner_grant)
        self.assertEqual(preparation_state(service.engine.store),'UNSTARTED')
        self.assertEqual(scene.world.count_writes(),0)
        limits = service.engine.authority.limits
        with patch.object(service.engine,'workspace_market',{'execution_fresh':False}):
            with self.assertRaisesRegex(RuntimeError,'WORKSPACE_CAPITAL_VALUATION_UNAVAILABLE'):
                service.engine.review_workspace_capital(scene.spec['settings'],limits)
        updated = deepcopy(scene.spec)
        updated['revision'] += 1
        updated['settings']['totalCapitalUsdt'] = ''
        self.assertEqual(service.driver.inspect(updated)['action'],'prepare')

    def test_declined_result_survives_corrected_cap_reprepare_restart_and_separate_owner_decision(self):
        scene = self.open()
        decision, result = self.declined(scene)
        service = scene.service
        self.assertEqual(preparation_state(service.engine.store),'DECLINED_EMPTY')
        revised = deepcopy(scene.spec)
        revised['revision'] += 1
        revised['settings'].update(totalCapitalUsdt='',quoteByVenue={'bitget':'39','gate':'25'})
        for field, value in (('maxLegUsdt','30'),('quoteByVenue',{'bitget':'41','gate':'20'})):
            other = deepcopy(revised)
            other['settings'][field] = value
            self.assertEqual(replacement_state(service.engine.store,other),'IN_USE')
        other = deepcopy(revised)
        other['legs'][0]['generation'] += 1
        self.assertEqual(replacement_state(service.engine.store,other),'IN_USE')
        store = service.engine.store
        key = RECEIPT + decision
        saved = read_control(store.load(),key)
        for state in ('CHECKING','WAITING','DONE','INTERRUPTED'):
            with patch.object(store,'load',return_value=dict(store.load(),**{
                    key:canonical(dict(saved,result=dict(saved['result'],status=state)))})):
                self.assertEqual(replacement_state(store,revised),'IN_USE')
        pause = token_hex(16)
        self.assertEqual(service.operator({'id':pause,'action':'pause'})[0],200)
        self.assertEqual(service.driver.inspect(revised)['action'],'prepare')
        self.assertEqual(service.driver.prepare(revised)['status'],'PREPARING')
        self.wait(lambda:service.installation_id and service.engine and service.engine.startup_complete,service=service)
        self.assertEqual(scene.world.count_writes(),0)
        service.close()
        restored = scene.open()
        ready = self.wait(lambda:(r if (r:=restored.driver.inspect(revised))['state']=='READY' else None),service=restored)
        self.assertIsNone(restored.engine.authority.owner_grant)
        self.assertEqual(restored.driver.lookup(decision),result)
        self.assertEqual(restored.receipt(pause)['receipt']['status'],'DONE')
        self.assertEqual(restored.engine.authority.operating_limits['quoteByVenue'],revised['settings']['quoteByVenue'])
        new_id = token_hex(16)
        self.assertEqual(restored.driver.confirm(revised,new_id,ready['scopeToken'])['status'],'PENDING')
        self.wait(lambda:restored.driver.lookup(new_id)['status']=='ACTIVE',service=restored)
        scene.market.low_edge = None
        self.wait(lambda:scene.world.count_writes()==2,service=restored)
        self.wait(lambda:restored.ledger()['production']['groups'][0]['status']=='PAIRED',service=restored)
        self.assertEqual((len(restored.ledger()['production']['groups']),restored.driver.lookup(decision)),(1,result))

    def test_reducing_the_selected_pools_within_sealed_cap_needs_only_new_confirmation(self):
        scene = self.open()
        decision, result = self.declined(scene)
        service = scene.service
        revised = deepcopy(scene.spec)
        revised['revision'] += 1
        revised['settings']['quoteByVenue'] = {'bitget':'15','gate':'15'}
        identity = service.installation_id
        review = self.wait(lambda:(r if (r:=service.driver.inspect(revised))['state']=='READY' else None),service=service)
        self.assertNotIn('action',review)
        self.assertEqual(service.driver.lookup(decision),result)
        new_id = token_hex(16)
        self.assertEqual(service.driver.confirm(revised,new_id,review['scopeToken'])['status'],'PENDING')
        self.wait(lambda:service.driver.lookup(new_id)['status']=='ACTIVE',service=service)
        self.assertEqual(service.installation_id,identity)
        self.assertEqual(scene.world.count_writes(),0)
