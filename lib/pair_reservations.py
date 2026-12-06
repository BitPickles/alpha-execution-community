"""Atomic two-leg reservations for native workers sharing the same trading account."""
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, localcontext
from hashlib import sha256
from pathlib import Path
import json
import sqlite3
import time

from lib.local_paths import long_io


class FundsUnavailable(ValueError):
    def __init__(self, code, pool=None):
        super().__init__(code)
        self.pool = pool


def _amount(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation,TypeError,ValueError):
        raise FundsUnavailable('ACCOUNT_AMOUNT_UNKNOWN') from None
    if not amount.is_finite() or amount < 0 or amount.adjusted() > 28 or amount.as_tuple().exponent < -28:
        raise FundsUnavailable('ACCOUNT_AMOUNT_UNKNOWN')
    return amount


def _pool_key(pool):
    # Venue account identity, margin pool and settlement asset. Key aliases never partition a real wallet.
    if not isinstance(pool,tuple) or len(pool)!=4 or not all(type(v) is str and 0<len(v)<=160 for v in pool):
        raise FundsUnavailable('ACCOUNT_POOL_UNKNOWN')
    return sha256(json.dumps(pool,ensure_ascii=True,separators=(',',':')).encode()).hexdigest()


class PairReservations:
    def __init__(self, path, *, clock=None):
        self.path = Path(path)
        self.clock = clock or (lambda:time.time_ns()//1_000_000)
        with self.transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS pair_groups (id TEXT PRIMARY KEY, owner TEXT NOT NULL, revision INTEGER NOT NULL, terms TEXT NOT NULL, settled INTEGER)')
            db.execute('CREATE TABLE IF NOT EXISTS pair_holds (pool TEXT NOT NULL, trade TEXT NOT NULL REFERENCES pair_groups(id), amount TEXT NOT NULL, PRIMARY KEY(pool,trade))')
            db.execute('CREATE TABLE IF NOT EXISTS pair_pool_reconciled (pool TEXT PRIMARY KEY, at_ms INTEGER NOT NULL)')

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(long_io(self.path),timeout=5,isolation_level=None)
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def reserve(self, group, strategy_id, revision, costs, balances, *, observed_at_ms):
        """costs maps real wallet tuples to required units. balances supplies confirmed free funds and local exchange locks."""
        if (not isinstance(group,str) or not 1<=len(group)<=100 or not isinstance(strategy_id,str)
                or not 1<=len(strategy_id)<=100 or type(revision) is not int or revision<1 or not costs):
            raise FundsUnavailable('RESERVATION_SCOPE_INVALID')
        if type(observed_at_ms) is not int or not 0<=self.clock()-observed_at_ms<=5000:
            raise FundsUnavailable('ACCOUNT_SNAPSHOT_STALE')
        requirements = {_pool_key(pool):_amount(amount) for pool,amount in costs.items()}
        if any(not qty for qty in requirements.values()):
            raise FundsUnavailable('RESERVATION_AMOUNT_INVALID')
        with self.transaction() as db, localcontext() as arithmetic:
            arithmetic.prec = 80
            terms = json.dumps(sorted((key,str(amount.normalize())) for key,amount in requirements.items()))
            prior = db.execute('SELECT owner,revision,terms,settled FROM pair_groups WHERE id=?',(group,)).fetchone()
            if prior is not None:
                if prior!=(strategy_id,revision,terms,None):
                    raise FundsUnavailable('RESERVATION_ALREADY_CONSUMED')
                return {'state':'RESERVED','reused':True,'low':[]}
            low = []
            for pool in costs:
                key = _pool_key(pool)
                evidence = balances.get(pool)
                if not isinstance(evidence,dict) or not isinstance(evidence.get('locks',{}),dict):
                    raise FundsUnavailable('ACCOUNT_POOL_UNKNOWN',pool)
                cutoff = db.execute('SELECT at_ms FROM pair_pool_reconciled WHERE pool=?',(key,)).fetchone()
                if cutoff and observed_at_ms<=cutoff[0]:
                    raise FundsUnavailable('ACCOUNT_RECONCILIATION_REQUIRED',pool)
                outstanding = db.execute('SELECT trade,amount FROM pair_holds WHERE pool=?',(key,))
                # Available funds already exclude exchange-confirmed locks. Only subtract the unreflected part of each local hold.
                free = _amount(evidence.get('available'))
                for trade,amount in outstanding:
                    locked = _amount(evidence.get('locks',{}).get(trade,0))
                    free -= max(Decimal(0),Decimal(amount)-locked)
                needed = requirements[key]
                if free<needed:
                    raise FundsUnavailable('INSUFFICIENT_AVAILABLE_FUNDS',pool)
                if free-needed<needed:
                    low.append({'venue':pool[0],'asset':pool[3],'remaining':str(free-needed)})
            db.execute('INSERT INTO pair_groups VALUES(?,?,?,?,NULL)',(group,strategy_id,revision,terms))
            db.executemany('INSERT INTO pair_holds VALUES(?,?,?)',[(k,group,str(v)) for k,v in requirements.items()])
            return {'state':'RESERVED','reused':False,'low':low}

    def settle(self, group, *, reconciled_at_ms):
        """The native caller reconciles both exchanges or proves no dispatch before releasing the group."""
        if type(reconciled_at_ms) is not int or not 0<reconciled_at_ms<=self.clock():
            raise FundsUnavailable('ACCOUNT_RECONCILIATION_REQUIRED')
        with self.transaction() as db:
            original = db.execute('SELECT settled FROM pair_groups WHERE id=?',(group,)).fetchone()
            if original is None:
                raise FundsUnavailable('RESERVATION_NOT_FOUND')
            if original[0] is not None:
                return
            db.execute('''INSERT INTO pair_pool_reconciled(pool,at_ms)
                SELECT pool,? FROM pair_holds WHERE trade=?
                ON CONFLICT(pool) DO UPDATE SET at_ms=MAX(at_ms,excluded.at_ms)''',(reconciled_at_ms,group))
            db.execute('DELETE FROM pair_holds WHERE trade=?',(group,))
            db.execute('UPDATE pair_groups SET settled=? WHERE id=?',(reconciled_at_ms,group))
