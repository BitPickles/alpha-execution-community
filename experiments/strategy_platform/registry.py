"""Offline strategy definitions and instances backed by the caller's transaction."""

from copy import deepcopy
from decimal import Decimal
from uuid import uuid4

from .contracts import (
    ContractError,
    StrategyDefinition,
    StrategyInstance,
    check_definition,
    digest_of,
    positive_decimal,
    strategy_identifier,
    text,
    validate_package,
    validate_parameters,
    version_identifier,
)


def initial_state():
    return {'definitions': {}, 'instances': {}}


class VersionConflict(ContractError):
    """A registered definition is immutable."""


def register(state, package) -> StrategyDefinition:
    body = validate_package(package)
    manifest = body['manifest']
    key = f"{manifest['strategy_id']}@{manifest['strategy_version']}"
    checksum = digest_of(body)
    existing = state['definitions'].get(key)
    if existing is not None:
        if existing['digest'] != checksum:
            raise VersionConflict('同一策略版本不可覆盖，请注册新版本')
        return definition_for(state, manifest['strategy_id'], manifest['strategy_version'])
    definition = dict(**body, digest=checksum, status='REGISTERED_DISABLED')
    state['definitions'][key] = definition
    return deepcopy(definition)


def definition_for(state, strategy_id, version) -> StrategyDefinition:
    key = f'{strategy_identifier(strategy_id)}@{version_identifier(version)}'
    definition = state['definitions'].get(key)
    if definition is None:
        raise ContractError('策略版本尚未注册')
    check_definition(definition)
    return deepcopy(definition)


def create_instance(state, *, strategy_id, version, name, params, budget_usdt) -> StrategyInstance:
    definition = definition_for(state, strategy_id, version)
    budget = positive_decimal(budget_usdt, 'budget_usdt', high=Decimal(definition['risk']['max_budget_usdt']))
    identifier = uuid4().hex
    instance = dict(id=identifier, strategy_id=strategy_id, version=version,
                    definition_digest=definition['digest'], name=text(name, '实例名称', maximum=60),
                    params=validate_parameters(params, definition['manifest']['config_schema']),
                    budget_usdt=budget, status='DISABLED', version_history=[])
    state['instances'][identifier] = instance
    return deepcopy(instance)


def migrate(state, instance_id, version, *, confirm, params=None) -> StrategyInstance:
    """Pin a new immutable version after the runtime verifies settlement."""
    if confirm is not True:
        raise ContractError('版本迁移须明确确认')
    if type(instance_id) is not str or instance_id not in state['instances']:
        raise ContractError('策略实例不存在')
    instance = state['instances'][instance_id]
    if instance['status'] not in ('DISABLED', 'STOPPED'):
        raise ContractError('运行或暂停的实例不能切换版本')
    version_identifier(version)
    if version == instance['version']:
        if params is not None:
            raise ContractError('同一固定版本不能用迁移入口更改参数')
        return deepcopy(instance)

    definition = definition_for(state, instance['strategy_id'], version)
    positive_decimal(instance['budget_usdt'], 'budget_usdt', high=Decimal(definition['risk']['max_budget_usdt']))
    if params is None:
        prior = next((item for item in reversed(instance['version_history']) if item['version'] == version), instance)
        params = prior['params']
    resolved = validate_parameters(params, definition['manifest']['config_schema'])
    snapshot = deepcopy({key: instance[key] for key in ('version', 'definition_digest', 'params', 'budget_usdt')})
    instance['version_history'].append(snapshot)
    instance.update(version=version, definition_digest=definition['digest'], params=resolved, status='DISABLED')
    return deepcopy(instance)
