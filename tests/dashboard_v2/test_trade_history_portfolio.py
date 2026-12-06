from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from experiments.dashboard_v2.operations_source import LocalExecutionRuntime
from experiments.dashboard_v2.trade_history import history
from experiments.openai_arbitrage.production_controls import RECEIPT, canonical
from experiments.openai_arbitrage.production_dashboard import _trade_owner
from lib.pair_reservations import FundsUnavailable, PairReservations
from lib.workspace_trades import page, parse
from lib.settled_returns import DAY,HOUR,combine,summarize


class PortfolioTests(unittest.TestCase):
    def test_day_contributions_follow_settlement_time_including_unassigned_and_previous_read_day(self):
        midnight=90*DAY-8*HOUR
        a,b=dict(strategyId='one',name='更名前'),dict(strategyId='two',name='已暂停')
        before=summarize([(midnight-2,'18',a)],midnight-1,attributed=True)
        left=summarize([(midnight,'2.12',a),(midnight+3,'-.02',b)],midnight+4,attributed=True)
        right=summarize([(midnight+5,'-1',dict(a,name='更名后')),(midnight+6,'0.3',{})],midnight+7,attributed=True)
        portfolio=combine([before,left,right])
        values={r['strategyId']:(r['name'],r['netUsdt'],r['settledCount']) for r in portfolio['contributions']}
        self.assertEqual(values,{'one':('更名后','1.12',2),'two':('已暂停','-0.02',1),None:(None,'0.3',1)})
        self.assertEqual(portfolio['dailyNetUsdt'],'1.40')
        self.assertNotIn('contributions',combine([left,summarize([(midnight,'1')],midnight+4)]))

    def test_settled_returns_use_real_settlement_time_and_never_sum_account_cash(self):
        midnight=90*DAY-8*HOUR
        end=midnight+2*HOUR
        first=summarize([(end-40*DAY,'19.1'),(midnight-1,'11'),(midnight+2,'1.25')],end)
        second=summarize([(midnight+20,'-1'),(end-1,'2.05')],end)
        merged=combine([first,second])
        self.assertEqual((merged['openingUsdt'],merged['dailyNetUsdt'],merged['settledCount']),('19.1','2.30',5))
        self.assertEqual([p['netUsdt'] for p in merged['points']],['11','0.25','2.05'])
        self.assertIsNone(combine([first,None]))
        self.assertIsNone(summarize([(end+1,'100')],end))
        self.assertIsNone(summarize([(end,'NaN')],end))
    def test_concurrent_strategies_can_share_funds_and_cannot_spend_the_same_remainder(self):
        now = 1_800_000_000_000
        a,b = ('gate','account1','unified','USDT'),('bitget','account2','spot','OPENAI')
        costs = {a:'40',b:'2'}
        balances = {a:{'available':'100'},b:{'available':'5'}}
        with TemporaryDirectory() as directory:
            path = Path(directory)/'native-pair-reservations.db'
            workers = [PairReservations(path,clock=lambda:now) for _ in range(3)]
            def reserve(i):
                try:
                    return workers[i].reserve(str(i),'strategy-'+str(i),1,costs,balances,observed_at_ms=now)
                except FundsUnavailable as error:
                    return str(error)
            with ThreadPoolExecutor(3) as pool:
                results = list(pool.map(reserve,range(3)))
            winners = [i for i,r in enumerate(results) if isinstance(r,dict)]
            self.assertEqual(len(winners),2)
            self.assertIn('INSUFFICIENT_AVAILABLE_FUNDS',results)
            self.assertEqual(sum(bool(results[i]['low']) for i in winners),1)
            recovered = PairReservations(path,clock=lambda:now)
            i,j = winners
            self.assertTrue(recovered.reserve(str(i),'strategy-'+str(i),1,costs,balances,observed_at_ms=now)['reused'])
            # First hold is already reflected in available on both exchanges.
            actual = {a:{'available':'60','locks':{str(i):'40'}},b:{'available':'3','locks':{str(i):'2'}}}
            self.assertEqual(recovered.reserve('small','strategy-3',1,{a:'20',b:'1'},actual,observed_at_ms=now)['state'],'RESERVED')
            recovered.settle(str(j),reconciled_at_ms=now)
            with self.assertRaisesRegex(FundsUnavailable,'RECONCILIATION_REQUIRED'):
                recovered.reserve('later','strategy-4',1,costs,balances,observed_at_ms=now)
            with self.assertRaisesRegex(FundsUnavailable,'ALREADY_CONSUMED'):
                recovered.reserve(str(j),'strategy-'+str(j),1,costs,balances,observed_at_ms=now)

    def test_trade_owner_needs_original_successful_matching_version(self):
        command = 'd'*32
        sid = 'ls-'+'1'*32
        spec = dict(id=sid,revision=3,name='双腿',origin=dict(kind='MONITOR',id='m-'+'e'*32,version=2))
        request = dict(action='paired-bind',id=command,spec=spec)
        result = dict(action='paired-bind',status='DONE',id=command,
                      evidence=dict(strategyVersion=command,strategyId=sid,strategyRevision=3))
        def owner():
            return _trade_owner({RECEIPT+command:canonical(dict(request=request,result=result))},command)
        self.assertEqual(owner()['origin'],spec['origin'])
        self.assertEqual(owner()['strategyId'],sid)
        result['evidence']['strategyRevision'] = 4
        self.assertIsNone(owner())

    def test_trade_history_scope_and_cursor_are_enforced_before_rendering(self):
        sid,other = 'ls-'+'1'*32,'ls-'+'2'*32
        rows = [dict(id=f'grp-{i:020x}',atMs=999-i//3,strategyId=sid if i%2 else other,
                     status='PAIRED',name='saved') for i in range(80)]
        def reader(scope,anchor,group):
            selected = [r for r in rows if (scope=='all' or r['strategyId']==scope) and (not group or group==r['id'])]
            return page(selected,anchor)
        ops = SimpleNamespace(native_runtime=LocalExecutionRuntime('f'*32,lambda:{},read_trade_history=reader))
        server = SimpleNamespace(operations=ops)
        first = history(server,sid)
        second = history(server,sid,first['next'])
        self.assertEqual(len(first['rows'])+len(second['rows']),40)
        self.assertTrue(all(r['strategyId']==sid for r in first['rows']+second['rows']))
        self.assertFalse({r['id'] for r in first['rows']} & {r['id'] for r in second['rows']})
        self.assertEqual(history(server,sid,group=rows[0]['id'])['rows'],[])
        ops.native_runtime = LocalExecutionRuntime('f'*32,lambda:{},read_trade_history=lambda *_:page(rows))
        rejected = history(server,sid)
        self.assertEqual((rejected['coverage'],rejected['rows']),('UNAVAILABLE',[]))
        self.assertNotIn('ledgerConnection',rejected)
        ops.native_runtime = None
        disconnected = history(server)
        self.assertEqual((disconnected['coverage'],disconnected['ledgerConnection']),('UNAVAILABLE','NOT_CONNECTED'))
        server.paired_strategy_driver=SimpleNamespace(trade_history=reader)
        ops.native_runtime=SimpleNamespace()
        partial=history(server,sid)
        self.assertEqual(partial['coverage'],'UNAVAILABLE')
        self.assertNotIn('ledgerConnection',partial)
        self.assertEqual(partial['rows'],first['rows'])
        with self.assertRaises(ValueError):
            parse(['all','before','-1'])

    def test_unknown_original_times_stay_visible_and_page_after_known_trades(self):
        sid = 'ls-'+'1'*32
        rows = [dict(id=f'grp-{i:020x}',strategyId=sid,name='隔离回执',atMs=None,
                     status='RECOVERY_REQUIRED',evidenceStatus='INCOMPLETE') for i in range(44)]
        rows += [dict(id='grp-'+'f'*20,strategyId=sid,name='已核对交易',status='PAIRED',atMs=999)]
        def reader(scope,anchor,group):
            selected = [r for r in rows if r['strategyId']==scope and (not group or r['id']==group)]
            return dict(page(selected,anchor),coverage='UNAVAILABLE')
        ops = SimpleNamespace(native_runtime=LocalExecutionRuntime('f'*32,lambda:{},read_trade_history=reader),
                              live_strategies=SimpleNamespace(progress=lambda *_:{}))
        server = SimpleNamespace(operations=ops)
        first = history(server,sid)
        self.assertEqual((first['rows'][0]['atMs'],first['coverage']),(999,'UNAVAILABLE'))
        self.assertTrue(first['next'].startswith('0-grp-'))
        second = history(server,sid,first['next'])
        self.assertEqual(len(set(r['id'] for r in first['rows']+second['rows'])),len(rows))
        chosen = second['rows'][-1]
        self.assertEqual(history(server,sid,group=chosen['id'])['rows'],[chosen])
        self.assertIsNone(chosen['atMs'])
