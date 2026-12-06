"""Sanitized local worker evidence shared with the workbench and authorized Agents."""

import re

from .operations_state import _number, original_read_failure, validate_m4_observation
from .m4_read_observation import public_read_receipt, receipt_scope
from .m4_group_ledger import public_group_records
from .operations_groups import remainder_diagnostic
from .m4_strategy_evidence import configuration, historical_gate_scope, inventory_opportunities, owner_authorization, scope_checks


EXECUTION_STATES = ('STARTING', 'STOPPED', 'WAITING', 'ACCOUNT_PAUSED', 'FROZEN', 'HEDGE_CHECKING',
                    'HEDGE_WORKING', 'LOSS_PAUSED', 'MARKET_PAUSED', 'ORDER_RECOVERY', 'READ_ONLY_DEGRADED')
PUBLIC_REASONS = frozenset('''
    BITGET_TIMING_UNVERIFIED BITGET_LOCAL_CLOCK_INCONSISTENT BITGET_RESPONSE_OUTSIDE_REQUEST_WINDOW
    BITGET_SNAPSHOT_TOO_OLD FEE_MARK_DEPTH_UNAVAILABLE FEE_MARK_DEPTH_UNVERIFIED FEE_MARK_EXPIRED FEE_MARK_UNAVAILABLE
    FILL_HISTORY_INCOMPLETE GATE_FINISHED_HISTORY_UNVERIFIED GATE_ORDER_NOT_FOUND_UNVERIFIED GATE_SEQUENCE_GAP
    GATE_SYNCING GATE_WS_DISCONNECTED LIVE_BOOK_LEASE_EXPIRED LIVE_BOOK_TIMING_UNVERIFIED OBSERVATION_UNAVAILABLE
    ORDER_CHANNEL_RECOVERY_REQUIRED ORDER_CHANNEL_STATUS_UNAVAILABLE ORIGINAL_ORDER_UNVERIFIED PAIR_UNSYNCHRONIZED
    PRODUCTION_ACCOUNT_LEDGER_MISMATCH PRODUCTION_CAPITAL_LIMIT PRODUCTION_STRATEGY_CAPITAL_LIMIT PRODUCTION_FINAL_BOOK_EXPIRED
    PRODUCTION_FRESH_ACTIVATION_REQUIRED PRODUCTION_GATE_MINIMUM_SCOPE_UNVERIFIED PRODUCTION_HEDGE_AUTHORIZATION_REQUIRED
    PRODUCTION_HEDGE_BUDGET_OR_TERMS_UNAVAILABLE PRODUCTION_HEDGE_CANCEL_PENDING PRODUCTION_HEDGE_FEE_UNVERIFIED
    PRODUCTION_HEDGE_LOCK_UNVERIFIED PRODUCTION_HEDGE_NET_LOSS PRODUCTION_HEDGE_NET_QUANTITY_UNVERIFIED
    PRODUCTION_HEDGE_ORDER_ENDED PRODUCTION_HEDGE_PRICE_BAND_EXPIRED PRODUCTION_HEDGE_PRICE_BAND_UNAVAILABLE
    PRODUCTION_HEDGE_SHORTFALL_LIMIT PRODUCTION_HEDGE_TERMS_REJECTED PRODUCTION_KEYCHAIN_HANDOFF_REQUIRED
    PRODUCTION_LOSS_LIMIT PRODUCTION_NATIVE_FILL_MISMATCH PRODUCTION_OPEN_ORDERS_REMAIN PRODUCTION_ORIGINAL_ORDER_OPEN
    PRODUCTION_PROTECTED_LEDGER_UNVERIFIED PRODUCTION_REALIZED_LOSS_PAUSE PRODUCTION_WRITE_AUTHORIZATION_EXPIRED
    PRODUCTION_WRITE_AUTHORIZATION_REVOKED WORKSPACE_CREDENTIAL_SIGNING_REQUIRED WORKSPACE_LEASE_EXPIRED
    PUBLIC_MARKET_RATE_LIMITED VENUE_REQUEST_UNCONFIRMED OTHER_RUNTIME_REASON
'''.split())


class ObservationFailure(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__('Local worker observation unavailable')


def _object(value):
    if value is not None and type(value) is not dict:
        raise ValueError('Invalid observation object')
    return value or {}


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _choice(value, *options):
    return value if value in options else None


def _group(value):
    return value if isinstance(value, str) and re.fullmatch('grp-[a-f0-9]{20}', value) else None


def _public_reason(value):
    # The protected worker also puts exception text in these fields. Keep unrecognized halts visible without exporting that text.
    if value is None or value == '':
        return None
    return value if isinstance(value, str) and value in PUBLIC_REASONS else 'OTHER_RUNTIME_REASON'


def observation_projection(raw):
    data = validate_m4_observation(raw)
    if _count(data['lastSampleAtMs']) is None:
        raise ValueError('Invalid observation timestamp')
    result = {key: data[key] for key in ('schema', 'source', 'sourceRevision', 'lastSampleAtMs',
                                         'mode', 'liveEnabled', 'writeEnabled')}
    result.update(state=_choice(data.get('state'), 'STARTING', 'WAITING', 'MARKET_FROZEN', 'STOPPED'),
                  strategy='OpenAI 盘前库存套利' if data.get('strategy') == 'OpenAI 盘前库存套利' else None,
                  executionState=_choice(data.get('executionState'), *EXECUTION_STATES),
                  executionReason=_public_reason(data.get('executionReason')),
                  durableHalt=_public_reason(data.get('durableHalt')), balanceMismatch=bool(data.get('balanceMismatch')),
                  accountObservedAtMs=_count(data.get('accountObservedAtMs')), orders=_count(data.get('orders')),
                  fills=_count(data.get('fills')), nextReadRetryAtMs=_count(data.get('nextReadRetryAtMs')),
                  exposureQuantity=_number(data.get('exposureQuantity')), exposureUsdt=_number(data.get('exposureUsdt')))
    accounts = _object(data.get('accounts'))
    result.update(strategyConfiguration=configuration(data), ownerAuthorization=owner_authorization(data),
                  keyScopeChecks=scope_checks(data), gateScopeReported=historical_gate_scope(data),
                  orderChannel=_choice(data.get('orderChannel'), 'ARMED', 'DISABLED'))
    result['opportunities'] = inventory_opportunities(data,result['strategyConfiguration'])
    result['accounts'] = {venue: _choice(accounts.get(venue), '已核对', '有挂单') for venue in ('bitget', 'gate')}
    pending = _object(data.get('unfinishedPair'))
    if pending:
        hedge = _object(pending.get('hedge'))
        if pending.get('group') is not None and _group(pending['group']) is None:
            raise ValueError('Invalid active group')
        result['unfinishedPair'] = dict(group=_group(pending.get('group')),
            state=_choice(pending.get('state'), 'ORIGINAL_ORDER_UNKNOWN', 'RECOVERY_REQUIRED'),
            firstVenue=_choice(pending.get('firstVenue'), 'gate', 'bitget'), firstSide=_choice(pending.get('firstSide'), 'BUY', 'SELL'),
            confirmedFirstFill=_number(pending.get('confirmedFirstFill')),
            hedge={key: _number(hedge.get(key)) for key in ('confirmedHedgeFill', 'remainingQty')})
        failure = original_read_failure(data)
        reported = _object(_object(data.get('operator')).get('recovery')).get('group')
        if failure and (not failure.get('group') or failure['group'] == reported and
                        (pending.get('group') is None or pending['group'] == reported)):
            result['lastReadFailure'] = failure
        scope = receipt_scope(data)
        receipt = public_read_receipt(data.get('originalReadReceipt'), scope)
        if receipt is not None:
            result['originalReadReceipt'] = receipt
        ledger = public_group_records(data.get('groupLedger'), scope)
        if ledger is not None:
            result['groupLedger'] = ledger
    operator = _object(data.get('operator'))
    if operator:
        recovery, job = _object(operator.get('recovery')), _object(operator.get('job'))
        result['operator'] = dict(preference=_choice(operator.get('preference'), 'RUN', 'PAUSED'),
            recovery=dict(group=_group(recovery.get('group')), controlledBy=_choice(recovery.get('controlledBy'),
                'USER', 'SYSTEM', 'WAITING'), action=_choice(recovery.get('action'), 'AUTOMATIC', 'CHECK', 'QUERY_ONLY',
                'ATTEMPT_CONSUMED', 'REVIEW_REQUIRED', 'REVIEW_ENDED_HEDGE'),
                canResumeHedge=recovery.get('canResumeHedge') is True),
            job=dict(status=_choice(job.get('status'), 'CHECKING', 'WAITING', 'SUCCEEDED', 'BLOCKED', 'COMPLETED')))
        remainder = remainder_diagnostic(data, receipt_scope(data))
        if remainder is not None:
            result['operator']['recovery']['remainder'] = remainder
        bound = operator.get('workspaceStrategy')
        if 'workspaceStrategy' in operator and bound is None:
            result['operator']['workspaceStrategy'] = None
        elif (type(bound) is dict and isinstance(bound.get('id'), str) and re.fullmatch('ls-[a-f0-9]{32}', bound['id'])
              and type(bound.get('revision')) is int and 0 < bound['revision'] < 2**31):
            result['operator']['workspaceStrategy'] = dict(id=bound['id'], revision=bound['revision'])
        if (operator.get('preference') == 'PAUSED' and (operator.get('ownerPauseRecorded') is True or
                job.get('action') == 'pause' and job.get('status') == 'DONE' and isinstance(job.get('id'), str)
                and re.fullmatch('[a-f0-9]{32}', job['id']))):
            result['operator']['ownerPauseRecorded'] = True
    rows = data.get('recentFills')
    if rows is not None and not isinstance(rows, list):
        raise ValueError('Invalid observation fills')
    result['recentFills'] = [dict(venue=_choice(str(row.get('venue', '')).lower(), 'gate', 'bitget'),
        side=_choice(row.get('side'), 'BUY', 'SELL'), atMs=_count(row.get('atMs')),
        quantity=_number(row.get('quantity')), price=_number(row.get('price'))) for row in (rows or [])[:8]]
    return result
