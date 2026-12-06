"""Synthetic build identities used only by upgrade tests."""
from hashlib import sha256
from scripts.windows_runtime_inputs import RUNTIME_SHA


def _fixture(label):
    def digest(part):
        return sha256((label + part).encode()).hexdigest()
    return dict(revision=digest("revision")[:40], source=digest("source"), runtime=RUNTIME_SHA, technical=digest("capture"))

PRODUCT_129 = _fixture("product_129")
PRODUCT_130 = _fixture("product_130")
PRODUCT_131 = _fixture("product_131")
PRODUCT_132 = _fixture("product_132")
PRODUCT_133 = _fixture("product_133")
PRODUCT_134 = _fixture("product_134")
PRODUCT_135 = _fixture("product_135")
PRODUCT_136 = _fixture("product_136")
PRODUCT_137 = _fixture("product_137")
PRODUCT_138 = _fixture("product_138")
FILL_HEDGE_RC1 = _fixture("fill_hedge_rc1")
OWNER_BALANCE_RELEASE = _fixture("owner_balance_release")
LIFECYCLE_1316 = _fixture("lifecycle_1316")
LIFECYCLE_1317 = _fixture("lifecycle_1317")
ROUND_OPENING_1318 = _fixture("round_opening_1318")
PAIRED_BUILDS = (PRODUCT_130, PRODUCT_131, PRODUCT_132, PRODUCT_133, PRODUCT_134, PRODUCT_135, PRODUCT_136, PRODUCT_137, PRODUCT_138, FILL_HEDGE_RC1, OWNER_BALANCE_RELEASE, LIFECYCLE_1316, LIFECYCLE_1317, ROUND_OPENING_1318)
PREVIOUS_BUILDS = (PRODUCT_129, *PAIRED_BUILDS)
