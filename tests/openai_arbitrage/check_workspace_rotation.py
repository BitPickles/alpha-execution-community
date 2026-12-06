from contextlib import closing
from pathlib import Path
import json,sys
sys.path.insert(0,sys.argv[1])
from integrations.nautilus.phase2.persistence import DurableNativeStore
from experiments.openai_arbitrage.production_controls import COMMAND, PREFERENCE, RECEIPT
from experiments.openai_arbitrage.workspace_binding import BINDING, challenge, specification
from experiments.openai_arbitrage.workspace_reconfiguration import replacement_state
row = json.load(sys.stdin)
candidate = specification(row['candidate'])
with closing(DurableNativeStore(Path(sys.argv[2]),read_only=True)) as db:
    phase = replacement_state(db, candidate)
    ready = phase == row.get('phase','PAUSED_EMPTY') and challenge(candidate) == row['scope']
    if ready and phase=='DECLINED_EMPTY':
        opening = json.loads(db.load()['openai:opening'])['opening']
        ready = {v:r['account_id'] for v,r in opening.items()} == row.get('accounts')
    if ready and len(sys.argv)==4:
        if phase != 'DECLINED_EMPTY':
            raise ValueError('WORKSPACE_ROTATION_BLOCKED')
        history = {k:v for k,v in db.load().items() if k in (BINDING, COMMAND, PREFERENCE) or k.startswith(RECEIPT)}
        with closing(DurableNativeStore(Path(sys.argv[3]))) as fresh, fresh.transaction():
            previous = fresh.load()
            if previous not in ({}, history) or fresh.intentions() or fresh.load_orders() or fresh.load_accounts():
                raise ValueError('WORKSPACE_EMPTY_STORE_REQUIRED')
            for k,v in history.items():
                fresh.add(k,v)
    print(json.dumps({'ready': bool(ready)}))
