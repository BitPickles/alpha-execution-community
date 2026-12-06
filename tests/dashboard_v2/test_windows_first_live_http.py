"""An empty Windows workbench reaches two captured venue orders through its actual owner HTTP routes."""
from contextlib import ExitStack, closing
from copy import deepcopy
from decimal import Decimal
import errno
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from secrets import token_hex
import socket
import shutil
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from account_center.service import AccountCenter
from account_center.vault import WindowsVault
from experiments.dashboard_v2 import m4_runtime, windows_owner
from experiments.dashboard_v2.operations_api import Operations
from experiments.dashboard_v2.server import account_strategy_choices
from experiments.dashboard_v2.windows_workspace_host import WindowsHost
from experiments.openai_arbitrage.windows_workspace import WindowsWorkspace
from monitoring.auth import Auth
from lib.local_paths import long_io
from experiments.openai_arbitrage.workspace_binding import specification
from integrations.nautilus.phase2.persistence import DurableNativeStore
from tests.openai_arbitrage import test_windows_workspace as native_cases
from tests.dashboard_v2.isolated_strategy_workbench import workbench
from tests.dashboard_v2.workbench_round_balances import check_rounds, check_unconfirmed_cancel


@unittest.skipUnless(os.name == 'nt', 'Windows local workbench')
class WindowsFirstLiveHttpTests(unittest.TestCase):
    wait = native_cases.WindowsWorkspaceTests.wait

    def test_finishing_stops_reads_and_only_the_next_start_records_changed_cash(self):
        workbench(exercise=check_rounds)

    def test_finish_waits_for_the_original_cancel_without_reading_balances_or_sending_another_order(self):
        workbench(exercise=check_unconfirmed_cancel)

    def test_owner_identity_reopens_in_a_long_windows_profile(self):
        if not windows_owner._interactive_owner():
            self.skipTest('requires a non-elevated active Windows desktop')
        with TemporaryDirectory() as tmp, ExitStack() as cleanup:
            root = Path(tmp)
            profile = root / ('local-profile-' * 7)
            long_io(profile).mkdir()
            cleanup.callback(shutil.rmtree, long_io(profile))
            home = profile / ('local-data-' * 7)
            workspace = root / 'test-workspace'
            with patch.object(windows_owner, '_known_folder', return_value=home):
                path, _ = windows_owner._location(workspace)
                self.assertGreater(len(str(path)), 260)
                token = windows_owner.workspace_access(workspace, create=True)
                self.assertEqual(windows_owner.workspace_access(workspace, create=True), token)
                self.assertTrue(windows_owner.verify_owner(workspace, 'Bearer ' + token))

    def test_new_accounts_permissions_draft_owner_confirmation_and_two_native_legs(self):
        self._first_live(set_total=True)

    def test_omitted_total_reaches_the_native_approval_and_only_one_pair(self):
        self._first_live(set_total=False)

    def test_windows_incident_length_prepares_native_service_before_owner_confirmation(self):
        self._first_live(set_total=False, prepare_only=True)

    def _first_live(self, *, set_total, prepare_only=False):
        if not windows_owner._interactive_owner():
            self.skipTest('requires a non-elevated active Windows desktop')
        real_connect = socket.socket.connect
        with native_cases.WindowsWorkspaceTests.setup_service(self) as scene, ExitStack() as start:
            original_reply = scene.world.respond
            def exchange_reply(venue, wire):
                self.assertNotIn('/account/main_keys', wire.url)
                payload = original_reply(venue, wire)
                if venue == 'bitget' and '/api/v3/account/info' in wire.url:
                    payload['data']['permissions'].append('copy_futures_order')
                return payload
            start.enter_context(patch.object(scene.world, 'respond', side_effect=exchange_reply))
            root = scene.directory.parent
            operations_dir = root / 'empty-workbench'
            if not set_total:
                scene.world.balances['gate']['USDT'] += Decimal('0.000000000123456789')
            if prepare_only:
                operations_dir = root / ('w' * (178 - len(str(root)) - 1))
                staged = operations_dir / ('.native-prepare-' + 'a' * 32) / 'openai-production-native.sqlite3'
                self.assertEqual((len(str(staged)), len(str(staged) + '.writer.lock')), (260, 272))
                self.assertEqual(operations_dir.resolve().parent, root.resolve())
                start.callback(lambda: shutil.rmtree(long_io(operations_dir)) if long_io(operations_dir).exists() else None)
            operations = Operations(operations_dir)
            probes = []
            def provider(venue, profile, materials, *, operation):
                self.assertEqual(operation, 'verify')
                self.assertEqual(materials, scene.book.keys[venue])
                proof = deepcopy(scene.book.data[venue])
                probes.append(venue)
                if venue == 'gate':
                    proof['verification_checks'].update(permissions='PERMISSION_DENIED', trade={'spot': 'unknown'})
                    proof['permissions']['trade'] = 'unknown'
                else:
                    proof['verification_checks']['live_scope']['restricted'] = False
                return proof
            accounts = AccountCenter(root / 'empty-accounts', mode='PRIVATE_READONLY', auth=Auth(()), vault=WindowsVault(),
                provider=provider, strategies=account_strategy_choices, valuation=lambda *_: {})
            execution = WindowsWorkspace(operations_dir / 'protected-execution', accounts, scene.package,
                                         record_preparation=operations.live_strategies.record_preparation)
            scene.owner = execution
            start.callback(execution.close)
            start.enter_context(patch.object(windows_owner, '_known_folder', return_value=root))
            secret = windows_owner.workspace_access(operations_dir, create=True)
            start.callback(shutil.rmtree, long_io(root / 'AlphaExecutionCommunity'))
            host = WindowsHost(scene.package, execution, operations_dir, '7'*64)
            start.callback(host.group_ledger.close)
            server = start.enter_context(m4_runtime.make_m4_runtime_server(0, revision=scene.package.revision,
                operations=operations, account_center=accounts, workbench_platform=host, original_reads=host.reads))
            server.refresh_installed_runtime = lambda: host.attach(operations)
            execution.start()
            start.enter_context(operations.live_strategies.workers(server))
            port = server.server_port
            def local_only(client, address):
                if address != ('127.0.0.1', port):
                    raise AssertionError('this test only connects to its own loopback HTTP port')
                return real_connect(client, address)
            start.enter_context(patch.object(socket.socket, 'connect', new=local_only))
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            start.callback(thread.join, 3)
            start.callback(server.shutdown)
            browser = {'X-Dashboard-Request': 'browser', 'X-Alpha-Workspace-Owner': secret}
            def request(path, body=None, *, extra=None, expected=200):
                headers = dict(browser, **(extra or {}))
                if body is not None:
                    headers.update({'Origin': f'http://127.0.0.1:{port}', 'Content-Type': 'application/json'})
                with closing(HTTPConnection('127.0.0.1', port, timeout=8)) as connection:
                    connection.request('GET' if body is None else 'POST', path,
                                       None if body is None else json.dumps(body).encode(), headers)
                    reply = connection.getresponse()
                    result = json.loads(reply.read())
                    self.assertEqual(reply.status, expected, (path, result.get('error')))
                    if cookie := reply.getheader('Set-Cookie'):
                        browser['Cookie'] = cookie.split(';', 1)[0]
                    return result
            web = '/api/dashboard/v1/'
            api = '/api/operations/v1/live-strategies'
            connect = '/api/account-center/v1/accounts/connect'
            browser['X-Dashboard-CSRF'] = request(web + 'session')['csrf']
            self.assertEqual(request(api)['accounts'], [])
            legs = []
            for leg in scene.spec['legs']:
                venue = leg['venue']
                grant = request(web + 'confirm', {'path': connect})['confirmation']
                account = request(connect, dict(venue=venue, profile='unified' if venue == 'bitget' else 'standard',
                    name='新工作台 ' + venue, purpose='STRATEGY_REFERENCE', materials=scene.book.keys[venue]),
                    extra={'X-Dashboard-Confirm': grant, 'Idempotency-Key': token_hex(16)})
                legs.append(dict(leg, accountId=account['account']['id'], credentialId=account['credentials'][0]['id']))
            settings = scene.spec['settings'].copy()
            floor = '17.125' if set_total else '0'
            settings['hedgeFloorBp'] = floor
            if not set_total:
                del settings['totalCapitalUsdt']
                settings.pop('quoteByVenue')
                settings['riskLimits'] = dict(maxRoundLossUsdt='0', maxDailyLossUsdt='0')
            draft = request(api, dict(requestId=token_hex(16), name='本次空账户的双腿策略',
                templateId=scene.spec['templateId'], settings=settings))
            self.assertEqual({(leg['venue'],leg['credentialId']) for leg in draft['strategy']['legs']},
                             {(leg['venue'],leg['credentialId']) for leg in legs})
            self.assertEqual(draft['strategy']['settings']['totalCapitalUsdt'], settings.get('totalCapitalUsdt', ''))
            self.assertEqual(draft['entryPolicy']['type'], 'DYNAMIC_INVENTORY_BP')
            path = api + '/' + draft['strategy']['id']
            revision = {'revision': draft['strategy']['revision']}
            self.assertFalse(draft['canReview'])
            self.assertTrue(draft['canViewConfirmation'])
            self.assertIsNone(request(path + '/review', revision)['review'])
            if not set_total:
                independent_settings = dict(settings, buyOn=['gate'], quoteByVenue={'gate':'37'}, hedgeFloorBp='12.5')
                independent = request(api, dict(requestId=token_hex(16), name='另一份单向买入草稿',
                    templateId=scene.spec['templateId'], settings=independent_settings))['strategy']
                self.assertNotEqual(independent['id'], draft['strategy']['id'])
                self.assertEqual(independent['legs'], draft['strategy']['legs'])
                sheet = request(api + '/' + independent['id'] + '/review', {'revision':independent['revision']})
                self.assertTrue(sheet['canViewConfirmation'])
                self.assertEqual(sheet['strategy']['settings']['quoteByVenue'], {'bitget':'', 'gate':'37'})
                self.assertEqual(sheet['strategy']['settings']['hedgeFloorBp'], '12.5')
                self.assertEqual(request(path)['strategy'], draft['strategy'])
            self.assertEqual(scene.world.count_writes(), 0)
            self.assertCountEqual(probes, ['gate','bitget'])
            if prepare_only:
                reason = PermissionError(errno.EACCES,'private fixture text',str(staged) + '.writer.lock')
                with patch('experiments.openai_arbitrage.windows_workspace.DurableNativeStore',side_effect=reason):
                    failed = request(path + '/prepare',revision)['preparation']
                self.assertEqual((failed['status'],failed['code']), ('BLOCKED','PREPARATION_ACCESS_DENIED'))
                self.assertEqual(request(path)['preparation'], failed)
                self.assertNotIn('preparation',request(api+'/'+independent['id']))
                with operations.live_strategies.db.connect() as log:
                    entry = log.execute("""SELECT details FROM strategy_preparation_events
                        WHERE strategy_id=? AND revision=? AND status='BLOCKED'""",(draft['strategy']['id'],revision['revision'])).fetchone()
                details = json.loads(entry[0])
                self.assertTrue(details.pop('location'))
                self.assertEqual(details,dict(stage='ledger',errno=errno.EACCES,
                                                           errorType='PermissionError',pathLength=272))
                self.assertFalse(any(operations_dir.glob('.native-prepare-*')))
                with patch('experiments.openai_arbitrage.windows_workspace._markets',side_effect=TimeoutError('fixture')):
                    self.assertEqual(request(path+'/prepare',revision)['preparation']['status'],'PREPARING')
                    self.wait(lambda: (request(path).get('preparation') or {}).get('code')=='PREPARATION_TIMED_OUT',
                              service=execution)
                    self.wait(lambda: not execution.worker.is_alive(),service=execution)
                original_installation = execution.marker['id']
                self.assertEqual(scene.world.count_writes(),0)
            self.assertIn(request(path + '/prepare', revision)['preparation']['status'], ('PREPARING', 'READY'))
            self.wait(lambda: request(path)['canReview'], service=execution, limit=25)
            self.assertEqual(execution.engine.limits.total_capital is None, not set_total)
            if not set_total:
                self.assertIsNone(execution.engine.limits.bitget_quote)
                self.assertIsNone(execution.engine.limits.gate_quote)
                self.assertEqual(execution.engine.limits.max_daily_loss, 0)
            reviewed = request(path + '/review', revision)
            self.assertEqual(reviewed['runtimeHedge'],draft['entryPolicy']['hedge'])
            self.assertEqual(reviewed['runtimeHedge']['floorBp'],floor)
            estimate = reviewed['quotePreview']['directions'][0]
            self.assertEqual(estimate['buy_venue'],'gate')
            self.assertIsNotNone(estimate['netEdgeBp'])
            self.assertIsNotNone(estimate['inventoryThresholdBp'])
            review = reviewed['review']
            self.assertIsNotNone(review)
            self.assertEqual(scene.world.count_writes(), 0)
            if prepare_only:
                self.assertEqual(execution.marker['id'], original_installation)
                reported = execution.engine._local_opening()['gate']['balances']['USDT']['available']
                self.assertEqual(Decimal(reported), scene.world.balances['gate']['USDT'])
                self.assertNotIn('preparation', reviewed)
                self.assertEqual(execution.installation_state(specification(draft['strategy']))['code'], 'INSTALLED')
                self.assertTrue(execution.engine.startup_complete)
                with operations.live_strategies.db.connect() as log:
                    events = log.execute('SELECT status FROM strategy_preparation_events WHERE strategy_id=? ORDER BY seq',
                                         (draft['strategy']['id'],)).fetchall()
                self.assertEqual([r[0] for r in events], ['PREPARING','BLOCKED','PREPARING','BLOCKED','PREPARING','READY'])
                self.assertEqual(reviewed['strategy']['status'], 'DRAFT')
                self.assertFalse(execution.status()['liveEnabled'])
                self.assertFalse(execution.status()['writeEnabled'])
                staged.parent.mkdir()
                with closing(DurableNativeStore(execution.private.file(staged.name),read_only=True)) as source:
                    source.backup(staged)
                with closing(DurableNativeStore(staged,read_only=True)) as snapshot:
                    self.assertIn('openai:opening',snapshot.load())
                    self.assertFalse(snapshot.intentions())
                return
            decision = dict(revision, reviewId=review['id'])
            request(path + '/confirm', decision, expected=403)
            self.assertEqual(scene.world.count_writes(), 0)
            confirmation = {'X-Dashboard-Confirm': review['confirmation']}
            request(path + '/confirm', decision, extra=confirmation)
            self.wait(lambda: request(path)['strategy']['status'] == 'ACTIVE', service=execution)
            self.assertEqual(execution.engine.operator.configured()['settings']['hedgeFloorBp'],floor)
            request(path + '/confirm', decision, extra=confirmation)
            native = {'Authorization': 'Bearer ' + secret}
            self.wait(lambda: (request('/api/ledger', extra=native)['production']['groups'] or [{}])[0].get('status') == 'PAIRED',
                      service=execution, limit=20)
            ledger = request('/api/ledger', extra=native)['production']
            self.assertEqual({(o['venue'], o['side'], o['status']) for o in ledger['orders']},
                             {('gate','BUY','FILLED'), ('bitget','SELL','FILLED')})
            self.assertEqual((len(ledger['groups']), scene.world.count_writes()), (1, 2))
            self.assertEqual(operations.native_runtime.installation_id, execution.installation_id)
