from . import (
    capture_leads,  # noqa: F401  pure storefront capture routing (2026-10-15), no ORM models
    carrier_tracking,  # noqa: F401  pure UPS/USPS tracking clients (GOL-2272), no ORM models
    consult_area,  # noqa: F401  consult design areas (GOL-3575, spec C.3)
    consult_module,  # noqa: F401  seeded goal modules (GOL-3575, spec C.1)
    consult_plan,  # noqa: F401  consult plans + sections + C.8 snapshots (GOL-3575, spec C.4/C.8)
    consult_practice,  # noqa: F401  seeded syntropic practices (GOL-3575, spec C.2)
    consult_travel,  # noqa: F401  pure travel estimator (GOL-3575, spec C.7), no ORM models
    crm_lead,  # noqa: F401  consult stage/step/modules/areas on crm.lead (GOL-3575, spec C.5)
    grove_email_log,  # noqa: F401  customer-email delivery log + Mailgun event apply (GOL-2903)
    grove_enrich_job,  # noqa: F401  Perenual enrich job queue + budgeted cron (GOL-2391)
    grove_mailgun_token,  # noqa: F401  single-use Mailgun webhook token ledger (GOL-2903)
    grove_publish,  # noqa: F401  pure HMAC signer/sender (GOL-985), no ORM models
    grove_publish_event,  # noqa: F401
    grove_stripe_event,  # noqa: F401
    label_batch,  # noqa: F401  Pirate Ship label batch + rows (GOL-2271)
    live_quote,  # noqa: F401  live Pirate Ship quote cache + fallback alerts (GOL-3927)
    live_quote_chain,  # noqa: F401  pure live→zip-area→zone chain (GOL-3927), no ORM models
    mailgun_gateway,  # noqa: F401  pure HMAC verify + event parse (GOL-2903), no ORM models
    mailing_contact,  # noqa: F401  welcome-window gate on mailing.contact (GOL-3454)
    newsletter,  # noqa: F401  pure list/tag helpers (GOL-221, GOL-3454), no ORM models
    order_attribution,  # noqa: F401  pure UTM/attribution validation (GOL-4077), no ORM models
    order_rollup,  # noqa: F401  weekly order/preorder digest cron (GOL-1978)
    pirateship_rates,  # noqa: F401  pure keyless Pirate Ship client (GOL-3927), no ORM models
    planner_evidence,  # noqa: F401  planner fact evidence / disputes (GOL-3549)
    planner_plan,  # noqa: F401  saved plans + Approve as guild (GOL-3549)
    planner_proposal,  # noqa: F401  learning-loop proposals + nightly cron (GOL-3549)
    planner_rule,  # noqa: F401  engine weights served by the feed (GOL-3549)
    planner_signal,  # noqa: F401  anonymous cart/plan signals (GOL-3549)
    planner_suggestion,  # noqa: F401  community plant suggestions (GOL-3549)
    planner_tester,  # noqa: F401  tester tokens (GOL-3549)
    potting_batch,  # noqa: F401
    printify_client,  # noqa: F401  pure HTTP client, no ORM models
    printify_sync,  # noqa: F401  pure mapping, no ORM models
    product_product,  # noqa: F401
    product_public_category,  # noqa: F401  department tree metadata (GOL-2744)
    product_template,  # noqa: F401
    product_template_attribute_value,  # noqa: F401  price_extra → product.availability (2026-11-09)
    sale_order,  # noqa: F401
    sale_order_ops,  # noqa: F401  order lanes + holds (Discord order operations)
    seed_season,  # noqa: F401  pure seed pre-order season resolver (GOL-3257), no ORM models
    shipping_zones,  # noqa: F401  pure rate engine (GOL-15), no ORM models
    stock_picking,  # noqa: F401  fulfilment badge on transfers (GOL-1933 follow-up)
    stock_quant,  # noqa: F401  on-hand → product.availability webhook (GOL-1896)
    stripe_gateway,  # noqa: F401  pure Stripe REST client (GOL-642), no ORM models
    website,  # noqa: F401
    zone_alert,  # noqa: F401  spring zone warnings already sent
)
