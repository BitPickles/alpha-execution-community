"""Private proofs linking a selected credential version to the native signer's verified account."""
from hashlib import sha256
from decimal import Decimal
import hmac
import json
import re

from .production_policy import MARKETS, MAX_LEG, MAX_QUANTITY, MIN_LEG, QUANTITY_GRID
from .production_risk import DEPTH_FIRST_HEDGE, hedge_floor_bp, require


TEMPLATE = 'openai-spot-inventory'
PAIR_TEMPLATE = 'custom-two-leg'
BINDING = 'openai:production:workspace-strategy'
LEASE_MS = 2_000
EXECUTION_OBSERVATION_MS = 6_000
RISK_KEYS = {'maxExposureUsdt', 'maxRoundLossUsdt', 'maxDailyLossUsdt'}


def canonical(value):
    return json.dumps(value, ensure_ascii=True, separators=(',', ':'), sort_keys=True).encode('ascii')


def _signing_key(venue, materials):
    if venue not in ('bitget', 'gate') or not isinstance(materials, dict):
        raise ValueError('WORKSPACE_CREDENTIAL_INVALID')
    fields = ('apiKey', 'secret', 'passphrase') if venue == 'bitget' else ('apiKey', 'secret')
    if not all(isinstance(materials.get(field), str) and 0 < len(materials[field]) <= 1024 for field in fields):
        raise ValueError('WORKSPACE_CREDENTIAL_INVALID')
    return sha256(canonical(['alpha-local-live-key-v1', venue, *[materials[field] for field in fields]])).digest()


def credential_identity(venue, materials, uid):
    return _identity_from_key(venue, _signing_key(venue, materials), uid)


def _identity_from_key(venue, key, uid):
    if not isinstance(uid, str) or not re.fullmatch(r'[0-9]{1,32}', uid):
        raise ValueError('WORKSPACE_ACCOUNT_IDENTITY_INVALID')
    return hmac.digest(key, canonical(['alpha-local-live-uid-v1', venue, uid]), 'sha256').hex()


def credential_proof(venue, materials, challenge, identity):
    return _proof_from_key(venue, _signing_key(venue, materials), challenge, identity)


def _proof_from_key(venue, key, challenge, identity):
    if not all(isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value) for value in (challenge, identity)):
        raise ValueError('WORKSPACE_BINDING_PROOF_INVALID')
    return hmac.digest(key, canonical(['alpha-local-live-proof-v1', venue, challenge, identity]), 'sha256').hex()


class NativeSigner:
    """Prove the exact materials passed to this signed bridge without exporting credentials or a reusable verifier."""

    def __init__(self, venue, credentials):
        self.venue = venue
        raw = dict(apiKey=credentials['api_key'], secret=credentials['api_secret'])
        if venue == 'bitget':
            raw['passphrase'] = credentials['passphrase']
        self._key = _signing_key(venue, raw)

    def matches(self, challenge, uid, proof):
        if not isinstance(proof, str) or not re.fullmatch('[a-f0-9]{64}', proof):
            return False
        identity = _identity_from_key(self.venue, self._key, uid)
        return hmac.compare_digest(proof, _proof_from_key(self.venue, self._key, challenge, identity))


def specification(raw):
    """Canonical product identity. Trusted account evidence is checked separately by the account center."""
    if isinstance(raw, dict) and raw.get('templateId') == PAIR_TEMPLATE:
        from experiments.dashboard_v2.custom_live_strategy import custom_spec, settings_issue
        from monitoring.contracts import Problem
        try:
            result = custom_spec(raw)
        except (Problem, ValueError, KeyError, TypeError):
            raise ValueError('WORKSPACE_SPEC_INVALID') from None
        require(isinstance(raw.get('id'),str) and re.fullmatch('ls-[0-9a-f]{32}',raw['id'])
                and type(raw.get('revision')) is int and 1 <= raw['revision'] < 2**31
                and not settings_issue(result), 'WORKSPACE_SPEC_INVALID')
        legs = result['legs']
        require({(l['venue'],l['product'],l['symbol']) for l in legs} ==
                {(venue,'SPOT',symbol) for venue,symbol in MARKETS.items()}, 'CUSTOM_MARKET_UNAVAILABLE')
        require(all(l['accountId'] and l['credentialId'] and l['generation'] for l in legs), 'WORKSPACE_LEGS_INVALID')
        settings = result['settings']
        require(settings['executionMode'] in ('ONE_SHOT','CONTINUOUS') and settings['entry']['mode'] in ('FIXED_BP','INVENTORY_BP'),
                'PAIRED_EXECUTION_RULE_UNAVAILABLE')
        sizing = settings['sizing']
        if sizing['mode']=='QUANTITY_RATIO':
            qty=Decimal(sizing['firstQuantity'])
            require(0<qty<=MAX_QUANTITY and qty%QUANTITY_GRID==0 and
                    0<qty*Decimal(sizing['secondPerFirst'])<=MAX_QUANTITY,'PAIRED_QUANTITY_OUTSIDE_NATIVE_GRID')
        else:
            require(sizing['mode']=='EQUAL_NOTIONAL' and MIN_LEG<=Decimal(sizing['firstNotionalUsdt'])<=MAX_LEG,
                    'PAIRED_LEG_OUTSIDE_NATIVE_LIMIT')
        require(min(Decimal(settings['entry']['minNetBp']),Decimal(settings['hedge']['minNetBp']))>=0,
                'PAIRED_NEGATIVE_EDGE_UNSUPPORTED')
        result.update(id=raw['id'],revision=raw['revision'])
        return result
    require(isinstance(raw, dict) and raw.get('templateId') == TEMPLATE
            and isinstance(raw.get('id'), str) and re.fullmatch('ls-[0-9a-f]{32}', raw['id'])
            and type(raw.get('revision')) is int and 1 <= raw['revision'] < 2**31
            and isinstance(raw.get('name'), str) and 1 <= len(raw['name']) <= 100
            and isinstance(raw.get('legs'), list) and len(raw['legs']) == 2, 'WORKSPACE_SPEC_INVALID')
    legs = {}
    for leg in raw['legs']:
        require(isinstance(leg, dict) and isinstance(leg.get('venue'), str) and leg['venue'] in MARKETS
                and leg['venue'] not in legs and leg.get('product') == 'SPOT' and leg.get('symbol') == MARKETS[leg['venue']]
                and isinstance(leg.get('accountId'), str) and re.fullmatch('ac-[0-9a-f]{32}', leg['accountId'])
                and isinstance(leg.get('credentialId'), str) and re.fullmatch('ak-[0-9a-f]{32}', leg['credentialId'])
                and type(leg.get('generation')) is int and 1 <= leg['generation'] < 2**31, 'WORKSPACE_LEGS_INVALID')
        legs[leg['venue']] = {key:leg[key] for key in ('venue','product','symbol','accountId','credentialId','generation')}
    settings = raw.get('settings')
    required = {'buyOn','maxLegUsdt','totalCapitalUsdt','quoteByVenue'}
    require(isinstance(settings, dict) and required <= settings.keys() <= required | {'riskLimits','hedgeFloorBp'}
            and isinstance(settings['buyOn'], list) and 1 <= len(settings['buyOn']) <= 2
            and all(isinstance(v,str) and v in MARKETS for v in settings['buyOn'])
            and len(set(settings['buyOn'])) == len(settings['buyOn'])
            and isinstance(settings['quoteByVenue'], dict) and settings['quoteByVenue'].keys() == MARKETS.keys()
            and all(isinstance(s, str) and re.fullmatch(r'(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?', s)
                    for s in [settings['maxLegUsdt'],*(v for v in settings['quoteByVenue'].values() if v != '')])
            and (settings['totalCapitalUsdt'] == '' or isinstance(settings['totalCapitalUsdt'], str)
                 and re.fullmatch(r'(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?', settings['totalCapitalUsdt'])
                 and Decimal(settings['totalCapitalUsdt']) > 0),
            'WORKSPACE_SETTINGS_INVALID')
    if 'riskLimits' in settings:
        risk = settings['riskLimits']
        require(isinstance(risk,dict) and risk.keys() in (RISK_KEYS, RISK_KEYS-{'maxExposureUsdt'}), 'WORKSPACE_SETTINGS_INVALID')
        if all(value == '' for value in risk.values()):
            settings = {key:value for key,value in settings.items() if key != 'riskLimits'}
        else:
            if risk.get('maxExposureUsdt', '') == '':
                risk = dict(risk, maxExposureUsdt=settings['maxLegUsdt'])
                settings = dict(settings, riskLimits=risk)
            require(all(isinstance(v,str) and re.fullmatch(r'(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?', v)
                        and (k != 'maxExposureUsdt' or Decimal(v)>0) for k,v in risk.items()), 'WORKSPACE_SETTINGS_INVALID')
    spec = dict(id=raw['id'], revision=raw['revision'], name=raw['name'], templateId=TEMPLATE,
                legs=[legs[v] for v in sorted(legs)], settings=dict(settings,buyOn=sorted(settings['buyOn'])))
    if 'hedgePolicy' in raw:
        require(raw['hedgePolicy'] == DEPTH_FIRST_HEDGE, 'WORKSPACE_HEDGE_POLICY_MISMATCH')
        spec['hedgePolicy'] = raw['hedgePolicy']
    if 'hedgeFloorBp' in settings:
        require(spec.get('hedgePolicy') == DEPTH_FIRST_HEDGE, 'WORKSPACE_HEDGE_POLICY_MISMATCH')
        spec['settings']['hedgeFloorBp'] = hedge_floor_bp(settings)
    return spec


def challenge(spec):
    if spec.get('templateId') == PAIR_TEMPLATE:
        return sha256(canonical(spec)).hexdigest()
    return sha256(canonical(['alpha-workspace-strategy-v1', spec])).hexdigest()


def native_settings(spec):
    """Project confirmed fields into the limits already enforced by the native journal."""
    if spec.get('templateId') != PAIR_TEMPLATE:
        return spec['settings']
    rules = spec['settings']
    limits = rules['limits']
    legs=[min(MAX_LEG,Decimal(limits[key])) if limits[key] else MAX_LEG for key in ('firstLegUsdt','secondLegUsdt')]
    max_leg=min(max(legs),Decimal(limits['totalUsdt']) if limits['totalUsdt'] else MAX_LEG)
    require(max_leg >= MIN_LEG, 'PAIRED_LEG_BELOW_NATIVE_MINIMUM')
    return dict(buyOn=[leg['venue'] for leg in spec['legs'] if leg['side']=='BUY'],
                maxLegUsdt=format(max_leg,'f'),totalCapitalUsdt=limits['totalUsdt'],
                quoteByVenue=dict.fromkeys(MARKETS,''),
                riskLimits=dict(maxExposureUsdt=format(max_leg,'f'),maxDailyLossUsdt=limits['maxDailyLossUsdt'] or '0',
                                maxRoundLossUsdt=limits['maxRoundLossUsdt'] or '0'),
                hedgeFloorBp=rules['hedge']['minNetBp'])


def lease_challenge(spec, expires):
    return sha256(canonical(['alpha-workspace-entry-lease-v1', challenge(spec), expires])).hexdigest()
