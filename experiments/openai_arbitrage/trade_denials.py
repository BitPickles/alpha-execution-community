"""Relay only explicit exchange trade-denial facts to the corresponding saved credential version."""
import json
import re
from uuid import uuid4

QUEUE = 'openai:production:credential-denials'
_GATE = {'READ_ONLY':'TRADE_DENIED','INVALID_KEY':'AUTH_INVALID','IP_FORBIDDEN':'IP_RESTRICTED'}
_BITGET = {'40014':'TRADE_DENIED','40038':'IP_RESTRICTED','40006':'AUTH_INVALID','40012':'AUTH_INVALID',
           '40036':'PASSPHRASE_INVALID','40037':'AUTH_INVALID','40041':'AUTH_INVALID'}


def record(authority,venue,raw_code):
    code = (_BITGET if venue=='bitget' else _GATE if venue=='gate' else {}).get(str(raw_code))
    operator = getattr(authority,'operator',None)
    if not code or not operator:
        return
    store = operator.store
    with store.transaction():
        fields = store.load()
        bound = operator.workspace.current(fields)
        group = operator.execution.journal.active(fields=fields)
        if not bound or not group or group.get('strategyVersion')!=bound.get('decision'):
            return
        leg = next((l for l in bound['spec']['legs'] if l['venue']==venue),None)
        if not leg:
            return
        fact = {k:leg[k] for k in ('accountId','credentialId','generation','product','symbol')}
        fact.update(code=code)
        pending = json.loads(fields.get(QUEUE,b'[]'))
        if not any(all(r.get(k)==v for k,v in fact.items()) for r in pending):
            pending.append(dict(fact,id=uuid4().hex))
            store.add(QUEUE,json.dumps(pending,separators=(',',':')).encode())


def relay(store,request):
    with store.transaction():
        pending = json.loads(store.load().get(QUEUE,b'[]'))
        if request=={'action':'workspace-trade-denials'}:
            return 200,{'rows':pending[:20]}
        if (request.keys()=={'action','id'} and request['action']=='workspace-denial-recorded'
                and type(request['id']) is str and re.fullmatch('[0-9a-f]{32}',request['id'])):
            store.add(QUEUE,json.dumps([r for r in pending if r['id']!=request['id']],separators=(',',':')).encode())
            return 200,{'status':'RECORDED'}
        return 400,{'reason':'INVALID_REQUEST'}
