"""Pure JSON SDK for an external Agent. No credentials, broker clients or imports from strategy packages."""

import argparse
from decimal import Decimal
import json
from pathlib import Path
import sys
from time import time

from .contracts import (
    ContractError,
    MAX_PAYLOAD_BYTES,
    Signal,
    StrategyDefinition,
    StrategyInstance,
    TradeIntent,
    choice,
    digest_of,
    fields,
    load_json,
    positive_decimal,
    run_package_tests,
    validate_intent,
    validate_package,
    validate_parameters,
    validate_signal,
)
from .registry import initial_state, register


def make_signal(instance: StrategyInstance, *, signal_id, snapshot_id, source, observed_at, expires_at, now) -> Signal:
    return validate_signal(dict(id=signal_id, instance_id=instance['id'], strategy_version=instance['version'],
                                snapshot_id=snapshot_id, source=source, observed_at=observed_at, expires_at=expires_at),
                           now=now)


def make_intent(signal: Signal, instance: StrategyInstance, definition: StrategyDefinition, *,
                kind, target, now, idempotency_key=None) -> TradeIntent:
    signal = validate_signal(signal, now=now, max_age=definition['risk']['max_data_age_seconds'])
    identity = dict(instance_id=signal['instance_id'], strategy_version=signal['strategy_version'],
                    snapshot_id=signal['snapshot_id'], signal_id=signal['id'], observed_at=signal['observed_at'],
                    expires_at=signal['expires_at'], kind=kind)
    basis = {key: identity[key] for key in ('instance_id', 'strategy_version', 'signal_id', 'kind')}
    key = digest_of(basis) if idempotency_key is None else idempotency_key
    raw = dict(**identity, id=digest_of(dict(**basis, idempotency_key=key)), idempotency_key=key, target=target)
    return validate_intent(raw, instance, definition, now=now)


def inspect_package(raw):
    normalized = validate_package(raw)
    return dict(status='PASS', stage='VALIDATED_OFFLINE', live_enabled=False,
                strategy_id=normalized['manifest']['strategy_id'],
                version=normalized['manifest']['strategy_version'],
                digest=digest_of(normalized), tests=run_package_tests(normalized))


def read_document(path):
    if path == '-':
        return load_json(sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1))
    with Path(path).open('rb') as file:
        return load_json(file.read(MAX_PAYLOAD_BYTES + 1))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    validate = commands.add_parser('validate', help='validate a local strategy package and run its contract vectors')
    validate.add_argument('package')
    propose = commands.add_parser('propose', help='emit one JSON intent against an offline instance snapshot')
    propose.add_argument('package')
    propose.add_argument('request', help='JSON with instance, signal, kind and target')
    propose.add_argument('--now', type=float, help='timestamp for deterministic local tests')
    args = parser.parse_args(argv)
    try:
        package = read_document(args.package)
        if args.command == 'validate':
            output = inspect_package(package)
        else:
            definition = register(initial_state(), package)
            request = read_document(args.request)
            fields(request, ('instance', 'signal', 'kind', 'target'), ('idempotency_key',))
            instance = request['instance']
            fields(instance, ('id', 'strategy_id', 'version', 'definition_digest', 'name', 'params',
                              'budget_usdt', 'status'), ('version_history',))
            positive_decimal(instance['budget_usdt'], 'budget_usdt',
                             high=Decimal(definition['risk']['max_budget_usdt']))
            validate_parameters(instance['params'], definition['manifest']['config_schema'])
            choice(instance['status'], {'DISABLED', 'RUNNING', 'PAUSED', 'STOPPED'}, '实例状态')
            now = time() if args.now is None else args.now
            intent = make_intent(request['signal'], instance, definition, kind=request['kind'],
                                 target=request['target'], now=now, idempotency_key=request.get('idempotency_key'))
            output = dict(status='PASS', stage='PROPOSAL_ONLY', live_enabled=False, intent=intent)
        status = 0
    except (ContractError, OSError) as exc:
        output = dict(status='FAIL', live_enabled=False,
                      message=str(exc) if isinstance(exc, ContractError) else '无法读取本地 JSON 文档')
        status = 2
    print(json.dumps(output, ensure_ascii=True, sort_keys=True))
    return status


if __name__ == '__main__':
    raise SystemExit(main())
