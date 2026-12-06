from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from experiments.dashboard_v2.live_strategy_driver import LiveStrategyDriver
from experiments.openai_arbitrage.trade_denials import record,relay
from integrations.nautilus.phase2.persistence import DurableNativeStore


class TradeDenialDeliveryTests(unittest.TestCase):
    def test_only_confirmed_leg_denial_survives_restart_and_is_retried_with_original_generation(self):
        group = {'strategyVersion':'original'}
        leg = dict(venue='gate',accountId='ac-'+32*'a',credentialId='ak-'+32*'b',generation=3,
                   product='SPOT',symbol='OPENAI_USDT')
        bound = dict(decision='original',spec={'legs':[leg]})
        def source(store):
            operator=SimpleNamespace(store=store,workspace=SimpleNamespace(current=lambda _:bound),
                execution=SimpleNamespace(journal=SimpleNamespace(active=lambda **_:group)))
            return SimpleNamespace(operator=operator)
        queue={'action':'workspace-trade-denials'}
        with TemporaryDirectory() as root:
            path=Path(root)/'ledger.sqlite3'
            with closing(DurableNativeStore(path,initialize=True)) as store:
                authority=source(store)
                for code in ('403','FORBIDDEN','FOK_NOT_FILL'):
                    record(authority,'gate',code)
                record(authority,'bitget','40014')
                group['strategyVersion']='different'
                record(authority,'gate','READ_ONLY')
                self.assertEqual(relay(store,queue)[1]['rows'],[])
                group['strategyVersion']='original'
                for _ in range(2):
                    record(authority,'gate','READ_ONLY')
                self.assertEqual(len(relay(store,queue)[1]['rows']),1)
            with closing(DurableNativeStore(path)) as store:
                receiver=Mock(side_effect=[OSError('service unavailable'),True])
                driver=LiveStrategyDriver(SimpleNamespace(record_trade_denial=receiver),lambda row:relay(store,row),
                                          None,None,None)
                driver.sync_trade_denials()
                self.assertEqual(len(relay(store,queue)[1]['rows']),1)
                driver.sync_trade_denials()
                receiver.assert_called_with(leg['accountId'],leg['credentialId'],3,'SPOT','TRADE_DENIED',symbol='OPENAI_USDT')
                self.assertEqual(relay(store,queue)[1]['rows'],[])
