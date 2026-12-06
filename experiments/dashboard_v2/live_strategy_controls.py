"""Persist each local owner's pause, resume or stop and follow the original native receipt."""
import re
from time import monotonic

from monitoring.contracts import Problem, choice, dump, fields, integer, load
from .access import CONFIRM_SECONDS
from .live_strategy_checks import UNAVAILABLE, digest
from .live_strategy_close import command_receipt
from .live_strategy_spec import request_id


SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_operator_controls (
    request_id TEXT PRIMARY KEY, command_id TEXT UNIQUE NOT NULL, strategy_id TEXT NOT NULL,revision INTEGER NOT NULL,
    action TEXT NOT NULL,created_at INTEGER NOT NULL,status TEXT NOT NULL,receipt TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS strategy_operator_pending ON strategy_operator_controls(strategy_id)
    WHERE status IN ('SUBMITTING','PENDING');
CREATE INDEX IF NOT EXISTS strategy_original_lookup ON strategy_operator_controls(created_at) WHERE status='LOOKUP_ONLY';
CREATE TABLE IF NOT EXISTS strategy_start_handoffs (
    command_id TEXT PRIMARY KEY, freeze_id TEXT NOT NULL, review TEXT NOT NULL);
-- Older releases wrote this exact local placeholder without an execution receipt.
UPDATE strategy_operator_controls SET status='LOOKUP_ONLY',receipt=NULL
WHERE status='BLOCKED' AND receipt=json_object('id',command_id,'message','已被后续策略操作取代。','status','BLOCKED');
"""


def _public_receipt(row):
    receipt=load(row['receipt']) if row['receipt'] else dict(status='PENDING',id=row['command_id'])
    if row['status']=='LOOKUP_ONLY':
        receipt.setdefault('message','已收到后续操作，正在核对原请求的执行回执。')
    return dict(receipt,action=row['action'])


def latest(live,strategy):
    with live.db.connect() as db:
        row=db.execute('''SELECT status,action,receipt,command_id FROM strategy_operator_controls WHERE strategy_id=? AND revision=?
                        ORDER BY rowid DESC LIMIT 1''',(strategy['id'],strategy['revision'])).fetchone()
    if row is None: return None
    return _public_receipt(row)


def _record(live,row,reply):
    receipt=command_receipt(row,reply)
    with live.db.connect(write=True) as db:
        db.execute("""UPDATE strategy_operator_controls SET
            status=CASE WHEN status='LOOKUP_ONLY' AND ?='PENDING' THEN status ELSE ? END,receipt=?
            WHERE command_id=? AND status IN ('SUBMITTING','PENDING','LOOKUP_ONLY')""",
            (receipt['status'],receipt['status'],dump(receipt),row['command_id']))


def _blocked(row,message):
    return dict(id=row['command_id'],strategyId=row['strategy_id'],strategyRevision=row['revision'],
                status='BLOCKED',message=message)


def _start_with_remainder(live,driver,strategy,row):
    """Retry either leg of the owner's instruction using its original native request ID."""
    command=row['command_id']
    receipt=driver.lookup_control(strategy,command)
    if receipt is not None:
        return receipt
    if live.clock() >= row['created_at']+CONFIRM_SECONDS*1000:
        return _blocked(row,'本次开始操作已过期，请核对当前仓位并重新开始。')
    with live.db.connect() as db:
        expected=db.execute('SELECT freeze_id,review FROM strategy_start_handoffs WHERE command_id=?',(command,)).fetchone()
    run=driver.execution_for(strategy)
    if run.get('state')=='UNKNOWN':
        return None
    stage=run.get('lifecycle') or {}
    if not expected or stage.get('mode')!='FREEZE' or stage.get('id')!=expected['freeze_id']:
        return _blocked(row,'暂停状态已变化，请重新核对当前交易组。')
    balance=driver.strategy_balance(strategy)
    retain_id=digest(['retain-before-start',command])[:32]
    job=balance.get('job') or {}
    if job.get('id')==retain_id:
        if job.get('status') in ('BLOCKED','INTERRUPTED'):
            return _blocked(row,'原组的剩余敞口未核对通过，请查看操作回执。')
        if job.get('status')=='DONE' and (job.get('evidence') or {}).get('status')=='OWNER_RETAINED':
            if balance.get('halted'):
                return _blocked(row,'原组敞口已保留，请先处理账户对账差异。')
            if stage.get('phase')=='DONE' and run.get('canResume'):
                return driver.control(strategy,'RESUME',command)
        return None
    if (stage.get('phase')!='CHOICE' or (balance.get('handoff') or {}).get('review')!=expected['review']
            or balance.get('halted')):
        return _blocked(row,'本组敞口或账户状态已变化，请核对后重新开始。')
    status,_=driver.strategy_balance(strategy,dict(id=retain_id,action='retain-exposure',
        strategy=strategy['id'],revision=strategy['revision'],review=expected['review']))
    if status not in (200,202):
        return _blocked(row,'保留原组敞口的请求未受理，请重新查看本组。')
    return None


def _send(live,driver,strategy,row):
    try:
        reply=(_start_with_remainder(live,driver,strategy,row) if row['action']=='START_NEW_GROUP'
               else driver.control(strategy,row['action'],row['command_id']))
        if reply is not None:
            _record(live,row,reply)
    except (Problem,ValueError,*UNAVAILABLE):
        pass  # Ambiguous delivery must be reconciled through the original command ID.


def submit(live,server,strategy,body):
    fields(body,('revision','action','requestId'),('freezeId','review'))
    action=choice(body['action'],('PAUSE','RESUME','CHECK_RESUME','STOP','FREEZE','FINISH','START_NEW_GROUP'))
    handoff=action=='START_NEW_GROUP'
    fields(body,('revision','action','requestId')+(('freezeId','review') if handoff else ()))
    if handoff and (not isinstance(body['freezeId'],str) or not re.fullmatch('[a-f0-9]{32}',body['freezeId']) or
                    not isinstance(body['review'],str) or not re.fullmatch('[a-f0-9]{64}',body['review'])):
        raise Problem('暂停凭据或敞口核对信息无效。',409)
    rev=integer(body['revision'],1);key=request_id(body['requestId'])
    sid=strategy['id'];driver=getattr(server,'paired_strategy_driver',None)
    if rev!=strategy['revision'] or strategy['status']!='ACTIVE':
        raise Problem('请在当前已确认的双腿策略办理此操作。',409)
    with live.lock:
        with live.db.connect(write=True) as db:
            row=db.execute('SELECT * FROM strategy_operator_controls WHERE request_id=?',(key,)).fetchone()
            if row:
                if (row['strategy_id'],row['revision'],row['action'])!=(sid,rev,action):
                    raise Problem('该操作编号已用于其他策略或动作。',409)
                if handoff:
                    original=db.execute('SELECT freeze_id,review FROM strategy_start_handoffs WHERE command_id=?',(row['command_id'],)).fetchone()
                    if not original or tuple(original)!=(body['freezeId'],body['review']):
                        raise Problem('该操作编号已用于另一笔敞口。',409)
                return dict(control=_public_receipt(row))
            current=live._row(sid,db)
            if current['archived_at'] is not None or current['status']!='ACTIVE' or current['revision']!=rev:
                raise Problem('请在当前已确认的双腿策略办理此操作。',409)
            if not callable(getattr(driver,'control',None)):
                raise Problem('当前执行通道暂未提供这份策略的运行控制。',409)
            if handoff and not all(callable(getattr(driver,name,None)) for name in ('strategy_balance','execution_for','lookup_control')):
                raise Problem('当前执行通道暂时无法核对原组敞口。',409)
            pending=db.execute("SELECT command_id,action,revision FROM strategy_operator_controls WHERE strategy_id=? AND status IN ('SUBMITTING','PENDING')",(sid,)).fetchone()
            if pending and (pending['revision']!=rev or action in ('FREEZE','FINISH') and action!=pending['action']):
                db.execute("UPDATE strategy_operator_controls SET status='LOOKUP_ONLY' WHERE command_id=?",
                           (pending['command_id'],))
            elif pending:
                raise Problem('正在核对这份策略上一次操作，请查看原回执。',409)
            command=digest(['operator',sid,rev,action,key])[:32]
            db.execute("INSERT INTO strategy_operator_controls VALUES(?,?,?,?,?,?,'SUBMITTING',NULL)",
                       (key,command,sid,rev,action,live.clock()))
            if handoff:
                db.execute('INSERT INTO strategy_start_handoffs VALUES(?,?,?)',(command,body['freezeId'],body['review']))
            row=db.execute('SELECT * FROM strategy_operator_controls WHERE request_id=?',(key,)).fetchone()
        _send(live,driver,strategy,row)
        live.wakeup.set()
        return dict(control=latest(live,strategy))


def reconcile(live,server,publish):
    driver=getattr(server,'paired_strategy_driver',None)
    lookup=getattr(driver,'lookup_control',None)
    if not callable(lookup): return
    with live.lock,live.db.connect() as db:
        # Poll recent requests normally. Older unresolved originals get one read-only sweep per minute.
        since=live.clock()-CONFIRM_SECONDS*1000
        now=monotonic()
        if now>=getattr(live,'next_old_control_lookup',0):
            since=0
            live.next_old_control_lookup=now+CONFIRM_SECONDS
        rows=db.execute("""SELECT * FROM strategy_operator_controls WHERE status IN ('SUBMITTING','PENDING')
                        OR (status='LOOKUP_ONLY' AND created_at>=?)""",(since,)).fetchall()
        for row in rows:
            try:
                source=live._row(row['strategy_id'],db)
                if source['revision']!=row['revision']:
                    continue
                strategy=publish(source)
                lookup_only=row['status']=='LOOKUP_ONLY' or source['archived_at'] is not None or source['status']!='ACTIVE'
                if row['action']=='START_NEW_GROUP' and not lookup_only:
                    _send(live,driver,strategy,row)
                    continue
                reply=lookup(strategy,row['command_id'])
                if reply is not None: _record(live,row,reply)
                elif lookup_only:
                    continue
                elif live.clock() < row['created_at']+CONFIRM_SECONDS*1000:
                    _send(live,driver,strategy,row)
                else:
                    _record(live,row,dict(id=row['command_id'],strategyId=row['strategy_id'],strategyRevision=row['revision'],
                                          status='BLOCKED',message='执行服务确认原操作未受理，请根据当前状态重新操作。'))
            except (Problem,ValueError,*UNAVAILABLE):
                continue
