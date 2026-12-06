"""Isolated read-only observations for the two OpenAI inventory accounts."""

from contextlib import closing
from dataclasses import asdict, dataclass
from decimal import Decimal, localcontext
import json
from pathlib import Path
import re
import sqlite3
import stat
from threading import Lock
from time import time_ns

from experiments.strategy_platform.contracts import canonical_json, decimal_text, digest_of, load_json
from experiments.two_leg.store import Store


INSTRUMENTS = {'bitget': 'PREOPAIUSDT', 'gate': 'OPENAI_USDT'}
SOURCES = frozenset(('FIXTURE', 'OWNER_EXPORT_UNVERIFIED'))
OPEN_STATUSES = frozenset(('OPEN', 'PARTIALLY_FILLED'))
TERMINAL_STATUSES = frozenset(('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED'))
BALANCES = ('available_base', 'locked_base', 'available_quote', 'locked_quote', 'pending_delivery_base', 'cost_basis_quote')
AUDIT_LIMIT = 100
RECORD_LIMIT = 150
_APPLICATION_ID = 0x4F414343
_AUDIT_EVENTS = ('LOCAL_OBSERVATION_ACCEPTED', 'PACKET_VALIDATION_FAILED', 'CONTINUITY_OR_SOURCE_CHECK_FAILED')
_BALANCE_ISSUES = frozenset(f'{venue}:BALANCE_DELTA_{suffix}' for venue in INSTRUMENTS for suffix in ('UNEXPLAINED', 'UNVERIFIED'))


class AccountDataError(ValueError):
    """Invalid observations cannot replace the last locally checked facts."""


def _fields(value, names, label):
    if type(value) is not dict or value.keys() != set(names):
        raise AccountDataError(f'{label}字段缺失或超出允许范围')
    return value


def _choice(value, allowed, label):
    if type(value) is not str or value not in allowed:
        raise AccountDataError(f'{label}不受支持')
    return value


def _token(value, prefix, label, *, nullable=False):
    if value is None and nullable:
        return None
    if type(value) is not str or not re.fullmatch(prefix + r'[a-z0-9][a-z0-9-]{0,27}', value):
        raise AccountDataError(f'{label}须为预先脱敏的稳定别名')
    return value


def _amount(value, label, *, required=False, signed=False, positive=False):
    if value is None and not required:
        return None
    result = decimal_text(value, label) if signed else decimal_text(value, label, low=Decimal(0))
    if positive and result == '0':
        raise AccountDataError(f'{label}须大于零')
    return result


def _timestamp(value, label):
    if type(value) is not int or not 0 <= value <= 253_402_300_799_999:
        raise AccountDataError(f'{label}须为非负 UTC 毫秒时间戳')
    return value


def _flag(value, label):
    if type(value) is not bool:
        raise AccountDataError(f'{label}须为明确的完整性标识')
    return value


def _private_path(path, *, directory=False, optional=False):
    try:
        entry = path.lstat()
    except FileNotFoundError:
        if optional:
            return False
        raise
    reparse = getattr(entry, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    valid_type = stat.S_ISDIR(entry.st_mode) if directory else stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1
    if reparse or not valid_type:
        raise AccountDataError('观察库目录或文件必须独立且不经链接')
    return True


@dataclass(frozen=True)
class AccountBinding:
    venue: str
    account_alias: str
    subaccount_alias: str | None
    instrument: str

    def __post_init__(self):
        if type(self.venue) is not str or self.venue not in INSTRUMENTS or INSTRUMENTS[self.venue] != self.instrument:
            raise AccountDataError('只允许绑定两地的准确 OpenAI 产品')
        _token(self.account_alias, 'acct-', '账户')
        _token(self.subaccount_alias, 'sub-', '子账户', nullable=True)


FIXTURE_BINDINGS = (
    AccountBinding('bitget', 'acct-demo-bitget', 'sub-demo-bitget', 'PREOPAIUSDT'),
    AccountBinding('gate', 'acct-demo-gate', 'sub-demo-gate', 'OPENAI_USDT'),
)


def _bounded_rows(values, parser, id_field):
    if type(values) is not list or len(values) > RECORD_LIMIT:
        raise AccountDataError('记录数量超出本机检查上限')
    unique = {}
    for value in values:
        row = parser(value)
        key = row[id_field]
        if key in unique and row != unique[key]:
            raise AccountDataError('重复的记录标识含冲突事实')
        unique[key] = row
    return [unique[key] for key in sorted(unique)]


def _order(row):
    _fields(row, ('order_ref', 'side', 'status', 'qty', 'filled_qty', 'limit_price', 'held_base', 'held_quote', 'updated_at_ms'), '订单')
    status = _choice(row['status'], OPEN_STATUSES | TERMINAL_STATUSES | {'UNKNOWN'}, '订单状态')
    qty = _amount(row['qty'], '订单数量', required=True, positive=True)
    filled = _amount(row['filled_qty'], '累计成交数量')
    held_base = _amount(row['held_base'], '订单占用库存')
    held_quote = _amount(row['held_quote'], '订单占用报价资金')
    if filled is not None:
        executed, requested = Decimal(filled), Decimal(qty)
        if (executed > requested or (status == 'OPEN' and executed != 0)
                or (status == 'PARTIALLY_FILLED' and not 0 < executed < requested)
                or (status == 'FILLED' and executed != requested)
                or (status == 'REJECTED' and executed != 0)):
            raise AccountDataError('订单状态、数量和累计成交不一致')
    if status in TERMINAL_STATUSES and any(value not in (None, '0') for value in (held_base, held_quote)):
        raise AccountDataError('终态订单仍报告资金占用')
    return dict(order_ref=_token(row['order_ref'], 'ord-', '订单引用'),
                side=_choice(row['side'], ('BUY', 'SELL'), '订单方向'), status=status, qty=qty, filled_qty=filled,
                limit_price=_amount(row['limit_price'], '限价', positive=True), held_base=held_base,
                held_quote=held_quote, updated_at_ms=_timestamp(row['updated_at_ms'], '订单更新时间'))


def _fill(row):
    _fields(row, ('fill_ref', 'order_ref', 'side', 'qty', 'price', 'fee', 'fee_asset', 'filled_at_ms'), '成交')
    fee = _amount(row['fee'], '成交费用', signed=True)
    asset = row['fee_asset']
    if asset is not None:
        asset = _choice(asset, ('BASE', 'QUOTE', 'OTHER'), '成交费用币种')
    if (fee is None) != (asset is None):
        raise AccountDataError('成交费用与费用币种须成对提供')
    return dict(fill_ref=_token(row['fill_ref'], 'fill-', '成交引用'),
                order_ref=_token(row['order_ref'], 'ord-', '成交关联订单'),
                side=_choice(row['side'], ('BUY', 'SELL'), '成交方向'),
                qty=_amount(row['qty'], '成交数量', required=True, positive=True),
                price=_amount(row['price'], '成交价格', required=True, positive=True), fee=fee, fee_asset=asset,
                filled_at_ms=_timestamp(row['filled_at_ms'], '成交时间'))


def _account(row, binding):
    identity = asdict(binding)
    _fields(row, (*identity, 'observed_at_ms', 'balances', 'fees', 'history', 'orders', 'fills'), '账户观察')
    if any(row[key] != value for key, value in identity.items()):
        raise AccountDataError('交易所、账户、子账户或产品与本机绑定不一致')
    observed = _timestamp(row['observed_at_ms'], '账户观察时间')
    _fields(row['balances'], BALANCES, '余额')
    _fields(row['fees'], ('maker_bp', 'taker_bp'), '费率')
    balances = {name: _amount(row['balances'][name], '余额') for name in BALANCES}
    fees = {name: _amount(value, '费率', signed=True) for name, value in row['fees'].items()}
    flags = ('open_orders_complete', 'orders_complete', 'fills_complete')
    history = _fields(row['history'], (*flags, 'from_ms', 'through_ms'), '历史查询范围')
    history = {**{name: _flag(history[name], '历史分页') for name in flags},
               **{name: _timestamp(history[name], '历史边界') for name in ('from_ms', 'through_ms')}}
    if not history['from_ms'] <= history['through_ms'] <= observed:
        raise AccountDataError('历史区间晚于观察时间或前后颠倒')
    orders = _bounded_rows(row['orders'], _order, 'order_ref')
    fills = _bounded_rows(row['fills'], _fill, 'fill_ref')
    indexed_orders = {order['order_ref']: order for order in orders}
    totals = {}
    for order in orders:
        if order['updated_at_ms'] > observed:
            raise AccountDataError('订单更新时间晚于观察时间')
    for fill in fills:
        if not history['from_ms'] <= fill['filled_at_ms'] <= history['through_ms']:
            raise AccountDataError('成交时间超出声明的历史区间')
        order = indexed_orders.get(fill['order_ref'])
        if order and (order['side'] != fill['side'] or fill['filled_at_ms'] > order['updated_at_ms']):
            raise AccountDataError('订单与成交方向或时间不一致')
        totals[fill['order_ref']] = totals.get(fill['order_ref'], Decimal(0)) + Decimal(fill['qty'])
    for key, total in totals.items():
        if key in indexed_orders:
            order = indexed_orders[key]
            if total > Decimal(order['filled_qty'] or order['qty']):
                raise AccountDataError('成交明细超出订单的累计成交')
    return dict(**identity, observed_at_ms=observed, balances=balances, fees=fees, history=history, orders=orders, fills=fills)


def _packet(value, bindings):
    _fields(value, ('version', 'source', 'accounts'), '账户资料')
    if type(value['version']) is not int or value['version'] != 1:
        raise AccountDataError('账户资料版本不受支持')
    source = _choice(value['source'], SOURCES, '资料来源')
    rows = value['accounts']
    if type(rows) is not list or len(rows) != len(bindings) or any(type(row) is not dict for row in rows):
        raise AccountDataError('同一资料须包含两个独立账户')
    accounts = []
    for binding in bindings:
        selected = [row for row in rows if row.get('venue') == binding.venue]
        if len(selected) != 1:
            raise AccountDataError('交易所账户须各有一条独立记录')
        with localcontext() as context:
            context.prec = 64
            accounts.append(_account(selected[0], binding))
    return dict(version=1, source=source, accounts=accounts)


def _current_holds(account, order_field, balance_field):
    if (not account['history']['open_orders_complete']
            or any(row['status'] == 'UNKNOWN' for row in account['orders'])):
        return None
    values = [row[order_field] for row in account['orders'] if row['status'] in OPEN_STATUSES]
    if None in values:
        return None
    with localcontext() as context:
        context.prec = 64
        total = sum((Decimal(value) for value in values), Decimal(0))
    locked = account['balances'][balance_field]
    if locked is not None and total > Decimal(locked):
        raise AccountDataError('该产品的订单占用超过账户报告的冻结量')
    return format(total, 'f')


def _account_view(account):
    return dict(account, transferable=False,
                order_locked_base=_current_holds(account, 'held_base', 'locked_base'),
                order_locked_quote=_current_holds(account, 'held_quote', 'locked_quote'),
                orders=[dict(row, ownership='EXTERNAL_UNCLAIMED') for row in account['orders']],
                fills=[dict(row, ownership='EXTERNAL_UNCLAIMED') for row in account['fills']])


def _issues(accounts, max_skew_ms):
    observed = [row['observed_at_ms'] for row in accounts]
    issues = ['CROSS_ACCOUNT_CLOCK_SKEW'] if max(observed) - min(observed) > max_skew_ms else []
    for account in accounts:
        scope = account['venue'] + ':'
        history = account['history']
        if (not all(history[key] for key in ('open_orders_complete', 'orders_complete', 'fills_complete'))
                or account['observed_at_ms'] - history['through_ms'] > max_skew_ms):
            issues.append(scope + 'HISTORY_INCOMPLETE')
        if any(account['balances'][key] is None for key in BALANCES[:4]):
            issues.append(scope + 'BALANCES_UNKNOWN')
        if account['balances']['pending_delivery_base'] is None:
            issues.append(scope + 'PENDING_DELIVERY_UNKNOWN')
        if account['balances']['cost_basis_quote'] is None:
            issues.append(scope + 'COST_BASIS_UNKNOWN')
        if any(value is None for value in account['fees'].values()):
            issues.append(scope + 'ACCOUNT_FEES_UNKNOWN')
        if any(row['status'] == 'UNKNOWN' or row['filled_qty'] is None for row in account['orders']):
            issues.append(scope + 'ORDER_STATE_UNKNOWN')
        if account['order_locked_base'] is None or account['order_locked_quote'] is None:
            issues.append(scope + 'ORDER_HOLDS_UNKNOWN')
        refs = {row['order_ref'] for row in account['orders']}
        if any(row['order_ref'] not in refs for row in account['fills']):
            issues.append(scope + 'FILL_ORDER_REFERENCE_UNKNOWN')
        if any(row['fee'] is None for row in account['fills']):
            issues.append(scope + 'FILL_FEES_UNKNOWN')
    return issues


def _continuity(previous, current):
    for before, after in zip(previous['accounts'], current['accounts']):
        if after['observed_at_ms'] <= before['observed_at_ms']:
            raise AccountDataError('两地均须重新观察，旧资料不能确认恢复')
        if after['history']['from_ms'] > before['history']['through_ms']:
            raise AccountDataError('两次观察的历史范围有缺口')
        next_orders = {row['order_ref']: row for row in after['orders']}
        next_fills = {row['fill_ref']: row for row in after['fills']}
        for old in before['orders']:
            candidate = next_orders.get(old['order_ref'])
            if candidate is None:
                overlaps = after['history']['from_ms'] <= old['updated_at_ms'] <= after['history']['through_ms']
                if old['status'] not in TERMINAL_STATUSES or (overlaps and after['history']['orders_complete']):
                    raise AccountDataError('连续观察缺少旧订单或最终状态')
                continue
            if ((old['side'], old['qty'], old['limit_price']) !=
                    (candidate['side'], candidate['qty'], candidate['limit_price'])
                    or old['updated_at_ms'] > candidate['updated_at_ms']
                    or (old['updated_at_ms'] == candidate['updated_at_ms'] and old != candidate)
                    or (old['status'] in TERMINAL_STATUSES and old['status'] != candidate['status'])
                    or (old['filled_qty'] is not None and (candidate['filled_qty'] is None
                        or Decimal(old['filled_qty']) > Decimal(candidate['filled_qty'])))):
                raise AccountDataError('连续观察中的订单标识、状态或成交累计冲突')
        for old in before['fills']:
            candidate = next_fills.get(old['fill_ref'])
            overlaps = after['history']['from_ms'] <= old['filled_at_ms'] <= after['history']['through_ms']
            if (candidate is not None and candidate != old) or (overlaps and candidate is None and after['history']['fills_complete']):
                raise AccountDataError('连续观察中的成交标识冲突或重叠区间缺少成交')


def _balance_continuity(previous, current):
    """Flag unexplained balance moves without allocating them to this strategy."""
    issues = []
    for before, after in zip(previous['accounts'], current['accounts']):
        old = [before['balances'][key] for key in BALANCES[:4]]
        new = [after['balances'][key] for key in BALANCES[:4]]
        if None in old or None in new:
            continue
        with localcontext() as context:
            context.prec = 96
            delta = [sum(map(Decimal, new[index:index + 2])) - sum(map(Decimal, old[index:index + 2]))
                     for index in (0, 2)]
            old_fills = {row['fill_ref'] for row in before['fills']}
            fills = [row for row in after['fills'] if row['fill_ref'] not in old_fills]
            if delta == [0, 0] and not fills:
                continue
            venue = after['venue']
            if (any(not row['history']['fills_complete'] or row['history']['through_ms'] != row['observed_at_ms']
                    for row in (before, after)) or any(row['filled_at_ms'] <= before['observed_at_ms'] or row['fee'] is None
                    for row in fills)):
                issues.append(venue + ':BALANCE_DELTA_UNVERIFIED')
                continue
            expected = [Decimal(0), Decimal(0)]
            for row in fills:
                quantity = Decimal(row['qty']) * (1 if row['side'] == 'BUY' else -1)
                expected[0] += quantity
                expected[1] -= quantity * Decimal(row['price'])
                if row['fee_asset'] in ('BASE', 'QUOTE'):
                    expected[int(row['fee_asset'] == 'QUOTE')] -= Decimal(row['fee'])
            if delta != expected:
                issues.append(venue + ':BALANCE_DELTA_UNEXPLAINED')
    return issues


class AccountMonitor:
    """Read local observations, never construct exchange or OMS requests."""

    def __init__(self, directory, bindings, *, clock_ms=None, max_age_ms=60_000, max_skew_ms=5_000):
        bindings = tuple(bindings)
        if (len(bindings) != 2 or not all(isinstance(binding, AccountBinding) for binding in bindings)
                or {binding.venue for binding in bindings} != INSTRUMENTS.keys()):
            raise AccountDataError('须预先绑定 Bitget 与 Gate 各一个账户')
        if type(max_age_ms) is not int or type(max_skew_ms) is not int or not 0 <= max_skew_ms < max_age_ms:
            raise AccountDataError('无效的只读观察时效限制')
        self.bindings = tuple(sorted(bindings, key=lambda item: item.venue))
        self.clock_ms = clock_ms if clock_ms is not None else lambda: time_ns() // 1_000_000
        self.max_age_ms, self.max_skew_ms = max_age_ms, max_skew_ms
        self._started_at_ms = _timestamp(self.clock_ms(), '本机启动时间')
        self._observed_digest = None
        self._lock = Lock()
        self._path = Path(directory) / 'account-monitor.sqlite3'
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            _private_path(self._path.parent, directory=True)
            if _private_path(self._path, optional=True):
                self._read_validated()
            else:
                self._check_sidecars()
            self._store = Store(self._path, application_id=_APPLICATION_ID,
                                initial=dict(version=1, snapshot=None, digest=None, audit=[], continuity_issues=[]))
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError):
            raise AccountDataError('账户观察库不可用或绑定不一致。保留原文件，需人工核对') from None

    def _check_sidecars(self):
        for suffix in ('-journal', '-wal', '-shm'):
            _private_path(self._path.with_name(self._path.name + suffix), optional=True)

    def _read_validated(self):
        _private_path(self._path.parent, directory=True)
        _private_path(self._path)
        self._check_sidecars()
        with closing(sqlite3.connect(self._path.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
            if connection.execute('PRAGMA application_id').fetchone()[0] != _APPLICATION_ID:
                raise AccountDataError('账户观察库格式不符')
            row = connection.execute('SELECT state FROM plan_lab WHERE slot=1').fetchone()
            if row is None:
                raise AccountDataError('账户观察库缺少检查点')
            state = json.loads(row[0])
            return state, self._stored_packet(state)

    def _stored_packet(self, state):
        _fields(state, ('version', 'snapshot', 'digest', 'audit', 'continuity_issues'), '本机观察库')
        if type(state['version']) is not int or state['version'] != 1 or type(state['audit']) is not list or len(state['audit']) > AUDIT_LIMIT:
            raise AccountDataError('本机观察库版本或审计记录无效')
        for row in state['audit']:
            _fields(row, ('at_ms', 'event'), '本机审计事件')
            _timestamp(row['at_ms'], '本机审计时间')
            _choice(row['event'], _AUDIT_EVENTS, '本机审计事件')
        continuity = state['continuity_issues']
        if type(continuity) is not list or len(continuity) > len(_BALANCE_ISSUES):
            raise AccountDataError('本机余额连续性记录无效')
        for issue in continuity:
            _choice(issue, _BALANCE_ISSUES, '本机余额连续性记录')
        snapshot = state['snapshot']
        if snapshot is None and state['digest'] is None:
            return None
        snapshot = _packet(snapshot, self.bindings)
        if digest_of(snapshot) != state['digest']:
            raise AccountDataError('本机观察库摘要不符')
        return snapshot

    def import_snapshot(self, raw_bytes):
        """Validate a bounded local packet. Source labels confer no authorization."""
        with self._lock:
            now = _timestamp(self.clock_ms(), '本机观察时间')
            try:
                self._read_validated()
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError):
                raise AccountDataError('账户观察库不可用。保留原文件，需人工核对') from None
            reason = 'PACKET_VALIDATION_FAILED'
            try:
                packet = _packet(load_json(raw_bytes), self.bindings)
                if any(account['observed_at_ms'] > now for account in packet['accounts']):
                    raise AccountDataError('账户观察时间晚于本机时间')
                for account in packet['accounts']:
                    _account_view(account)
                digest = digest_of(packet)
                reason = 'CONTINUITY_OR_SOURCE_CHECK_FAILED'

                def commit(state):
                    previous = self._stored_packet(state)
                    if digest == state['digest']:
                        return False
                    if previous is not None:
                        if previous['source'] != packet['source']:
                            raise AccountDataError('演示与业主资料须使用独立观察库')
                        _continuity(previous, packet)
                        if self._observed_digest is None and any(row['observed_at_ms'] < self._started_at_ms for row in packet['accounts']):
                            raise AccountDataError('恢复要求启动后重新观察两地账户')
                        state['continuity_issues'] = sorted(set(state['continuity_issues']) | set(_balance_continuity(previous, packet)))
                    state.update(snapshot=packet, digest=digest)
                    self._audit(state, now, 'LOCAL_OBSERVATION_ACCEPTED')
                    return True

                if self._store.change(commit):
                    self._observed_digest = digest
            except ValueError as error:
                def reject(state):
                    self._stored_packet(state)
                    self._audit(state, now, reason)

                self._store.change(reject)
                raise AccountDataError(str(error)) from None
            return self._view(now)

    @staticmethod
    def _audit(state, now, event):
        state['audit'] = (state['audit'] + [dict(at_ms=now, event=event)])[-AUDIT_LIMIT:]

    def _view(self, now):
        state, snapshot = self._read_validated()
        rejected = bool(state['audit'] and state['audit'][-1].get('event') in (
            'PACKET_VALIDATION_FAILED', 'CONTINUITY_OR_SOURCE_CHECK_FAILED'))
        status, source, observed, accounts, issues = 'NO_ACCOUNT_OBSERVATION', None, None, [], []
        if snapshot is not None:
            source = snapshot['source']
            accounts = [_account_view(account) for account in snapshot['accounts']]
            observed = min(account['observed_at_ms'] for account in accounts)
            issues = _issues(accounts, self.max_skew_ms) + state['continuity_issues']
            if not 0 <= now - observed <= self.max_age_ms:
                issues.append('ACCOUNT_OBSERVATION_STALE_OR_CLOCK_INVALID')
            if rejected:
                issues.append('LATEST_IMPORT_REJECTED')
            if self._observed_digest != state['digest']:
                issues.append('RESTART_RECHECK_REQUIRED')
            status = 'RECHECK_REQUIRED' if issues else 'LOCAL_OBSERVATION_COMPLETE'
        elif rejected:
            issues.append('LATEST_IMPORT_REJECTED')
        return dict(source=source, state=status, observed_at_ms=observed, accounts=accounts, issues=issues,
                    audit=state['audit'], ready=False, live_enabled=False, account_api_verified=False)

    def view(self):
        with self._lock:
            try:
                return self._view(_timestamp(self.clock_ms(), '本机观察时间'))
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError):
                raise AccountDataError('账户观察库不可用。保留原文件，需人工核对') from None


def fixture_snapshot(now_ms, *, origin_ms=None):
    """Independent mock inventory and one external order with a partial fill."""
    observed = _timestamp(now_ms, '演示观察时间')
    origin = observed if origin_ms is None else _timestamp(origin_ms, '演示起点时间')
    if origin > observed:
        raise AccountDataError('演示起点晚于观察时间')
    prior = max(origin - 1_000, 0)
    accounts = []
    for binding in FIXTURE_BINDINGS:
        gate = binding.venue == 'gate'
        accounts.append(dict(**asdict(binding), observed_at_ms=observed,
            balances=dict(available_base='3.5' if gate else '1.25', locked_base='0.5' if gate else '0',
                          available_quote='850' if gate else '1100', locked_quote='0',
                          pending_delivery_base='0', cost_basis_quote='500'),
            fees=dict(maker_bp='10', taker_bp='20'),
            history=dict(open_orders_complete=True, orders_complete=True, fills_complete=True, from_ms=prior,
                         through_ms=observed),
            orders=[dict(order_ref='ord-mock-gate', side='SELL', status='PARTIALLY_FILLED', qty='0.75',
                         filled_qty='0.25', limit_price='730', held_base='0.5', held_quote='0',
                         updated_at_ms=prior)] if gate else [],
            fills=[dict(fill_ref='fill-mock-gate', order_ref='ord-mock-gate', side='SELL', qty='0.25',
                        price='730', fee='0.365', fee_asset='QUOTE', filled_at_ms=prior)] if gate else []))
    return canonical_json(dict(version=1, source='FIXTURE', accounts=accounts))
