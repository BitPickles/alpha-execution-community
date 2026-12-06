"""Portable evidence contract for the protected OpenAI one-shot controller."""
import json

POLICY = 'openai-owner-authorization-v2'
SUITES = (
    'test_live_governance',
    'test_live_owner_controller',
    'test_once_live',
    'test_gate_close',
    'test_bitget_close',
    'test_venue_execution',
    'test_gate_book',
    'test_gate_feed',
    'test_market',
    'test_opening',
    'test_mac_readonly',
)
INSTALLATION_CHECKS = ('source_tree', 'runtime_tree', 'native_images', 'dedicated_identity')


def evidence(source_sha256, runtime_sha256, suite_counts):
    """Record executed checks. Live account and market evidence is separate."""
    if (set(suite_counts) != set(SUITES)
            or not all(type(n) is int and n > 0 for n in suite_counts.values())):
        raise ValueError('TECHNICAL_TEST_COVERAGE_INCOMPLETE')
    return dict(policy=POLICY, execution='M4_NETWORK_DENIED', source_sha256=source_sha256,
                runtime_sha256=runtime_sha256, installation={name: 'PASS' for name in INSTALLATION_CHECKS},
                suites={name: {'executed': suite_counts[name], 'result': 'PASS'} for name in SUITES})


def validate_evidence(raw, source_sha256, runtime_sha256):
    def unique(pairs):
        result = dict(pairs)
        if len(pairs) != len(result):
            raise ValueError('TECHNICAL_EVIDENCE_DUPLICATE_FIELD')
        return result

    try:
        recorded = json.loads(raw, object_pairs_hook=unique)
        counts = {key: item['executed'] for key, item in recorded['suites'].items()}
        expected = evidence(source_sha256, runtime_sha256, counts)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError('TECHNICAL_EVIDENCE_INVALID') from None
    if recorded != expected:
        raise ValueError('TECHNICAL_EVIDENCE_SCOPE_OR_RESULT_INVALID')
    return recorded
