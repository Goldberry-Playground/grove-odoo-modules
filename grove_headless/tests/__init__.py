# Auto-discovered by Odoo's test runner when invoked with --test-enable.
#
# EVERY Odoo-native (TransactionCase/HttpCase) test module MUST be listed here
# or Odoo silently never runs it — green CI does not mean the suite ran (see the
# grove-odoo native-test-discovery gotcha). A module that also appears in the
# root conftest's `collect_ignore_glob` is skipped by pytest too; missing from
# BOTH lists is the "double-skip" that leaves a suite fully dormant (GOL-1936).
from . import (
    test_abandoned_cart_gc,  # noqa: F401
    test_availability_events,  # noqa: F401
    test_bundle_packing_slip,  # noqa: F401
    test_bundle_substitution,  # noqa: F401
    test_capture_endpoints,  # noqa: F401
    test_capture_leads,  # noqa: F401
    test_carrier_closeout,  # noqa: F401
    test_carrier_tracking,  # noqa: F401
    test_carrier_tracking_cron,  # noqa: F401
    test_checkout_compliance_gate,  # noqa: F401
    test_checkout_quote,  # noqa: F401
    test_checkout_ship_wave,  # noqa: F401
    test_consult_compliance_gate,  # noqa: F401
    test_consult_facts,  # noqa: F401
    test_consult_line,  # noqa: F401
    test_consult_models,  # noqa: F401
    test_consult_products,  # noqa: F401
    test_consult_routes,  # noqa: F401
    test_consult_seed,  # noqa: F401
    test_consult_travel,  # noqa: F401
    test_content_draft_request,  # noqa: F401
    test_detail_serialization,  # noqa: F401
    test_discord_env_tag,  # noqa: F401  Discord posts name their sending instance
    test_effective_shipping_tier,  # noqa: F401
    test_enrich_job,  # noqa: F401
    test_enrich_status,  # noqa: F401
    test_fulfillment_pool_gate,  # noqa: F401
    test_fulfillment_state,  # noqa: F401
    test_grove_email_log,  # noqa: F401
    test_growing_facts,  # noqa: F401
    test_html_field_tracking,  # noqa: F401
    test_kit_boms,  # noqa: F401
    test_label_batch,  # noqa: F401
    test_label_batch_zones,  # noqa: F401
    test_label_reconcile,  # noqa: F401
    test_listing_audit,  # noqa: F401
    test_listing_gate,  # noqa: F401
    test_mark_shipped,  # noqa: F401
    test_mark_shipped_tracking,  # noqa: F401
    test_migration_relink_xmlids,  # noqa: F401
    test_newsletter_subscribe,  # noqa: F401
    test_order_attribution,  # noqa: F401  pure UTM/attribution sanitiser (GOL-4077)
    test_order_attribution_flow,  # noqa: F401  attribution write + read endpoint (GOL-4077)
    test_order_card_refresh,  # noqa: F401
    test_order_digest,  # noqa: F401
    test_order_hold_nudge,  # noqa: F401
    test_order_holds,  # noqa: F401
    test_order_label_refunded_move,  # noqa: F401
    test_order_lanes,  # noqa: F401
    test_order_ops_api,  # noqa: F401
    test_order_ops_views,  # noqa: F401
    test_order_rollup,  # noqa: F401
    test_order_route_access,  # noqa: F401
    test_pickup_settlement,  # noqa: F401
    test_pirateship_import,  # noqa: F401
    test_planner_catalog,  # noqa: F401
    test_planner_catalog_queries,  # noqa: F401
    test_planner_facts,  # noqa: F401
    test_planner_learning,  # noqa: F401
    test_planner_routes,  # noqa: F401
    test_plant_compliance,  # noqa: F401
    test_poller_lifecycle,  # noqa: F401
    test_pos,  # noqa: F401
    test_potting_batch,  # noqa: F401
    test_preorder_cap,  # noqa: F401
    test_preorder_label_skip,  # noqa: F401
    test_printify_catalog,  # noqa: F401
    test_printify_checkout,  # noqa: F401
    test_printify_client,  # noqa: F401
    test_printify_exclusions,  # noqa: F401
    test_printify_product_sync,  # noqa: F401
    test_printify_push,  # noqa: F401
    test_printify_sync_map,  # noqa: F401
    test_printify_webhook,  # noqa: F401
    test_product_detail_queries,  # noqa: F401
    test_product_list_queries,  # noqa: F401
    test_product_slug,  # noqa: F401
    test_promotions,  # noqa: F401
    test_publish_event,  # noqa: F401
    test_seed_checkout,  # noqa: F401
    test_seed_season,  # noqa: F401
    test_seed_settlement,  # noqa: F401
    test_settlement_failure_handling,  # noqa: F401
    test_setup_books_order_rebind,  # noqa: F401
    test_shared_pool_qty,  # noqa: F401
    test_ship_wave_hand_label,  # noqa: F401
    test_shipping_calendar,  # noqa: F401
    test_shipping_rates_feed,  # noqa: F401
    test_shipping_zones,  # noqa: F401
    test_shippo_client,  # noqa: F401
    test_shop_departments,  # noqa: F401
    test_stripe_checkout,  # noqa: F401
    test_tenant_routing,  # noqa: F401
    test_untaxed_goods_audit,  # noqa: F401
    test_usda_zone,  # noqa: F401
    test_usda_zone_filters,  # noqa: F401
    test_wv_taxes,  # noqa: F401
    test_zone_alerts,  # noqa: F401
    test_zone_late_and_markall,  # noqa: F401
)
