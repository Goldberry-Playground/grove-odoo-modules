# Auto-discovered by Odoo's test runner when invoked with --test-enable.
#
# EVERY Odoo-native (TransactionCase/HttpCase) test module MUST be listed here
# or Odoo silently never runs it — a green CI check does NOT mean the suite ran
# (grove-odoo native-test-discovery gotcha; GOL-1936/GOL-1941).
from . import (
    test_accounts,  # noqa: F401
    test_agent_group,  # noqa: F401
    test_cashline,  # noqa: F401
    test_detach,  # noqa: F401
    test_enterprise,  # noqa: F401
    test_import_dedupe,  # noqa: F401
    test_mirror,  # noqa: F401
    test_proposals,  # noqa: F401
)
