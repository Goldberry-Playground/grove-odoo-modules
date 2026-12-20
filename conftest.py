# conftest.py (root) — Sets up module stubs to prevent pytest from importing
# the real grove_headless/__init__.py during collection. The main conftest is in
# grove_headless/tests/conftest.py, scoped to that directory so stubs don't
# affect test collection elsewhere in the repo.
import os
import sys
import types


def _stub_pkg(name: str, real_path: str | None = None) -> types.ModuleType:
    m = types.ModuleType(name)
    m.__package__ = name
    m.__path__ = [real_path] if real_path else []
    m.__file__ = None
    return m


# Stub odoo and the submodules that grove_headless/__init__.py pulls in.
for _mod in ("odoo", "odoo.http", "odoo.fields", "odoo.models", "odoo.api", "odoo.exceptions"):
    sys.modules.setdefault(_mod, types.ModuleType(_mod))

# Stub grove_headless as a package so pytest doesn't import the real __init__.py.
_ROOT = os.path.dirname(__file__)
_gh_dir = os.path.join(_ROOT, "grove_headless")
sys.modules.setdefault("grove_headless", _stub_pkg("grove_headless", _gh_dir))
sys.modules.setdefault(
    "grove_headless.controllers", _stub_pkg("grove_headless.controllers", os.path.join(_gh_dir, "controllers"))
)
sys.modules.setdefault("grove_headless.models", _stub_pkg("grove_headless.models", os.path.join(_gh_dir, "models")))
sys.modules.setdefault("grove_headless.tests", _stub_pkg("grove_headless.tests", os.path.join(_gh_dir, "tests")))

# Same for grove_schedule_f (its real __init__ imports Odoo models).
_sf_dir = os.path.join(_ROOT, "grove_schedule_f")
sys.modules.setdefault("grove_schedule_f", _stub_pkg("grove_schedule_f", _sf_dir))
sys.modules.setdefault("grove_schedule_f.models", _stub_pkg("grove_schedule_f.models", os.path.join(_sf_dir, "models")))
sys.modules.setdefault("grove_schedule_f.tests", _stub_pkg("grove_schedule_f.tests", os.path.join(_sf_dir, "tests")))

# Same for grove_calendar (its real __init__ imports Odoo models). The pure
# formatter test (test_discord_format) loads discord_format.py by file path, so
# it does not need the package import; the stub just stops pytest from executing
# the real __init__ chain during collection.
_gc_dir = os.path.join(_ROOT, "grove_calendar")
sys.modules.setdefault("grove_calendar", _stub_pkg("grove_calendar", _gc_dir))
sys.modules.setdefault("grove_calendar.models", _stub_pkg("grove_calendar.models", os.path.join(_gc_dir, "models")))
sys.modules.setdefault("grove_calendar.tests", _stub_pkg("grove_calendar.tests", os.path.join(_gc_dir, "tests")))

# Same for grove_ops (its real __init__ imports Odoo models). The pure spec
# tests load scripts/setup_ops.py by file path, so they do not need the package
# import; the stub just stops pytest from executing the real __init__ chain.
_go_dir = os.path.join(_ROOT, "grove_ops")
sys.modules.setdefault("grove_ops", _stub_pkg("grove_ops", _go_dir))
sys.modules.setdefault("grove_ops.models", _stub_pkg("grove_ops.models", os.path.join(_go_dir, "models")))
sys.modules.setdefault("grove_ops.tests", _stub_pkg("grove_ops.tests", os.path.join(_go_dir, "tests")))

# The files below need a real Odoo runtime (TransactionCase etc.). They run
# under Odoo's --test-enable runner, not pytest — exclude them from pytest
# collection entirely so the odoo stubs above can't give them a confusing
# half-imported death. Pure-Python tests (loaded via importlib by file path)
# stay collected.
collect_ignore_glob = [
    "grove_headless/tests/test_abandoned_cart_gc.py",
    "grove_headless/tests/test_capture_endpoints.py",
    "grove_headless/tests/test_growing_facts.py",
    "grove_headless/tests/test_html_field_tracking.py",
    "grove_headless/tests/test_effective_shipping_tier.py",
    "grove_headless/tests/test_detail_serialization.py",
    "grove_headless/tests/test_wv_taxes.py",
    "grove_headless/tests/test_untaxed_goods_audit.py",
    "grove_headless/tests/test_tenant_routing.py",
    "grove_headless/tests/test_bundle_packing_slip.py",
    "grove_headless/tests/test_kit_boms.py",
    "grove_headless/tests/test_migration_relink_xmlids.py",
    "grove_headless/tests/test_potting_batch.py",
    "grove_headless/tests/test_preorder_cap.py",
    "grove_headless/tests/test_preorder_label_skip.py",
    "grove_headless/tests/test_product_slug.py",
    "grove_headless/tests/test_product_list_queries.py",
    "grove_headless/tests/test_product_detail_queries.py",
    "grove_headless/tests/test_pos.py",
    "grove_headless/tests/test_newsletter_subscribe.py",
    "grove_headless/tests/test_stripe_checkout.py",
    "grove_headless/tests/test_publish_event.py",
    "grove_headless/tests/test_availability_events.py",
    "grove_headless/tests/test_checkout_quote.py",
    "grove_headless/tests/test_live_quote_checkout.py",
    "grove_headless/tests/test_checkout_ship_wave.py",
    "grove_headless/tests/test_fulfillment_pool_gate.py",
    "grove_headless/tests/test_fulfillment_state.py",
    "grove_headless/tests/test_shared_pool_qty.py",
    "grove_headless/tests/test_shop_departments.py",
    "grove_headless/tests/test_grove_email_log.py",
    "grove_headless/tests/test_mark_shipped.py",
    "grove_headless/tests/test_mark_shipped_tracking.py",
    "grove_headless/tests/test_pickup_settlement.py",
    "grove_headless/tests/test_settlement_failure_handling.py",
    "grove_headless/tests/test_setup_books_order_rebind.py",
    "grove_headless/tests/test_ship_wave_hand_label.py",
    "grove_headless/tests/test_label_batch.py",
    "grove_headless/tests/test_label_batch_zones.py",
    "grove_headless/tests/test_label_reconcile.py",
    "grove_headless/tests/test_pirateship_import.py",
    "grove_headless/tests/test_carrier_tracking_cron.py",
    "grove_headless/tests/test_carrier_closeout.py",
    "grove_headless/tests/test_poller_lifecycle.py",
    "grove_headless/tests/test_order_attribution_flow.py",
    "grove_headless/tests/test_order_rollup.py",
    "grove_headless/tests/test_order_hold_nudge.py",
    "grove_headless/tests/test_order_card_refresh.py",
    "grove_headless/tests/test_order_holds.py",
    "grove_headless/tests/test_order_label_refunded_move.py",
    "grove_headless/tests/test_order_ops_api.py",
    "grove_headless/tests/test_order_route_access.py",
    "grove_headless/tests/test_order_ops_views.py",
    "grove_headless/tests/test_zone_alerts.py",
    "grove_headless/tests/test_zone_late_and_markall.py",
    "grove_headless/tests/test_listing_gate.py",
    "grove_headless/tests/test_listing_audit.py",
    "grove_headless/tests/test_discord_env_tag.py",
    "grove_headless/tests/test_planner_catalog.py",
    "grove_headless/tests/test_planner_catalog_queries.py",
    "grove_headless/tests/test_planner_facts.py",
    "grove_headless/tests/test_planner_roles.py",
    "grove_headless/tests/test_consult_facts.py",
    "grove_headless/tests/test_planner_learning.py",
    "grove_headless/tests/test_planner_routes.py",
    "grove_headless/tests/test_enrich_job.py",
    "grove_headless/tests/test_enrich_status.py",
    "grove_headless/tests/test_content_draft_request.py",
    "grove_headless/tests/test_promotions.py",
    "grove_headless/tests/test_checkout_compliance_gate.py",
    "grove_headless/tests/test_checkout_declared_bundle.py",
    "grove_headless/tests/test_consult_compliance_gate.py",
    "grove_headless/tests/test_consult_line.py",
    "grove_headless/tests/test_consult_models.py",
    "grove_headless/tests/test_consult_products.py",
    "grove_headless/tests/test_consult_routes.py",
    "grove_headless/tests/test_consult_seed.py",
    "grove_headless/tests/test_usda_zone.py",
    "grove_headless/tests/test_seed_checkout.py",
    "grove_headless/tests/test_seed_settlement.py",
    "grove_headless/tests/test_printify_product_sync.py",
    "grove_headless/tests/test_printify_catalog.py",
    "grove_headless/tests/test_printify_checkout.py",
    "grove_headless/tests/test_printify_push.py",
    "grove_headless/tests/test_printify_webhook.py",
    "grove_headless/tests/test_printify_exclusions.py",
    "grove_schedule_f/tests/test_accounts.py",
    "grove_schedule_f/tests/test_agent_group.py",
    "grove_schedule_f/tests/test_cashline.py",
    "grove_schedule_f/tests/test_detach.py",
    "grove_schedule_f/tests/test_enterprise.py",
    "grove_schedule_f/tests/test_import_dedupe.py",
    "grove_schedule_f/tests/test_mirror.py",
    "grove_schedule_f/tests/test_proposals.py",
    # grove_calendar Odoo-runtime (TransactionCase) tests — run under the Odoo
    # install-smoke-test, not pytest. The pure formatter test stays collected.
    "grove_calendar/tests/test_grove_public_domain.py",
    "grove_calendar/tests/test_digest_cron.py",
    "grove_calendar/tests/test_discord_events_cron.py",
    "grove_calendar/tests/test_discord_exceptions.py",
    "grove_calendar/tests/test_evening_recurrence.py",
    "grove_calendar/tests/test_grove_website_domain.py",
    "grove_calendar/tests/test_events_feed_route.py",
    "grove_calendar/tests/test_milestone_calendar.py",
    "grove_ops/tests/test_projects.py",
    "grove_ops/tests/test_aspect_coverage.py",
    "grove_ops/tests/test_groups.py",
    "grove_ops/tests/test_week_approval.py",
    "grove_ops/tests/test_register.py",
]
