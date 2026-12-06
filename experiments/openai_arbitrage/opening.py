"""M4-only opening balance acceptance using the existing native cache store."""
from contextlib import closing, contextmanager
from decimal import Decimal, localcontext
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
from tempfile import TemporaryDirectory
import time

from .mac_readonly import (
    ASSETS, BALANCE_FIELDS, INSTRUMENTS, OPTIONAL_OPENING_ASSETS, ReadOnlyRefused,
    _capture, _compare_balances, _number,
    _regular_bytes, _save_private, _uid,
)


def _plain(path):
    info = path.lstat()
    if (path.resolve(strict=True) != path or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise ReadOnlyRefused('LEDGER_FILE_UNSAFE')
    return info


def _private_dir(path):
    info = path.lstat()
    if (path.resolve(strict=True) != path or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ReadOnlyRefused('LEDGER_DIRECTORY_UNSAFE')


def _stopped(path):
    return not path.is_symlink() and path.is_file()


def _legacy_scope(root):
    cfg = json.loads(_regular_bytes(root / 'config.json'))
    fields = (
        (cfg.get('ledger', {}).get('path', 'data/arb.sqlite3'), 'data/arb.sqlite3'),
        (cfg.get('strategy', {}).get('live_journal', 'data/live_orders.jsonl'), 'data/live_orders.jsonl'),
        (cfg.get('strategy', {}).get('trader_lock_file', 'data/trader.lock'), 'data/trader.lock'),
        (cfg.get('strategy', {}).get('stop_file', 'STOP'), 'STOP'),
    )
    if any(root / setting != root / expected for setting, expected in fields):
        raise ReadOnlyRefused('LEGACY_LEDGER_SCOPE_UNVERIFIED')


@contextmanager
def _legacy_lock(root):
    import fcntl

    _legacy_scope(root)
    if not _stopped(root / 'STOP'):
        raise ReadOnlyRefused('LEGACY_STOP_REQUIRED')
    path = root / 'data/trader.lock'
    _plain(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            raise ReadOnlyRefused('LEGACY_TRADER_LOCK_UNAVAILABLE') from None
        yield


def _legacy_counts(database, journal):
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ReadOnlyRefused('LEGACY_LEDGER_INTEGRITY_UNVERIFIED')
        rows = db.execute('SELECT session_id,status,paired,residual_base,error,raw_json FROM arb_cycles').fetchall()
    sessions, unresolved, historical = set(), 0, 0
    for session_id, status, paired, residual, error, raw in rows:
        if not session_id or session_id in sessions:
            raise ReadOnlyRefused('LEGACY_LEDGER_ID_UNVERIFIED')
        sessions.add(session_id)
        zero = isinstance(residual, str) and _number(residual, signed=True) is not None and Decimal(residual) == 0
        settled = (status in ('filled', 'completed') and paired == 1 and zero) or (
            status == 'resolved_no_exposure' and zero)
        if status == 'sell_not_filled':
            # The pinned old trader records its intended quantities in this row.
            # The raw outcome, rather than the intended leg quantities, marks no fill.
            data = json.loads(raw)
            settled = isinstance(data, dict) and data.get('status') == 'sell_not_filled' and (zero or residual is None)
        unresolved += not settled
        historical += bool(error) or status in ('sell_not_filled', 'resolved_no_exposure')
    missing = set()
    with journal.open(encoding='utf-8') as stream:
        for line in stream:
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get('session_id'), str) or not row.get('event'):
                raise ReadOnlyRefused('LEGACY_JOURNAL_UNVERIFIED')
            if row['event'] in ('sell_first_intent', 'cycle_complete') and row['session_id'] not in sessions:
                missing.add(row['session_id'])
    return dict(unresolved_groups=unresolved, missing_journal_sessions=len(missing),
                historical_exception_rows=historical, historical_status='PRESERVED_NOT_REVERIFIED')


def _legacy_quiescence(root, private):
    old = root / 'data/arb.sqlite3'
    wal = old.with_name(old.name + '-wal')
    journal = root / 'data/live_orders.jsonl'
    if old.with_name(old.name + '-journal').exists():
        raise ReadOnlyRefused('LEGACY_LEDGER_HOT_JOURNAL')
    paths = (old, journal, wal) if wal.exists() else (old, journal)

    def fingerprint():
        infos = [_plain(path) for path in paths]
        return [(info.st_ino, info.st_size, info.st_mtime_ns) for info in infos]

    before = fingerprint()
    if any(size > 512_000_000 for _, size, _ in before):
        raise ReadOnlyRefused('LEGACY_LEDGER_SIZE_UNVERIFIED')
    with TemporaryDirectory(dir=private, prefix='.legacy-audit-') as tmp:
        target = Path(tmp)
        for path in paths:
            shutil.copyfile(path, target / path.name)
        if before != fingerprint() or wal.exists() != (wal in paths):
            raise ReadOnlyRefused('LEGACY_LEDGER_CHANGED')
        result = _legacy_counts(target / old.name, target / journal.name)
    return result


def _opening_asset_scope(venue, assets):
    return set(ASSETS[venue]) <= set(assets) <= set(ASSETS[venue] + OPTIONAL_OPENING_ASSETS[venue])


def _opening_inputs(report, facts):
    venues = report['venues']
    if any(venues.get(venue, {}).get('all_spot_open_zero') is not True
           or venues[venue].get('open_order_count_first_page') != 0 for venue in ASSETS):
        raise ReadOnlyRefused('OPEN_ORDERS_NOT_CONFIRMED_ZERO')
    if (venues['gate'].get('trade_crosscheck', '').endswith('_CONFLICT')
            or venues['gate'].get('trade_crosscheck') == 'GATE_ORDER_ID_DUPLICATE'):
        raise ReadOnlyRefused('GATE_HISTORY_CONFLICT')
    for venue in ASSETS:
        captured = facts.get(venue, {})
        if (not _uid(captured.get('account_id')) or type(captured.get('observed_at_ms')) is not int
                or not 0 <= time.time_ns() // 1_000_000 - captured['observed_at_ms'] <= 60_000):
            raise ReadOnlyRefused('OPENING_ACCOUNT_OR_TIME_UNVERIFIED')
        if not _opening_asset_scope(venue, captured['balances']):
            raise ReadOnlyRefused('OPENING_BALANCE_SCOPE_UNVERIFIED')
        for row in captured['balances'].values():
            if any(_number(row.get(field)) is None for field in BALANCE_FIELDS):
                raise ReadOnlyRefused('OPENING_BALANCE_INCOMPLETE')
            with localcontext() as ctx:
                ctx.prec = 80
                if Decimal(row['total']) != Decimal(row['available']) + Decimal(row['locked']):
                    raise ReadOnlyRefused('OPENING_BALANCE_COMPONENT_CONFLICT')
            if venue == 'bitget' and (_number(row.get('debt')) is None or Decimal(row['debt']) != 0):
                raise ReadOnlyRefused('BITGET_DEBT_UNVERIFIED')


def _native_currencies(precision):
    from nautilus_trader.model.enums import CurrencyType
    from nautilus_trader.model.objects import Currency, FIXED_PRECISION

    required = {asset for assets in ASSETS.values() for asset in assets}
    optional = {asset for assets in OPTIONAL_OPENING_ASSETS.values() for asset in assets}
    if not required <= set(precision) <= required | optional:
        raise ReadOnlyRefused('NATIVE_CURRENCY_SCOPE_UNVERIFIED')
    currencies = {}
    for code, digits in precision.items():
        if type(digits) is not int or not 0 <= digits <= FIXED_PRECISION:
            raise ReadOnlyRefused('NATIVE_CURRENCY_PRECISION_UNVERIFIED')
        current = Currency.from_str(code)
        currency = Currency(code, digits, current.iso4217, current.name, CurrencyType.CRYPTO)
        if current.precision != digits:
            Currency.register(currency, overwrite=True)
        currencies[code] = currency
    return currencies


def _native_seed(store, facts, legacy):
    from nautilus_trader.accounting.accounts.cash import CashAccount
    from nautilus_trader.core.uuid import UUID4
    from nautilus_trader.model.enums import AccountType
    from nautilus_trader.model.events import AccountState
    from nautilus_trader.model.identifiers import AccountId
    from nautilus_trader.model.objects import Currency, FIXED_PRECISION
    from integrations.nautilus.cash_balances import cash_event_balances

    precision = {}
    for venue, captured in facts.items():
        if not _opening_asset_scope(venue, captured['balances']):
            raise ReadOnlyRefused('OPENING_BALANCE_SCOPE_UNVERIFIED')
        for asset, row in captured['balances'].items():
            with localcontext() as ctx:
                ctx.prec = 80
                digits = max(-Decimal(row[field]).normalize().as_tuple().exponent
                             for field in BALANCE_FIELDS)
            precision[asset] = min(FIXED_PRECISION, max(digits, precision.get(asset, Currency.from_str(asset).precision)))
    _native_currencies(precision)
    with store.transaction():
        for venue, captured in facts.items():
            rows, info = cash_event_balances({asset:tuple(row[k] for k in BALANCE_FIELDS)
                                              for asset,row in captured['balances'].items()})
            ts = captured['observed_at_ms'] * 1_000_000
            account_id = AccountId(venue.upper() + '-' + captured['account_id'])
            state = AccountState(account_id, AccountType.CASH, None, True, rows, [], info, UUID4(), ts, ts)
            store.add_account(CashAccount(state))
        store.add('openai:opening', json.dumps(dict(precision=precision, opening=facts, legacy=legacy),
                                             allow_nan=False).encode())
        store.audit('openai_opening_created', {'live_enabled': False})


def _native_checkpoint(store, *, verify_seed=False):
    from integrations.nautilus.cash_balances import exchange_cash_balances

    raw = store.load().get('openai:opening')
    if raw is None:
        raise ReadOnlyRefused('NATIVE_OPENING_MISSING')
    meta = json.loads(raw)
    _native_currencies(meta['precision'])
    cache = store.restore_cache()
    if cache.orders() or cache.positions() or store.intentions() or len(cache.accounts()) != len(ASSETS):
        raise ReadOnlyRefused('NATIVE_OPENING_NOT_QUIESCENT')
    expected = {}
    for account in cache.accounts():
        venue, identity = str(account.id).split('-', 1)
        venue = venue.lower()
        captured = meta['opening'][venue]
        if captured['account_id'] != identity:
            raise ReadOnlyRefused('NATIVE_OPENING_ACCOUNT_CONFLICT')
        rows = {asset:dict(zip(BALANCE_FIELDS, (format(n,'f') for n in values),strict=True))
                for asset,values in exchange_cash_balances(account).items()}
        if not _opening_asset_scope(venue, rows) or set(rows) != set(captured['balances']):
            raise ReadOnlyRefused('NATIVE_OPENING_CURRENCY_CONFLICT')
        if verify_seed and any(Decimal(value) != Decimal(captured['balances'][coin][key])
                               for coin, row in rows.items() for key, value in row.items()):
            raise ReadOnlyRefused('NATIVE_OPENING_ROUNDTRIP_MISMATCH')
        expected[venue] = dict(account_id=identity, instrument=INSTRUMENTS[venue],
                               observed_at_ms=captured['observed_at_ms'], balances=rows)
    return dict(version=1, source='NEW_SYSTEM_INVENTORY_LEDGER', venues=expected)


def _audit_recheck(store, facts, checkpoint):
    # A retained baseline may be older than the fresh observation on a retry.
    # Native balances remain immutable. Scope and freshness of the current read
    # are checked independently in _opening_inputs.
    aligned = {venue: {**row, 'observed_at_ms': facts[venue]['observed_at_ms']}
               for venue, row in checkpoint['venues'].items()}
    statuses, deltas = _compare_balances(facts, {**checkpoint, 'venues': aligned})
    ready = all(value == 'MATCH' for row in statuses.values() for value in row.values())
    with store.transaction():
        store.add(f'openai:check:{time.time_ns()}', json.dumps(dict(
            observations=facts, opening_times={v:r['observed_at_ms'] for v,r in checkpoint['venues'].items()},
            results=statuses, exchange_minus_ledger=deltas), allow_nan=False).encode())
        store.audit('openai_opening_recheck', {'all_balances_match': ready, 'live_enabled': False})
    return statuses, ready


def _opening_path(private):
    folder = private / 'opening-native'
    folder.mkdir(mode=0o700, exist_ok=True)
    _private_dir(folder)
    db = folder / 'native.sqlite3'
    existing = db.exists()
    for item in folder.iterdir():
        if item.name not in {'native.sqlite3', 'native.sqlite3-wal', 'native.sqlite3-shm',
                             'native.sqlite3.writer.lock', 'native.sqlite3.alerts.jsonl'}:
            raise ReadOnlyRefused('NATIVE_OPENING_FILES_UNVERIFIED')
        if stat.S_IMODE(_plain(item).st_mode) != 0o600:
            raise ReadOnlyRefused('NATIVE_OPENING_FILES_UNVERIFIED')
    if not existing and any(folder.iterdir()):
        raise ReadOnlyRefused('NATIVE_OPENING_DATABASE_MISSING')
    return db, existing


def accept_opening(legacy_root, root):
    from integrations.nautilus.phase2.persistence import DurableNativeStore, PersistenceError

    report = dict(venues={}, requests=[], private_facts_written=False, opening_status='OPENING_PENDING')
    try:
        with _legacy_lock(legacy_root):
            first, facts = _capture(legacy_root, opening=True)
            report.update(first)
            saved = _save_private(root, facts)
            report['private_facts_written'] = saved['private_facts_written']
            private = root / 'private-readonly'
            _private_dir(private)
            legacy = _legacy_quiescence(legacy_root, private)
            report['legacy_readonly_audit'] = legacy
            if legacy['unresolved_groups'] or legacy['missing_journal_sessions']:
                raise ReadOnlyRefused('LEGACY_GROUPS_NOT_CONFIRMED_ZERO')
            _opening_inputs(first, facts)
            path, existing = _opening_path(private)
            if not existing:
                with closing(DurableNativeStore(path, initialize=True)) as store:
                    _native_seed(store, facts, legacy)
            report['opening_retained'] = existing
            with closing(DurableNativeStore(path)) as store:
                checkpoint = _native_checkpoint(store, verify_seed=True)
                report['native_restore_verified'] = True
                second, observed = _capture(legacy_root, opening=True)
                report['recheck_requests'] = second['requests']
                report['recheck_all_spot_open_zero'] = {
                    v: second['venues'].get(v, {}).get('all_spot_open_zero', False) for v in ASSETS}
                if (not _stopped(legacy_root / 'STOP') or not _stopped(root / 'STOP')
                        or not _stopped(root / 'LIVE_DISABLED')):
                    raise ReadOnlyRefused('M4_STOP_AND_LIVE_DISABLED_REQUIRED')
                if any(observed[v]['observed_at_ms'] is None or observed[v]['observed_at_ms'] <= facts[v]['observed_at_ms']
                       for v in ASSETS):
                    raise ReadOnlyRefused('SECOND_OBSERVATION_NOT_FRESH')
                statuses, matches = _audit_recheck(store, observed, checkpoint)
                report['reconciliation'] = statuses
                _opening_inputs(second, observed)
                report['opening_status'] = 'OPENING_RECONCILED' if matches else 'OPENING_BALANCE_DIFFERENCE'
    except ReadOnlyRefused as error:
        report['opening_status'] = str(error)
    except (ValueError, OSError, OverflowError, sqlite3.Error, PersistenceError):
        report['opening_status'] = 'OPENING_ACCEPTANCE_STOPPED'
    return report
