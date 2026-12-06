"""Read saved risk events and notification diagnostics from the same local incident, without dispatching a notification."""
import re
from urllib.parse import quote

from monitoring.contracts import Problem, identifier, integer, load
from monitoring.incidents import KINDS, MAX_INCIDENT_AGE
from monitoring.storage import rows


DELIVERY_CODES = {
    'telegram_api_accepted','telegram_rate_limit','telegram_api_rejected','telegram_receipt_unrecognized',
    'bark_api_accepted','bark_api_rejected','bark_receipt_unrecognized','interrupted_after_claim',
    'fixture_no_network','channel_disabled_or_unconfigured','connection_error','network_timeout_or_unverified',
    'response_unverified','incident_recovered','acknowledged',
}


def _summary(row, body, now):
    stamp = row['observed_at']
    known = body.get('quality') == 'VERIFIED' and 0 <= now-stamp <= MAX_INCIDENT_AGE
    return dict(id=row['id'],type=row['type'],title=KINDS.get(row['type'],('风险事件',))[0],
                severity=row['level'],state=row['status'],revision=row['revision'],acknowledged=row['ack_at'] is not None,
                observedAtMs=stamp,current=known,protection=body.get('protection') if known else None,
                exposureUsdt=body.get('amount_usdt') if known else None,
                ownerAction=dict(label='在工作台查看事件',href='#monitor-event/'+quote(row['id'],safe='')))


def _runtime(server):
    runtime = getattr(server,'monitoring',None)
    if runtime is None:
        raise Problem('本机事件与通知尚未启用。',503)
    return runtime


def incident_list(server, *, offset=0, limit=30):
    runtime = _runtime(server)
    offset,limit = integer(offset,0,1_000_000),integer(limit,1,100)
    batch = runtime.incidents.list(offset=offset,limit=limit+1)
    now = runtime.clock()
    return dict(source='LOCAL_MONITORING',mode=runtime.mode,asOfMs=now,
                incidents=[_summary(row,row['body'],now) for row in batch[:limit]],
                nextOffset=offset+limit if len(batch)>limit else None)


def _code(value):
    if value is None:
        return None
    if isinstance(value,str) and (value in DELIVERY_CODES or re.fullmatch(r'http_[1-5][0-9]{2}',value)):
        return value
    return 'OTHER'


def incident_detail(server, id, *, offset=0, limit=30):
    runtime = _runtime(server)
    event_id = identifier(id)
    offset,limit = integer(offset,0,1_000_000),integer(limit,1,100)
    now = runtime.clock()
    with runtime.database.connect(read=True) as db:
        item = db.execute('SELECT id,type,level,status,revision,ack_at,observed_at,body FROM incidents WHERE id=?',(event_id,)).fetchone()
        if item is None:
            raise Problem('找不到这个风险事件。',404)
        transitions = rows(db,'SELECT at,phase,level FROM transitions WHERE id=? ORDER BY seq DESC LIMIT ? OFFSET ?',
                           (event_id,limit+1,offset))
        deliveries = rows(db,'SELECT channel,phase,state,created_at,due_at,attempts,result FROM outbox WHERE topic=? '
                          'ORDER BY created_at DESC,key LIMIT ? OFFSET ?',(event_id,limit+1,offset))
        attempts = rows(db,'SELECT o.channel,a.number,a.started_at,a.finished_at,a.state,a.detail FROM attempts a '
                        'JOIN outbox o ON o.key=a.key WHERE o.topic=? ORDER BY a.started_at DESC,a.key,a.number DESC '
                        'LIMIT ? OFFSET ?',(event_id,limit+1,offset))
        summary = _summary(item,load(item['body']),now)
    return dict(source='LOCAL_MONITORING',mode=runtime.mode,asOfMs=now,incident=summary,
                timeline=[dict(atMs=r['at'],phase=r['phase'],severity=r['level']) for r in transitions[:limit]],
                notifications=[dict(channel=r['channel'],phase=r['phase'],state=r['state'],atMs=r['created_at'],
                                    dueAtMs=r['due_at'],attempts=r['attempts'],code=_code(r['result'])) for r in deliveries[:limit]],
                deliveryAttempts=[dict(channel=r['channel'],number=r['number'],startedAtMs=r['started_at'],
                                       finishedAtMs=r['finished_at'],state=r['state'],code=_code(r['detail'])) for r in attempts[:limit]],
                nextOffset=offset+limit if max(map(len,(transitions,deliveries,attempts)))>limit else None)
