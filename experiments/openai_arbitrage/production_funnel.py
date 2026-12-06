"""Durable diagnostics, separate from the native order and risk decisions."""
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from lib.local_paths import long_io

from .production_journal import ACTIVE, COMPLETED
from .production_policy import DIRECTIONS


def direction(buy, sell):
    return buy+'->'+sell


def _label(value):
    return value if isinstance(value,str) and re.fullmatch('[A-Z][A-Z0-9_]{1,95}',value) else 'OBSERVATION_UNAVAILABLE'


def _increment(bucket, key):
    bucket[key] = bucket.get(key,0)+1


class OpportunityFunnel:
    """A window per sealed revision and mode, surviving work-process restarts."""

    def __init__(self, directory, revision, *, private_file=None):
        if not re.fullmatch('[0-9a-f]{40}',revision):
            raise ValueError('FUNNEL_REVISION_INVALID')
        self.revision = revision
        self.path = Path(directory)/('opportunity-funnel-'+revision+'.json')
        self.windows = {}
        self.current = None
        self.available = True
        try:
            if private_file is not None:
                private_file(self.path)
            flags = os.O_RDONLY | getattr(os,'O_NOFOLLOW',0) | getattr(os,'O_NONBLOCK',0)
            with os.fdopen(os.open(long_io(self.path),flags),'rb') as source:
                info = os.fstat(source.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>262_144
                        or private_file is None and (not hasattr(os,'getuid') or info.st_uid!=os.getuid()
                                                    or stat.S_IMODE(info.st_mode)!=0o600)):
                    raise ValueError('FUNNEL_FILE_UNVERIFIED')
                document = json.load(source)
                if document['revision']!=revision or type(document['windows']) is not dict:
                    raise ValueError('FUNNEL_FILE_UNVERIFIED')
                self.windows = document['windows']
        except FileNotFoundError:
            pass
        except (OSError,ValueError,KeyError,TypeError):
            self.available = False

    def begin(self, snapshot, at_ms, mode, market_reason):
        if not self.available:
            return
        self.current = dict(at=at_ms,key=snapshot.get('received_at_ms',at_ms),
                            fresh=snapshot['execution_fresh'],mode=mode,marketReason=market_reason,rows={})

    def observe(self, buy, sell, *, phase, terms=None, reason=None, risk_passed=False):
        if self.current is None:
            return
        fact = None if terms is None else dict(
            netBp=str(terms.net_edge_bp),thresholdBp=str(terms.inventory_threshold_bp),
            quantity=str(terms.canonical_quantity),buyPrice=str(terms.buy_price),sellPrice=str(terms.sell_price))
        self.current['rows'].setdefault(direction(buy,sell),{})[phase] = dict(
            terms=fact,aboveBp=terms is not None and terms.passes_profit,
            riskPassed=risk_passed,reason=None if reason is None else _label(reason))

    def sign_result(self, buy, sell, reason=None):
        if self.current is not None:
            phases = self.current['rows'].setdefault(direction(buy,sell),{})
            if reason=='PRODUCTION_FINAL_OPPORTUNITY_CHANGED' and phases.get('sign',{}).get('reason'):
                return
            phases['sign'] = dict(reason=None if reason is None else _label(reason))

    def tag(self, buy, sell, at_ms):
        if self.current is None:
            return None
        return dict(revision=self.revision,mode=self.current['mode'],direction=direction(buy,sell),atMs=at_ms)

    def finish(self, blocker):
        if self.current is None:
            return
        tick, self.current = self.current, None
        if not self.available:
            return
        try:
            windows = deepcopy(self.windows)
            window = windows.setdefault(tick['mode'],dict(sinceAtMs=tick['at'],directions={}))
            # Only the outer observation is a sample. Final-book re-reads and
            # duplicate callbacks do not inflate either market counter.
            if tick['key']<=window.get('lastKey',-1):
                return
            window.update(lastKey=tick['key'],lastAtMs=tick['at'])
            for buy,sell in DIRECTIONS:
                name = direction(buy,sell)
                row = window['directions'].setdefault(name,dict(counts={},rejections={},latest=None))
                counts = row['counts']
                if not tick['fresh']:
                    _increment(counts,'marketSkipped')
                    _increment(row['rejections'],'market:'+_label(tick['marketReason']))
                    continue
                _increment(counts,'marketValid')
                phases = tick['rows'].get(name,{})
                selected = phases.get('candidate')
                if selected is None and not blocker:
                    continue
                signature = ([selected['terms'], selected['reason'] if selected['terms'] is None else None]
                             if selected else row.get('signature',[None,None]))
                if signature!=row.get('signature'):
                    row.update(signature=signature,seen=[])
                seen = row['seen']
                if selected is not None:
                    row['latest'] = dict(selected,atMs=tick['at'])
                    if selected['reason']=='DEPTH_INSUFFICIENT':
                        _increment(counts,'depthSkipped')
                if selected and selected['terms'] is not None:
                    stages = ['candidate']
                    if selected['aboveBp']:
                        stages.append('aboveBp')
                    if selected['riskPassed'] or phases.get('recheck',{}).get('riskPassed'):
                        stages.append('riskPassed')
                else:
                    stages = []
                if 'sign' in phases:
                    stages.append('beforeSign')
                reasons = {phase+':'+result['reason'] for phase,result in phases.items() if result['reason']}
                if blocker and (selected is None or tick['mode']!='READ_ONLY' and 'sign' not in phases):
                    reasons.add('entry:'+_label(blocker))
                for stage in stages:
                    if stage not in seen:
                        _increment(counts,stage)
                        seen.append(stage)
                for reason in sorted(reasons):
                    if reason not in seen:
                        _increment(row['rejections'],reason)
                        seen.append(reason)
            self._save(windows)
            self.windows = windows
        except (OSError,ValueError,KeyError,TypeError):
            self.available = False

    def _save(self, windows):
        output = NamedTemporaryFile(dir=long_io(self.path.parent),prefix='.opportunity-funnel-',delete=False)
        name = Path(output.name)
        try:
            with output:
                output.write(json.dumps(dict(revision=self.revision,windows=windows),separators=(',',':')).encode())
                output.flush()
                os.fsync(output.fileno())
            os.replace(name,long_io(self.path))
        finally:
            name.unlink(missing_ok=True)

    def projection(self, mode, *, fields=None, native_orders=None, intentions=None):
        try:
            return self._projection(mode,fields,native_orders,intentions)
        except (KeyError,TypeError,ValueError):
            # Bad diagnostic history must not suppress account or order status.
            self.available = False
            return None

    def _projection(self, mode, fields, native_orders, intentions):
        window = self.windows.get(mode)
        if not self.available or not window:
            return None
        rows = {name:{k:deepcopy(row[k]) for k in ('counts','rejections','latest')}
                for name,row in window['directions'].items()}
        if fields is not None and mode!='READ_ONLY':
            orders = {str(order.client_order_id):order for order in native_orders}
            attempted = {row['client_order_id'] for row in intentions if row['dispatch_attempted']}
            for row in rows.values():
                row['native'] = dict.fromkeys(('intent','attempt','confirmed','filled','paired'),0)
            for key,raw in fields.items():
                if key!=ACTIVE and not key.startswith(COMPLETED):
                    continue
                group = json.loads(raw)
                tag = group.get('funnel') if group else None
                if not tag or tag['revision']!=self.revision or tag['mode']!=mode:
                    continue
                row = rows.setdefault(tag['direction'],dict(counts={},rejections={},latest=None,
                    native=dict.fromkeys(('intent','attempt','confirmed','filled','paired'),0)))
                native = row['native']
                ids = group['ids']
                _increment(native,'intent')
                if any(cid in attempted for cid in ids):
                    _increment(native,'attempt')
                if any('openai:ack:'+cid in fields or cid in orders and orders[cid].venue_order_id is not None for cid in ids):
                    _increment(native,'confirmed')
                if any(cid in orders and orders[cid].filled_qty.as_decimal()>0 for cid in ids):
                    _increment(native,'filled')
                if group.get('outcome')=='PAIRED':
                    _increment(native,'paired')
        result = dict(revision=self.revision,source=mode,sinceAtMs=window['sinceAtMs'],
                      lastAtMs=window['lastAtMs'],directions=rows)
        if mode=='READ_ONLY' and 'EXECUTION' in self.windows:
            result['previousExecution'] = self.projection('EXECUTION',fields=fields,
                                                          native_orders=native_orders,intentions=intentions)
        return result
