"""Durable storage adapter for native Nautilus Cache events, not another OMS.

Orders/accounts/positions are reconstructed by Nautilus. SQLite only preserves
their serialized event histories, dispatch intentions, indices and audit trail.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3
import threading
import time

import msgspec
import nautilus_trader
from nautilus_trader.accounting.factory import AccountFactory
from nautilus_trader.cache.cache import Cache
from nautilus_trader.cache.facade import CacheDatabaseFacade
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import AccountType, CurrencyType, OmsType
from nautilus_trader.model.events import AccountState
from nautilus_trader.model.identifiers import (AccountId, ClientId, ClientOrderId,
    InstrumentId, PositionId, StrategyId)
from nautilus_trader.model.orders import OrderUnpacker
from nautilus_trader.model.position import Position
from nautilus_trader.model.objects import AccountBalance, Currency, Money
from nautilus_trader.serialization.serializer import MsgSpecSerializer
from lib.local_paths import long_io, sqlite_readonly_uri

ENGINE_VERSION = '1.231.0'
APPLICATION_ID = 0x414e5032
CANCEL_LEDGER_VERSION = 1
MAX_CANCEL_AUTHORIZATIONS = 3
_CANCEL_PROOF_FIELDS = frozenset({'client_order_id','account_id','venue_order_id','instrument_id',
    'quantity','filled_quantity','order_status','side','order_type','source_kind','query_id',
    'fingerprint','observed_ns','observed_monotonic_ns','epoch'})
_CANCEL_RECON_FIELDS=frozenset({'native_status','confirmed_venue_status'})


def native_cancel_facts(order):
    """Native identity/state only; never changes an order or generates an event."""
    if order is None or order.account_id is None or order.venue_order_id is None:
        raise PersistenceError('cancel_order_identity_missing')
    number=lambda value:format(value.as_decimal().normalize(),'f')
    return dict(client_order_id=str(order.client_order_id),account_id=str(order.account_id),
        venue_order_id=str(order.venue_order_id),instrument_id=str(order.instrument_id),
        quantity=number(order.quantity),filled_quantity=number(order.filled_qty),
        order_status=order.status.name,side=order.side.name,order_type=order.order_type.name)


def _cancel_proof(proof, *, fresh,source_kind='LOOPBACK_FIXTURE'):
    if type(proof) is not dict or set(proof) not in (_CANCEL_PROOF_FIELDS,_CANCEL_PROOF_FIELDS|_CANCEL_RECON_FIELDS):
        raise PersistenceError('cancel_proof_fields_invalid')
    for key,value in proof.items():
        if key in {'observed_ns','observed_monotonic_ns','epoch'}:
            if type(value) is not int or value<0:raise PersistenceError('cancel_proof_clock_invalid')
        elif type(value) is not str or not 1<=len(value)<=160 or any(ord(c)<32 for c in value):
            raise PersistenceError('cancel_proof_value_invalid')
    native_status=proof.get('native_status',proof['order_status'])
    confirmed_status=proof.get('confirmed_venue_status',proof['order_status'])
    if (source_kind not in {'LOOPBACK_FIXTURE','OFFICIAL_BINANCE_DEMO','LOCAL_NATIVE_DEMO_PROTOCOL'}
            or proof['source_kind']!=source_kind or native_status!=proof['order_status']
            or confirmed_status not in {'ACCEPTED','PARTIALLY_FILLED'}
            or native_status not in {confirmed_status,'PENDING_CANCEL'}
            or re.fullmatch('[a-f0-9]{32}',proof['query_id']) is None
            or re.fullmatch('[a-f0-9]{64}',proof['fingerprint']) is None):
        raise PersistenceError('cancel_proof_scope_invalid')
    try:
        quantity,filled=(Decimal(proof[k]) for k in ('quantity','filled_quantity'))
        if (not quantity.is_finite() or not filled.is_finite() or quantity<=0 or not 0<=filled<quantity
                or (confirmed_status=='ACCEPTED')!=(filled==0)):
            raise PersistenceError('cancel_proof_quantity_invalid')
    except (InvalidOperation,ValueError):
        raise PersistenceError('cancel_proof_quantity_invalid') from None
    if fresh and (not 0<=time.time_ns()-proof['observed_ns']<=5_000_000_000
            or not 0<=time.monotonic_ns()-proof['observed_monotonic_ns']<=5_000_000_000):
        raise PersistenceError('cancel_proof_expired')
    return proof


class PersistenceError(RuntimeError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def emergency_alert(path, code):
    """Independent fsync'ed alert, usable even when the native DB is corrupt.

    Stable codes only. No exception strings, payloads, credentials or key paths.
    An external supervisor must watch/forward this local alert in deployment.
    """
    target = long_io(str(path) + '.alerts.jsonl')
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = canonical({'at_ns': time.time_ns(), 'code': code,
        'new_risk_blocked': True}) + b'\n'
    descriptor = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        if os.write(descriptor, raw) != len(raw):
            raise PersistenceError('independent_alert_write_failed')
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class DurableNativeStore(CacheDatabaseFacade):
    """Explicit-init single-writer SQLite implementation of the native facade.

    A schema/engine pin, integrity check and manifest detect missing/corrupt rows.
    Hashes protect accidental corruption, not an attacker with DB write access.
    """
    cancel_source_kind='LOOPBACK_FIXTURE'

    def __init__(self, path: Path, *, initialize=False, read_only=False):
        super().__init__()
        self.path=Path(path)
        io_path=long_io(self.path)
        self.lock=threading.RLock()
        self._owner=None; self.db=None; self._depth=0
        self._verified_read=False
        self.read_only=read_only
        if read_only:
            if initialize or nautilus_trader.__version__ != ENGINE_VERSION:
                raise PersistenceError('native_read_only_scope_invalid')
            try:
                self.db=sqlite3.connect(sqlite_readonly_uri(io_path),uri=True,timeout=1,isolation_level=None)
                self.db.row_factory=sqlite3.Row
                self.db.execute('PRAGMA query_only=ON')
                self.db.execute('BEGIN')
                self.verify_integrity()
                self.serializer=MsgSpecSerializer(msgspec.msgpack)
            except BaseException:
                self.close()
                raise
            return
        if nautilus_trader.__version__ != ENGINE_VERSION:
            emergency_alert(self.path,'unreviewed_engine_version')
            raise PersistenceError('unreviewed_engine_version')
        if not io_path.exists() and not initialize:
            emergency_alert(self.path,'database_missing_recovery_required')
            raise PersistenceError('database_missing_recovery_required')
        if io_path.exists() and initialize:
            emergency_alert(self.path,'initialization_requires_new_database')
            raise PersistenceError('initialization_requires_new_database')
        io_path.parent.mkdir(parents=True, exist_ok=True)
        self._owner=io_path.with_suffix(io_path.suffix+'.writer.lock').open('a+b')
        try:
            self._owner.seek(0,os.SEEK_END)
            if not self._owner.tell():self._owner.write(b'0');self._owner.flush()
            self._owner.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(self._owner.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self._owner.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.db=sqlite3.connect(io_path,timeout=10,isolation_level=None,check_same_thread=False)
            self.db.row_factory=sqlite3.Row
            if initialize:
                self.db.execute(f'PRAGMA application_id={APPLICATION_ID}')
                self.db.executescript('''
                CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE entities(kind TEXT NOT NULL,id TEXT NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,PRIMARY KEY(kind,id));
                CREATE TABLE event_history(kind TEXT NOT NULL,entity_id TEXT NOT NULL,event_id TEXT NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,ordinal INTEGER NOT NULL,PRIMARY KEY(kind,entity_id,event_id),UNIQUE(kind,entity_id,ordinal));
                CREATE TABLE intents(client_order_id TEXT PRIMARY KEY,order_sha256 TEXT NOT NULL,group_id TEXT,dispatch_attempted INTEGER NOT NULL DEFAULT 0,cancel_attempted INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE audit(seq INTEGER PRIMARY KEY AUTOINCREMENT,code TEXT NOT NULL,details TEXT NOT NULL,previous_hash TEXT NOT NULL,entry_hash TEXT NOT NULL,at_ns INTEGER NOT NULL);
                ''')
                self.db.executemany('INSERT INTO meta VALUES (?,?)', [('schema','1'),('engine',ENGINE_VERSION),('recovery_gate','FROZEN')])
            # Validate existing files before a write pragma can mutate a foreign DB.
            if not initialize:self.verify_integrity()
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('PRAGMA foreign_keys=ON')
            if initialize:
                self._seal()
                self.audit('store_initialized')
            self.verify_integrity()
        except BaseException as error:
            self.close()
            try:
                emergency_alert(self.path,'native_store_open_failed')
            except OSError as alert:
                error.add_note(f'native_store_alert_unavailable errno={alert.errno}')
            raise
        self.serializer=MsgSpecSerializer(msgspec.msgpack)

    def close(self):
        with self.lock:
            if self.db is not None:
                self.db.close()
                self.db = None
            if self._owner is not None:
                self._owner.close()
                self._owner = None

    def _inventory(self):
        return {'meta':[(r[0],r[1]) for r in self.db.execute("SELECT key,value FROM meta WHERE key!='manifest' ORDER BY key")],
                'entities':[tuple(r) for r in self.db.execute('SELECT kind,id,sha256 FROM entities ORDER BY kind,id')],
                'events':[tuple(r) for r in self.db.execute('SELECT kind,entity_id,event_id,sha256,ordinal FROM event_history ORDER BY kind,entity_id,ordinal')],
                'intents':[tuple(r) for r in self.db.execute('SELECT * FROM intents ORDER BY client_order_id')],
                'audit':[tuple(r) for r in self.db.execute('SELECT seq,entry_hash FROM audit ORDER BY seq')]}

    def _seal(self):
        self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('manifest',digest(canonical(self._inventory()))))

    def verify_integrity(self):
        with self.lock:
            return self._verify_integrity()

    def _verify_integrity(self):
        # The outer transaction has already verified this exact SQLite snapshot.
        if self.db is None:
            raise PersistenceError('native_store_closed')
        if self._depth or self._verified_read:
            return True
        try:
            if self.db.execute('PRAGMA application_id').fetchone()[0]!=APPLICATION_ID:
                raise PersistenceError('wrong_database_role')
            if self.db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise PersistenceError('sqlite_integrity_failure')
            values=dict(self.db.execute('SELECT key,value FROM meta'))
            if values.get('schema')!='1' or values.get('engine')!=ENGINE_VERSION:raise PersistenceError('schema_or_engine_mismatch')
            if values.get('manifest')!=digest(canonical(self._inventory())):raise PersistenceError('database_manifest_mismatch')
            for table in ('entities','event_history'):
                for row in self.db.execute(f'SELECT payload,sha256 FROM {table}'):
                    if digest(row['payload'])!=row['sha256']:raise PersistenceError('native_payload_checksum_failure')
            previous='0'*64
            for row in self.db.execute('SELECT * FROM audit ORDER BY seq'):
                expected=digest(canonical([row['code'],row['details'],previous,row['at_ns']]))
                if row['previous_hash']!=previous or row['entry_hash']!=expected:raise PersistenceError('audit_chain_failure')
                previous=expected
        except sqlite3.DatabaseError as exc:
            raise PersistenceError('database_unreadable') from exc
        return True

    @contextmanager
    def verified_read(self):
        """Pin one verified snapshot across related local reads. Never hold it over venue I/O."""
        with self.lock:
            if self.db is None:
                raise PersistenceError('native_store_closed')
            if self._depth or self._verified_read:
                yield
                return
            owns_transaction = not self.db.in_transaction
            if owns_transaction:
                self.db.execute('BEGIN')
            try:
                self.verify_integrity()
                self._verified_read = True
                yield
            finally:
                self._verified_read = False
                if owns_transaction:
                    self.db.rollback()

    @contextmanager
    def transaction(self):
        with self.lock:
            if self.read_only or self._verified_read:
                raise PersistenceError('native_store_read_only')
            if self.db is None:
                raise PersistenceError('native_store_closed')
            if self._depth:
                self._depth+=1
                try:yield
                finally:self._depth-=1
                return
            self.db.execute('BEGIN IMMEDIATE')
            try:
                self.verify_integrity()
                self._depth=1
                yield
                self._seal();self.db.execute('COMMIT')
            except BaseException:
                self.db.execute('ROLLBACK');raise
            finally:self._depth=0

    def _audit(self,code,details=None):
        # Only stable codes/counts/IDs/hashes from this layer; no exceptions/auth headers.
        safe=json.dumps(details or {},sort_keys=True,separators=(',',':'))
        previous=self.db.execute('SELECT entry_hash FROM audit ORDER BY seq DESC LIMIT 1').fetchone()
        previous=previous[0] if previous else '0'*64
        at=time.time_ns();entry=digest(canonical([code,safe,previous,at]))
        self.db.execute('INSERT INTO audit(code,details,previous_hash,entry_hash,at_ns) VALUES (?,?,?,?,?)',(code,safe,previous,entry,at))

    def audit(self,code,details=None):
        with self.transaction():self._audit(code,details)

    def set_gate(self,ready,reason):
        with self.transaction():
            self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('recovery_gate','READY' if ready else 'FROZEN'))
            self._audit('gate_ready' if ready else 'gate_frozen',{'reason':reason})

    def record_intent(self,order,group_id=None):
        raw=self.serializer.serialize(order.events[0]);cid=str(order.client_order_id)
        with self.transaction():
            row=self.db.execute('SELECT order_sha256,group_id FROM intents WHERE client_order_id=?',(cid,)).fetchone()
            if row and (row['order_sha256']!=digest(raw) or row['group_id']!=group_id):raise PersistenceError('intent_id_conflict')
            if not row:
                self.db.execute('INSERT INTO intents(client_order_id,order_sha256,group_id) VALUES (?,?,?)',(cid,digest(raw),group_id))
                self._store('order',cid,order.events)
                self._audit('intent_persisted',{'client_order_id':cid})
        return cid

    def mark_dispatch_attempt(self,cid,*,cancel=False):
        with self.transaction():
            field='cancel_attempted' if cancel else 'dispatch_attempted'
            row=self.db.execute(f'SELECT {field} FROM intents WHERE client_order_id=?',(cid,)).fetchone()
            if not row:raise PersistenceError('intent_not_persisted')
            if row[0]:raise PersistenceError('dispatch_already_attempted_query_required')
            self.db.execute(f'UPDATE intents SET {field}=1 WHERE client_order_id=?',(cid,))
            self._audit('cancel_attempt_persisted' if cancel else 'submit_attempt_persisted',{'client_order_id':cid})

    def _cancel_ledger(self,cid):
        """Schema-1 extension in existing general entities; old bits never reset."""
        row=self.db.execute('SELECT cancel_attempted FROM intents WHERE client_order_id=?',(cid,)).fetchone()
        if row is None:raise PersistenceError('intent_not_persisted')
        raw=self.load().get('phase4:cancel-authorizations:v1:'+cid)
        if raw is None:return dict(version=CANCEL_LEDGER_VERSION,legacy_attempts=int(bool(row[0])),attempts=[])
        try:
            ledger=json.loads(raw)
            if (set(ledger)!={'version','legacy_attempts','attempts'}
                    or type(ledger['version']) is not int or ledger['version']!=CANCEL_LEDGER_VERSION
                    or type(ledger['legacy_attempts']) is not int or ledger['legacy_attempts'] not in {0,1}
                    or type(ledger['attempts']) is not list
                    or len(ledger['attempts'])+ledger['legacy_attempts']>MAX_CANCEL_AUTHORIZATIONS):
                raise PersistenceError('cancel_ledger_invalid')
            tokens=set();queries=set()
            for attempt in ledger['attempts']:
                if (type(attempt) is not dict or set(attempt)!={'authorization_id','run_id','proof','dispatch_started','abandoned'}
                        or any(type(attempt[k]) is not str or re.fullmatch('[a-f0-9]{32}',attempt[k]) is None
                               for k in ('authorization_id','run_id'))
                        or any(type(attempt[k]) is not bool for k in ('dispatch_started','abandoned'))
                        or (attempt['dispatch_started'] and attempt['abandoned'])):
                    raise PersistenceError('cancel_ledger_invalid')
                proof=_cancel_proof(attempt['proof'],fresh=False,source_kind=self.cancel_source_kind)
                if proof['client_order_id']!=cid or attempt['authorization_id'] in tokens or proof['query_id'] in queries:
                    raise PersistenceError('cancel_ledger_invalid')
                tokens.add(attempt['authorization_id']);queries.add(proof['query_id'])
            expected=bool(ledger['legacy_attempts'] or any(a['dispatch_started'] for a in ledger['attempts']))
            if bool(row[0])!=expected:raise PersistenceError('cancel_legacy_flag_conflict')
            return ledger
        except PersistenceError:raise
        except Exception:raise PersistenceError('cancel_ledger_invalid') from None

    def cancel_authorizations(self,cid):
        with self.lock:
            self.verify_integrity()
            return self._cancel_ledger(str(cid))

    def reserve_cancel_authorization(self,cid,proof,*,run_id,authorization_id):
        """Reserve bounded attempt from new verified observation, not a wire send.

        Reservations count toward the fixed cap, including a crash before send.
        A restarted coordinator cannot reuse one: consumption also requires its
        in-memory run/ticket and the current native facts at the final hook.
        """
        cid=str(cid);proof=json.loads(canonical(_cancel_proof(proof,fresh=True,source_kind=self.cancel_source_kind)))
        if (proof['client_order_id']!=cid or any(type(v) is not str or re.fullmatch('[a-f0-9]{32}',v) is None
                for v in (run_id,authorization_id))):raise PersistenceError('cancel_authorization_identity_invalid')
        with self.transaction():
            ledger=self._cancel_ledger(cid)
            if len(ledger['attempts'])+ledger['legacy_attempts']>=MAX_CANCEL_AUTHORIZATIONS:
                raise PersistenceError('cancel_attempt_limit_reached')
            if any(a['proof']['query_id']==proof['query_id'] for a in ledger['attempts']):
                raise PersistenceError('cancel_query_evidence_already_used')
            old=[a for a in ledger['attempts'] if not a['dispatch_started'] and not a['abandoned']]
            for a in old:a['abandoned']=True
            entry=dict(authorization_id=authorization_id,run_id=run_id,proof=proof,
                       dispatch_started=False,abandoned=False)
            ledger['attempts'].append(entry)
            self.add('phase4:cancel-authorizations:v1:'+cid,canonical(ledger))
            self._audit('cancel_authorization_reserved',{'client_order_id':cid,
                'attempt':len(ledger['attempts'])+ledger['legacy_attempts'],
                'query_id':proof['query_id'],'proof_sha256':digest(canonical(proof)),
                'superseded_unconsumed':len(old)})
        return authorization_id

    def consume_cancel_authorization(self,cid,authorization_id,*,run_id,proof):
        """Commit exactly once at final post-quota boundary before transport."""
        cid=str(cid);_cancel_proof(proof,fresh=True,source_kind=self.cancel_source_kind)
        with self.transaction():
            ledger=self._cancel_ledger(cid)
            matches=[a for a in ledger['attempts'] if a['authorization_id']==authorization_id]
            if len(matches)!=1:raise PersistenceError('cancel_authorization_missing')
            entry=matches[0]
            if entry['run_id']!=run_id or entry['proof']!=proof or entry['dispatch_started'] or entry['abandoned']:
                raise PersistenceError('cancel_authorization_not_current')
            native=native_cancel_facts(self.load_order(ClientOrderId(cid)))
            if any(proof[k]!=v for k,v in native.items()):raise PersistenceError('cancel_native_facts_changed')
            # The entry check precedes RLock acquisition and full integrity /
            # native deserialization work. Time spent there cannot extend a
            # permit: check again under the transaction lock, before writing.
            _cancel_proof(proof,fresh=True,source_kind=self.cancel_source_kind)
            entry['dispatch_started']=True
            self.add('phase4:cancel-authorizations:v1:'+cid,canonical(ledger))
            self.db.execute('UPDATE intents SET cancel_attempted=1 WHERE client_order_id=?',(cid,))
            self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('recovery_gate','FROZEN'))
            self._audit('cancel_dispatch_consumed',{'client_order_id':cid,
                'attempt':ledger['legacy_attempts']+ledger['attempts'].index(entry)+1,
                'query_id':proof['query_id'],'proof_sha256':digest(canonical(proof))})

    def abandon_cancel_authorization(self,cid,authorization_id,*,run_id):
        with self.transaction():
            ledger=self._cancel_ledger(str(cid))
            matches=[a for a in ledger['attempts'] if a['authorization_id']==authorization_id and a['run_id']==run_id]
            if len(matches)!=1:raise PersistenceError('cancel_authorization_missing')
            entry=matches[0]
            if entry['dispatch_started'] or entry['abandoned']:return
            entry['abandoned']=True
            self.add('phase4:cancel-authorizations:v1:'+str(cid),canonical(ledger))
            self._audit('cancel_authorization_abandoned',{'client_order_id':str(cid),
                'query_id':entry['proof']['query_id']})

    def intentions(self, *, group_id=None):
        with self.lock:
            if group_id is not None:
                return [dict(row) for row in self.db.execute(
                    'SELECT * FROM intents WHERE group_id=? ORDER BY client_order_id', (group_id,))]
            return [dict(row) for row in self.db.execute('SELECT * FROM intents ORDER BY client_order_id')]
    def audits(self):
        with self.lock:
            return [dict(row) for row in self.db.execute('SELECT * FROM audit ORDER BY seq')]

    @contextmanager
    def newest_audit_details(self, code):
        with self.lock, closing(self.db.execute('SELECT details FROM audit WHERE code=? ORDER BY seq DESC', (code,))) as cursor:
            yield (json.loads(row[0]) for row in cursor)

    def _store(self,kind,key,objects):
        values=[self.serializer.serialize(obj) for obj in objects]
        blob=msgspec.msgpack.encode(values)
        with self.transaction():
            if kind in {'order','position','account'}:
                history=kind
                if kind in {'order','position'} and self.db.execute('SELECT 1 FROM entities WHERE kind=? AND id=?',
                                                                     ('superseded_'+kind,key)).fetchone():
                    history='corrected_'+kind
                existing={r['event_id']:r for r in self.db.execute('SELECT * FROM event_history WHERE kind=? AND entity_id=?',(history,key))}
                if len(objects)<len(existing):raise PersistenceError('native_history_regression')
                for ordinal,(obj,raw) in enumerate(zip(objects,values)):
                    event_id=str(obj.id)
                    prior=existing.get(event_id)
                    if prior and (prior['sha256']!=digest(raw) or prior['ordinal']!=ordinal):raise PersistenceError('native_event_conflict')
                    if not prior:self.db.execute('INSERT INTO event_history VALUES (?,?,?,?,?,?)',(history,key,event_id,raw,digest(raw),ordinal))
            self.db.execute('INSERT OR REPLACE INTO entities VALUES (?,?,?,?)',(kind,key,blob,digest(blob)))
            self._audit('native_entity_persisted',{'kind':kind,'entity_id':key,'events':len(objects)})

    def supersede_native_fill_projection(self, order, position):
        """Publish a corrected native projection without deleting or replacing original events."""
        with self.lock:
            if not self._depth:raise PersistenceError('native_transaction_required')
            for kind,key,events in (('order',str(order.client_order_id),order.events),
                                    ('position',str(position.id),position.events)):
                if not events or self.db.execute('SELECT 1 FROM entities WHERE kind=? AND id=?',
                                                 ('superseded_'+kind,key)).fetchone():
                    raise PersistenceError('native_fill_projection_already_corrected')
                result=self.db.execute('INSERT INTO entities SELECT ?,id,payload,sha256 FROM entities WHERE kind=? AND id=?',
                                       ('superseded_'+kind,kind,key))
                if result.rowcount!=1:raise PersistenceError('native_fill_projection_missing')
                self._store(kind,key,events)

    def _account_event_reader(self):
        opening = self.db.execute("SELECT 1 FROM entities WHERE kind='general' AND id='openai:opening'").fetchone()
        return self._exact_openai_account_event if opening is not None else self.serializer.deserialize

    @staticmethod
    def _exact_openai_account_event(raw):
        """OpenAI cash snapshots keep decimal balances through native deserialization."""
        row = msgspec.msgpack.decode(raw)
        if (row.get('type') != 'AccountState' or row.get('account_type') != 'CASH'
                or row.get('base_currency') is not None or row.get('margins') != []
                or row['account_id'].split('-',1)[0] not in ('BITGET','GATE')):
            raise PersistenceError('openai_cash_snapshot_scope_invalid')
        balances = []
        with localcontext() as context:
            context.prec = 80
            for item in row['balances']:
                currency = Currency.from_str(item['currency'])
                amounts = tuple(Decimal(item[name]) for name in ('total','locked','free'))
                if not all(amount.is_finite() and amount >= 0 for amount in amounts):
                    raise PersistenceError('openai_cash_snapshot_balance_invalid')
                money = tuple(Money.from_decimal(amount,currency) for amount in amounts)
                if tuple(value.as_decimal() for value in money) != amounts:
                    raise PersistenceError('openai_cash_snapshot_precision_mismatch')
                balances.append(AccountBalance(*money))
        return AccountState(AccountId(row['account_id']),AccountType.CASH,None,row['reported'],
                            balances,[],row['info'],UUID4.from_str(row['event_id']),row['ts_event'],row['ts_init'])

    def _read_objects(self, kind):
        deserialize = self._account_event_reader() if kind == 'account' else self.serializer.deserialize
        return {row['id']: [deserialize(raw) for raw in msgspec.msgpack.decode(row['payload'])]
                for row in self.db.execute('SELECT id,payload FROM entities WHERE kind=? ORDER BY id', (kind,))}

    def _objects(self, kind):
        with self.lock:
            self.verify_integrity()
            return self._read_objects(kind)

    def add_instrument(self,value):
        for currency in (value.get_base_currency(),value.quote_currency,value.get_settlement_currency()):
            if currency is not None:self.add_currency(currency)
        self._store('instrument',str(value.id),[value])
    def add_currency(self,value):
        # Currency has a native scalar state but no MsgSpecSerializer delegate.
        self.add('currency:'+value.code,msgspec.msgpack.encode(value.__getstate__()))
    def add_synthetic(self,value):raise PersistenceError('synthetic_instrument_not_enabled')
    def add_account(self,value):
        # The account history and its currency definitions form one cache update.
        with self.transaction():
            for currency in value.currencies():self.add_currency(currency)
            self._store('account',str(value.id),value.events)
    def append_account_state(self, event):
        """Append a verified snapshot without re-encoding the audited history."""
        if type(event) is not AccountState:
            raise PersistenceError('native_account_event_required')
        key = str(event.account_id)
        with self.transaction():
            row = self.db.execute("SELECT payload FROM entities WHERE kind='account' AND id=?", (key,)).fetchone()
            history = list(self.db.execute(
                "SELECT event_id,ordinal,payload FROM event_history WHERE kind='account' AND entity_id=? ORDER BY ordinal",
                (key,)))
            if row is None or not history:
                raise PersistenceError('native_account_history_missing')
            prefix = msgspec.msgpack.decode(row['payload'])
            if (prefix != [entry['payload'] for entry in history]
                    or any(entry['ordinal'] != index for index,entry in enumerate(history))
                    or str(event.id) in {entry['event_id'] for entry in history}):
                raise PersistenceError('native_account_history_conflict')
            deserialize = self._account_event_reader()
            events = [deserialize(saved) for saved in prefix]
            account = AccountFactory.create(events[0])
            for previous in events[1:]:
                account.apply(previous)
            if (account.id != event.account_id or event.account_type != account.type
                    or event.ts_event < events[-1].ts_event):
                raise PersistenceError('native_account_event_mismatch')
            account.apply(event)
            for currency in account.currencies():
                self.add_currency(currency)
            raw = self.serializer.serialize(event)
            blob = msgspec.msgpack.encode([*prefix, raw])
            self.db.execute("INSERT INTO event_history VALUES ('account',?,?,?,?,?)",
                            (key,str(event.id),raw,digest(raw),len(prefix)))
            self.db.execute("UPDATE entities SET payload=?,sha256=? WHERE kind='account' AND id=?",
                            (blob,digest(blob),key))
            self._audit('native_entity_persisted',{'kind':'account','entity_id':key,'events':len(prefix)+1})

    def update_account(self,value):self.add_account(value)
    def add_order(self,value,position_id=None,client_id=None):
        self._store('order',str(value.client_order_id),value.events)
        self.index_order_position(value.client_order_id,position_id)
        if client_id is not None:self.add('client:'+str(value.client_order_id),str(client_id).encode())
    def update_order(self,value):self._store('order',str(value.client_order_id),value.events)
    def add_position(self,value):self._store('position',str(value.id),value.events)
    def update_position(self,value):self.add_position(value)
    def index_order_position(self,client_order_id,position_id):
        if position_id is not None:self.add('position:'+str(client_order_id),str(position_id).encode())
    def add(self,key,value):
        if not isinstance(value,bytes):raise PersistenceError('native_general_bytes_required')
        blob=msgspec.msgpack.encode([value])
        with self.transaction():self.db.execute('INSERT OR REPLACE INTO entities VALUES (?,?,?,?)',('general',str(key),blob,digest(blob)))

    def _read_fields(self):
        return {row['id']: msgspec.msgpack.decode(row['payload'])[0]
                for row in self.db.execute("SELECT id,payload FROM entities WHERE kind='general'")}

    def load(self):
        with self.lock:
            self.verify_integrity()
            return self._read_fields()

    def load_field(self, key):
        with self.verified_read():
            row = self.db.execute("SELECT payload FROM entities WHERE kind='general' AND id=?", (key,)).fetchone()
            return None if row is None else msgspec.msgpack.decode(row['payload'])[0]

    def load_currencies(self):
        result={}
        for key,raw in self.load().items():
            if key.startswith('currency:'):
                code,precision,iso,name,kind=msgspec.msgpack.decode(raw)
                result[code]=Currency(code,precision,iso,name,CurrencyType(kind))
                Currency.register(result[code],overwrite=False)
        return result
    def load_instruments(self):return {v[0].id:v[0] for v in self._objects('instrument').values()}
    def load_synthetics(self):return {}
    def load_accounts(self):
        result={}
        for events in self._objects('account').values():
            obj=AccountFactory.create(events[0])
            for event in events[1:]:obj.apply(event)
            result[obj.id]=obj
        return result
    @staticmethod
    def _replay_order(events):
        obj=OrderUnpacker.from_init(events[0])
        for event in events[1:]:obj.apply(event)
        return obj
    def _replay_orders(self, histories):
        orders = (self._replay_order(events) for events in histories.values())
        return {order.client_order_id: order for order in orders}

    def load_orders(self):
        return self._replay_orders(self._objects('order'))

    def _order_snapshot_rows(self):
        return self._read_fields(), self._read_objects('order'), self.intentions()

    @classmethod
    @contextmanager
    def open_order_snapshot(cls, path):
        """Read immediately after the new read transaction has passed its full integrity check."""
        with closing(cls(path, read_only=True)) as store:
            fields, histories, intents = store._order_snapshot_rows()
            yield store, (fields, store._replay_orders(histories), intents)

    def load_order_snapshot(self):
        """Read reporting fields, native orders and intents under one integrity check."""
        with self.lock:
            self.verify_integrity()
            fields, histories, intentions = self._order_snapshot_rows()
        return fields, self._replay_orders(histories), intentions

    def _read_order(self, key):
        row = self.db.execute("SELECT payload,sha256 FROM entities WHERE kind='order' AND id=?", (str(key),)).fetchone()
        if row is None:
            return None
        if digest(row['payload']) != row['sha256']:
            raise PersistenceError('native_payload_checksum_failure')
        events = [self.serializer.deserialize(raw) for raw in msgspec.msgpack.decode(row['payload'])]
        return self._replay_order(events)

    def load_pending_order(self,key):
        """Validate one order written inside a transaction before sealing the ledger."""
        with self.lock:
            if not self._depth:raise PersistenceError('native_transaction_required')
            return self._read_order(key)
    def load_positions(self):
        result={};instruments=self.load_instruments()
        for events in self._objects('position').values():
            obj=Position(instruments[events[0].instrument_id],events[0])
            for event in events[1:]:obj.apply(event)
            result[obj.id]=obj
        return result
    def load_all(self):return dict(currencies=self.load_currencies(),instruments=self.load_instruments(),synthetics={},accounts=self.load_accounts(),orders=self.load_orders(),positions=self.load_positions())
    def load_index_order_position(self):return {ClientOrderId(k[9:]):PositionId(v.decode()) for k,v in self.load().items() if k.startswith('position:')}
    def load_index_order_client(self):return {ClientOrderId(k[7:]):ClientId(v.decode()) for k,v in self.load().items() if k.startswith('client:')}
    def load_account(self,key):return self.load_accounts().get(key)
    def load_order(self, key):
        with self.lock:
            self.verify_integrity()
            order = self._read_order(key)
            return order if order is not None and order.client_order_id == key else None
    def load_position(self,key):return self.load_positions().get(key)
    def load_instrument(self,key):return self.load_instruments().get(key)
    def load_currency(self,key):return self.load_currencies().get(key)
    def load_synthetic(self,key):return None
    def load_actor(self,key):return msgspec.msgpack.decode(self.load().get('actor:'+str(key),b'\x80'))
    def load_strategy(self,key):return msgspec.msgpack.decode(self.load().get('strategy:'+str(key),b'\x80'))
    def update_actor(self,value):self.add('actor:'+str(value.id),msgspec.msgpack.encode(value.save()))
    def update_strategy(self,value):self.add('strategy:'+str(value.id),msgspec.msgpack.encode(value.save()))
    def snapshot_order_state(self,value):self.update_order(value)
    def snapshot_position_state(self,value,ts_snapshot,unrealized_pnl=None):self.update_position(value)
    def heartbeat(self,timestamp):self.add('heartbeat',str(timestamp).encode())
    def flush(self):raise PersistenceError('destructive_flush_forbidden')
    def delete_order(self,key):raise PersistenceError('history_delete_forbidden')
    def delete_position(self,key):raise PersistenceError('history_delete_forbidden')

    def restore_cache(self):
        self.verify_integrity()
        cache=Cache(database=self)
        cache.cache_all();cache.cache_orders();cache.cache_general();cache.build_index()
        if not cache.check_integrity():raise PersistenceError('native_cache_integrity_failure')
        return cache

    def checkpoint_cache(self,cache):
        """Explicit import for an already-existing native cache; normal callbacks persist incrementally."""
        for value in cache.instruments():self.add_instrument(value)
        for value in cache.accounts():self.add_account(value)
        for value in cache.orders():self.add_order(value,position_id=value.position_id)
        for value in cache.positions():self.add_position(value)

    def backup(self,destination):
        destination=long_io(destination)
        if destination.exists():raise PersistenceError('backup_target_exists')
        with self.lock:
            self.verify_integrity()
            target=sqlite3.connect(destination)
            try:self.db.backup(target)
            finally:target.close()
        return digest(destination.read_bytes())
