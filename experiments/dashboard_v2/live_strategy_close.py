"""Owner-confirmed reverse pairs limited to the selected strategy's attributable open lots."""
from decimal import Decimal
import re
from uuid import uuid4

from monitoring.contracts import Problem, dump, fields, integer, load
from .access import CONFIRM_SECONDS
from .custom_live_strategy import FIXED_MARKETS, NUMBER
from .live_strategy_checks import UNAVAILABLE, digest


SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_closures (
    review_id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL, revision INTEGER NOT NULL, fingerprint TEXT NOT NULL,
    scope_token TEXT NOT NULL, expires_at INTEGER NOT NULL, status TEXT NOT NULL, command_id TEXT UNIQUE, receipt TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS strategy_close_pending ON strategy_closures(strategy_id) WHERE status IN ('SUBMITTING','PENDING');
CREATE INDEX IF NOT EXISTS strategy_close_index ON strategy_closures(strategy_id,revision);
"""


def _scope(row):
    return 'live-strategy-close/{}/{}/{}'.format(row['strategy_id'],row['revision'],row['review_id'])


def _blocked(message,code='ATTRIBUTED_CLOSE_UNAVAILABLE'):
    return dict(state='BLOCKED',code=code,message=message),None


def _market(leg):
    return leg.get('marketId') or '/'.join([leg['venue'],'SPOT' if leg['product']=='SPOT' else 'PERP',leg['symbol']])


def preview(server,strategy,clock):
    driver=getattr(server,'paired_strategy_driver',None)
    inspect=getattr(driver,'close_preview',None)
    if strategy['status'] != 'ACTIVE' or not callable(inspect):
        return _blocked('当前通道尚不能核对并反向平掉本策略的两腿仓位。')
    try:
        raw=inspect(strategy)
    except (Problem,*UNAVAILABLE):
        return _blocked('暂时无法读取本策略的原仓位，请刷新状态。')
    if not isinstance(raw,dict):
        return _blocked('尚未收到本策略的仓位回执。')
    if raw.get('state')!='READY':
        return _blocked(str(raw.get('message') or '尚无可确认的两腿平仓数量。')[:240],str(raw.get('code') or 'ATTRIBUTED_CLOSE_UNAVAILABLE')[:100])
    now=clock()
    token=raw.get('scopeToken')
    if (raw.get('strategyId')!=strategy['id'] or type(raw.get('strategyRevision')) is not int or
        raw['strategyRevision']!=strategy['revision'] or not isinstance(token,str) or not 1<=len(token)<=256 or
        type(raw.get('observedAtMs')) is not int or type(raw.get('validUntilMs')) is not int or
        not 0<raw['observedAtMs']<=now<raw['validUntilMs'] or len(strategy['legs'])!=2 or
        not isinstance(raw.get('legs'),list) or len(raw['legs'])!=2):
        return _blocked('本策略的平仓归属、数量或有效期尚未核对。')
    legs=[]
    for suggested,original in zip(raw['legs'],strategy['legs']):
        if not isinstance(suggested,dict):
            return _blocked('原两腿与本次平仓范围不一致。')
        side=suggested.get('side')
        qty=suggested.get('quantity')
        if (suggested.get('marketId')!=_market(original) or side not in ('BUY','SELL') or
            original.get('side') and side==original['side'] or
            type(qty) is not str or not re.fullmatch(NUMBER,qty) or Decimal(qty)<=0):
            return _blocked('原两腿与本次平仓范围不一致。')
        market=_market(original)
        public=dict(marketId=market,side=side,quantity=format(Decimal(qty).normalize(),'f'))
        if market in FIXED_MARKETS:
            public['unit']=FIXED_MARKETS[market]['base']
        legs.append(public)
    if legs[0]['side']==legs[1]['side']:
        return _blocked('本次平仓缺少可核对的两条反向腿。')
    result=dict(state='READY',legs=legs,observedAtMs=raw['observedAtMs'],validUntilMs=raw['validUntilMs'])
    return result,dict(token=token,fingerprint=digest([strategy['id'],strategy['revision'],legs,token]))


def detail(live,server,strategy):
    with live.db.connect() as db:
        last=db.execute('''SELECT receipt,status FROM strategy_closures WHERE strategy_id=? AND revision=?
            AND command_id IS NOT NULL ORDER BY rowid DESC LIMIT 1''',(strategy['id'],strategy['revision'])).fetchone()
    current=(dict(state='NOT_CHECKED',message='打开平仓确认单时核对本策略的两腿仓位。')
             if callable(getattr(getattr(server,'paired_strategy_driver',None),'close_preview',None))
             else _blocked('当前通道尚不能核对并反向平掉本策略的两腿仓位。')[0])
    if last:
        current['receipt']=load(last['receipt']) if last['receipt'] else dict(status='PENDING')
        if last['status'] in ('SUBMITTING','PENDING'):
            current.update(state='PENDING',message='正在核对本策略的原平仓请求。')
        elif last['status']=='COMPLETED':
            current.update(state='COMPLETED',message='上次确认的平仓请求已经完成。')
    return current


def review(live,server,strategy,body,identity):
    fields(body,('revision',))
    if integer(body['revision'],1)!=strategy['revision']:
        raise Problem('请重新读取当前策略版本。',409)
    current=detail(live,server,strategy)
    if current['state']=='PENDING':
        return dict(close=current,review=None)
    result,bound=preview(server,strategy,live.clock)
    now=live.clock()
    if not bound:
        return dict(close=result,review=None)
    with live.lock,live.db.connect(write=True) as db:
        pending=db.execute("SELECT 1 FROM strategy_closures WHERE strategy_id=? AND status IN ('SUBMITTING','PENDING')",
                           (strategy['id'],)).fetchone()
        used=db.execute("SELECT 1 FROM strategy_closures WHERE strategy_id=? AND status='COMPLETED' AND fingerprint=?",
                        (strategy['id'],bound['fingerprint'])).fetchone()
        if pending or used:
            raise Problem('这批持仓已有平仓请求，请查看原回执。',409)
        row=db.execute('''SELECT * FROM strategy_closures WHERE strategy_id=? AND fingerprint=? AND status='REVIEW'
                          AND expires_at>? ORDER BY rowid DESC LIMIT 1''',(strategy['id'],bound['fingerprint'],now)).fetchone()
        if row is None:
            rid=uuid4().hex
            until=min(now+CONFIRM_SECONDS*1000,result['validUntilMs'])
            db.execute('INSERT INTO strategy_closures VALUES(?,?,?,?,?,?,?,NULL,NULL)',(rid,strategy['id'],strategy['revision'],
                       bound['fingerprint'],bound['token'],until,'REVIEW'))
            row=db.execute('SELECT * FROM strategy_closures WHERE review_id=?',(rid,)).fetchone()
    token=server.dashboard_access.issue_confirmation(identity,_scope(row))
    return dict(close=result,review=dict(id=row['review_id'],expiresAt=row['expires_at'],confirmation=token))


def command_receipt(row,raw):
    if not isinstance(raw,dict) or raw.get('id')!=row['command_id'] or raw.get('strategyId')!=row['strategy_id'] or (
        type(raw.get('strategyRevision')) is not int or raw['strategyRevision']!=row['revision'] or
        raw.get('status') not in ('PENDING','COMPLETED','BLOCKED')):
        raise ValueError('操作回执与所选策略或原请求不符。')
    receipt={k:raw[k] for k in ('id','status','strategyId','strategyRevision')}
    group=raw.get('groupId')
    if isinstance(group,str) and re.fullmatch('grp-[a-f0-9]{20}',group):
        receipt['groupId']=group
    for k in ('code','message'):
        if isinstance(raw.get(k),str): receipt[k]=raw[k][:240]
    if type(raw.get('atMs')) is int: receipt['atMs']=raw['atMs']
    return receipt


def _record(live,row,raw):
    receipt=command_receipt(row,raw)
    with live.db.connect(write=True) as db:
        db.execute("UPDATE strategy_closures SET status=?,receipt=? WHERE command_id=? AND status IN ('SUBMITTING','PENDING')",
                   (receipt['status'],dump(receipt),row['command_id']))


def _send(live,server,strategy,row):
    try:
        result=server.paired_strategy_driver.close_strategy(strategy,row['command_id'],row['scope_token'])
        _record(live,row,result)
    except (Problem,ValueError,*UNAVAILABLE):
        pass  # Only a matching original receipt can settle an uncertain dispatch.


def confirm(live,server,strategy,body,handler,identity):
    fields(body,('revision','reviewId'))
    revision=integer(body['revision'],1)
    rid=body['reviewId']
    if type(rid) is not str or not re.fullmatch('[a-f0-9]{32}',rid):
        raise Problem('平仓确认单无效。',409)
    with live.lock:
        with live.db.connect(write=True) as db:
            row=db.execute('SELECT * FROM strategy_closures WHERE review_id=? AND strategy_id=? AND revision=?',
                           (rid,strategy['id'],revision)).fetchone()
            if row is None or revision!=strategy['revision']:
                raise Problem('本次平仓确认与所选策略不符。',409)
            if row['command_id'] is not None:
                return dict(close=detail(live,server,strategy))
            server.dashboard_access.require_confirmation(handler,identity,_scope(row))
            _,bound=preview(server,strategy,live.clock)
            if row['expires_at']<=live.clock() or not bound or row['fingerprint']!=bound['fingerprint']:
                raise Problem('本策略持仓或平仓条件已变化，请重新核对。',409)
            existing=db.execute("""SELECT 1 FROM strategy_closures WHERE strategy_id=? AND
                (status IN ('SUBMITTING','PENDING') OR (status='COMPLETED' AND fingerprint=?))""",
                (strategy['id'],bound['fingerprint'])).fetchone()
            if existing:
                raise Problem('这批持仓已有平仓请求，请查看原回执。',409)
            command=digest(['close',strategy['id'],revision,rid])[:32]
            db.execute("UPDATE strategy_closures SET status='SUBMITTING',command_id=? WHERE review_id=?",(command,rid))
            row=db.execute('SELECT * FROM strategy_closures WHERE review_id=?',(rid,)).fetchone()
        _send(live,server,strategy,row)
        live.wakeup.set()
        return dict(close=detail(live,server,strategy))


def reconcile(live,server,publish):
    lookup=getattr(getattr(server,'paired_strategy_driver',None),'lookup_close',None)
    if not callable(lookup): return
    with live.lock,live.db.connect() as db:
        rows=db.execute("SELECT * FROM strategy_closures WHERE status IN ('SUBMITTING','PENDING')").fetchall()
    for row in rows:
        with live.lock:
            with live.db.connect() as db:
                current=db.execute('SELECT status FROM strategy_closures WHERE command_id=?',(row['command_id'],)).fetchone()
            if current['status'] not in ('SUBMITTING','PENDING'): continue
            strategy=publish(live._row(row['strategy_id']))
            try:
                result=lookup(strategy,row['command_id'])
                if result is not None: _record(live,row,result)
                else:
                    _,bound=preview(server,strategy,live.clock)
                    if live.clock()<row['expires_at'] and bound and bound['fingerprint']==row['fingerprint']:
                        _send(live,server,strategy,row)
                    else:
                        _record(live,row,dict(id=row['command_id'],strategyId=strategy['id'],strategyRevision=row['revision'],
                            status='BLOCKED',message='执行通道确认原请求未受理。请重新核对当前仓位。'))
            except (Problem,ValueError,*UNAVAILABLE):
                continue
