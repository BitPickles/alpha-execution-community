"""Read an existing Windows scope across audited product releases without resealing its consent."""
from hashlib import sha256

from .production_controls import RECEIPT, STRATEGY_SETTINGS, canonical, grant_review, read_control, strategy_scope, strategy_settings
from .production_journal import ACTIVE
from .production_risk import ProductionBlocked
from .workspace_binding import PAIR_TEMPLATE, TEMPLATE, challenge, native_settings, specification


# The first community release has no trusted predecessor.
PAIRED_BUILDS = ()
PREVIOUS_BUILDS = ()


def accepts_previous_build(build, package):
    # The executing backend has passed verified_package(). Its offline captures
    # include native recovery of these exact predecessors with the same runtime.
    return (build in PREVIOUS_BUILDS
            and package.revision != build['revision'] and package.runtime_digest == build['runtime'])


def original_approval(authority, fields, bound):
    """The DPAPI grant already matched this installation, decision, revision and review.

    Independently verify its final native receipt, immutable source of the saved configuration, financial
    review and original key proofs. A pending old review remains pending owner action under this build.
    """
    spec = bound['spec']
    decision = bound['decision']
    review = bound['review']
    build = authority.install_build
    request_row = read_control(fields, RECEIPT + decision) or {}
    if not isinstance(request_row,dict):
        return False
    request = request_row.get('request')
    result = request_row.get('result')
    if not isinstance(request,dict) or not isinstance(result,dict):
        return False
    facts = result.get('evidence') or {}
    accounts = authority.grant.get('accounts') or {}
    active = read_control(fields, ACTIVE)
    actions = {TEMPLATE:'workspace-bind'}
    if build in PAIRED_BUILDS:
        actions[PAIR_TEMPLATE] = 'paired-bind'
    action = actions.get(spec.get('templateId'))
    if (not action or not isinstance(facts,dict) or bound.get('phase') != 'ACTIVE' or result.get('status') != 'DONE'
            or result.get('id') != decision or request.get('id') != decision
            or request.get('action') != action or result.get('action') != action
            or request.get('spec') != spec or request.get('scopeToken') != bound.get('scopeToken')
            or bound.get('configurationReview') != [build['source'],build['runtime'],build['revision'],review]
            or facts.get('runPreference') != 'RUN' or facts.get('strategyVersion') != decision or facts.get('strategyId') != spec['id']
            or type(facts.get('strategyRevision')) is not int or facts['strategyRevision'] != spec['revision']
            or spec['id'] != authority.spec['id'] or spec['legs'] != authority.spec['legs']
            or spec['revision'] < authority.spec['revision']
            or (spec['revision'] == authority.spec['revision'] and spec != authority.spec)
            or (active is not None and (not isinstance(active,dict) or active.get('strategyVersion') != decision))
            or accounts.keys() != {'bitget','gate'} or authority.signers.keys() != accounts.keys()):
        return False
    if sha256(canonical(grant_review(authority.grant,authority.operating_limits))).hexdigest() != review:
        return False
    try:
        spec = specification(spec)
        selected = {key:value for key,value in native_settings(spec).items() if key!='riskLimits'}
        expected = dict(version=decision,scope=strategy_scope(authority.grant),settings=strategy_settings(selected,authority.operating_limits))
    except (ValueError,ProductionBlocked):
        return False
    if read_control(fields,STRATEGY_SETTINGS) != expected:
        return False
    digest = challenge(spec)
    proofs = request.get('proofs')
    return (isinstance(proofs,dict) and proofs.keys() == accounts.keys()
            and all(authority.signers[venue].matches(digest,uid,proofs[venue]) for venue,uid in accounts.items()))
