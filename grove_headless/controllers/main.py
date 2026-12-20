import collections
import html
import json
import logging
import os
import re
import time
from datetime import date as _date
from datetime import datetime as _datetime
from datetime import timedelta
from datetime import timezone as _timezone
from types import SimpleNamespace

import psycopg2
import requests
from markupsafe import Markup
from odoo import fields, http, tools
from odoo.exceptions import AccessError, UserError
from odoo.http import Response, request

from ..hooks import _get_company_wv_state_tax
from ..models import (
    bundle_substitution,
    capture_leads,
    live_quote,
    live_quote_chain,
    order_attribution,
    printify_client,
    promotions,
    stripe_gateway,
)
from ..models.discord_tag import discord_webhook_url as _discord_webhook_url
from ..models.discord_tag import tag_discord_message
from ..models.image_resolution import GROVE_MIN_IMAGE_LONG_EDGE
from ..models.label_batch import LabelBatchError
from ..models.mail_from import mail_from_vals
from ..models.newsletter import (
    NEWSLETTER_LIST_KEYS,
    WAITLIST_INTEREST_PREFIX,
    _humanize_slug,
    newsletter_tag_names,
    resolve_newsletter_lists,
)
from ..models.order_alerts import (
    SALES_LARGE_ORDER_THRESHOLD,
    build_order_card_payload,
    format_merchant_email,
    format_new_order_discord,
    format_sales_order_note,
    promo_codes_from_line_names,
)
from ..models.order_lanes import parse_label_cost, parse_tracking
from ..models.plant_compliance import blocked_states_for as compliance_blocked_states_for
from ..models.plant_compliance import evaluate_line as compliance_evaluate_line
from ..models.plant_compliance import excluded_taxa_for_state
from ..models.plant_compliance import genus_for as compliance_genus_for
from ..models.preorder_email import (
    confirmation_deposit_line,
    preship_balance_line,
    seed_confirmation_line,
    seed_preship_balance_line,
)
from ..models.seed_season import (
    SEED_MIX_REFUSAL,
    is_seed_only,
    seed_cart_harvest_year,
    seed_cart_refusal,
    seed_season,
)
from ..models.shipment_email import NOTIFY_STATUSES, shipment_notice_copy
from ..models.shipping_boxes import (
    billable_weight_lb,
    can_ship_bareroot,
    dormancy_window,
    packing_mode,
    potted_billable_weight_lb,
)
from ..models.shipping_calendar import (
    LEAFED_WINDOW,
    MODE_PREORDER,
    USDA_ZONE_SELECTION,
    merge_calendar_override,
    pickup_waves,
    preorder_waves,
    resolve_fulfillment,
    serialize_ship_options,
    ship_options,
    unknown_zone_ships_now,
    usda_zone_for_zip,
)
from ..models.shipping_zones import (
    GREEN_STATES,
    SEED_SHIP_EXCLUDED_STATES,
    SEED_SHIP_STATES,
    STATE_ZONE_BANDS,
    box_rate,
    canonical_state_code,
    compute_order_shipping,
    pack_for_state,
    rate_feed,
    single_potted_rate,
    single_tree_rate,
    unshippable_reason,
    zone_for_state,
)
from .product_domain import build_product_domain, company_domain, slugify, zone_response

# Grove has sales-tax nexus only in West Virginia, so the WV 6% state tax (the
# product default set by hooks.setup_wv_sales_tax) legally applies only to a
# WV-destination shipment. Any order shipping elsewhere must have EVERY sales
# tax stripped from EVERY line — not only the WV-named ones — see
# _apply_destination_tax. Matching on WV names alone let a stray stock "15%" tax
# (account.tax id 6) survive on out-of-state orders and overcharge customers
# (GOL-3074); out of state is $0 tax regardless of what tax a line carries.
WV_NEXUS_STATE = "WV"

_logger = logging.getLogger(__name__)


# Defense-in-depth caps on contact/address fields. Must mirror the BFF's limits
# (see @grove/odoo-client) — anyone with a valid API key can call this endpoint
# directly, so we never trust the BFF to have already enforced these.
MAX_NAME = 200
MAX_EMAIL = 254
MAX_PHONE = 30
MAX_STREET = 200
MAX_CITY = 100
MAX_STATE = 50
MAX_ZIP = 20
MAX_COUNTRY = 100

# Newsletter opt-in caps. Brand/source/interest values become res.partner.category
# tag names, so bound them to keep the tag table from being flooded by a caller
# with a valid API key posting junk. Interests are also capped in count.
MAX_BRAND = 50
MAX_SOURCE = 100
MAX_INTEREST = 50
MAX_INTERESTS = 20

EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


def _check_lengths(values: dict, limits: dict) -> str | None:
    """Return an error message if any value in `values` is not a valid bounded string.

    Non-string non-None values fail the same as too-long strings — anyone with
    a valid API key (auth="bearer") can hit the controller directly with junk
    types like `{"name": 5, "zip": 28801}`, so `len(v)` on a non-string would
    raise TypeError and surface as a 500 with a Werkzeug traceback.
    """
    for key, limit in limits.items():
        v = values.get(key)
        if v is None:
            continue
        if not isinstance(v, str):
            return f"{key} must be a string"
        if len(v) > limit:
            return f"{key} exceeds {limit} characters"
    return None


def _today_utc() -> _date:
    """Calendar date in UTC — the basis the frontend fulfillment resolver uses
    (grove-sites product-view.tsx / fulfillment-mode.ts). The shipping-calendar
    MODE that gates checkout charging (GOL-1309) and the /shipping/options
    preview both resolve on this UTC basis so they agree on the wave boundary; a
    server-local ``_date.today()`` could differ by a day near midnight and land
    a shopper on a different mode than the page they were shown. Legacy rate/box
    helpers (packing_mode, ship_options, single_tree_rate) stay on server-local
    ``_date.today()`` — a distinct axis, out of scope here."""
    return _datetime.now(_timezone.utc).date()


# Fields exposed in the public product list (keep minimal for performance)
PRODUCT_LIST_FIELDS = [
    "id",
    "name",
    "list_price",
    "default_code",
    "website_published",
    "grove_featured",
    "image_128",
    "grove_slug",
    # Purchasability flag. The grid + ?cat= facets now include published-but-
    # not-for-sale "coming soon" placeholders (sale_ok=False, GOL-757/760 —
    # build_product_domain gates on website_published alone), so every card
    # needs sale_ok to render as not-purchasable ("Coming soon") instead of
    # falsely claiming "In stock". The detail page likewise reads it to lock the
    # buy box (no Add-to-Cart, no Bareroot "Reserve" deposit) — without it the
    # frontend derives purchasability from stock alone and a qty-0 Bareroot
    # placeholder leaks a live reservation.
    "sale_ok",
    # SEO copy (GOL-2884). Both are on the LIST payload — not just detail —
    # because the storefront's getBySlug resolves a PDP through
    # /grove/api/v1/products?slug=X (the list endpoint) and reads results[0],
    # so GOL-2878's generateMetadata consumes these from the list shape. Odoo
    # returns False for an empty char/text; _normalize_seo coerces that to ""
    # so a `?? fallback` in TS is never poisoned by JSON `false`.
    "grove_seo_description",
    "grove_seo_title",
]

# SEO char/text fields that must serialize as "" (never JSON false) when unset.
SEO_TEXT_FIELDS = ("grove_seo_description", "grove_seo_title")

PRODUCT_DETAIL_FIELDS = PRODUCT_LIST_FIELDS + [
    "description_sale",
    # website_description holds the species "guide" body (agent-drafted, then
    # human-reviewed). It is read here but the value is GATED by
    # _gate_guide_fields on the way out — an un-approved draft is withheld even
    # though the field is in the read set. grove_guide_ready is Wes's approval
    # flag. See GATH-130 (this contract) / GATH-127 (frontend GuideBlock) /
    # GATH-121 (the drafting routine that writes website_description).
    "website_description",
    "grove_guide_ready",
    "categ_id",
    "currency_id",
    "website_url",
    "image_1920",
]

# Fields only present when the `stock` module is installed.
OPTIONAL_STOCK_FIELDS = ["qty_available"]


def _available_fields(model, fields):
    """Filter `fields` to those that actually exist on the model."""
    return [f for f in fields if f in model._fields]


def _list_in_stock(product, pool_qty=None):
    """Live stock signal for a grid card (GOL-2517).

    ``True`` when any variant has sellable on-hand quantity. Pool-aware — reads
    ``variant.grove_shared_pool_qty("qty_available")`` (the same source the PDP
    variant display uses, GOL-2237) so a Bareroot placeholder with zero own
    stock but stocked potted siblings is not falsely shown sold out. Caller
    guards on the ``stock`` module being installed; invoke on a
    ``with_company()`` record so ``qty_available`` reads the right company.

    ``pool_qty`` (a page-level ``grove_shared_pool_qty_map("qty_available")``
    result) lets the list resolve every card off one batched map instead of a
    per-variant sibling rescan — the quadratic the detail path already removed
    (GOL-3933). Omit it and the card resolves on its own, to the same value.
    """
    variants = product.product_variant_ids
    if pool_qty is not None:
        return any(pool_qty.get(v.id, 0) > 0 for v in variants)
    return any(v.grove_shared_pool_qty("qty_available") > 0 for v in variants)


def _json_response(data, status=200, headers=None):
    """Return a plain JSON HTTP response (not Odoo JSON-RPC).

    ``headers`` (a dict) is merged onto the response — used by the planner
    catalog feed to set ``Cache-Control: public, max-age=300`` (GOL-3379).
    """
    body = json.dumps(data, default=str)
    return Response(
        body,
        status=status,
        content_type="application/json",
        headers=headers,
    )


def _operator_denied():
    """Answer 403 unless the logged-in caller may run order actions, else None.

    ``auth="bearer"`` accepts any valid login, and the order routes then work under
    ``sudo()``, where the check inside the model always passes. So each route calls
    this first, on the caller's own rights. Runs before any lookup, so a refused
    caller can't learn which orders exist."""
    try:
        request.env["sale.order"]._grove_require_order_operator()
    except AccessError:
        _logger.warning("Order route refused for user id %s on %s", request.env.uid, request.httprequest.path)
        return _json_response({"error": "Not allowed to change this order."}, status=403)
    return None


def _wants_html(httprequest):
    """True when the caller is a browser that prefers HTML over JSON.

    A mail client doing an RFC 8058 one-click POST (or any programmatic caller)
    sends no ``Accept`` header or ``*/*`` and keeps getting JSON; a human who
    clicks a newsletter link opens it in a browser, whose ``Accept`` lists
    ``text/html``, and is served a rendered page instead (GOL-3808).
    """
    return "text/html" in (httprequest.headers.get("Accept") or "")


def _html_response(markup_body, status=200):
    """Return a minimal HTML page response (``markup_body`` is trusted markup)."""
    return Response(markup_body, status=status, content_type="text/html; charset=utf-8")


# Each tenant sandbox (nursery/ggg/goldberry) signs its Stripe webhook events
# with a DIFFERENT endpoint secret, yet all tenants POST to the single
# /grove/api/v1/stripe/webhook URL. So verification must try EVERY configured
# tenant secret and accept on any match (mirrors Stripe's own guidance for one
# endpoint serving multiple signing secrets). Names are lowercase to match the
# odoo process-env convention already used for stripe_test_* (see the QA
# compose `environment:` block); Terra wires these per-tenant vars in T2
# (GOL-1016). `stripe_test_webhook_secret` stays for backward-compat with the
# legacy single-tenant env.
STRIPE_WEBHOOK_SECRET_ENV_VARS = (
    "stripe_webhook_secret_nursery",
    "stripe_webhook_secret_ggg",
    "stripe_webhook_secret_goldberry",
    "stripe_test_webhook_secret",
)


def _configured_webhook_secrets():
    """Return the non-empty webhook signing secrets from the environment, in a
    stable order and de-duplicated (a value shared across env vars is tried
    once)."""
    secrets = []
    for name in STRIPE_WEBHOOK_SECRET_ENV_VARS:
        value = os.environ.get(name, "")
        if value and value not in secrets:
            secrets.append(value)
    return secrets


def _verify_stripe_webhook(raw, sig, secrets):
    """Verify a Stripe-Signature header against ANY of the given tenant secrets.

    Returns (True, None) on the first secret that validates, else
    (False, last_error). Every secret is tried WITHOUT an early exit on match:
    the per-secret HMAC is cheap and running them all keeps the response time
    from leaking (via how many secrets were tried) which tenant signed the
    event.
    """
    verified = False
    last_error = None
    for secret in secrets:
        try:
            stripe_gateway.verify_webhook_signature(raw, sig, secret)
            verified = True
        except stripe_gateway.StripeError as exc:
            last_error = exc
    # Honour the documented contract: (True, None) on success. Every secret is
    # still tried (constant-time), but a match must not surface the mismatch
    # error from a later, non-owning tenant's secret (GOL-2014).
    return verified, (None if verified else last_error)


# Each tenant (nursery/ggg/goldberry) is a separate LLC with its OWN Stripe
# account + secret key, so a checkout session and a refund must be created with
# the key belonging to the tenant that owns the order. The webhook-VERIFY path
# above cannot know which tenant signed an event, so it tries every secret;
# here the tenant IS known (from the website/company), so we select exactly one
# key — creating a session with the wrong key would route that LLC's revenue
# into another LLC's account, and a refund whose payment_intent lives in a
# different account fails outright. Names are lowercase to match the odoo
# process-env convention already used for stripe_*_secret (Terra wires the
# per-tenant vars, GOL-973). The single fallback key routes every tenant to one
# account — a single merchant-of-record — with zero code change, so the
# per-tenant-vs-single-account choice stays a config decision.
STRIPE_SECRET_KEY_ENV_PREFIX = "stripe_secret_key_"
# Single merchant-of-record fallback key. Prefer the non-"test" name; the old
# ``stripe_test_secret_key`` name is still read as a fallback while prod serves
# a worktree that predates this rename (dual-read, GOL-1892 item d). The var
# holds a LIVE key in prod, so the old "test" name was a sandbox trap.
STRIPE_SECRET_KEY_FALLBACK_ENV = "stripe_secret_key"
STRIPE_SECRET_KEY_LEGACY_ENV = "stripe_test_secret_key"  # deprecated alias
# When set to a known tenant slug, the single fallback key belongs to THAT LLC
# only; every other known tenant fails closed even in pure single-merchant mode.
# This protects prod TODAY (before per-tenant vars land) from misrouting a
# goldberry/ggg checkout into the nursery LLC's account (GOL-1892 option 2).
# Inert until Terra wires the var, so pure-legacy/QA behaviour is unchanged.
STRIPE_LEGACY_KEY_TENANT_ENV = "stripe_legacy_key_tenant"

# One-time guard so the deprecation warning below is logged once per process,
# not on every checkout, while prod still serves the legacy env var name.
_LEGACY_SECRET_ENV_WARNED = False


def _fallback_secret_key():
    """The single merchant-of-record fallback key.

    Reads the non-"test" ``stripe_secret_key`` name first, then the deprecated
    ``stripe_test_secret_key`` alias so the rename can land before Terra's env
    change without a flag day (GOL-1892 item d). odoocker#613 arms prod under the
    legacy name today, so the alias MUST stay readable until the odoocker env
    rename ships as its own coordinated PR — never a same-moment flip across two
    repos on the money path. Emitting a one-time warning when the deprecated name
    is what resolves gives ops a signal to complete the rename.
    """
    key = os.environ.get(STRIPE_SECRET_KEY_FALLBACK_ENV, "")
    if key:
        return key
    legacy = os.environ.get(STRIPE_SECRET_KEY_LEGACY_ENV, "")
    if legacy:
        global _LEGACY_SECRET_ENV_WARNED
        if not _LEGACY_SECRET_ENV_WARNED:
            _LEGACY_SECRET_ENV_WARNED = True
            _logger.warning(
                "Stripe secret key resolved from deprecated env var %r; "
                "rename to %r (see GOL-1892; coordinate with the odoocker env rename).",
                STRIPE_SECRET_KEY_LEGACY_ENV,
                STRIPE_SECRET_KEY_FALLBACK_ENV,
            )
    return legacy


def _any_per_tenant_key_configured():
    """True when ANY non-empty ``stripe_secret_key_{slug}`` var is set — i.e.
    per-tenant (one-account-per-LLC) mode is active for this deployment."""
    return any(name.startswith(STRIPE_SECRET_KEY_ENV_PREFIX) and value for name, value in os.environ.items())


def _tenant_secret_key(tenant):
    """Return the Stripe secret key to charge/refund `tenant`'s orders with.

    Fail-closed money-flow guard (GOL-1892): a known tenant is NEVER charged
    with another LLC's key. Resolution order:

    1. The per-tenant ``stripe_secret_key_{tenant}`` key wins — each LLC's money
       lands in its own account.
    2. If per-tenant mode is active (any per-tenant key is set) but THIS tenant
       has no key, return ``""`` so the caller emits its 503 — never borrow the
       fallback key, which would misroute revenue into the wrong LLC's books.
    3. Pure single-merchant mode (no per-tenant keys at all): use the single
       fallback key. If ``stripe_legacy_key_tenant`` pins that key to one LLC,
       only that tenant may use it; every other known tenant fails closed.

    Returns ``""`` when no eligible key is configured so callers keep emitting
    the existing "not configured yet" 503 rather than calling Stripe empty.
    """
    if tenant:
        key = os.environ.get(f"{STRIPE_SECRET_KEY_ENV_PREFIX}{tenant}", "")
        if key:
            return key
    # (2) Per-tenant mode is active but this tenant is unwired → fail closed.
    if _any_per_tenant_key_configured():
        return ""
    # (3) Single-merchant mode. Honour an explicit legacy-key owner if set.
    legacy_owner = os.environ.get(STRIPE_LEGACY_KEY_TENANT_ENV, "").strip().lower()
    if legacy_owner and tenant != legacy_owner:
        return ""
    return _fallback_secret_key()


def _image_url(model, record, size):
    """Return the ``/web/image`` path for ``record``'s image at ``size``, or None.

    Odoo's ``/web/image/...`` route serves its OWN gray placeholder PNG at HTTP
    200 for records with no image, so the storefront can't tell an imageless
    product apart from a real one (a valid 200 image, so the frontend's onError
    never fires). Gating on the image field's truthiness lets us emit null and
    hand imageless products to the frontend's branded botanical placeholder.

    ``size`` (e.g. ``"image_128"``) doubles as the presence gate: every image
    size derives from ``image_1920``, and the served field is already loaded, so
    checking it avoids reading extra image bytes.
    """
    return f"/web/image/{model}/{record.id}/{size}" if record[size] else None


def _image_unique_map(model, records):
    """``{record_id: image_unique}`` for a recordset, in one attachment search.

    ``image_unique`` is a per-photo cache key the storefront appends to every
    ``/web/image`` URL (``?unique=…``) so a replaced photo gets a fresh URL
    instead of serving stale bytes for the 31-day image cache (GOL-3950). It is
    also the token the pre-encoder (GOL-3926 part C) names each encoded file by.

    The value is the checksum of the record's stored image ir.attachment — the
    same bytes ``/web/image`` serves and the key Odoo's own route caches on —
    falling back to the record's ``write_date`` when a stored image has no
    checksum. The stored field is ``image_1920`` for ``image.mixin`` records
    (product.template, product.image) but ``image_variant_1920`` for a
    ``product.product`` variant's own photo. A variant with no own photo serves
    the *template's* image, so we key those on the template's ``image_1920``
    attachment: a bare variant ``write_date`` never moves when the shared photo
    is replaced.

    Only records that actually carry an image get a key, so the key set matches
    the one ``_image_url`` emits a URL for (an imageless record → no URL, no
    unique). Image fields are always attachment-backed, so the attachment's
    existence is the presence signal — no image bytes are read. One search across
    the whole recordset keeps the list and planner feeds from an N+1.
    """
    if not records:
        return {}
    attachments = records.env["ir.attachment"].sudo()

    def _checksums(res_model, res_field, res_ids):
        if not res_ids:
            return {}
        return {
            att.res_id: att.checksum
            for att in attachments.search(
                [
                    ("res_model", "=", res_model),
                    ("res_field", "=", res_field),
                    ("res_id", "in", list(res_ids)),
                ]
            )
        }

    # product.product stores its own photo under image_variant_1920; image.mixin
    # records (product.template, product.image) store it under image_1920.
    own_field = "image_variant_1920" if model == "product.product" else "image_1920"
    own = _checksums(model, own_field, records.ids)
    # Variants falling back to the template image: key on the template's photo.
    tmpl = {}
    if model == "product.product":
        missing = records.filtered(lambda r: r.id not in own)
        tmpl_ids = missing.mapped("product_tmpl_id")
        tmpl = _checksums("product.template", "image_1920", tmpl_ids.ids)

    def _write_date_token(record):
        return fields.Datetime.to_string(record.write_date) if record.write_date else None

    tokens = {}
    for record in records:
        if record.id in own:
            tokens[record.id] = own[record.id] or _write_date_token(record)
        elif model == "product.product" and record.product_tmpl_id.id in tmpl:
            tmpl_rec = record.product_tmpl_id
            tokens[record.id] = tmpl[tmpl_rec.id] or _write_date_token(tmpl_rec)
        # else: no stored image anywhere -> no key (pairs with a null URL).
    return tokens


def _image_unique(model, record):
    """``image_unique`` for a single record, or None when it has no image.

    See :func:`_image_unique_map`. For a hot path over many records, call the map
    once rather than this per row.
    """
    return _image_unique_map(model, record).get(record.id)


# Sentinel for "image_unique not supplied" so a serializer can tell an explicit
# ``None`` (a known imageless record, from a batched map) apart from an omitted
# argument (resolve it on my own). A bare ``None`` default can't make that
# distinction, and recomputing on every imageless row would defeat the batching.
_UNSET = object()


def _serialize_products(products, fields):
    """Read a product recordset into plain dicts safe for JSON, in ONE batched read.

    ``read()`` only fetches for the records it is called on, so calling it per
    card skips the page's prefetch and costs a query (plus, for an image field,
    a filestore read) per product. The list endpoint reads the whole page here.
    """
    records = products.read(fields)
    for record in records:
        # Replace many2one tuples with {id, name} objects
        for key, value in record.items():
            if isinstance(value, (list, tuple)) and len(value) == 2 and isinstance(value[0], int):
                record[key] = {"id": value[0], "name": value[1]}
            # bytes (image) -> skip in JSON, use dedicated image URL instead
            if isinstance(value, bytes):
                record[key] = None
    return records


def _serialize_product(product, fields):
    """Read a single product into a plain dict safe for JSON."""
    records = _serialize_products(product, fields)
    return records[0] if records else None


def _normalize_seo(data):
    """Coerce the SEO text fields to "" when Odoo read them as ``False``.

    Odoo returns ``False`` for an empty char/text field, which ``_serialize_product``
    passes through verbatim and JSON renders as ``false``. The storefront keys SEO
    off a ``value ?? defaultTemplate`` fallback (GOL-2878); ``false`` is not nullish,
    so it would slip past ``??`` and render the literal string "false" in a <title>.
    Normalising to "" here keeps the field a plain string the frontend can treat as
    empty. Mutates ``data`` in place (the fields are already in the read set).
    """
    for key in SEO_TEXT_FIELDS:
        if key in data:
            data[key] = data[key] or ""
    return data


def _serialize_facts(product):
    """Growing-facts block for the detail endpoint.

    Catalog spec 2026-07-13 (first 8) plus the listing-content-gate facts
    (GOL-2382): chars normalise to "" when blank, selections to None so the
    storefront can distinguish "not applicable" from an unset selection.
    """
    return {
        "botanical_name": product.grove_botanical_name or "",
        "zone_min": product.grove_zone_min or None,
        "zone_max": product.grove_zone_max or None,
        "layer": product.grove_layer or "",
        "sun": product.grove_sun or "",
        "mature_size": product.grove_mature_size or "",
        "spacing": product.grove_spacing or "",
        "soil": product.grove_soil or "",
        # Listing-content-gate facts (GOL-2382).
        "growth_rate": product.grove_growth_rate or None,
        "bloom_season": product.grove_bloom_season or "",
        "harvest_season": product.grove_harvest_season or "",
        "watering": product.grove_watering or None,
        "wildlife": product.grove_wildlife or "",
        "mature_spread": product.grove_mature_spread or "",
        "chill_hours": product.grove_chill_hours or "",
        "pollination": product.grove_pollination or "",
        "years_to_fruit": product.grove_years_to_fruit or "",
        # Planner facts (GOL-3378, order-builder §A): the scoreable subset plus
        # the computed ready flag. Same blank conventions — integers to None when
        # 0, chars to "", booleans as booleans, selection to None.
        "years_to_fruit_min": product.grove_years_to_fruit_min or None,
        "pollination_min": product.grove_pollination_min or None,
        "harvest_months": product.grove_harvest_months or "",
        "tolerates_wet": bool(product.grove_tolerates_wet),
        "tolerates_poor_soil": bool(product.grove_tolerates_poor_soil),
        "tolerates_shade": bool(product.grove_tolerates_shade),
        "wildlife_value": product.grove_wildlife_value or None,
        "planner_priority": product.grove_planner_priority or None,
        "planner_ready": bool(product.grove_planner_ready),
    }


# Public category that holds the storefront bundle packages. The spec calls it
# "public category 6"; 6 is its prod id, which we must not hardcode (QA/test ids
# differ), so the feed resolves it by this stable name (GOL-3379 §B).
FOOD_FOREST_PACKAGES_CATEGORY = "Food Forest Packages"

# Cache the planner catalog at the edge/BFF for 5 minutes (GOL-3379 §B). The
# storefront fetches it once per quiz run through a server-side BFF route, so a
# short public TTL is safe and keeps the quiz snappy without hammering Odoo.
PLANNER_CATALOG_CACHE_CONTROL = "public, max-age=300"


def _harvest_months_list(value):
    """Parse ``grove_harvest_months`` ("9,10,11") into ``[9, 10, 11]``.

    Returns ``[]`` for a blank or unparseable value — the planner reads an empty
    list as "no harvest-month data", never a ``False``. Non-numeric tokens are
    dropped so a hand-typed stray can't 500 the feed.
    """
    if not value:
        return []
    months = []
    for token in str(value).split(","):
        token = token.strip()
        if token.isdigit():
            months.append(int(token))
    return months


def _planner_substitute_tmpl_id(genus, substitute_by_genus):
    """Template id the substitution engine would swap in for ``genus``, or None.

    Resolves the genus -> substitute (Castanea -> Carya ovata / Shagbark Hickory)
    via ``bundle_substitution``, then maps the substitute's genus to a concrete
    template in this storefront via ``substitute_by_genus`` (built from the
    published, sale_ok catalog). ``None`` when the genus has no substitute or the
    substitute isn't carried here.
    """
    if not genus:
        return None
    sub = bundle_substitution.substitute_for(genus)
    if sub is None:
        return None
    return substitute_by_genus.get(compliance_genus_for(sub.botanical))


def _planner_tier(product):
    """The shipping tier a planner line advertises and carts for this template (GOL-3800).

    #1243's one-button cart adds every planting line with the zone's first open
    pre-order wave, and ``_validate_ship_wave`` only lets a wave carry
    bareroot-tier lines (a potted-tier line is refused outside ``LEAFED_WINDOW``
    and never mixes with a bareroot line). Josh 2026-11-12: a plant that HAS an
    active bareroot variant is sold bareroot in the planner, even when the
    template default is the deliberate "untagged -> potted" undercharge fail-safe.
    So the planner tier is ``"bareroot"`` whenever a bareroot variant exists, else
    the template's own tier. The template field and the fail-safe are untouched —
    this only changes what the feed advertises and which variant it carts, so the
    one-button cart passes the gate. ``product_variant_ids`` is already the active
    variants, so a bareroot variant found here is the "active bareroot variant"
    Josh's ruling keys on.
    """
    if any(v.grove_effective_shipping_tier == "bareroot" for v in product.product_variant_ids):
        return "bareroot"
    return product.grove_shipping_tier or None


def _planner_potted_only_dropped(product, today):
    """True when a potted-only plant must drop out of the planner feed (GOL-3800).

    A plant with no bareroot variant is potted-tier, and ``_validate_ship_wave``
    refuses a potted line outside ``LEAFED_WINDOW`` — the planner one-button cart
    always rides a wave, so #1243's cart would fail for it. Josh 2026-11-12 chose
    the narrowest gom-side fix: keep potted-only plants out of the one-button cart
    by dropping them from the feed while ``today`` is outside the leafed window
    (they cannot ride a wave then anyway). Inside the window they stay; packaging
    a potted/spawn line into the one-button planting is the Train #6 question
    (GOL-3800 spawn tier, manifest GOL-3926). ``today`` mirrors the checkout gate's
    ``_date.today()`` so the feed and the gate agree on the window boundary.
    """
    if _planner_tier(product) == "bareroot":
        return False
    start, end = LEAFED_WINDOW
    return not (start <= (today.month, today.day) <= end)


def _planner_line_variant(product, planner_tier, has_stock_field):
    """The ``product.product`` a planner line should add for this template.

    Cart lines and the checkout session key on ``product.product`` (``variant_id``),
    not on the template, so the feed resolves the variant here — otherwise the
    storefront BFF spends one ``/products/<id>`` detail call per plant just to find
    it (GOL-3524). Prefer a variant whose effective shipping tier matches the
    plant's ``planner_tier`` (the advertised format — the Bareroot variant of a
    plant sold bareroot in the planner, not its pickup-only Potted sibling), and
    among those a variant with sellable stock so the planner never adds a sold-out
    line. Fall back to the template's default variant (``product_variant_id``) when
    nothing matches. Stock is only consulted when ``stock`` is installed
    (``has_stock_field``), mirroring the ``_list_in_stock`` guard.
    """
    candidates = product.product_variant_ids.filtered(lambda v: v.grove_effective_shipping_tier == planner_tier)
    if not candidates:
        return product.product_variant_id
    if has_stock_field:
        in_stock = candidates.filtered(lambda v: v.grove_shared_pool_qty("qty_available") > 0)
        if in_stock:
            return in_stock[0]
    return candidates[0]


def _planner_is_nitrogen_fixer(product):
    """True when the plant is a nitrogen fixer (GOL-3574 §B).

    Reads the explicit ``grove_nitrogen_fixer`` boolean, which GOL-3574 resolves
    the old open item with: the field is a computed default seeded from the same
    Wildlife/Soil text match (so untouched rows read identically) but stays
    editable, so a consultant correction wins.
    """
    return bool(product.grove_nitrogen_fixer)


def _serialize_planner_plant(product, substitute_by_genus, has_stock_field, image_unique=None):
    """One plant row for the planner catalog feed (GOL-3379 §B).

    Blank conventions mirror ``_serialize_facts``: integers to ``None`` at 0,
    selections to ``None`` when unset, booleans as booleans, ``harvest_months`` a
    list (never a ``False``). ``blocked_states`` is the carve-out lookup on the
    parsed genus, emptied by ``grove_compliance_exempt`` (the admin escape hatch),
    and the regulated-state set for an empty/unparseable botanical name — the same
    fail-safe the checkout gate applies.
    """
    botanical = product.grove_botanical_name or ""
    genus = compliance_genus_for(botanical)
    blocked_states = [] if product.grove_compliance_exempt else compliance_blocked_states_for(botanical)
    planner_tier = _planner_tier(product)
    line_variant = _planner_line_variant(product, planner_tier, has_stock_field)
    variant_price = line_variant.lst_price if line_variant else None
    return {
        "id": product.id,
        "slug": product.grove_slug or "",
        "name": product.name or "",
        "botanical_name": botanical,
        "genus": genus,
        # ``price`` is the cart-relevant price: the storefront planner engine
        # sums ``plant.price`` for the subtotal and the cart line keys on it
        # (@grove/planner plan.ts / bundle.ts), and the BFF's detail-fetch path
        # already overwrites it with the variant price. Carrying the resolved
        # variant lets the BFF skip that fetch, so the feed must set ``price`` to
        # the variant's ``lst_price`` here (GOL-3524) — otherwise every now-
        # unenriched row would quote the template list price. ``variant_price``
        # is the same value under the spec's explicit name.
        "price": variant_price if variant_price is not None else product.list_price,
        "variant_id": line_variant.id if line_variant else None,
        "variant_price": variant_price,
        # The tier the planner lane advertises (GOL-3800): "bareroot" when the
        # plant has a bareroot variant, so the storefront's pickPlannerVariant
        # fallback and display agree with the Bareroot ``variant_id`` carted above.
        "tier": planner_tier,
        "pickup_only": bool(product.grove_pickup_only),
        "in_stock": _list_in_stock(product) if has_stock_field else True,
        "preorder_cap_reached": bool(product.grove_preorder_cap_reached),
        "layer": product.grove_layer or None,
        "zone_min": product.grove_zone_min or None,
        "zone_max": product.grove_zone_max or None,
        "years_to_fruit_min": product.grove_years_to_fruit_min or None,
        "pollination_min": product.grove_pollination_min or None,
        "harvest_months": _harvest_months_list(product.grove_harvest_months),
        "tolerates": {
            "wet": bool(product.grove_tolerates_wet),
            "poor_soil": bool(product.grove_tolerates_poor_soil),
            "shade": bool(product.grove_tolerates_shade),
        },
        "wildlife_value": product.grove_wildlife_value or None,
        "priority": product.grove_planner_priority or None,
        # Syntropic framing (GOL-3548 §A.3): role, succession and stratum words,
        # the living-mulch and substrate markers, the review flag, and the
        # (text-matched) nitrogen fixer bit. Blank conventions as above:
        # selections to None when unset, booleans as booleans, substrate a
        # string or null.
        "role": product.grove_planner_role or None,
        "succession": product.grove_succession or None,
        "stratum": product.grove_planner_stratum or None,
        "living_mulch": bool(product.grove_living_mulch),
        "substrate": product.grove_substrate or None,
        "flagged": bool(product.grove_planner_flagged),
        "nitrogen_fixer": _planner_is_nitrogen_fixer(product),
        "blocked_states": blocked_states,
        "substitute_id": _planner_substitute_tmpl_id(genus, substitute_by_genus),
        "image": _image_url("product.template", product, "image_512"),
        # Cache-busting token for the image above (GOL-3950); the feed resolves it
        # once for the whole page (see planner_catalog) to avoid an N+1.
        "image_unique": image_unique,
    }


def _serialize_consult_facts(product):
    """The consultant-depth facts added to a plant row for ``scope=consult`` (GOL-3574 §B).

    Merged onto the base planner row by the feed. Blank conventions mirror
    ``_serialize_planner_plant``: selections to ``None`` when unset, floats/ints
    to ``None`` at 0, booleans as booleans. ``nitrogen_fixer`` is deliberately
    NOT repeated here — the base row already carries it from the same field.
    """
    return {
        "syntropic_stratum": product.grove_syntropic_stratum or None,
        "succession_stage": product.grove_succession_stage or None,
        "mature_height_m": product.grove_mature_height_m or None,
        "canopy_closure_years": product.grove_canopy_closure_years or None,
        "coppice_tolerant": bool(product.grove_coppice_tolerant),
        "pruning_response": product.grove_pruning_response or None,
        "root_type": product.grove_root_type or None,
        "allelopathy": product.grove_allelopathy or None,
        "log_suitability": product.grove_log_suitability or None,
        "consult_ready": bool(product.grove_consult_ready),
    }


def _planner_rules_for_scope(env, scope):
    """``{key: value}`` planner scoring weights for ``scope`` (planner beta B, GOL-3549).

    Guarded: the ``grove.planner.rule`` table ships in planner beta B. Until it
    lands this returns ``{}`` and the storefront engine falls back to its own
    constants, so the consult feed is serveable and green on its own (GOL-3574 is
    blocked only by planner beta A). When beta B merges, the seeded rows populate
    the object with no feed change.
    """
    if "grove.planner.rule" not in env:
        return {}
    return env["grove.planner.rule"].sudo().rules_for_scope(scope)


def _bundle_component_ids(env, variant, phantom_boms=None, exploded=None):
    """Component template ids of a phantom-BoM bundle, repeated per unit qty.

    e.g. a Mountain Mama kit of 2× template 93, 2× 91, 1× 133 -> ``[93, 93, 91,
    91, 133]`` (the shape the storefront's bundle-match reads as a multiset).
    Empty when there is no BoM (a consult-built package, GOL-2589 seeds the real
    ones) or ``mrp`` is absent. Best-effort: a BoM explode hiccup logs and yields
    ``[]`` rather than breaking the read-only feed.

    ``phantom_boms`` is an already-resolved ``{variant: bom}`` map (one batched
    ``_bom_find`` over every bundle variant, GOL-3932) covering ``variant``; omit
    it and this variant is searched on its own.

    ``exploded`` is this variant's already-computed ``bom.explode`` component
    lines (``promotions.explode_bundle_boms``). Pass it to share one explode with
    the tree-count pass instead of exploding the BoM a second time per bundle
    (GOL-4063); an empty list is an exploded bundle with no components, not a
    missing one. Omit it and the BoM is resolved and exploded here.
    """
    if exploded is None:
        if "mrp.bom" not in env.registry:
            return []
        if phantom_boms is None:
            bom = env["mrp.bom"].sudo()._bom_find(variant, bom_type="phantom").get(variant)
        else:
            bom = phantom_boms.get(variant)
        if not bom:
            return []
        try:
            _boms, exploded = bom.explode(variant, 1)
        except Exception:  # noqa: BLE001 — a bundle BoM gap must not break the feed
            _logger.warning("GOL-3379: could not explode bundle BoM for variant %s", variant.id, exc_info=True)
            return []
    component_ids = []
    for bom_line, line_data in exploded:
        qty = int(line_data.get("qty") or bom_line.product_qty or 0)
        if qty > 0:
            component_ids.extend([bom_line.product_id.product_tmpl_id.id] * qty)
    return component_ids


def _serialize_planner_bundle(env, template, tree_counts=None, phantom_boms=None, explosions=None):
    """One bundle row for the planner catalog feed (GOL-3379 §B).

    ``tree_count`` is the existing promo-engine count (``variant_tree_count``),
    emitted on every bundle so the shape is uniform; for a consult-built package
    with no BoM the engine's count is the only size signal the planner gets.

    ``tree_counts`` (a ``promotions.variant_tree_counts`` result) and
    ``phantom_boms`` (a ``{variant: bom}`` map) let the feed resolve every
    bundle's BoM once up front and serve the count and components from memory
    instead of a phantom-BoM search per bundle (GOL-3932, mirroring gom#412's
    product-detail fix). ``explosions`` (a ``promotions.explode_bundle_boms``
    result) goes one further: the component ids read this bundle's already-exploded
    lines rather than re-exploding its BoM, so the row costs no explode of its own
    (GOL-4063). Omit them and each bundle resolves and explodes itself.
    """
    variant = template.product_variant_id
    variant_price = variant.lst_price if variant else None
    exploded = explosions.get(variant) if explosions is not None else None
    return {
        "id": template.id,
        "slug": template.grove_slug or "",
        "name": template.name or "",
        # See _serialize_planner_plant: ``price`` carries the cart variant's price
        # so the storefront needs no detail fetch and no change (GOL-3524).
        "price": variant_price if variant_price is not None else template.list_price,
        "variant_id": variant.id if variant else None,
        "variant_price": variant_price,
        "component_ids": _bundle_component_ids(env, variant, phantom_boms, exploded),
        "consult_built": bool(template.grove_consult_built),
        "tree_count": (tree_counts[variant.id] if tree_counts is not None else promotions.variant_tree_count(variant)),
    }


def _phantom_kit_boms(variants):
    """Map each variant to its phantom (kit) BoM, or ``{}`` when mrp is absent.

    Single source of truth for "this line ships everywhere via per-state
    component substitution" (GOL-2237): the checkout block-gate skip and the
    storefront ``ships_all_green_states`` flag (GOL-2988) both resolve bundles
    through this one ``bom_type="phantom"`` lookup, so the advertise side (the
    PDP carve-out notice) and the fulfil side (the checkout gate) cannot drift.
    ``mrp.bom._bom_find`` is batched — pass the whole variant recordset to keep
    it one query, not an N+1.
    """
    env = variants.env
    if "mrp.bom" not in env.registry:
        return {}
    return env["mrp.bom"]._bom_find(variants, bom_type="phantom")


def _ships_all_green_states(product, phantom_boms=None):
    """True when this template sells as a substitution bundle (phantom kit BoM).

    A bundle (e.g. Remembrance Grove) ships to every green-list state because
    its components are swapped per destination at checkout (GOL-2237), so the
    carve-out gate skips the per-taxon block for it. The storefront reads this
    to suppress the PDP carve-out notice for such a product — otherwise the PDP
    would warn "not cleared for <state>" on an order we can actually fulfil
    (GOL-2988). Derived from the same phantom-BoM lookup the gate performs, so
    the notice and the gate can never disagree. True if ANY variant resolves to
    a phantom BoM (a template-level kit applies to every variant).

    ``phantom_boms`` is an already-resolved ``{variant: bom}`` map covering at
    least this template's variants — the list endpoint warms one for the whole
    page so the grid costs a single ``_bom_find`` search instead of one per card
    (review on PR #310). ``_bom_find`` is a live search, so unlike the loop's
    other per-card reads it is never satisfied by ORM prefetch. Omit it and the
    lookup runs for this template alone, which is what the detail path wants.
    """
    variants = product.product_variant_ids
    boms = phantom_boms if phantom_boms is not None else _phantom_kit_boms(variants)
    return any(boms.get(variant) for variant in variants)


def _fulfillment_flags(product, phantom_boms=None):
    """Storefront fulfillment/compliance flags for a template (GOL-2587).

    ``pickup_only`` lets the storefront reuse the existing potted pickup-only UI
    for a product forced to farm pickup regardless of shipping tier;
    ``compliance_exempt`` lets it hide the per-state plant-health notice for a
    product Josh has cleared by hand. ``consult_built`` lets the PDP/checkout
    show the "mix is constrained for this destination" carve-out notice for a
    consult-built SKU (134/135), keyed on the flag rather than on the empty
    botanical, and read against ``compliance.carve_outs`` already in the rate
    feed (GOL-3019 §4; Iris wires the render on PR #970's estimator branch, copy
    signed by CMO-Sora). ``ships_all_green_states`` is the inverse escape: it
    drops the per-state carve-out warning entirely for a substitution bundle
    that really does ship everywhere (GOL-2988). All four ride both list +
    detail (Iris wires the render — GOL twin).
    """
    return {
        "pickup_only": bool(product.grove_pickup_only),
        "compliance_exempt": bool(product.grove_compliance_exempt),
        "consult_built": bool(product.grove_consult_built),
        "ships_all_green_states": _ships_all_green_states(product, phantom_boms),
        # Printify merch (spec 2026-10-13-printify-merch-design.md §4): the route
        # drives the storefront branch; lead_time renders "ships in ..." on
        # Printify products and is None for every in-house product.
        "fulfillment_route": product.grove_fulfillment_route or "in_house",
        "lead_time": product.printify_lead_time if product.grove_fulfillment_route == "printify" else None,
    }


def _serialize_bundle_components(product):
    """Declared bundle components for the PDP's 2b-ia mirror (GOL-4351).

    One ``{name, botanical_name}`` row per ``grove_bundle_component_ids`` record,
    in the SAME order as ``_declared_bundle_components`` — the checkout gate's
    source of truth (GOL-2952 item 1) — so the storefront PDP can mirror the
    refuse/swap decision step ``2b-ia`` makes from these components and never
    disagree with checkout (GOL-4349). ``botanical_name`` is the component's own
    ``grove_botanical_name`` (already clean/single-sourced, GOL-2961), empty
    string when unset. Non-bundle templates serialize ``[]``, which the frontend
    treats as "behave as today". Reads only prefetched fields, so the list path
    can warm the whole page once (see ``product_list``) and this stays a cache
    hit rather than an N+1.
    """
    return [
        {"name": comp.name, "botanical_name": comp.grove_botanical_name or ""}
        for comp in product.grove_bundle_component_ids
    ]


def _category_slug(category):
    """URL slug the API emits/matches for a public category (GOL-2744).

    Prefers the authored ``grove_slug`` and falls back to ``slugify(name)`` so a
    rename no longer silently changes a category's URL. Single source of truth
    is the model helper; this thin wrapper keeps the call sites readable.
    """
    return category.grove_effective_slug()


def _category_department(category):
    """Walk a category's ancestry to the department root it lives under.

    Returns the ``product.public.category`` record whose ``grove_node_kind`` is
    ``department`` (a category is at most under one department), or an empty
    recordset when the category hangs off no department (e.g. the Guilds
    collection, or legacy categories the migration hasn't reparented).
    """
    node = category
    seen = set()
    while node:
        if node.id in seen:  # guard against a cyclic parent_id
            break
        seen.add(node.id)
        if node.grove_node_kind == "department":
            return node
        node = node.parent_id
    return category.browse()


def _product_department(product):
    """`{slug, name}` for the department a product belongs to, else ``None``.

    Derived from the product's public-category ancestry. A product mapped into
    more than one department (rare) resolves to the first one found in
    ``public_categ_ids`` order, which is stable.
    """
    for category in product.public_categ_ids:
        dept = _category_department(category)
        if dept:
            return {"slug": _category_slug(dept), "name": dept.name}
    return None


def _dept_category_ids(env, dept_slug):
    """Public-category ids under a department slug, for the ``dept=`` filter.

    Resolves the department root by ``grove_slug`` (falling back to
    ``slugify(name)``) and returns the ids of the department itself plus every
    descendant category, so ``public_categ_ids in [...]`` selects the whole
    department. An unknown slug returns ``[]`` -> the caller must treat that as
    "match nothing" (``[-1]``), never "match everything".
    """
    slug = slugify(dept_slug or "")
    if not slug:
        return []
    Category = env["product.public.category"].sudo()
    departments = Category.search([("grove_node_kind", "=", "department")])
    root = departments.filtered(lambda c: _category_slug(c) == slug)
    if not root:
        return []
    root = root[0]
    # child_id is the direct-children One2many; recurse for the full subtree.
    ids = [root.id]
    frontier = root.child_id
    while frontier:
        ids.extend(frontier.ids)
        frontier = frontier.child_id
    return ids


def _published_category_counts(env, company):
    """Published-product counts keyed by public-category id, for one company.

    One search over published templates; each product contributes to every
    public category it is directly tagged with. The nav builder rolls these up
    to department and collection totals via the category ancestry.
    """
    Template = env["product.template"].sudo().with_company(company)
    products = Template.search(
        [
            ("website_published", "=", True),
            ("company_id", "in", [company.id, False]),
        ]
    )
    counts = {}
    dept_products = {}  # department id -> set(product ids), for de-duped rollup
    coll_products = {}
    for product in products:
        for category in product.public_categ_ids:
            counts[category.id] = counts.get(category.id, 0) + 1
            dept = _category_department(category)
            if dept:
                dept_products.setdefault(dept.id, set()).add(product.id)
            node = category
            seen = set()
            while node:
                if node.id in seen:
                    break
                seen.add(node.id)
                if node.grove_node_kind == "collection":
                    coll_products.setdefault(node.id, set()).add(product.id)
                node = node.parent_id
    dept_counts = {k: len(v) for k, v in dept_products.items()}
    coll_counts = {k: len(v) for k, v in coll_products.items()}
    return counts, dept_counts, coll_counts


def _serialize_department(dept, direct_counts, dept_counts):
    """Serialize one department root (+ its categories) for /catalog/nav."""
    product_count = dept_counts.get(dept.id, 0)
    categories = []
    for child in dept.child_id.sorted(lambda c: (c.sequence, c.id)):
        categories.append(
            {
                "slug": _category_slug(child),
                "name": child.name,
                "count": direct_counts.get(child.id, 0),
            }
        )
    return {
        "slug": _category_slug(dept),
        "name": dept.name,
        "kind": "department",
        "status": dept.grove_dept_status or "live",
        "teaser": dept.grove_teaser or "",
        "facets": dept.grove_facet_list(),
        "coming_list": dept.grove_coming_items(),
        "categories": categories,
        "product_count": product_count,
    }


def _catalog_nav(env, company):
    """Build the storefront department tree for /catalog/nav (GOL-2744).

    Departments render when their status is ``live`` **and** they have >=1
    published product, or when their status is ``coming_soon``; ``hidden``
    departments and live-with-zero-product departments are dropped here so the
    storefront never has to know the rule. The Guilds collection is returned
    alongside as its own node (it can hold products from any department).
    """
    Category = env["product.public.category"].sudo()
    direct_counts, dept_counts, coll_counts = _published_category_counts(env, company)

    departments = []
    for dept in Category.search([("grove_node_kind", "=", "department")]).sorted(lambda c: (c.sequence, c.id)):
        status = dept.grove_dept_status or "live"
        if status == "hidden":
            continue
        if status == "live" and dept_counts.get(dept.id, 0) == 0:
            continue
        departments.append(_serialize_department(dept, direct_counts, dept_counts))

    guilds = None
    collection = Category.search([("grove_node_kind", "=", "collection")], limit=1)
    if collection:
        guilds = {
            "slug": _category_slug(collection),
            "name": collection.name,
            "kind": "collection",
            "teaser": collection.grove_teaser or "",
            "product_count": coll_counts.get(collection.id, 0),
        }

    return {"departments": departments, "guilds": guilds}


def _gate_guide_fields(product, data):
    """Withhold the species-guide body until Wes has approved it.

    ``website_description`` carries the guide body written by the Paperclip
    guide-drafting routine (GATH-121). Agent-authored HTML is a weaker trust
    story than the human prose it replaces, so it must not reach any client
    until Wes ticks ``grove_guide_ready`` on the product form. The frontend
    GuideBlock (GATH-127) also gates on ``grove_guide_ready`` and sanitizes the
    body, but enforcing the gate here means an un-approved draft can never cross
    the API boundary at all — defense in depth, not just a hidden UI element.

    Mutates ``data`` in place (it is already in the read set) and returns it:
    - ``grove_guide_ready`` -> a plain bool the frontend keys its render on.
    - ``website_description`` -> the body when approved, else ``None``. Also
      ``None`` (never ``False`` / ``""``) when approved-but-empty, so the
      frontend renders its "coming soon" placeholder rather than an empty block.
    """
    ready = bool(product.grove_guide_ready)
    data["grove_guide_ready"] = ready
    data["website_description"] = (product.website_description or None) if ready else None
    return data


def _cultivar_count(product):
    """Distinct **cultivar** count for a template — the storefront "varieties".

    A template's ``product_variant_ids`` is the Cartesian product of its axes
    (Cultivar × Format), so a single-cultivar plant with a Potted/Bareroot Format
    axis has two variants but is still *one* variety (GOL-919). Count distinct
    Cultivar attribute values across the active variants instead, and floor at 1
    so a Format-only product (no Cultivar axis, so the set is empty) reads
    "1 variety" rather than "0".
    """
    cultivars = {
        value.name
        for variant in product.product_variant_ids
        for value in variant.product_template_variant_value_ids
        if value.attribute_id.name == "Cultivar"
    }
    return len(cultivars) or 1


def _template_rootstock(product):
    """Template-wide Rootstock value for products where propagation is metadata,
    not a purchasable axis (GOL-1117).

    Most grafted/seedling plants carry a *single* rootstock across every variant
    (e.g. all apple cultivars grafted on M.111). Modelling that as a variant-
    creating attribute would regenerate the whole Cultivar x Format grid — blowing
    away SKUs and stock. Instead it is a ``no_variant`` attribute line: one value,
    no variant explosion. Surface that value uniformly on each variant so the
    storefront renders a Rootstock metadata pill (GOL-1112).

    Only a single-value no_variant line is treated as template-wide; a multi-value
    line is ambiguous per-variant and reads as no axis ("").
    """
    for line in product.attribute_line_ids:
        if line.attribute_id.name == "Rootstock" and line.attribute_id.create_variant == "no_variant":
            names = line.product_template_value_ids.mapped("name")
            return names[0] if len(names) == 1 else ""
    return ""


def _seed_season_payload(product):
    """Top-level ``seed_season`` object for a seed pre-order template (GOL-3257 §5).

    Returns ``None`` for any template whose shipping tier is not ``seed`` so the
    key is simply absent on ordinary products. For a seed template it runs the
    pure :func:`seed_season` resolver as of today (``adding_lb=0`` — the plain
    catalog read, no cart context) and serializes its ``date`` fields to ISO
    ``YYYY-MM-DD`` strings. The storefront gates the "Reserve for $1" CTA on
    ``open`` and shows the (possibly rolled-over) window from these dates.
    """
    if product.grove_shipping_tier != "seed":
        return None
    season = seed_season(product, _date.today())
    return {
        "year": season["year"],
        "ship_start": season["ship_start"].isoformat() if season["ship_start"] else None,
        "ship_end": season["ship_end"].isoformat() if season["ship_end"] else None,
        "order_by": season["order_by"].isoformat() if season["order_by"] else None,
        "rolled_over": season["rolled_over"],
        "reason": season["reason"],
        "open": season["open"],
    }


def _structure_variant(variant, template_rootstock="", pool_qty=None, tree_counts=None, image_unique=_UNSET):
    """Structured variant entry: axes parsed into fields, not display-name strings.

    Reads ``product_template_attribute_value_ids`` (the full per-variant
    combination, single-value axes included) rather than
    ``product_template_variant_value_ids`` (only the axes with 2+ values, which
    Odoo treats as variant-*differentiating*). A single-cultivar plant — the
    common shape, where Format is the only multi-value axis — carries its
    Cultivar as a single-value ``create_variant='always'`` line; that value is
    absent from ``product_template_variant_value_ids``, so reading it there
    surfaced a blank ``cultivar`` for every such product (GOL-2014). The
    attribute-value field still excludes ``no_variant`` axes (e.g. a metadata
    Rootstock line), so the ``_template_rootstock`` fallback below is unaffected.

    ``pool_qty`` (a ``grove_shared_pool_qty_map("qty_available")`` result) and
    ``tree_counts`` (a ``promotions.variant_tree_counts`` result) let the detail
    resolve the whole template in batched reads instead of a sibling scan and a
    BoM search per variant. Omit them and this variant is resolved on its own,
    to the same values.
    """
    axis = {v.attribute_id.name: v.name for v in variant.product_template_attribute_value_ids}
    return {
        "id": variant.id,
        "display_name": variant.display_name,
        "sku": variant.default_code or "",
        "cultivar": axis.get("Cultivar", ""),
        "format": axis.get("Format", ""),
        # Propagation axis (GOL-1117): "grafted" vs "seedling" rootstock. Optional —
        # a real per-variant Rootstock axis wins; otherwise fall back to the
        # template-wide no_variant value (see _template_rootstock). Absent -> "",
        # which the storefront reads as "no rootstock pill / selector" (GOL-1112).
        "rootstock": axis.get("Rootstock", "") or template_rootstock,
        # Printify merch axes (spec 2026-10-13-printify-merch-design.md §4). Empty for plants.
        "color": axis.get("Color", ""),
        "size": axis.get("Size", ""),
        "price": variant.lst_price,
        # Shared-pool availability (GOL-2031 peat & bagged): a Bareroot variant
        # ships the potted stock too (de-potted + bagged at packing), so the
        # PDP must not show "sold out" while its potted sibling sits at 30.
        "qty_available": (
            pool_qty[variant.id] if pool_qty is not None else variant.grove_shared_pool_qty("qty_available")
        ),
        "shipping_tier": variant.grove_effective_shipping_tier,
        # Seed pre-order "Pack size" axis (GOL-3257 §5): the display value sits
        # beside cultivar/format/rootstock ("" when the product has no Pack size
        # axis), and pack_lb is the per-pack weight the cap/settlement math uses.
        # 0.0 on non-seed variants, which the storefront never reads.
        "pack_size": axis.get("Pack size", ""),
        "pack_lb": variant.grove_seed_pack_lb or 0.0,
        "image_url": _image_url("product.product", variant, "image_128"),
        # Cache-busting token for image_url (GOL-3950). Passed in so the detail
        # resolves the whole variant set in one attachment search; computed on its
        # own (keyed on the template photo for a variant with no own image) when
        # omitted. None when the variant has no image.
        "image_unique": _image_unique("product.product", variant) if image_unique is _UNSET else image_unique,
        # Qualifying-tree count for one unit (GOL-2439): 1 for a nursery plant,
        # the bundle's BoM tree count (Remembrance Grove = 5), 0 for supplies,
        # gift cards and services. The storefront sums tree_count × qty across
        # the cart for the volume-tier nudge; a missing field hides the nudge.
        "tree_count": (tree_counts[variant.id] if tree_counts is not None else promotions.variant_tree_count(variant)),
    }


# Deterministic order for the variant list the PDP consumes (GOL-1868).
# product_variant_ids carries no `sequence`, so Odoo's default recordset order is
# a function of per-environment SKU/creation data — this is why prod surfaced
# Potted first while QA surfaced Bareroot first (GOL-1862). Rank shippable /
# preorderable tiers (bareroot) ahead of pickup-only ones (potted); unknown tiers
# sort last but stay deterministic via the id tiebreak, so every consumer
# receives an intentional order. Belt-and-braces only: the frontend must still
# not depend on array order for correctness (GOL-1862 already ensures it doesn't).
_SHIPPING_TIER_RANK = {"bareroot": 0, "potted": 1}


def _variant_sort_key(variant):
    tier = variant.grove_effective_shipping_tier or ""
    return (_SHIPPING_TIER_RANK.get(tier, len(_SHIPPING_TIER_RANK)), variant.id)


def _ordered_variants(product):
    """product_variant_ids in a deterministic, intentional order (GOL-1868)."""
    return product.product_variant_ids.sorted(key=_variant_sort_key)


def _serialize_images(product):
    """Gallery list: template hero first, then eCommerce media images.

    Every entry carries ``image_unique`` (GOL-3950) — the per-photo cache key the
    storefront appends to both ``url`` and ``thumb_url``. The hero is keyed on the
    template photo; each media image on its own (``product.image``) photo, resolved
    in one batched attachment search.
    """
    images = []
    if product.image_1920:
        images.append(
            {
                "id": 0,
                "url": f"/web/image/product.template/{product.id}/image_1024",
                "thumb_url": f"/web/image/product.template/{product.id}/image_256",
                "image_unique": _image_unique("product.template", product),
            }
        )
    media_unique = _image_unique_map("product.image", product.product_template_image_ids)
    for media in product.product_template_image_ids:
        images.append(
            {
                "id": media.id,
                "url": f"/web/image/product.image/{media.id}/image_1024",
                "thumb_url": f"/web/image/product.image/{media.id}/image_256",
                "image_unique": media_unique.get(media.id),
            }
        )
    return images


class GroveHeadlessAPI(http.Controller):
    """Public JSON endpoints for the Grove headless storefronts."""

    # ── Health ───────────────────────────────────────────────────────────

    @http.route(
        "/grove/api/v1/health",
        type="http",
        auth="none",
        methods=["GET"],
        csrf=False,
    )
    def health(self, **_kwargs):
        return _json_response({"status": "ok"})

    # ── Product list ─────────────────────────────────────────────────────

    @http.route(
        "/grove/api/v1/products",
        type="http",
        auth="public",
        website=True,
        methods=["GET"],
        csrf=False,
    )
    def product_list(self, **kwargs):
        website = request.website
        current_company = website.company_id

        # ?cat=<slug> browses by website (public) category — the storefront's
        # plant-type nav. Resolve the slug to public-category ids here (the pure
        # domain builder can't reach the Odoo category table). An unrecognised
        # slug resolves to [] -> the builder returns an empty set, not the whole
        # catalog.
        cat_category_ids = None
        if str(kwargs.get("cat") or "").strip():
            cat_slug = slugify(kwargs.get("cat"))
            categories = request.env["product.public.category"].sudo().search([])
            cat_category_ids = [c.id for c in categories if _category_slug(c) == cat_slug]

        # ?dept=<slug> scopes the grid to one department (its own category +
        # every descendant). An unknown slug resolves to [] so the domain builder
        # matches nothing rather than the whole catalog (GOL-2744).
        dept_category_ids = None
        if str(kwargs.get("dept") or "").strip():
            dept_category_ids = _dept_category_ids(request.env, kwargs.get("dept"))

        domain = build_product_domain(
            kwargs,
            current_company.id,
            cat_category_ids=cat_category_ids,
            dept_category_ids=dept_category_ids,
            tenant=website.grove_tenant_slug(),
        )

        limit = min(int(kwargs.get("limit", 40)), 200)
        offset = int(kwargs.get("offset", 0))

        products = (
            request.env["product.template"]
            .sudo()
            .with_company(current_company)
            .search(domain, limit=limit, offset=offset, order="name asc")
        )
        total = request.env["product.template"].sudo().with_company(current_company).search_count(domain)

        # Warm the batched preorder-cap compute once for the whole page so the
        # per-card read below is a cache hit, not an N+1 (GOL-2171). The frontend
        # renders sold-out identically whether it came from stock or the cap, so
        # the derived flag must ride every card the grid can show.
        products.mapped("grove_preorder_cap_reached")

        # GOL-2517: the grid needs a live stock signal or it can never show a
        # sell-out — until now the list payload carried no availability at all,
        # so `/shop` read "In stock" forever after an item zeroed out while the
        # (force-dynamic) PDP flipped correctly. Only when the `stock` module is
        # installed (mirrors the detail path's OPTIONAL_STOCK_FIELDS guard);
        # otherwise the card falls back to website_published in the normalizer.
        # Warm qty_available across every variant on the page in one batch to
        # keep the per-card read a cache hit rather than an N+1.
        has_stock_field = "qty_available" in request.env["product.product"]._fields
        page_pool_qty = None
        if has_stock_field:
            products.product_variant_ids.mapped("qty_available")
            # GOL-3933: _list_in_stock(product) called grove_shared_pool_qty per
            # variant — the per-variant sibling rescan (plus an attribute read a
            # variant) the detail path already replaced with the batched map. On
            # prod's multi-variant catalog that was the slow tail of the card
            # loop (~326 ms vs ~17 ms local). Resolve the whole page's pool once
            # so the per-card stock check is a dict lookup, not a quadratic scan.
            page_pool_qty = products.product_variant_ids.grove_shared_pool_qty_map("qty_available")

        # Same batching reason as the two warms above, with one wrinkle: the
        # phantom-BoM lookup behind ships_all_green_states (GOL-2988) is a live
        # `search()`, so ORM prefetch can never cover it. Resolve the whole
        # page's variants in one `_bom_find` and slice it per card below.
        page_phantom_boms = _phantom_kit_boms(products.product_variant_ids)

        # GOL-4351: warm the declared bundle components for the whole page so the
        # PDP-mirror field (`bundle_components`) is a cache hit per card, not an
        # N+1. `mapped` over the m2m reads the relation for every card in one
        # query and returns the union of component templates; warming name +
        # grove_botanical_name on that union is one query each. Non-bundles
        # contribute nothing and serialize `[]`.
        page_bundle_components = products.mapped("grove_bundle_component_ids")
        page_bundle_components.mapped("name")
        page_bundle_components.mapped("grove_botanical_name")

        # One read for the whole page, not one per card. bin_size makes
        # image_128 come back as its size ("1.2 Kb") from ir.attachment, never
        # the bytes: the card only needs to know whether an image exists. The
        # per-card read loaded and base64-encoded every thumbnail (~300 KB each,
        # 7.9 MB for the 26-card nursery grid) only to drop it: ~196 ms of the
        # request on prod vs ~9 ms batched (odoo-products-latency-warning,
        # 2026-11-03). The serializer nulls the size like it nulled the bytes,
        # so take presence from the cache that read just filled (no query).
        sized = products.with_context(bin_size=True)
        rows = {row["id"]: row for row in _serialize_products(sized, PRODUCT_LIST_FIELDS)}
        has_image = {p.id: bool(p.image_128) for p in sized}
        # One attachment search for the whole page's cache-busting tokens (GOL-3950),
        # same anti-N+1 reason as the reads above.
        image_unique = _image_unique_map("product.template", products)

        items = []
        for product in products:
            data = rows.get(product.id)
            if data:
                _normalize_seo(data)
                data["image_url"] = (
                    f"/web/image/product.template/{product.id}/image_128" if has_image[product.id] else None
                )
                data["image_unique"] = image_unique.get(product.id)
                data["slug"] = data.pop("grove_slug", "") or ""
                data["preorder_cap_reached"] = bool(product.grove_preorder_cap_reached)
                if has_stock_field:
                    data["in_stock"] = _list_in_stock(product, page_pool_qty)
                data["tags"] = [{"id": t.id, "name": t.name} for t in product.product_tag_ids]
                data["categories"] = [
                    {"id": c.id, "name": c.name, "slug": _category_slug(c)} for c in product.public_categ_ids
                ]
                data["department"] = _product_department(product)
                data["variant_count"] = len(product.product_variant_ids)
                data["cultivar_count"] = _cultivar_count(product)
                # Only a bareroot variant can be pre-ordered, so the card needs to know one
                # exists to say "Pre-order" instead of "Sold out" or "In stock".
                data["has_bareroot"] = any(
                    v.grove_effective_shipping_tier == "bareroot" for v in product.product_variant_ids
                )
                # GOL-2587: fulfillment/compliance flags so the storefront can
                # hide the state notice (exempt) and reuse the potted pickup-only
                # UI (pickup_only). Iris follow-up wires the render.
                data.update(_fulfillment_flags(product, page_phantom_boms))
                # GOL-4351: declared bundle components so the PDP can mirror the
                # checkout 2b-ia refuse/swap gate (GOL-4349). `[]` for non-bundles.
                data["bundle_components"] = _serialize_bundle_components(product)
                data["price_min"] = min(product.product_variant_ids.mapped("lst_price"), default=product.list_price)
                items.append(data)

        return _json_response(
            {
                "count": total,
                "limit": limit,
                "offset": offset,
                "results": items,
            }
        )

    # ── Product detail ───────────────────────────────────────────────────

    @http.route(
        "/grove/api/v1/products/<int:product_id>",
        type="http",
        auth="public",
        website=True,
        methods=["GET"],
        csrf=False,
    )
    def product_detail(self, product_id, **_kwargs):
        website = request.website
        current_company = website.company_id

        product = (
            request.env["product.template"]
            .sudo()
            .with_company(current_company)
            .search(
                [("id", "=", product_id), ("website_published", "=", True)]
                + company_domain(current_company.id, website.grove_tenant_slug()),
                limit=1,
            )
        )

        if not product:
            return _json_response({"error": "Product not found"}, status=404)

        detail_fields = PRODUCT_DETAIL_FIELDS + _available_fields(product, OPTIONAL_STOCK_FIELDS)
        data = _serialize_product(product, detail_fields)
        _normalize_seo(data)
        # Gate the agent-drafted guide body: withhold website_description until
        # grove_guide_ready is set (GATH-130). Must run after the raw read.
        _gate_guide_fields(product, data)
        data["image_url"] = _image_url("product.template", product, "image_1920")
        # Cache-busting token for the hero photo (GOL-3950), paired with image_url
        # and reused inside the image block below.
        data["image_unique"] = _image_unique("product.template", product)
        # Stored-photo resolution (GOL-837) so content owners / audit tooling can
        # see which products serve a below-minimum source and need re-shooting.
        data["image"] = {
            "url": data["image_url"],
            "unique": data["image_unique"],
            "width": product.grove_image_width or None,
            "height": product.grove_image_height or None,
            "low_res": bool(product.grove_image_low_res),
            "min_long_edge": GROVE_MIN_IMAGE_LONG_EDGE,
        }
        template_rootstock = _template_rootstock(product)
        # Resolve the per-variant BoM and shared-pool reads for the whole template
        # up front: per variant they cost two queries and a sibling scan each,
        # which put an 84-variant apple at 206 queries against 42 for two variants.
        variants = _ordered_variants(product)
        phantom_boms = _phantom_kit_boms(product.product_variant_ids)
        pool_qty = variants.grove_shared_pool_qty_map("qty_available")
        tree_counts = promotions.variant_tree_counts(variants, phantom_boms)
        variant_unique = _image_unique_map("product.product", variants)
        data["variants"] = [
            _structure_variant(v, template_rootstock, pool_qty, tree_counts, image_unique=variant_unique.get(v.id))
            for v in variants
        ]
        data["facts"] = _serialize_facts(product)
        # GOL-2587 fulfillment/compliance flags (see product_list).
        data.update(_fulfillment_flags(product, phantom_boms))
        # GOL-4351: declared bundle components so the PDP can mirror the checkout
        # 2b-ia refuse/swap gate (GOL-4349). `[]` for non-bundles.
        data["bundle_components"] = _serialize_bundle_components(product)
        # Storefront marketing description now lives in description_ecommerce
        # (GOL-2382); expose it as description_html (raw HTML — grove-sites
        # sanitizes on render). description_sale stays in the payload above until
        # the app has switched over.
        data["description_html"] = product.description_ecommerce or None
        data["tags"] = [{"id": t.id, "name": t.name} for t in product.product_tag_ids]
        data["categories"] = [{"id": c.id, "name": c.name, "slug": _category_slug(c)} for c in product.public_categ_ids]
        data["department"] = _product_department(product)
        data["images"] = _serialize_images(product)
        # Preorder-cap sold-out state (GOL-2171) — same derived flag as the grid
        # so the PDP buy box renders sold-out identically whether it came from
        # stock or from the cap. The frontend never computes the threshold.
        data["preorder_cap_reached"] = bool(product.grove_preorder_cap_reached)
        # Seed pre-orders (GOL-3257 §5): a seed template carries a top-level
        # shipping_tier + seed_season object (both absent on ordinary products).
        # The two signals move together — every variant of a seed template
        # computes grove_effective_shipping_tier == "seed" — so the storefront's
        # "seed if seed_season present OR any variant tier seed" check never sees
        # them disagree.
        season = _seed_season_payload(product)
        if season is not None:
            data["shipping_tier"] = "seed"
            data["seed_season"] = season

        return _json_response(data)

    # ── Planner catalog feed ─────────────────────────────────────────────

    @http.route(
        "/grove/api/v1/planner/catalog",
        type="http",
        auth="public",
        website=True,
        methods=["GET"],
        csrf=False,
    )
    def planner_catalog(self, scope="retail", **_kwargs):
        """One cached JSON document the order-builder quiz runs over (GOL-3379 §B).

        Public, no auth, same CORS and company scoping as ``/products``. The
        storefront fetches it once per quiz run through a server-side BFF route,
        never from the browser; a 5-minute public cache keeps it snappy. The
        response is read-only and idempotent, so the nightly listing audit can
        call and diff it.

        ``plants`` are the planner-ready, published, for-sale, non-seed templates
        for this storefront's company (``grove_planner_ready`` already excludes
        bundles and consult-built mixes). Out-of-stock plants stay in the feed so
        the planner can offer "notify me". ``bundles`` are the published Food
        Forest Packages. ``states``/``state_zones`` ship the green list and the
        ZIP-unknown USDA bands so the storefront carries no copy of either.

        ``?scope=consult`` (GOL-3574 §B) serves the same plant set with the
        consultant-depth facts merged onto each plant row and a ``rules`` object
        for the consult scope (from the planner rule table, planner beta B). The
        facts are catalog data, not secrets, so the endpoint stays public,
        read-only and company-scoped like the retail feed. Any other value falls
        back to the retail shape.
        """
        scope = "consult" if scope == "consult" else "retail"
        website = request.website
        current_company = website.company_id
        tenant = website.grove_tenant_slug()
        Template = request.env["product.template"].sudo().with_company(current_company)
        company_scope = company_domain(current_company.id, tenant)

        # Published, for-sale, planner-ready plants — seeds are not plants and
        # never appear in a tree-planting quiz (spec §C.2). grove_planner_ready
        # already excludes BoM bundles and consult-built mixes (§A).
        plant_domain = [
            ("sale_ok", "=", True),
            ("website_published", "=", True),
            ("grove_planner_ready", "=", True),
            ("grove_shipping_tier", "!=", "seed"),
        ] + company_scope
        plants = Template.search(plant_domain, order="grove_planner_priority asc, id asc")

        # Drop potted-only plants from the RETAIL feed while the date is outside
        # the leafed window: #1243's one-button cart always rides a wave, which
        # _validate_ship_wave refuses for a potted line out of season, so a
        # potted-only plant can never check out through the planner cart today
        # (GOL-3800, Josh 2026-11-12). Bareroot plants (incl. potted-default
        # templates that have a bareroot variant) stay in and advertise tier
        # "bareroot". The consult feed is an advisory facts feed, not a cart, so
        # it is never wave-gated and always serves the full planner-ready catalog.
        if scope == "retail":
            today = _date.today()
            plants = plants.filtered(lambda p: not _planner_potted_only_dropped(p, today))

        # Warm the batched preorder-cap + stock computes once for the whole page
        # so the per-plant reads below are cache hits, not N+1 (mirrors /products).
        plants.mapped("grove_preorder_cap_reached")
        has_stock_field = "qty_available" in request.env["product.product"]._fields
        if has_stock_field:
            plants.product_variant_ids.mapped("qty_available")

        # genus -> template id for substitute resolution. Built from the whole
        # published, sale_ok catalog (not just planner-ready plants) so a
        # substitute such as Shagbark Hickory resolves even if it isn't itself
        # recommendable. Smallest id wins for determinism.
        substitute_by_genus = {}
        sub_candidates = Template.search(
            [
                ("sale_ok", "=", True),
                ("website_published", "=", True),
                ("grove_botanical_name", "!=", False),
            ]
            + company_scope,
            order="id asc",
        )
        for candidate in sub_candidates:
            genus = compliance_genus_for(candidate.grove_botanical_name)
            if genus and genus not in substitute_by_genus:
                substitute_by_genus[genus] = candidate.id

        plant_unique = _image_unique_map("product.template", plants)
        plant_rows = [
            _serialize_planner_plant(p, substitute_by_genus, has_stock_field, image_unique=plant_unique.get(p.id))
            for p in plants
        ]

        # scope=consult: merge the consultant-depth facts onto each row in order
        # (plant_rows is built from `plants` 1:1) (GOL-3574 §B).
        if scope == "consult":
            for row, plant in zip(plant_rows, plants):
                row.update(_serialize_consult_facts(plant))

        # Bundles: published templates in the Food Forest Packages public
        # category, resolved by name (its prod id is 6; see the constant).
        bundle_rows = []
        ff_category = (
            request.env["product.public.category"]
            .sudo()
            .search([("name", "=", FOOD_FOREST_PACKAGES_CATEGORY)], limit=1)
        )
        if ff_category:
            bundles = Template.search(
                [("website_published", "=", True), ("public_categ_ids", "in", ff_category.ids)] + company_scope,
                order="id asc",
            )
            # Resolve every bundle's phantom BoM, explode it once, and compute its
            # tree count in one batched pass, then build each row from memory —
            # otherwise each bundle runs its own phantom-BoM search twice and
            # explodes its BoM twice (once for the count, once for the component
            # ids). GOL-3932 batched the search; explode_bundle_boms makes the
            # explode flat too (GOL-4063). _serialize_planner_bundle reads the
            # default variant, so batch over `product_variant_id` (the exact
            # variants it serializes).
            bundle_variants = bundles.product_variant_id
            phantom_boms = _phantom_kit_boms(bundle_variants)
            explosions = promotions.explode_bundle_boms(request.env, phantom_boms)
            tree_counts = promotions.variant_tree_counts(bundle_variants, phantom_boms, explosions)
            bundle_rows = [
                _serialize_planner_bundle(request.env, b, tree_counts, phantom_boms, explosions) for b in bundles
            ]

        body = {
            "generated_at": _datetime.now(_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            # Which catalog snapshot this feed is (GOL-3548 §A.3): a monotonic
            # integer bumped by any write to a planner field, so a planner signal
            # can record the catalog it was made against. The `rules` object is
            # planner beta B.
            "catalog_version": Template._grove_planner_catalog_version(),
            "states": sorted(GREEN_STATES),
            "state_zones": {state: STATE_ZONE_BANDS[state] for state in sorted(STATE_ZONE_BANDS)},
            "plants": plant_rows,
            "bundles": bundle_rows,
            # Editable scoring weights for the storefront engine (GOL-3549 §B.1).
            # Only keys that exist as rows ship; the engine falls back to its
            # constants (== the seed) for any missing key, so the first feed
            # after this lands changes nothing.
            "rules": request.env["grove.planner.rule"].sudo().rules_for_scope("retail"),
        }
        # scope=consult serves the consult-scope scoring rules (planner beta B's
        # table; {} until it lands). The retail feed's own `rules` object is
        # owned by planner beta B (GOL-3549) and added there.
        if scope == "consult":
            body["scope"] = "consult"
            body["rules"] = _planner_rules_for_scope(request.env, "consult")
        return _json_response(body, headers={"Cache-Control": PLANNER_CATALOG_CACHE_CONTROL})

    # ── Catalog nav (department tree) ────────────────────────────────────

    @http.route(
        "/grove/api/v1/catalog/nav",
        type="http",
        auth="public",
        website=True,
        methods=["GET"],
        csrf=False,
    )
    def catalog_nav(self, **_kwargs):
        """Storefront department tree: departments (+ categories, status, teaser,
        facets, coming_list, counts) and the Guilds collection (GOL-2744).

        Company-scoped like the product list. Cached and revalidated by the
        existing publish webhook (the storefront's ISR tag), so launching a
        family is a data change, not a deploy.
        """
        website = request.website
        return _json_response(_catalog_nav(request.env, website.company_id))

    # ── ZIP → USDA zone ──────────────────────────────────────────────────

    @http.route(
        "/grove/api/v1/zone",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
    )
    def zone_lookup(self, **kwargs):
        """USDA zone for a ZIP — powers the 'Will this grow for me?' widget."""
        zip_raw = str(kwargs.get("zip", ""))
        body, status = zone_response(zip_raw, usda_zone_for_zip(zip_raw))
        return _json_response(body, status=status)

    # ── Cart ─────────────────────────────────────────────────────────────

    @http.route(
        "/grove/api/v1/cart",
        type="http",
        auth="public",
        website=True,
        methods=["GET"],
        csrf=False,
    )
    def cart_get(self, **_kwargs):
        # request.cart is a lazy proxy injected by website_sale's ir_http override.
        # Resolves to the session's current cart or an empty recordset.
        sale_order = request.cart

        # Cross-company safety: a session cookie originating from another tenant
        # resolves to a sale.order in that tenant's company. Don't render lines
        # from another company's cart — fall through to the empty shape.
        if sale_order and sale_order.company_id != request.website.company_id:
            return _json_response({"lines": [], "amount_total": 0, "currency": None})

        if not sale_order:
            return _json_response({"lines": [], "amount_total": 0, "currency": None})

        # Cache-busting tokens for the whole cart in one attachment search (GOL-3950).
        line_unique = _image_unique_map("product.product", sale_order.order_line.product_id)
        lines = []
        for line in sale_order.order_line:
            lines.append(
                {
                    "id": line.id,
                    "product_id": line.product_id.id,
                    "product_name": line.product_id.display_name,
                    "quantity": line.product_uom_qty,
                    "price_unit": line.price_unit,
                    "price_subtotal": line.price_subtotal,
                    "image_url": _image_url("product.product", line.product_id, "image_128"),
                    "image_unique": line_unique.get(line.product_id.id),
                }
            )

        return _json_response(
            {
                "id": sale_order.id,
                "lines": lines,
                "amount_untaxed": sale_order.amount_untaxed,
                "amount_tax": sale_order.amount_tax,
                "amount_total": sale_order.amount_total,
                "currency": {
                    "id": sale_order.currency_id.id,
                    "name": sale_order.currency_id.name,
                },
            }
        )

    @http.route(
        "/grove/api/v1/cart",
        type="http",
        auth="public",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def cart_update(self, **_kwargs):
        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            return _json_response({"error": "Invalid JSON body"}, status=400)

        # Accept either `variant_id` (product.product) or `product_id` (product.template).
        # The frontend currently sends `product_id` from the detail page, so we resolve
        # template → default variant when no explicit variant is given.
        variant_id = payload.get("variant_id")
        template_id = payload.get("product_id")
        quantity = payload.get("quantity", 1)

        if not (variant_id or template_id):
            return _json_response({"error": "Either variant_id or product_id is required"}, status=400)

        try:
            quantity = float(quantity)
            if variant_id is not None:
                variant_id = int(variant_id)
            if template_id is not None:
                template_id = int(template_id)
        except (ValueError, TypeError):
            return _json_response({"error": "Invalid id or quantity"}, status=400)

        # Guard against negative or zero quantities — _cart_add interprets a
        # negative value as a removal, which would let an unauthenticated POST
        # delete arbitrary lines from someone else's session cart. Updates
        # and removals belong in dedicated endpoints, not the add handler.
        if quantity <= 0:
            return _json_response({"error": "quantity must be a positive number"}, status=400)

        current_company = request.website.company_id
        company_domain = [("company_id", "in", [current_company.id, False])]

        if variant_id is not None:
            variant = (
                request.env["product.product"]
                .sudo()
                .with_company(current_company)
                .search(
                    [("id", "=", variant_id), *company_domain],
                    limit=1,
                )
            )
        else:
            template = (
                request.env["product.template"]
                .sudo()
                .with_company(current_company)
                .search(
                    [
                        ("id", "=", template_id),
                        ("website_published", "=", True),
                        *company_domain,
                    ],
                    limit=1,
                )
            )
            variant = template.product_variant_id  # default variant

        if not variant:
            return _json_response({"error": "Product not found"}, status=404)

        # Cross-company safety mirror of cart_get: a session cookie that
        # leaked in from another tenant resolves to a foreign-company cart
        # that we must NOT mutate. Discard it and start a fresh cart scoped
        # to this website's company so the line goes to the right tenant.
        sale_order = request.cart
        if sale_order and sale_order.company_id != request.website.company_id:
            sale_order = request.website._create_cart()
        elif not sale_order:
            sale_order = request.website._create_cart()
        sale_order._cart_add(product_id=variant.id, quantity=quantity)

        # Carry the storefront planner's mix onto the cart (GOL-3381 spec C.4):
        # a `plan` object is accepted only on a line whose template is
        # consult-built (134/135), and stored on the sale order as
        # grove_planner_plan so the order form shows Wesley the customer's plan.
        plan = payload.get("plan")
        if isinstance(plan, dict) and variant.product_tmpl_id.grove_consult_built:
            sale_order.grove_planner_plan = plan

        return self.cart_get()

    # ── Shipping ─────────────────────────────────────────────────────────

    def _shipping_calendar_override(self):
        """Parsed `grove_headless.shipping_calendar` override, or None.

        The annual shipping calendar (GOL-1172) is admin-editable at runtime
        via this system parameter — a JSON blob deep-merged over the module
        defaults, so nursery ops can restate a zone's ship window once a year
        without a deploy. Malformed JSON is ignored (the feed falls back to
        defaults) rather than 500-ing the storefront.
        """
        return _parse_calendar_override(request.env)

    @http.route(
        "/grove/api/v1/shipping/options",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
    )
    def shipping_options(self, **kwargs):
        zip_code = kwargs.get("zip", "")
        state = kwargs.get("state", "")
        tier = kwargs.get("tier", "potted")
        is_pickup = (kwargs.get("fulfillment") or "").strip().lower() == "pickup"
        try:
            length_class = int(kwargs.get("length", "20"))
        except ValueError:
            length_class = 20
        today = _date.today()
        # Farm pickup resolves the bareroot window from the FARM's zone, not the
        # shopper's (GOL-1669): a warm-zone buyer collecting at the farm is bound
        # by when we can lift here. A missing/unrecognized customer ZIP no longer
        # blanks the pickup window. Ship (or unspecified) keeps the customer ZIP.
        window_zip = _farm_pickup_zip(request.env, request.website.company_id) if is_pickup else zip_code
        result = serialize_ship_options(ship_options(window_zip, tier, today))
        # Box Engine v2: per_tree_rate = cheapest single-unit shipment. Bareroot
        # quotes in the season's packing mode; potted / peat-and-bagged quotes
        # off its own box catalog (GOL-2199 go-live — was pickup-only). Farm
        # pickup pays no shipping, so no rate is quoted there; a potted quote is
        # None until the rate table carries potted rows (fail-safe, the
        # checkout breaker blocks unpriceable potted ship orders the same way).
        mode = packing_mode(today, dormancy_window(request.env))
        result["packing_mode"] = mode
        if is_pickup:
            result["per_tree_rate"] = None
        elif tier == "bareroot":
            result["per_tree_rate"] = single_tree_rate(state, length_class, mode)
        else:
            result["per_tree_rate"] = single_potted_rate(state)
        # GOL-1172: per-USDA-zone fulfillment mode for the three-mode frontend
        # (bareroot-preorder | bareroot-in-window | peat-and-bagged), computed
        # server-side from the same annual calendar the feed serves. Bareroot
        # only — potted is farm pickup, no ship timing.
        if tier == "bareroot":
            calendar = merge_calendar_override(self._shipping_calendar_override())
            # UTC basis (GOL-1309): the fulfillment MODE the shopper is shown
            # here must match the one the checkout gate re-resolves, and the
            # frontend resolves in UTC — see _today_utc. Zone keys off
            # window_zip (farm's ZIP on pickup — GOL-1669), same as the window.
            result["fulfillment"] = resolve_fulfillment(usda_zone_for_zip(window_zip), _today_utc(), calendar)
        else:
            result["fulfillment"] = None
        return _json_response(result)

    @http.route(
        "/grove/api/v1/shipping/rates",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
    )
    def shipping_rates(self, **_kwargs):
        """Live read-only shipping-rate feed for the storefront estimator (GOL-952).

        Serves the in-memory zone rate table (mirroring ``data/shipping_rates.json``)
        plus the authoritative zone->state green list, so the product-page estimator
        prices against exactly what checkout will charge instead of a bundled copy
        that drifts as the daily rate-checker rewrites the table. Public and cheap:
        no Shippo call in the request path, one cheap DB read (the calendar
        override system parameter). The frontend drops the ``zones`` map into
        ``resolveRateTable()`` and reads ``calendar.resolved[String(usdaZone)]``
        for the shopper's mode/ship_timing verbatim (GOL-1386), resolved
        server-side against ``date.today()`` so it never re-derives the backend
        state machine or disagrees on a timezone boundary day.

        The ``compliance`` block additionally carries ``consult_deferral_enabled``
        (GOL-3055): the armed state of the GOL-3019 consult-built deposit
        deferral, derived from ``sale.order._grove_consult_deferral_armed()`` so
        it reflects that method's self-guard (a GOL-3007 revert flips it False).
        The storefront reads it to tell a *deferred* deposit from a *refused* one
        on a consult-built SKU. ``rate_feed`` stays DB-free, so the armed state
        is computed here (where there is an ``env``) and injected.
        """
        armed = request.env["sale.order"].sudo().new()._grove_consult_deferral_armed()
        return _json_response(rate_feed(self._shipping_calendar_override(), _date.today(), armed))

    # ── Orders ───────────────────────────────────────────────────────────

    @http.route(
        "/grove/api/v1/orders",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def order_create(self, **_kwargs):
        """Create a draft sale.order from a posted cart payload.

        Auth: requires a valid API key via `Authorization: Bearer <key>` header.
        The Next.js BFF (see @grove/odoo-client) sends this header on every
        request; the key resolves to the Odoo user it was issued for. We use
        `auth="bearer"` (not `auth="user"`) because in Odoo 19 only the
        `bearer` auth method actually parses the Authorization header for an
        API key — `auth="user"` only honours session cookies. This prevents
        unauthenticated POSTs from the public internet creating sale.order
        and res.partner records (and bypassing the BFF / rate limits) against
        any of the three tenant companies. Cart endpoints stay `auth="public"`
        because they rely on website_sale's session-cookie cart proxy
        (`request.cart`), and `order_get` stays `auth="public"` because its
        gate is the per-order portal access_token.

        Body shape:
            {
              "contact": {"name": "...", "email": "...", "phone": "..."},
              "shipping": {"street": "...", "city": "...", "state": "WV",
                           "zip": "...", "country": "US"},
              "billing":  {...} | null,            # null = same as shipping
              "payment_method": "card",            # informational; real payment in later sprint
              "promo_code": "FLATWOODS",           # optional loyalty/promo code (GOL-2088)
              "items": [{"variant_id": 2, "quantity": 1}, ...]
            }
        """
        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            return _json_response({"error": "Invalid JSON body"}, status=400)

        order, error = _create_draft_order(request.website, request.env, payload)
        if error is not None:
            return error

        # Ensure a portal access token exists — required to fetch order details
        # later via GET without exposing PII through id-enumeration.
        access_token = order._portal_ensure_token()

        return _json_response(
            {
                "id": order.id,
                "name": order.name,
                "state": order.state,
                "access_token": access_token,
                "amount_untaxed": order.amount_untaxed,
                # Pre-payment draft, so tax is always Odoo's estimate here; the
                # labelled fields (GOL-4144) say so and flip to Stripe's on the
                # confirmation GET once settlement/write-back records it.
                "amount_tax": order.amount_tax,
                **_order_tax_display(order),
                "amount_total": order.amount_total,
                "currency": {
                    "id": order.currency_id.id,
                    "name": order.currency_id.name,
                },
                "line_count": len(order.order_line),
            }
        )

    @http.route(
        "/grove/api/v1/orders/<int:order_id>",
        type="http",
        auth="public",
        website=True,
        methods=["GET"],
        csrf=False,
    )
    def order_get(self, order_id, **kwargs):
        """Return public-safe order details for the confirmation page.

        Requires an `access_token` query param matching the order's token to
        prevent PII leak via incremental id enumeration. The token is returned
        in the order_create response and embedded in the success-page URL.
        """
        access_token = kwargs.get("access_token")
        if not access_token:
            return _json_response({"error": "access_token is required"}, status=403)

        website = request.website
        current_company = website.company_id

        order = (
            request.env["sale.order"]
            .sudo()
            .with_company(current_company)
            .search(
                [
                    ("id", "=", order_id),
                    ("company_id", "=", current_company.id),
                    ("access_token", "=", access_token),
                ],
                limit=1,
            )
        )
        if not order:
            return _json_response({"error": "Order not found"}, status=404)

        lines = [
            {
                "id": line.id,
                "product_name": line.product_id.display_name,
                "quantity": line.product_uom_qty,
                "price_unit": line.price_unit,
                "price_subtotal": line.price_subtotal,
            }
            for line in order.order_line
        ]

        return _json_response(
            {
                "id": order.id,
                "name": order.name,
                "state": order.state,
                "contact": {
                    "name": order.partner_id.name,
                    "email": order.partner_id.email,
                },
                "lines": lines,
                "amount_untaxed": order.amount_untaxed,
                # amount_tax stays for backward compatibility; sales_tax/
                # tax_is_estimate/tax_source (GOL-4144) carry the Stripe figure once
                # settlement/write-back records it, else Odoo's labelled estimate.
                "amount_tax": order.amount_tax,
                **_order_tax_display(order),
                "amount_total": order.amount_total,
                "currency": {
                    "id": order.currency_id.id,
                    "name": order.currency_id.name,
                },
            }
        )

    @http.route(
        "/grove/api/v1/orders/attribution",
        type="http",
        auth="bearer",
        website=True,
        methods=["GET"],
        csrf=False,
    )
    def order_attribution_report(self, **kwargs):
        """Revenue grouped by storefront attribution for the Sunday insights routine (GOL-4077).

        Bearer-auth'd read endpoint (same key class as /orders). Groups this
        tenant's paid orders over a date range by one attribution dimension —
        source / medium / campaign / content / term, default ``source`` — and
        returns order_count + revenue per bucket plus the range totals. Read-only
        and company-scoped. ``from`` / ``to`` are YYYY-MM-DD on date_order
        (inclusive); default range is the trailing 7 days for the Sunday routine.
        """
        group_key = (kwargs.get("group_by") or "source").strip().lower()
        field = order_attribution.GROUP_FIELDS.get(group_key)
        if field is None:
            return _json_response(
                {"error": "group_by must be one of: %s" % ", ".join(sorted(order_attribution.GROUP_FIELDS))},
                status=400,
            )
        today = _today_utc()
        try:
            date_to = _date.fromisoformat(kwargs["to"]) if kwargs.get("to") else today
            date_from = _date.fromisoformat(kwargs["from"]) if kwargs.get("from") else date_to - timedelta(days=7)
        except ValueError:
            return _json_response({"error": "from/to must be ISO dates (YYYY-MM-DD)"}, status=400)
        if date_from > date_to:
            return _json_response({"error": "from must not be after to"}, status=400)

        company = request.website.company_id
        # date_order is a Datetime; bound it to the inclusive calendar range.
        domain = [
            ("company_id", "=", company.id),
            ("grove_checkout_status", "in", list(order_attribution.REVENUE_STATUSES)),
            ("date_order", ">=", f"{date_from.isoformat()} 00:00:00"),
            ("date_order", "<=", f"{date_to.isoformat()} 23:59:59"),
        ]
        SaleOrder = request.env["sale.order"].sudo().with_company(company)
        groups = SaleOrder._read_group(domain=domain, groupby=[field], aggregates=["__count", "amount_total:sum"])
        rows = [
            {group_key: value or None, "order_count": count, "revenue": round(revenue or 0.0, 2)}
            for value, count, revenue in groups
        ]
        rows.sort(key=lambda r: r["revenue"], reverse=True)
        return _json_response(
            {
                "from": date_from.isoformat(),
                "to": date_to.isoformat(),
                "group_by": group_key,
                "currency": company.currency_id.name,
                "order_count": sum(r["order_count"] for r in rows),
                "revenue": round(sum(r["revenue"] for r in rows), 2),
                "groups": rows,
            }
        )

    @http.route(
        "/grove/api/v1/orders/<int:order_id>/mark-shipped",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def order_mark_shipped(self, order_id, **_kwargs):
        """Operator "packed & shipped" signal from the Discord bridge (GOL-1980).

        Bearer-auth'd like /orders (only the scoped bridge service key reaches
        it, never the public internet). Drives the *canonical* GOL-1981 terminal
        transition (``action_grove_mark_shipped`` — pickup-guarded, row-locked,
        idempotent), and on the real move does the two things a ship event now
        owns:

          1. **Settlement (GOL-2053).** Ship is exactly when a deposit-only
             preorder's deferred balance (tree prices + ACTUAL shipping +
             recomputed WV tax) is captured off-session. Fired here so a
             mark-shipped that never went through the Odoo label flow still
             settles — a shipped-but-uncaptured deposit order would strand money
             uncollected (CEO directive 2026-09-07). Idempotent: an order already
             ``settled`` (labels bought earlier via ``action_buy_shipping_labels``)
             is a no-op, and the order-scoped Stripe idempotency key means a
             replay never double-charges. Best-effort by contract — a decline is
             recorded and dunned, never rolls back the shipped transition.
          2. **Branded shipment email (GOL-1979).** Routed through the same
             ``_apply_delivery_status(..., "transit", ...)`` the Shippo webhook
             uses, so the customer gets exactly ONE "shipped" notice across both
             signals: the operator button sets the raw substatus to ``transit``,
             and a later Shippo transit scan then finds no change and re-sends
             nothing.

        Idempotent overall: a double-click / retry returns 200 with
        ``already_shipped: true`` and re-runs neither settlement nor email. A
        missing or foreign-tenant order is 404 (an id from another company never
        leaks or mutates here); a farm-pickup order is 409 (it collects at the
        farm and buys no label). The signal fails VISIBLY — a non-2xx on any
        failure — so the bridge surfaces it as an ephemeral error rather than
        acking in Discord and silently dropping the write (GOL-1975 guard).

        Body: ``{"actor": "<operator display name>", "tracking": "...", "cost": "12.40"}``.
        ``actor`` is stamped into the order chatter for the audit trail. Tracking
        and the label cost are required: a missing or invalid one is 422 and
        writes nothing. A held order, or a spring order with no batch label, is
        409. Every ``error`` string is shown to the operator as written. The
        label goes on the order before the ship, so the balance settles on the
        real cost and the email carries the number (``_grove_ship_with_label``).
        A resubmit with the same number changes nothing; a different number
        replaces the label and charges nothing more.
        """
        denied = _operator_denied()
        if denied:
            return denied

        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        actor = payload.get("actor")
        actor = actor if isinstance(actor, str) and actor.strip() else None

        current_company = request.website.company_id
        order = (
            request.env["sale.order"]
            .sudo()
            .with_company(current_company)
            .search(
                [("id", "=", order_id), ("company_id", "=", current_company.id)],
                limit=1,
            )
        )
        if not order:
            return _json_response({"error": "Order not found"}, status=404)
        if order.grove_fulfillment == "pickup":
            # Pickup collects at the farm, buys no label and sends no shipment
            # email — reject VISIBLY so the operator sees an ephemeral error,
            # never a silent ack of a transition that will not happen.
            return _json_response(
                {"error": "Order is farm pickup and cannot be marked shipped"},
                status=409,
            )

        raw_tracking = payload.get("tracking")
        try:
            tracking = parse_tracking(raw_tracking if isinstance(raw_tracking, str) else "")
            cost = parse_label_cost(payload.get("cost"))
        except ValueError as exc:
            return _json_response({"error": str(exc)}, status=422)

        try:
            result = order._grove_ship_with_label(tracking, cost, actor)
        except UserError as exc:
            # Returned, not raised, so a label that was already recorded stays
            # committed for a retry.
            return _json_response({"error": str(exc)}, status=409)

        stage = order.grove_fulfillment_stage
        # action_grove_mark_shipped returns False for BOTH "already shipped"
        # (idempotent double-click) and "illegal transition" (the order is not in
        # a shippable state, e.g. awaiting_payment / deposit_paid not yet waved).
        # Only the former is a safe 200 ack; the latter must fail VISIBLY so the
        # operator sees an ephemeral error, not a silent "already shipped" for a
        # write that never happened (GOL-1975 no-silent-ack guard).
        if not result["newly_shipped"] and stage not in ("shipped", "delivered"):
            return _json_response(
                {
                    "error": f"{order.name} can't be marked shipped yet. Its status is: {order._grove_stage_label()}.",
                    "grove_fulfillment_stage": stage,
                },
                status=409,
            )

        tracking = order.grove_tracking_numbers
        carriers = order.grove_shipping_carriers
        return _json_response(
            {
                "id": order.id,
                "name": order.name,
                "state": order.state,
                "grove_fulfillment_stage": stage,
                "grove_checkout_status": order.grove_checkout_status,
                "already_shipped": not result["newly_shipped"],
                "settlement": result["settlement"],
                "tracking_numbers": tracking.split("\n") if tracking else [],
                "carriers": carriers.split("\n") if carriers else [],
                "card": _safe_order_card(order),
            }
        )

    @http.route(
        "/grove/api/v1/orders/<int:order_id>/mark-collected",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def order_mark_collected(self, order_id, **_kwargs):
        """Operator "picked up at the farm" signal for a pickup order (GOL-2893).

        The pickup twin of ``order_mark_shipped``: bearer-auth'd and company-scoped
        the same way, and it drives the canonical GOL-1981 ``collected`` transition
        (``action_grove_mark_collected`` — pickup-guarded, row-locked, idempotent).
        Collection is the pickup analogue of a ship event, so on the REAL move it
        settles the deferred balance off-session (``_grove_mark_collected_and_settle``):
        a sold-out bareroot pickup order that took only the flat $10 deposit
        (GOL-2233) would otherwise walk out the gate with the trees and its balance
        never charged — pickup has no ship signal to trigger GOL-2053 settlement.

        Idempotent and best-effort by the same contract as mark-shipped: a double
        collect returns 200 ``already_collected`` and re-runs neither the transition
        nor the charge; a settlement decline flags ``settlement_failed`` + duns +
        alerts Discord but NEVER rolls back ``collected`` (the customer has the
        trees). A missing / foreign-tenant order is 404; a non-pickup (ship /
        preorder) order is 409 (it settles on the ship path, not here); a pickup
        order not in a collectable state fails VISIBLY with 409 rather than a silent
        "already collected" (GOL-1975 no-silent-ack guard).

        Body (optional): ``{"actor": "<operator id>"}`` — stamped into the chatter.
        Returns ``{newly_collected, settlement, grove_fulfillment_stage,
        grove_checkout_status}``.
        """
        denied = _operator_denied()
        if denied:
            return denied

        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            payload = {}
        actor = payload.get("actor")
        actor = actor if isinstance(actor, str) and actor.strip() else None

        current_company = request.website.company_id
        order = (
            request.env["sale.order"]
            .sudo()
            .with_company(current_company)
            .search(
                [("id", "=", order_id), ("company_id", "=", current_company.id)],
                limit=1,
            )
        )
        if not order:
            return _json_response({"error": "Order not found"}, status=404)
        if order.grove_fulfillment != "pickup":
            # A ship / preorder order settles on the ship path (mark-shipped /
            # label purchase), never here — reject VISIBLY so the operator sees an
            # ephemeral error, not a silent ack of a transition that will not run.
            return _json_response(
                {"error": "Order is not farm pickup and cannot be marked collected"},
                status=409,
            )

        result = order._grove_mark_collected_and_settle(operator=actor)

        stage = order.grove_fulfillment_stage
        # action_grove_mark_collected returns False for BOTH "already collected"
        # (idempotent double-click) and "illegal transition" (a pickup order not in
        # a collectable state, e.g. awaiting_payment). Only the former is a safe 200
        # ack; the latter must fail VISIBLY (GOL-1975 no-silent-ack guard).
        if not result["newly_collected"] and stage != "collected":
            return _json_response(
                {
                    "error": f"Order is not in a collectable state (stage: {stage}); not marked collected",
                    "grove_fulfillment_stage": stage,
                },
                status=409,
            )

        return _json_response(
            {
                "id": order.id,
                "name": order.name,
                "state": order.state,
                "grove_fulfillment_stage": stage,
                "grove_checkout_status": order.grove_checkout_status,
                "already_collected": not result["newly_collected"],
                "newly_collected": result["newly_collected"],
                "settlement": result["settlement"],
            }
        )

    @http.route(
        "/grove/api/v1/orders/<int:order_id>/assign-wave",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def order_assign_wave(self, order_id, **_kwargs):
        """Assign a deposit-paid order to a ship wave (GOL-2895).

        The programmatic twin of the "Assign to ship wave" Odoo server action,
        bearer-auth'd and company-scoped exactly like ``order_mark_shipped``.
        Drives the canonical ``action_grove_assign_wave`` (``deposit_paid`` →
        ``wave_assigned``), from where the balance charge + label purchase put the
        order back on the ship path. Without this a sold-out deposit order could
        never leave ``deposit_paid``: nothing batched it, the label import rejected
        it ("not awaiting a label"), and mark-shipped was an illegal jump.

        Idempotent and fails VISIBLY (GOL-1975 no-silent-ack): a re-assign of an
        order already ``wave_assigned`` returns 200 ``already_assigned``; a missing
        / foreign-tenant order is 404; a farm-pickup order is 409 (it collects at
        the farm and settles on the collect path, never a wave); a non-deposit
        order (not in a waveable state) is 409 rather than a silent ack of a
        transition that will not run.

        Body (optional): ``{"wave_ref": "<label>", "actor": "<operator id>"}`` —
        ``wave_ref`` is stamped into the chatter, ``actor`` is not used here (the
        wave note carries the audit trail)."""
        denied = _operator_denied()
        if denied:
            return denied

        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            payload = {}
        wave_ref = payload.get("wave_ref")
        wave_ref = wave_ref if isinstance(wave_ref, str) and wave_ref.strip() else None

        current_company = request.website.company_id
        order = (
            request.env["sale.order"]
            .sudo()
            .with_company(current_company)
            .search(
                [("id", "=", order_id), ("company_id", "=", current_company.id)],
                limit=1,
            )
        )
        if not order:
            return _json_response({"error": "Order not found"}, status=404)
        if order.grove_fulfillment == "pickup":
            return _json_response(
                {"error": "Order is farm pickup and cannot be assigned to a ship wave"},
                status=409,
            )

        newly_assigned = order.action_grove_assign_wave(wave_ref=wave_ref)

        stage = order.grove_fulfillment_stage
        # action_grove_assign_wave returns False for BOTH "already assigned"
        # (idempotent re-run) and "illegal transition" (e.g. awaiting_payment, a
        # fully-paid awaiting_label order). Only the former is a safe 200 ack; the
        # latter must fail VISIBLY (GOL-1975 no-silent-ack guard).
        if not newly_assigned and stage != "wave_assigned":
            return _json_response(
                {
                    "error": f"Order is not in a waveable state (stage: {stage}); not assigned to a wave",
                    "grove_fulfillment_stage": stage,
                },
                status=409,
            )

        return _json_response(
            {
                "id": order.id,
                "name": order.name,
                "state": order.state,
                "grove_fulfillment_stage": stage,
                "grove_checkout_status": order.grove_checkout_status,
                "already_assigned": not newly_assigned,
                "newly_assigned": newly_assigned,
                "wave_ref": wave_ref,
            }
        )

    # ── Pirate Ship label batch (GOL-2271) ────────────────────────────────

    @http.route(
        "/grove/api/v1/labels/config",
        type="http",
        auth="bearer",
        website=True,
        methods=["GET"],
        csrf=False,
    )
    def labels_config(self, **_kwargs):
        """Runner-facing switches. Exposes ``grove_headless.pirateship_autobuy``
        (seed "0" = review-only) so the grove-shipper runner knows whether a
        scheduled run may buy without ``--buy``. Bearer-auth'd like the other
        operator routes; no Pirate Ship credentials ever transit Odoo."""
        autobuy = request.env["ir.config_parameter"].sudo().get_param("grove_headless.pirateship_autobuy", "0")
        return _json_response({"pirateship_autobuy": str(autobuy).strip() in ("1", "true", "True")})

    @http.route(
        "/grove/api/v1/labels/batch",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def labels_batch_build(self, **_kwargs):
        """Build (or return) this company's open Pirate Ship batch for one zone.

        Body: ``{"zone": "6"}``, required (400 when missing or not a USDA zone).

        Idempotent (spec §B1): repeated calls return the SAME open/exported
        batch with freshly rebuilt rows — one row per packed box across the
        zone's eligible spring orders. Returns the batch id/name, the CSV
        download url, the row count and the expected total so the runner (and
        the manual path) can price-check before buying, plus ``skipped`` (the
        orders left out and why) and ``needs_confirmation`` (orders held out of
        the CSV until someone confirms no label was bought).

        200 with ``{rows: 0, batch_id: null, message}`` when nothing is eligible
        — the runner exits "nothing to ship" rather than uploading an empty
        spreadsheet. 409 when the zone's build window is not open."""
        denied = _operator_denied()
        if denied:
            return denied

        try:
            payload = json.loads(request.httprequest.data or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_response({"error": "Invalid JSON body"}, status=400)
        zone = str(payload.get("zone")) if isinstance(payload, dict) else ""
        if zone not in dict(USDA_ZONE_SELECTION):
            return _json_response({"error": "zone must be a USDA zone from 2 to 10"}, status=400)
        company = request.website.company_id
        try:
            result = request.env["grove.label.batch"].sudo().build_open_batch(company, zone)
        except UserError as exc:
            return _json_response({"error": str(exc)}, status=409)
        batch = result["batch"]
        body = {
            "batch_id": batch.id or None,
            "name": batch.name or None,
            "state": batch.state or None,
            "zone": zone,
            "rows": batch.row_count,
            "expected_total": round(batch.expected_total, 2),
            "csv_url": None,
            "skipped": result["skipped"],
            "needs_confirmation": result["needs_confirmation"],
            "message": result["message"],
        }
        if batch:
            csv_name = batch.csv_export_filename or f"{batch.name}.csv"
            body["csv_url"] = f"/web/content/grove.label.batch/{batch.id}/csv_export/{csv_name}?download=true"
        return _json_response(body)

    @http.route(
        "/grove/api/v1/labels/batch/<int:batch_id>/tracking",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def labels_batch_tracking(self, batch_id, **_kwargs):
        """Reconcile a batch from Pirate Ship's *Export Tracking Data* CSV.

        Multipart upload (``file=`` the tracking CSV). All-or-nothing: every row
        is validated before any order is written, and an order is advanced to
        ``label_purchased`` (firing the existing tracking email) only when all of
        its batch rows matched. Any validation failure returns **400** with the
        offending refs and writes nothing. Idempotent re-import: an order already
        tracked is skipped, never re-written. A batch from another tenant is 404.
        """
        denied = _operator_denied()
        if denied:
            return denied

        company = request.website.company_id
        batch = (
            request.env["grove.label.batch"]
            .sudo()
            .search([("id", "=", batch_id), ("company_id", "=", company.id)], limit=1)
        )
        if not batch:
            return _json_response({"error": "Batch not found"}, status=404)
        upload = request.httprequest.files.get("file")
        if upload is None:
            return _json_response({"error": "Missing tracking CSV (multipart 'file')"}, status=400)
        raw = upload.read()
        try:
            result = batch.import_tracking(raw, filename=upload.filename or "tracking.csv")
        except LabelBatchError as exc:
            return _json_response({"error": str(exc), "refs": exc.refs}, status=400)
        return _json_response(
            {
                "batch_id": batch.id,
                "name": batch.name,
                "state": batch.state,
                "orders_advanced": result["orders_advanced"],
                "skipped_already_tracked": result["skipped_already_tracked"],
                "total": result["total"],
                "manual_review": result.get("manual_review", []),
                "warnings": result.get("warnings", []),
            }
        )

    # ── Stripe checkout ──────────────────────────────────────────────────

    @http.route(
        "/grove/api/v1/checkout/quote",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def checkout_quote(self, **_kwargs):
        """Pre-checkout charge preview (GOL-2233): does THIS cart take the flat
        $10 reservation deposit today, or charge in full?

        Body: ``{"items": [{"variant_id": 2, "quantity": 1}, ...],
                 "fulfillment": "ship" | "pickup" | null}``.

        Read-only — no partner, order, or Stripe session is created. Runs the
        SAME predicate the checkout session charges by (``_deposit_reason_for_lines``,
        on live free/shared-pool stock in this storefront's company), so the
        storefront's cart and checkout-form summaries can show "$10 due today"
        before the Stripe step without ever disagreeing with the charge. The
        storefront BFF calls this server-side with its bearer key (same auth as
        ``/orders``), so stock detail never reaches the public internet
        unauthenticated.
        """
        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            return _json_response({"error": "Invalid JSON body"}, status=400)

        items = payload.get("items") or []
        if not isinstance(items, list) or not items:
            return _json_response({"error": "items must be a non-empty list"}, status=400)
        parsed_items: list[tuple[int, float]] = []
        for raw_item in items:
            try:
                # `.get("quantity", 1)`, never `or 1`: an explicit 0 is falsy, so
                # `0 or 1` would coerce it to one unit and sail past the
                # positivity guard below (Ada, review of #244). Defaulting only
                # on an ABSENT key keeps "omitted means one" while letting an
                # explicit 0 reach the guard; None/"" still raise and 400.
                parsed_items.append((int(raw_item.get("variant_id")), float(raw_item.get("quantity", 1))))
            except (AttributeError, TypeError, ValueError):
                return _json_response({"error": "Each item needs numeric variant_id and quantity"}, status=400)
        if any(qty <= 0 for _, qty in parsed_items):
            return _json_response({"error": "Each item quantity must be positive"}, status=400)

        fulfillment = payload.get("fulfillment")
        if fulfillment not in (None, "ship", "pickup"):
            return _json_response({"error": 'fulfillment must be "ship", "pickup" or null'}, status=400)

        # Same tenant scoping + company context as _create_draft_order, so the
        # quote reads exactly the stock the order lines would.
        company = request.website.company_id
        wanted_ids = {variant_id for variant_id, _ in parsed_items}
        variants = (
            request.env["product.product"]
            .sudo()
            .with_company(company)
            .search([("id", "in", list(wanted_ids)), ("company_id", "in", [company.id, False])])
        )
        by_id = {v.id: v for v in variants}
        missing = wanted_ids - set(by_id)
        if missing:
            return _json_response({"error": f"Product variant(s) not found: {sorted(missing)}"}, status=404)

        lines = [(by_id[variant_id], qty) for variant_id, qty in parsed_items]
        today = _date.today()

        # Printify merch quote (GOL-3314 §6): a Printify cart takes a LIVE
        # Printify shipping quote and never mixes with trees. This mirrors the
        # draft-order path so the storefront's pre-checkout summary matches what
        # /checkout/session will charge. A cart with no destination yet quotes
        # null shipping (the storefront re-quotes once the address is entered).
        route_variants = [v for v in variants if v.product_tmpl_id.type != "service"]
        printify = [v for v in route_variants if v.product_tmpl_id.grove_fulfillment_route == "printify"]
        if printify and len(printify) != len(route_variants):
            return _json_response({"error": PRINTIFY_MIXED_CART_MESSAGE}, status=409)
        shipping_amount = None
        if printify:
            ship_to = payload.get("shipping") if isinstance(payload.get("shipping"), dict) else {}
            dest = canonical_state_code(ship_to.get("state") or "")
            if ship_to.get("state") and dest not in printify_client.US_50_AND_DC:
                return _json_response({"error": PRINTIFY_DESTINATION_MESSAGE}, status=400)
            if dest and ship_to.get("zip"):
                qty_by_id = {variant_id: qty for variant_id, qty in parsed_items}
                line_items = [
                    {
                        "product_id": v.product_tmpl_id.printify_product_id,
                        "variant_id": v.printify_variant_id,
                        "quantity": int(qty_by_id.get(v.id, 1)),
                    }
                    for v in printify
                ]
                try:
                    shipping_amount = _printify_quote_cached(line_items, _printify_quote_address(ship_to, dest))
                except printify_client.PrintifyError:
                    return _json_response({"error": PRINTIFY_SHIPPING_UNAVAILABLE}, status=503)

        # Same potted-season / no-mixing / wave rules _create_draft_order enforces
        # (the quote carries a ZIP only for ship carts that already have one).
        shipping = payload.get("shipping") if isinstance(payload.get("shipping"), dict) else {}
        wave_error, ship_wave = _validate_ship_wave(
            request.env,
            payload,
            [SimpleNamespace(display_type=False, product_id=product, product_uom_qty=qty) for product, qty in lines],
            "pickup" if fulfillment == "pickup" else "ship",
            shipping.get("zip") or payload.get("zip"),
            _today_utc(),
            company,
            require_zone=False,
            website=request.website,
        )
        if wave_error:
            return _json_response({"error": wave_error}, status=400)
        reason = _deposit_reason_for_lines(request.env, lines, fulfillment, today, ship_wave)
        deposit_now = reason is not None
        # Seed carts take the $1 deposit (GOL-3257); every other deposit cart
        # takes the $10 bareroot deposit. Keep the quote's amount in lockstep
        # with _build_stripe_line_items so the cart preview never disagrees with
        # the Stripe charge.
        deposit_amount = stripe_gateway.SEED_DEPOSIT if reason == "seed" else stripe_gateway.PREORDER_DEPOSIT
        line_quotes = []
        for product, qty in lines:
            bareroot, sold_out, free = _line_sold_out(product, qty)
            quote = {
                "variant_id": product.id,
                "quantity": qty,
                "bareroot": bareroot,
                "sold_out": sold_out,
                "free_qty": free,
            }
            if _line_tier(product) == "seed":
                # Harvest year this line would reserve, authoritative over the
                # shopper's earlier localStorage cart stamp (Iris contract): the
                # season may have rolled between add and this re-check.
                adding_lb = (product.grove_seed_pack_lb or 0.0) * float(qty)
                quote["seed_harvest_year"] = seed_season(product.product_tmpl_id, today, adding_lb=adding_lb)["year"]
            line_quotes.append(quote)
        # Publish the order's single harvest year at the TOP LEVEL too (GOL-3257,
        # Josh 2026-10-13): the storefront (GOL-3258) reads it there to show/refuse
        # on a rollover. The per-line value stays. The mixing rule above (via
        # _validate_ship_wave) has already rejected any cart with two harvest
        # years, so a seed cart that reaches here carries exactly one.
        # Whether the free $0 planting consult may be offered (GOL-3381 spec D.2).
        # The storefront never computes the threshold itself — it reads this flag
        # and shows the "Add a free 15-minute planting consult" checkbox when true.
        # Computed the SAME way _create_draft_order's gate will decide, so the
        # cart checkbox and the checkout can never disagree.
        consult_eligible = _consult_eligible_for_quote(request.website, request.env, lines, payload.get("promo_code"))
        # The product.product id for the consult service line (GOL-3541 spec
        # D.2). Emitted on every quote (eligible or not) so the shape is uniform;
        # the storefront only renders the checkbox and appends the line when
        # consult_eligible is true. `null` when the ref is missing.
        consult_variant_id = _consult_variant_id_for_quote(request.website, request.env)
        response = {
            "deposit_now": deposit_now,
            "deposit_reason": reason,
            "deposit_amount": deposit_amount,
            "amount_due_today": deposit_amount if deposit_now else None,
            "after_cutover": _after_deposit_cutover(request.env, today),
            "ship_wave": ship_wave,
            "consult_eligible": consult_eligible,
            "consult_variant_id": consult_variant_id,
            "lines": line_quotes,
            "fulfillment_route": "printify" if printify else "in_house",
            "shipping_amount": shipping_amount,
        }
        seed_year = seed_cart_harvest_year(q.get("seed_harvest_year") for q in line_quotes)
        if seed_year is not None:
            response["seed_harvest_year"] = seed_year
        return _json_response(response)

    @http.route(
        "/grove/api/v1/checkout/session",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def checkout_session(self, **_kwargs):
        """Build a Stripe Checkout Session from a posted cart.

        Body = the /orders shape plus `success_url` + `cancel_url`. We create
        the draft sale.order first so Odoo computes the WV sales tax and the
        tiered shipping charge, then turn its lines into explicit Stripe line
        items (Stripe Tax is OFF — tax rides in as its own line). Charging
        matrix: in-stock lines charge in full; preorder lines charge a flat
        deposit with the balance saved for an off-session capture at ship time.

        Auth mirrors /orders (bearer): creating orders + Stripe sessions must
        not be reachable unauthenticated from the public internet.
        """
        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            return _json_response({"error": "Invalid JSON body"}, status=400)

        # Charge in the account belonging to THIS storefront's tenant so each
        # LLC's revenue lands in its own Stripe account (GOL-1766). The tenant
        # is the website serving the request; a single-account env falls back to
        # the legacy key inside _tenant_secret_key.
        tenant = request.website.grove_tenant_slug()
        secret_key = _tenant_secret_key(tenant)
        if not secret_key:
            # Code ships before keys land (GOL-642): the endpoint is live but
            # inert until Terra applies the Stripe secret key(s) to the droplet
            # env.
            return _json_response({"error": "Checkout is not configured yet"}, status=503)

        success_url = payload.get("success_url")
        cancel_url = payload.get("cancel_url")
        if not success_url or not cancel_url:
            return _json_response({"error": "success_url and cancel_url are required"}, status=400)

        order, error = _create_draft_order(request.website, request.env, payload)
        if error is not None:
            return error

        access_token = order._portal_ensure_token()
        # GOL-2233: an order takes a single flat $10 deposit when it is sold-out
        # bareroot or placed after the season cutover (default Oct 15); otherwise
        # it ships now and charges in full today. The deposit trigger is decided
        # inside _build_stripe_line_items (stock + date), decoupled from the
        # dormancy ship-window gate (GOL-1906), which still governs WHEN bareroot
        # actually leaves the nursery.
        # Per-tenant Stripe Tax cutover flag (GOL-2568): decides here whether this
        # session hands sales tax to Stripe (Customer + automatic_tax, no WV line)
        # or keeps today's Odoo-computed WV tax line. OFF is byte-identical to the
        # pre-GOL-2568 checkout and is the rollback.
        tax_enabled = _stripe_tax_enabled(order)
        line_items, preorder_ids, charged_cents = _build_stripe_line_items(order, tax_enabled=tax_enabled)
        if not line_items:
            order.unlink()
            return _json_response({"error": "Cart produced no chargeable line items"}, status=400)

        # Stripe substitutes {CHECKOUT_SESSION_ID} at redirect time so the
        # success/cancel pages can look the order up. Preserve any existing query.
        success_url += ("&" if "?" in success_url else "?") + "session_id={CHECKOUT_SESSION_ID}"
        cancel_url += ("&" if "?" in cancel_url else "?") + "session_id={CHECKOUT_SESSION_ID}"

        # Stripe Tax (GOL-2568), only when the tenant flag is ON: the ships-now
        # full-charge path lets Stripe compute destination tax on the session, so
        # we attach a Customer carrying the ship-to (Josh's route — no
        # shipping_address_collection). The deposit path charges a flat $10 with NO
        # tax (all tax is deferred to the ship-time settlement's
        # /v1/tax/calculations), so it keeps Tax OFF and lets Stripe auto-create the
        # customer from customer_email + setup_future_usage. With the flag OFF, both
        # paths keep customer_email + no automatic_tax — byte-identical to today.
        is_deposit = bool(preorder_ids)
        automatic_tax = tax_enabled and not is_deposit
        try:
            customer_id = _ensure_stripe_customer(request.env, order, secret_key) if automatic_tax else None
            session = stripe_gateway.create_checkout_session(
                secret_key,
                line_items=line_items,
                success_url=success_url,
                cancel_url=cancel_url,
                customer_email=None if customer_id else order.partner_id.email,
                customer=customer_id,
                automatic_tax=automatic_tax,
                setup_future_usage=is_deposit,
                metadata={"order_id": order.id, "order_ref": order.name, "access_token": access_token},
            )
        except stripe_gateway.StripeError as exc:
            # Leave the draft order for staff follow-up; return a clean 502
            # rather than a Werkzeug traceback.
            _logger.error("Stripe checkout session failed for order %s: %s", order.name, exc)
            return _json_response({"error": "Payment provider error creating checkout session"}, status=502)

        order.sudo().write(
            {
                "grove_stripe_session_id": session.get("id"),
                "grove_stripe_payment_intent": session.get("payment_intent") or False,
                "grove_preorder_variant_ids": ",".join(str(i) for i in preorder_ids) or False,
                "grove_checkout_status": "pending",
                # Dollars actually taken today — the base the ship-time settlement
                # subtracts from the (recomputed) order total (GOL-2053).
                "grove_amount_charged_today": round(charged_cents / 100.0, 2),
            }
        )

        # Disclosure for the review page (GOL-2052 constraint 1): a preorder
        # defers shipping + tax to an off-session charge at ship, so we tell the
        # shopper the ESTIMATED shipping/tax and what settles later, plainly. The
        # estimate is the quoted zone rate (kept for display only); the actual
        # amount is recomputed and charged when the box is packed.
        amount_due_today = round(charged_cents / 100.0, 2)
        shipping_deferred = bool(preorder_ids)
        estimated_shipping = round(
            sum(
                ol.price_unit
                for ol in order.order_line
                if ol.product_id and ol.product_id.default_code == SHIPPING_PRODUCT_CODE
            ),
            2,
        )
        # amount_total carries the full goods + shipping + tax; anything not
        # charged today (preorder tree balances, deferred shipping, deferred tax)
        # settles at ship.
        amount_due_at_ship = round(order.amount_total - amount_due_today, 2)

        return _json_response(
            {
                "session_id": session.get("id"),
                "checkout_url": session.get("url"),
                "order_id": order.id,
                "order_ref": order.name,
                "access_token": access_token,
                "has_preorder": bool(preorder_ids),
                "amount_due_today": amount_due_today,
                "amount_total": order.amount_total,
                # GOL-2052: shipping + tax deferral disclosure. When
                # `shipping_deferred` is true the review page must show
                # `estimated_shipping`/`estimated_tax` as ESTIMATES and state the
                # real amount is charged at ship; `amount_due_at_ship` is the
                # deferred remainder (tree balances + shipping + tax).
                "shipping_deferred": shipping_deferred,
                "estimated_shipping": estimated_shipping,
                "estimated_tax": round(order.amount_tax, 2),
                "amount_due_at_ship": amount_due_at_ship,
                "currency": order.currency_id.name,
                # Itemized charged-today breakdown — the SAME array Stripe renders
                # (goods / per-unit deposit / shipping / WV tax), so the review page
                # shows byte-identical math to the card page and the confirmation.
                # `amount_due_today` == sum(unit_amount * quantity) over this list.
                "line_items": [
                    {
                        "name": li["name"],
                        "kind": li.get("kind", "goods"),
                        "unit_amount": round(li["amount_cents"] / 100.0, 2),
                        "quantity": li["quantity"],
                    }
                    for li in line_items
                ],
            }
        )

    @http.route(
        "/grove/api/v1/checkout/promo/preview",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def checkout_promo_preview(self, **_kwargs):
        """Preview which discount a cart would get, WITHOUT creating anything
        (GOL-2431).

        Body = ``{items:[{variant_id, quantity}], fulfillment?, promo_code?}``
        with NO contact and NO shipping address (GOL-2439): the shopper can press
        Apply — and the page auto-previews the tier on load — before filling
        either in. Inside a ``cr.savepoint()`` we build the draft order with a
        synthetic contact and farm-pickup fulfillment (below) so the contact and
        ship-to gates never fire, resolve the best single discount (automatic
        volume tier vs promo code, whichever saves more) against the goods
        subtotal, read the numbers, then ROLL BACK. Never creates an order,
        never touches Stripe.

        The discount is address-free by construction — the volume tier keys off
        tree count and a code discounts the goods subtotal — so previewing as
        pickup yields the goods-based numbers ``subtotal_after`` reports; the
        authoritative, shipping-inclusive figure is computed at real checkout.

        Returns ``{ok, applied: "code"|"tier"|null, code, discount_amount,
        subtotal_after, message}`` plus an optional ``tier: {min_qty, percent}``
        when ``applied == "tier"``. A deposit/preorder cart with a code surfaces
        the same 400 the real checkout would; without a code it returns
        ``applied=null`` (a deposit cart simply earns no tier).

        Bearer auth mirrors /orders + /checkout/session: the storefront BFF calls
        this server-side with its key, so cart/stock detail never reaches the
        public internet unauthenticated.
        """
        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            return _json_response({"error": "Invalid JSON body"}, status=400)

        # A savepoint we always unwind: _create_draft_order (and the discount
        # resolver's own measurement savepoints) write real rows; rolling the
        # OUTER savepoint back guarantees no sale.order / partner / reward line
        # persists regardless of which internal path ran.
        class _Unwind(Exception):
            def __init__(self, response):
                self.response = response

        # The preview runs before the shopper has entered contact or a shipping
        # address, yet _create_draft_order requires a contact and — for a ship-to
        # cart — a green-list address to compute the shipping line. Neither
        # affects which discount applies, so we build against a synthetic contact
        # and farm-pickup fulfillment: pickup skips the ship-to/shipping/$0
        # gates while the goods lines, deposit detection and discount resolution
        # run exactly as checkout. The whole savepoint is rolled back, so the
        # synthetic partner never persists, never emails, never reaches Stripe.
        preview_payload = dict(payload)
        preview_payload["contact"] = {"name": "Promo preview", "email": "promo-preview@grove.invalid"}
        preview_payload["fulfillment"] = "pickup"
        preview_payload.pop("shipping", None)
        preview_payload.pop("billing", None)

        try:
            with request.env.cr.savepoint():
                # _create_draft_order runs the real deposit/discount path and
                # writes the outcome into `discount` (incl. an optional `tier`
                # when a volume tier applies). A deposit cart with a code 400s
                # here (same as the real checkout); a deposit cart without a code
                # returns applied=null.
                discount = {"ok": True, "applied": None, "code": None, "discount_amount": 0.0, "message": None}
                order, error = _create_draft_order(request.website, request.env, preview_payload, discount_out=discount)
                if error is not None:
                    raise _Unwind(error)
                discount["subtotal_after"] = round(promotions.goods_subtotal(order) - discount["discount_amount"], 2)
                raise _Unwind(_json_response(discount))
        except _Unwind as u:
            return u.response

    @http.route(
        "/grove/api/v1/checkout/tax/estimate",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def checkout_tax_estimate(self, **_kwargs):
        """Stripe Tax estimate for the checkout "Sales tax" row (GOL-4144).

        Body = the /orders cart shape (``items`` + ``shipping``/``fulfillment`` +
        optional ``promo_code``); contact is optional here (the storefront calls
        this once the shopper has COMPLETED the address or pickup choice, before
        they reach Stripe). Returns Stripe's destination tax on the cart so the
        review page can show the real figure instead of Odoo's estimate — cached
        per (cart, address), and for a deposit order returned as tax due WITH THE
        BALANCE rather than today. With the per-tenant Stripe Tax flag OFF it
        returns ``{"enabled": false}`` and calls nothing (byte-identical to today).

        Bearer auth mirrors /orders + /checkout/session: the storefront BFF calls
        this server-side with its key, so cart + address detail never reaches the
        public internet unauthenticated.
        """
        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            return _json_response({"error": "Invalid JSON body"}, status=400)

        body, error = _compute_tax_estimate(request.website, request.env, payload)
        if error is not None:
            return error
        return _json_response(body)

    @http.route(
        "/grove/api/v1/promotions/auto",
        type="http",
        auth="public",
        website=True,
        methods=["GET"],
        csrf=False,
    )
    def promotions_auto(self, **_kwargs):
        """Automatic volume-tier feed for the storefront nudge (GOL-2431):
        ``[{min_qty, percent, label}]`` derived from this tenant's automatic
        percent-discount programs, ascending by threshold. Public and cheap
        (config read only), like the shipping-rate feed — the storefront turns it
        into "Add 2 more trees to unlock 10% off"."""
        company = request.website.company_id
        # A bare JSON array `[{min_qty, percent, label}, ...]` (GOL-2439 contract):
        # the storefront normalizer reads the top-level array directly, so a
        # `{"tiers": [...]}` wrapper would parse as empty and silently hide the
        # nudge. Ascending by threshold (see auto_tier_feed).
        return _json_response(promotions.auto_tier_feed(request.env, company, _date.today()))

    @http.route(
        "/grove/api/v1/stripe/webhook",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
    )
    def stripe_webhook(self, **_kwargs):
        """Receive Stripe Checkout webhooks.

        type="http" (not "json") so Stripe sees real HTTP status codes — a
        "json" route wraps everything in HTTP 200 and would defeat Stripe's
        retry-on-failure. Signature-verified against the raw body, idempotent by
        event id. Handles checkout.session.completed / .expired; on an oversold
        in-stock line it refunds, apologises, and pings ops on Discord.
        """
        raw = request.httprequest.get_data() or b""
        sig = request.httprequest.headers.get("Stripe-Signature", "")
        secrets = _configured_webhook_secrets()
        if not secrets:
            _logger.warning("Stripe webhook rejected: no webhook secret configured")
            return _json_response({"error": "signature verification failed"}, status=400)
        verified, last_error = _verify_stripe_webhook(raw, sig, secrets)
        if not verified:
            _logger.warning("Stripe webhook rejected: %s", last_error)
            return _json_response({"error": "signature verification failed"}, status=400)

        try:
            event = json.loads(raw or b"{}")
        except (json.JSONDecodeError, ValueError):
            return _json_response({"error": "bad json"}, status=400)

        event_id = event.get("id")
        event_type = event.get("type")
        if not event_id:
            return _json_response({"error": "missing event id"}, status=400)

        env = request.env
        Event = env["grove.stripe.event"].sudo()
        # Fast-path dedupe covers the common retry; the UNIQUE constraint below
        # is the real guarantee against a race between concurrent deliveries.
        if Event.search_count([("event_id", "=", event_id)]):
            return _json_response({"ok": True, "duplicate": True})

        # Insert the id under the unique constraint inside a savepoint so a
        # concurrent duplicate collides here (caught → 200) instead of poisoning
        # the transaction.
        try:
            with env.cr.savepoint():
                ledger = Event.create({"event_id": event_id, "event_type": event_type})
                # Force the INSERT now so a unique-constraint collision raises
                # inside this savepoint (where we catch it) rather than later at
                # commit-flush, which would escape the guard.
                env.flush_all()
        except psycopg2.IntegrityError:
            return _json_response({"ok": True, "duplicate": True})

        session = (event.get("data") or {}).get("object") or {}
        try:
            if event_type == "checkout.session.completed":
                result = _handle_session_completed(env, session)
            elif event_type == "checkout.session.expired":
                result = _handle_session_expired(env, session)
            else:
                result = "ignored"
        except Exception:  # noqa: BLE001
            # Roll the whole transaction back — including the ledger insert — so
            # Stripe's retry can reprocess this event cleanly rather than seeing
            # it recorded-but-unhandled.
            _logger.exception("Stripe webhook %s (%s) handler failed", event_id, event_type)
            env.cr.rollback()
            return _json_response({"error": "handler error"}, status=500)

        ledger_vals = {"notes": result}
        # Back-reference the reconciled order on the ledger row so the event
        # trail is queryable order↔event (GOL-711 flag a: order_id was NULL on
        # every row). Cheap re-resolve — webhook volume is tiny.
        order = _find_order_for_session(env, session)
        if order:
            ledger_vals["order_id"] = order.id
        ledger.write(ledger_vals)
        return _json_response({"ok": True, "result": result})

    @http.route("/grove/api/v1/printify/webhook", type="http", auth="public", methods=["POST"], csrf=False)
    def printify_webhook(self, **_kwargs):
        """Receive Printify order/shipment webhooks (spec §7, GOL-3314).

        type="http" so Printify sees real status codes and redelivers on 5xx.
        HMAC-SHA256 verified against the raw body (X-Pfy-Signature: sha256=...),
        confirmed against developers.printify.com. The handler is idempotent: the
        tracking write is guarded and _apply_delivery_status dedupes and ranks, so
        a redelivery or an out-of-order event never double-emails or regresses.
        """
        raw = request.httprequest.get_data() or b""
        secret = os.environ.get("PRINTIFY_WEBHOOK_SECRET", "")
        signature = request.httprequest.headers.get(PRINTIFY_SIGNATURE_HEADER, "")
        if not printify_client.verify_signature(secret, raw, signature):
            return _json_response({"error": "invalid signature"}, status=401)
        try:
            event = json.loads(raw or b"{}")
        except ValueError:
            return _json_response({"error": "invalid JSON"}, status=400)
        try:
            action = _handle_printify_event(request.env, event)
        except printify_client.PrintifyError:
            _logger.warning("grove_headless: Printify webhook could not fetch order", exc_info=True)
            return _json_response({"error": "temporarily unavailable"}, status=503)
        return _json_response({"ok": True, "action": action})

    # ── Newsletter ───────────────────────────────────────────────────────

    @http.route(
        "/grove/api/v1/newsletter/subscribe",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def newsletter_subscribe(self, **_kwargs):
        """Upsert a newsletter opt-in contact and tag it for order attribution.

        Auth: `auth="bearer"` mirrors `order_create` — anyone with a valid API
        key (the Next.js BFF) may call this, but the public internet cannot
        create/tag res.partner records across tenants. The BFF calls this
        best-effort after a successful newsletter capture (grove-sites
        @grove/newsletter); a failure here never blocks the subscription.

        Body shape:
            {
              "email": "a@b.com",          # required
              "name": "Ada",              # optional
              "brand": "goldberry",       # tenant/brand slug
              "interests": ["fruit", ...], # free-form interest slugs
              "source": "homepage_footer", # capture location
              "consent": true,            # required truthy — opt-in proof
              "attribution": {"utm_source": "...", "utm_medium": "...", ...}
            }
        → 200 { partner_id, email, tags: [...], created: bool }

        Behaviour:
          - Resolves the tenant company from X-Grove-Tenant (website routing).
          - Upserts res.partner by email within that company (idempotent). An
            existing partner is reused as-is — we never overwrite name/email
            from a bearer POST (same safety stance as order_create).
          - Tags the partner with `newsletter`, `brand:<brand>`, and
            `interest:<x>` res.partner.category records (additive) so a later
            order carries the capture context for attribution.
          - Records `source` + `attribution` (utm_*) as a chatter note on the
            partner — an audit trail without a schema change.
        """
        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            return _json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(payload, dict):
            return _json_response({"error": "Invalid JSON body"}, status=400)

        email = payload.get("email")
        if not email:
            return _json_response({"error": "email is required"}, status=400)
        if not isinstance(email, str) or not EMAIL_RE.fullmatch(email):
            return _json_response({"error": "email is not a valid email address"}, status=400)

        # Consent is the opt-in proof — a subscribe without it must not tag the
        # contact as a newsletter subscriber. Treat any falsy/absent value as
        # missing consent rather than silently subscribing.
        if not payload.get("consent"):
            return _json_response({"error": "consent is required to subscribe"}, status=400)

        err = _check_lengths(
            payload,
            {"email": MAX_EMAIL, "name": MAX_NAME, "brand": MAX_BRAND, "source": MAX_SOURCE},
        )
        if err:
            return _json_response({"error": err}, status=400)

        interests = payload.get("interests") or []
        if not isinstance(interests, list):
            return _json_response({"error": "interests must be a list"}, status=400)
        if len(interests) > MAX_INTERESTS:
            return _json_response({"error": f"interests exceeds {MAX_INTERESTS} entries"}, status=400)
        for interest in interests:
            if not isinstance(interest, str):
                return _json_response({"error": "each interest must be a string"}, status=400)
            if len(interest) > MAX_INTEREST:
                return _json_response({"error": f"interest exceeds {MAX_INTEREST} characters"}, status=400)

        current_company = request.website.company_id
        Partner = request.env["res.partner"].sudo().with_company(current_company)

        partner = Partner.search(
            [
                ("email", "=", email),
                ("company_id", "in", [current_company.id, False]),
            ],
            limit=1,
        )
        created = not partner
        if not partner:
            name = payload.get("name") or email
            partner = Partner.create(
                {
                    "name": name,
                    "email": email,
                    "company_id": current_company.id,
                }
            )

        # Resolve any waitlist:<dept-slug> interest to its real department name
        # so the contact gets a readable "Waitlist: <Department>" tag (GOL-2744).
        waitlist_names = _resolve_waitlist_dept_names(request.env, interests)
        tag_names = newsletter_tag_names(payload.get("brand"), interests, waitlist_names=waitlist_names)
        source = payload.get("source")
        if isinstance(source, str) and source.strip():
            tag_names.append(f"source:{source.strip().lower()}")
        category_ids = _get_or_create_partner_categories(request.env, tag_names)
        if category_ids:
            partner.write({"category_id": [(4, cid) for cid in category_ids]})

        _log_newsletter_attribution(partner, source, payload.get("attribution"))

        # ── List of record: subscribe to the Odoo Email Marketing lists ──────
        # (GOL-3454, Josh "option C"). The res.partner tagging above stays for
        # order attribution; the mailing.list membership below is what actually
        # makes someone a newsletter subscriber. A failure here must not fail
        # the opt-in (best-effort, same stance as attribution logging), so it is
        # wrapped and only annotates the response.
        requested_lists = payload.get("lists")
        if requested_lists is not None and not isinstance(requested_lists, list):
            return _json_response({"error": "lists must be a list"}, status=400)
        if isinstance(requested_lists, list):
            for key in requested_lists:
                if not isinstance(key, str) or key.strip().lower() not in NEWSLETTER_LIST_KEYS:
                    return _json_response(
                        {"error": f"unknown list key: {key!r}; expected one of {list(NEWSLETTER_LIST_KEYS)}"},
                        status=400,
                    )
        tenant_slug = request.website.grove_tenant_slug()
        list_keys = resolve_newsletter_lists(
            tenant_slug,
            requested=requested_lists,
            multibrand=bool(payload.get("multibrand")),
        )
        subscribed_keys = []
        welcomed = False
        try:
            subscribed_keys, welcomed = _apply_newsletter_subscription(
                request.env, current_company, partner, email, payload.get("name"), list_keys
            )
        except Exception:  # noqa: BLE001 — list membership is best-effort; never fail the opt-in
            _logger.warning("newsletter list subscription failed for %s", email, exc_info=True)

        return _json_response(
            {
                "partner_id": partner.id,
                "email": partner.email,
                "tags": tag_names,
                "created": created,
                "lists": subscribed_keys,
                "welcomed": welcomed,
            }
        )

    # ── Newsletter: one-click unsubscribe + per-list preferences ─────────────

    @http.route(
        "/grove/api/v1/newsletter/unsubscribe",
        type="http",
        auth="public",
        website=True,
        methods=["GET", "POST"],
        csrf=False,
    )
    def newsletter_unsubscribe(self, **kwargs):
        """RFC 8058 one-click unsubscribe (the ``List-Unsubscribe-Post`` target).

        A mail client POSTs here with no session when the recipient clicks
        "unsubscribe". The link carries ``c`` (mailing.contact id) and ``t`` (a
        per-contact HMAC token); we verify the token, opt the contact out of
        *every* Grove list, and add the email to ``mail.blacklist`` so no future
        mailing reaches it. Always returns 200 on a valid token (RFC 8058
        requires the POST to succeed) and never reveals whether the contact
        exists for a bad one.

        A GET on the same URI (older clients, and every human who clicks the
        link in the email body, open it in a browser rather than doing a
        machine one-click POST) is non-destructive by HTTP contract. A browser
        (``Accept: text/html``) is served a minimal confirm page — the email,
        the current list state, and a button that POSTs back here to actually
        unsubscribe (GOL-3808); a programmatic client without ``text/html`` gets
        the JSON preference state as before.
        """
        wants_html = _wants_html(request.httprequest)
        contact = _newsletter_contact_from_token(request.env, kwargs.get("c"), kwargs.get("t"))
        if contact is None:
            if wants_html:
                return _html_response(
                    _newsletter_error_page("This unsubscribe link is invalid or has expired."), status=400
                )
            return _json_response({"error": "invalid or expired link"}, status=400)
        if request.httprequest.method == "GET":
            if wants_html:
                return _html_response(_newsletter_unsubscribe_page(request.env, contact))
            return _json_response(_newsletter_preferences_state(request.env, contact))
        contact.sudo().subscription_ids.write({"opt_out": True})
        if contact.email_normalized:
            request.env["mail.blacklist"].sudo()._add(contact.email_normalized)
        if wants_html:
            return _html_response(_newsletter_unsubscribed_page(request.env, contact))
        return _json_response({"ok": True, "unsubscribed": True})

    @http.route(
        "/grove/api/v1/newsletter/preferences",
        type="http",
        auth="public",
        website=True,
        methods=["GET", "POST"],
        csrf=False,
    )
    def newsletter_preferences(self, **kwargs):
        """Per-list preference centre behind a per-contact token (GOL-3454 §4).

        GET  ?c=&t=            → { email, blacklisted, lists: [{key, name, subscribed}] }
        POST { c, t, lists:{key: bool} } → apply each list's subscribed state and
             return the same shape. Unsubscribing from every list also blacklists
             the email; re-subscribing to any list lifts the blacklist (the
             recipient is asking for mail again).

        A browser (``Accept: text/html``) is served a self-contained HTML page
        instead of JSON (GOL-3808): GET renders a per-list checkbox form that
        POSTs back here as ``application/x-www-form-urlencoded``; the JSON body
        shape above is still honoured for programmatic callers.
        """
        wants_html = _wants_html(request.httprequest)
        if request.httprequest.method == "GET":
            contact = _newsletter_contact_from_token(request.env, kwargs.get("c"), kwargs.get("t"))
            if contact is None:
                if wants_html:
                    return _html_response(
                        _newsletter_error_page("This preferences link is invalid or has expired."), status=400
                    )
                return _json_response({"error": "invalid or expired link"}, status=400)
            if wants_html:
                return _html_response(_newsletter_preferences_page(request.env, contact))
            return _json_response(_newsletter_preferences_state(request.env, contact))

        # POST: an HTML form submits url-encoded fields (parsed into kwargs by
        # Odoo); a programmatic caller sends a JSON body we read off the request.
        is_form = not (request.httprequest.content_type or "").startswith("application/json")
        if is_form:
            raw_id, token = kwargs.get("c"), kwargs.get("t")
            shown = [k for k in (kwargs.get("keys") or "").split(",") if k in NEWSLETTER_LIST_KEYS]
            # An unchecked checkbox is simply absent from the submission, so the
            # hidden ``keys`` field tells us the full universe of lists on the
            # form and we read each one's presence as its desired state.
            desired = {key: bool(kwargs.get(f"list_{key}")) for key in shown}
        else:
            try:
                payload = json.loads(request.httprequest.data or "{}")
            except json.JSONDecodeError:
                return _json_response({"error": "Invalid JSON body"}, status=400)
            if not isinstance(payload, dict):
                return _json_response({"error": "Invalid JSON body"}, status=400)
            raw_id, token, desired = payload.get("c"), payload.get("t"), payload.get("lists")

        contact = _newsletter_contact_from_token(request.env, raw_id, token)
        if contact is None:
            if wants_html:
                return _html_response(
                    _newsletter_error_page("This preferences link is invalid or has expired."), status=400
                )
            return _json_response({"error": "invalid or expired link"}, status=400)
        if not isinstance(desired, dict):
            return _json_response({"error": "lists must be an object of {key: bool}"}, status=400)
        for key in desired:
            if key not in NEWSLETTER_LIST_KEYS:
                return _json_response({"error": f"unknown list key: {key!r}"}, status=400)
        _apply_newsletter_preferences(request.env, contact, desired)
        if wants_html:
            return _html_response(_newsletter_preferences_page(request.env, contact, saved=True))
        return _json_response(_newsletter_preferences_state(request.env, contact))

    # ── Capture: CRM leads + back-in-stock (2026-10-15 hotfix) ───────────

    @http.route(
        "/grove/api/v1/leads",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def capture_lead(self, **_kwargs):
        """Record a storefront consult / wholesale / farm-visit / state-waitlist
        request as a CRM lead (Josh 2026-10-15: customer relationships live in
        Odoo CRM; Ghost is only the newsletter).

        Body: {email, kind, name?, phone?, message?, label?, state?, department?, product_id?, source?}
        kind: food_forest_consult | wholesale | farm_visit | state_waitlist | dept_waitlist
        -> 200 {lead_id, partner_id, created}

        A ``dept_waitlist`` (shop "coming soon" notify-me) stays a CRM request
        and is never added to a mailing.list; it carries a ``Waitlist: <Dept>``
        contact tag so the launch pull matches the newsletter waitlist path.

        Same email + kind within 24 h appends a note to the open lead instead of
        creating a second one, so a double-submit never splits a relationship.
        """
        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            return _json_response({"error": "Invalid JSON body"}, status=400)
        clean, err = capture_leads.validate_lead(payload)
        if err:
            return _json_response({"error": err}, status=400)
        source = payload.get("source") if isinstance(payload.get("source"), str) else ""
        company = request.website.company_id
        lead, partner, created = _upsert_capture_lead(request.env, company, clean, source[:MAX_SOURCE])
        if created:
            _notify_discord(
                f":seedling: New {capture_leads.LEAD_KINDS[clean['kind']]} lead ({company.name}): "
                f"{lead.name} <{clean['email']}>",
                channel="sales",
            )
        return _json_response({"lead_id": lead.id, "partner_id": partner.id, "created": created})

    @http.route(
        "/grove/api/v1/products/<int:product_id>/notify-restock",
        type="http",
        auth="bearer",
        website=True,
        methods=["POST"],
        csrf=False,
    )
    def notify_restock(self, product_id, **_kwargs):
        """Subscribe an email to Odoo's back-in-stock alert for a product
        template (``product_id`` = template id, as on /products/<id>).

        Body: {email, name?, variant_id?} -> 200 {partner_id, variant_ids}
        Without ``variant_id`` every variant is watched; the hourly cron
        (product.product._send_availability_email) sends one email per template
        when any of them has stock again, then clears the subscription.
        """
        try:
            payload = json.loads(request.httprequest.data or "{}")
        except json.JSONDecodeError:
            return _json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(payload, dict):
            return _json_response({"error": "Invalid JSON body"}, status=400)
        email = payload.get("email")
        if not isinstance(email, str) or len(email) > MAX_EMAIL or not EMAIL_RE.fullmatch(email.strip()):
            return _json_response({"error": "email is not a valid email address"}, status=400)
        email = email.strip()
        name = payload.get("name") if isinstance(payload.get("name"), str) else ""

        company = request.website.company_id
        tmpl = (
            request.env["product.template"]
            .sudo()
            .with_company(company)
            .search(
                [
                    ("id", "=", product_id),
                    ("website_published", "=", True),
                    ("company_id", "in", [company.id, False]),
                ],
                limit=1,
            )
        )
        if not tmpl:
            return _json_response({"error": "Product not found"}, status=404)
        variants = tmpl.product_variant_ids
        variant_id = payload.get("variant_id")
        if variant_id not in (None, ""):
            try:
                variants = variants.filtered(lambda v: v.id == int(variant_id))
            except (TypeError, ValueError):
                return _json_response({"error": "variant_id must be an integer"}, status=400)
            if not variants:
                return _json_response({"error": "Variant not found"}, status=404)

        partner = _upsert_capture_partner(request.env, company, email, name[:MAX_NAME])
        is_new_request = any(partner not in v.stock_notification_partner_ids for v in variants)
        variants.write({"stock_notification_partner_ids": [(4, partner.id)]})
        if is_new_request:
            # Demand signal for sales (Josh 2026-10-30): how many people are
            # waiting on this product across all its variants. A repeat
            # subscribe is silent so a double-click never inflates the count.
            waiting = len(tmpl.product_variant_ids.mapped("stock_notification_partner_ids"))
            _notify_discord(
                f":bell: Back-in-stock request ({company.name}): {tmpl.name}, "
                f"{waiting} {'person' if waiting == 1 else 'people'} waiting",
                channel="sales",
            )
        return _json_response({"partner_id": partner.id, "variant_ids": variants.ids})


def _resolve_waitlist_dept_names(env, interests):
    """Map ``waitlist:<slug>`` interests to their real department names (GOL-2744).

    Returns ``{slug: department_name}`` for every waitlist interest whose slug
    matches a ``product.public.category`` department (by ``grove_slug``, falling
    back to ``slugify(name)``). Slugs with no match are simply absent, and the
    tag helper title-cases them as a fallback. One search regardless of count.
    """
    slugs = set()
    for interest in interests:
        if isinstance(interest, str) and interest.strip().lower().startswith(WAITLIST_INTEREST_PREFIX):
            slug = interest.strip().lower()[len(WAITLIST_INTEREST_PREFIX) :].strip()
            if slug:
                slugs.add(slug)
    if not slugs:
        return {}
    departments = env["product.public.category"].sudo().search([("grove_node_kind", "=", "department")])
    return {_category_slug(dept): dept.name for dept in departments if _category_slug(dept) in slugs}


def _get_or_create_partner_categories(env, names):
    """Resolve tag names to res.partner.category ids, creating any missing ones.

    res.partner.category is a global (company-less) taxonomy, so a single tag
    is shared across tenants — the partner it hangs off is still company-scoped.
    Fetches all existing matches in one query, then creates only the gaps.
    """
    unique_names = list(dict.fromkeys(n for n in names if n))
    if not unique_names:
        return []
    Category = env["res.partner.category"].sudo()
    existing = Category.search([("name", "in", unique_names)])
    by_name = {cat.name: cat.id for cat in existing}
    for name in unique_names:
        if name not in by_name:
            by_name[name] = Category.create({"name": name}).id
    return [by_name[name] for name in unique_names]


def _mirror_builtin_utm(order, vals):
    """Mirror source / medium / campaign onto Odoo's built-in utm.mixin m2o fields.

    No-op on a build that doesn't expose the utm fields on sale.order (guarded by
    a field-presence check, not a hard dependency). Reuses an existing utm record
    case-insensitively — so the seeded "Email" medium absorbs our lowercased
    "email" rather than spawning a duplicate — and only creates one when none
    matches. Keeps native Odoo UTM pivots in step with the dedicated Char fields;
    best-effort, so a utm write never fails an order.

    utm.source / utm.medium / utm.campaign carry a UNIQUE(name) constraint, so two
    concurrent checkouts introducing the same brand-new source would both find
    nothing, both create, and the loser's INSERT would raise an IntegrityError
    that poisons the whole checkout transaction (GOL-4208). The create is flushed
    inside a savepoint so the collision rolls back only the savepoint, not the
    order; the loser then re-reads the row the winner committed.
    """
    for field, utm_model, m2o in order_attribution.UTM_MIRROR:
        name = vals.get(field)
        if not name or m2o not in order._fields:
            continue
        Model = order.env[utm_model].sudo()
        record = Model.search([("name", "=ilike", name)], limit=1)
        if not record:
            try:
                with order.env.cr.savepoint():
                    record = Model.create({"name": name})
                    order.env.flush_all()
            except psycopg2.IntegrityError:
                record = Model.search([("name", "=ilike", name)], limit=1)
        if record:
            order[m2o] = record.id


def _apply_order_attribution(order, payload):
    """Stamp validated storefront attribution onto a freshly-created sale.order.

    Shared by POST /orders and POST /checkout/session via _create_draft_order, so
    both entry points capture attribution identically. Entirely best-effort: a
    bad payload writes nothing, and any failure is swallowed so attribution can
    never fail an order (GOL-4077). Returns the dict it wrote, for the caller's
    tests / logs.
    """
    vals = order_attribution.sanitize_attribution(payload)
    if not vals:
        return {}
    try:
        order.write(vals)
        _mirror_builtin_utm(order, vals)
    except Exception:  # noqa: BLE001 — attribution capture is best-effort, never fatal
        _logger.warning("Order attribution capture failed for order %s", order.id, exc_info=True)
    return vals


def _log_newsletter_attribution(partner, source, attribution):
    """Record newsletter capture source + utm attribution as a chatter note.

    A non-destructive audit trail that needs no schema change. Only posts when
    there is something to record, and swallows errors so an attribution log
    failure never fails an otherwise-successful opt-in (best-effort by design).
    """
    if not source and not attribution:
        return
    lines = ["<b>Newsletter opt-in</b>"]
    if source:
        lines.append(f"Source: {source}")
    if isinstance(attribution, dict):
        for key in sorted(attribution):
            value = attribution[key]
            if isinstance(value, (str, int, float)) and str(value).strip():
                lines.append(f"{key}: {value}")
    try:
        partner.sudo().message_post(body="<br/>".join(lines))
    except Exception:  # noqa: BLE001 — audit log is best-effort, never fatal
        _logger.warning("newsletter attribution log failed for partner %s", partner.id, exc_info=True)


# ── Newsletter list of record: subscription + token + welcome (GOL-3454) ──────

# A repeat subscribe inside this window reuses the contact and does NOT fire a
# second welcome email (Josh 2026-10-20, §3: "no second welcome within a short
# window"). A fresh list added after the window does earn a new welcome.
NEWSLETTER_WELCOME_WINDOW = timedelta(hours=24)

# Scope string for the per-contact unsubscribe/preferences HMAC. Changing it
# invalidates every link already in the wild.
_NEWSLETTER_TOKEN_SCOPE = "grove-newsletter-contact"


def _newsletter_list_record(env, key):
    """Resolve a list KEY to its seeded mailing.list, or an empty recordset."""
    try:
        return env.ref(f"grove_headless.mailing_list_{key}").sudo()
    except ValueError:
        return env["mailing.list"].sudo().browse()


def _newsletter_token(env, contact_id):
    """Stable, storage-free per-contact token for unsubscribe/preferences links.

    An HMAC over the contact id keyed by the database secret (``odoo.tools.hmac``)
    — the same primitive Odoo uses for its own unsubscribe links. No row to
    store and no GC cron to reap (Josh dropped the confirmation token entirely),
    yet the link is unforgeable and survives upgrades.
    """
    return tools.hmac(env(su=True), _NEWSLETTER_TOKEN_SCOPE, str(contact_id))


def _newsletter_contact_from_token(env, raw_id, token):
    """Return the mailing.contact for a (c, t) link pair, or None if it fails.

    Constant-time token comparison; a bad id or token yields None so callers
    can return an opaque error without leaking whether the contact exists.
    """
    if not raw_id or not token:
        return None
    try:
        contact_id = int(raw_id)
    except (TypeError, ValueError):
        return None
    if not tools.consteq(str(token), _newsletter_token(env, contact_id)):
        return None
    contact = env["mailing.contact"].sudo().browse(contact_id).exists()
    return contact or None


def _apply_newsletter_subscription(env, company, partner, email, name, list_keys):
    """Subscribe ``email`` to each list in ``list_keys`` and send one welcome.

    Returns ``(subscribed_keys, welcomed)``. Idempotent: an existing
    mailing.contact (matched on ``email_normalized``) is reused, an existing
    subscription is re-activated (``opt_out`` cleared) rather than duplicated,
    and the welcome is suppressed when the contact was welcomed inside
    :data:`NEWSLETTER_WELCOME_WINDOW`. A prior unsubscribe (blacklist) is
    honored: this unauthenticated route never lifts suppression or re-mails a
    previously opted-out address (that happens only on the token-gated
    preferences/unsubscribe routes).
    """
    normalized = tools.email_normalize(email) or email.strip().lower()
    Contact = env["mailing.contact"].sudo()
    Subscription = env["mailing.subscription"].sudo()

    # Honor a prior opt-out. This public route is authenticated only by the
    # shared storefront key, not by the mailbox owner, so a third party must
    # never re-subscribe, re-mail, or un-suppress an address that previously
    # unsubscribed (CAN-SPAM §5(a)(4)). For a blacklisted address we record the
    # intended keys for the response but make no durable consent change: leaving
    # the existing rows opted-out prevents a later token re-opt-in to one list
    # from silently reviving lists a stranger tried to add. Re-opt-in happens
    # only on the token-gated preferences route, which proves mailbox control.
    was_blacklisted = bool(normalized and env["mail.blacklist"].sudo().search([("email", "=", normalized)], limit=1))

    contact = Contact.search([("email_normalized", "=", normalized)], limit=1)
    if not contact:
        contact = Contact.create({"name": (name or email), "email": email})

    newly_active = False
    subscribed_keys = []
    for key in list_keys:
        mailing_list = _newsletter_list_record(env, key)
        if not mailing_list:
            continue
        subscribed_keys.append(key)
        if was_blacklisted:
            continue
        sub = Subscription.search([("contact_id", "=", contact.id), ("list_id", "=", mailing_list.id)], limit=1)
        if not sub:
            Subscription.create({"contact_id": contact.id, "list_id": mailing_list.id, "opt_out": False})
            newly_active = True
        elif sub.opt_out:
            sub.opt_out = False
            newly_active = True

    welcomed = False
    now = fields.Datetime.now()
    within_window = contact.grove_welcome_date and (now - contact.grove_welcome_date) < NEWSLETTER_WELCOME_WINDOW
    if subscribed_keys and newly_active and not within_window and not was_blacklisted:
        # The welcome is best-effort: the list membership above is the durable
        # subscription, so a mail-server hiccup must not cost us the signup or
        # the returned keys. Stamp the window only once the mail is queued.
        try:
            if _send_newsletter_welcome(env, company, contact, subscribed_keys):
                contact.grove_welcome_date = now
                welcomed = True
        except Exception:  # noqa: BLE001 — welcome email is best-effort
            _logger.warning("newsletter welcome send failed for contact %s", contact.id, exc_info=True)
    return subscribed_keys, welcomed


def _newsletter_preferences_state(env, contact):
    """Serialise a contact's per-list subscription state for the prefs page."""
    active_list_ids = set(contact.subscription_ids.filtered(lambda s: not s.opt_out).mapped("list_id").ids)
    lists = []
    for key in NEWSLETTER_LIST_KEYS:
        mailing_list = _newsletter_list_record(env, key)
        if not mailing_list:
            continue
        lists.append({"key": key, "name": mailing_list.name, "subscribed": mailing_list.id in active_list_ids})
    blacklisted = bool(
        contact.email_normalized
        and env["mail.blacklist"].sudo().search([("email", "=", contact.email_normalized)], limit=1)
    )
    return {"email": contact.email, "blacklisted": blacklisted, "lists": lists}


def _apply_newsletter_preferences(env, contact, desired):
    """Apply a ``{key: bool}`` preference map to a contact's subscriptions.

    Creates a subscription row for a newly-enabled list, flips ``opt_out`` for
    the rest. Unsubscribing from every list blacklists the email; enabling any
    list lifts the blacklist.
    """
    Subscription = env["mailing.subscription"].sudo()
    for key, want in desired.items():
        mailing_list = _newsletter_list_record(env, key)
        if not mailing_list:
            continue
        sub = Subscription.search([("contact_id", "=", contact.id), ("list_id", "=", mailing_list.id)], limit=1)
        if sub:
            sub.opt_out = not want
        elif want:
            Subscription.create({"contact_id": contact.id, "list_id": mailing_list.id, "opt_out": False})

    normalized = contact.email_normalized
    if normalized:
        any_active = bool(contact.subscription_ids.filtered(lambda s: not s.opt_out))
        if any_active:
            env["mail.blacklist"].sudo()._remove(normalized)
        else:
            env["mail.blacklist"].sudo()._add(normalized)


# ── Newsletter: self-contained browser pages for the token-gated links ────────
# A human who clicks the "unsubscribe" / "manage your preferences" link in the
# welcome email lands here in a browser. These render a minimal, self-contained
# HTML page (no storefront route, no external assets) so the visible link in the
# email actually works without JS (GOL-3808). All dynamic values are escaped via
# ``Markup.format``; the static CSS is pre-wrapped in ``Markup`` because it
# contains ``{ }`` that would otherwise be read as format fields.
_NEWSLETTER_PAGE_CSS = Markup(
    "body{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;"
    "background:#f6f5f0;color:#2b2b2b;margin:0;padding:1.5rem;line-height:1.5}"
    ".card{max-width:32rem;margin:2rem auto;background:#fff;border-radius:12px;"
    "padding:1.75rem 2rem;box-shadow:0 1px 4px rgba(0,0,0,.08)}"
    "h1{font-size:1.25rem;margin:0 0 1rem}"
    "ul{list-style:none;padding:0;margin:1rem 0}li{padding:.35rem 0}"
    "button{background:#3d5a3d;color:#fff;border:0;border-radius:8px;"
    "padding:.6rem 1.1rem;font-size:1rem;cursor:pointer;margin-top:.5rem}"
    "a{color:#3d5a3d}.muted{color:#777;font-size:.85rem}"
)


def _newsletter_page(title, inner):
    """Wrap page ``inner`` (trusted markup) in a minimal HTML document."""
    return (
        Markup(
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex"><title>'
        )
        + Markup(html.escape(title))
        + Markup("</title><style>")
        + _NEWSLETTER_PAGE_CSS
        + Markup('</style></head><body><div class="card">')
        + inner
        + Markup("</div></body></html>")
    )


def _newsletter_error_page(message):
    inner = Markup("<h1>Link problem</h1><p>{msg}</p>").format(msg=message)
    return _newsletter_page("Link problem", inner)


def _newsletter_unsubscribe_page(env, contact):
    """GET page for the unsubscribe link: show state + a POST-back button."""
    state = _newsletter_preferences_state(env, contact)
    rows = Markup("").join(
        Markup("<li>{mark} {name}</li>").format(
            mark="✓" if row["subscribed"] else "—",
            name=row["name"],
        )
        for row in state["lists"]
    )
    prefs_link = "/grove/api/v1/newsletter/preferences?c={c}&t={t}".format(
        c=contact.id, t=_newsletter_token(env, contact.id)
    )
    inner = (
        Markup("<h1>Unsubscribe</h1>")
        + Markup("<p>Managing email for <strong>{email}</strong>.</p>").format(email=state["email"])
        + Markup("<p>You're currently subscribed to:</p><ul>")
        + rows
        + Markup("</ul>")
        + Markup('<form method="post" action="/grove/api/v1/newsletter/unsubscribe">')
        + Markup('<input type="hidden" name="c" value="{c}">').format(c=str(contact.id))
        + Markup('<input type="hidden" name="t" value="{t}">').format(t=_newsletter_token(env, contact.id))
        + Markup('<button type="submit">Unsubscribe from everything</button></form>')
        + Markup('<p class="muted">Prefer to keep some lists? <a href="{url}">Manage your preferences</a>.</p>').format(
            url=prefs_link
        )
    )
    return _newsletter_page("Unsubscribe", inner)


def _newsletter_unsubscribed_page(env, contact):
    """Confirmation page shown after the unsubscribe button POSTs back."""
    prefs_link = "/grove/api/v1/newsletter/preferences?c={c}&t={t}".format(
        c=contact.id, t=_newsletter_token(env, contact.id)
    )
    inner = (
        Markup("<h1>You've been unsubscribed</h1>")
        + Markup("<p><strong>{email}</strong> has been removed from all of our email.</p>").format(
            email=contact.email or ""
        )
        + Markup(
            '<p class="muted">Changed your mind? <a href="{url}">Manage your preferences</a> to resubscribe.</p>'
        ).format(url=prefs_link)
    )
    return _newsletter_page("Unsubscribed", inner)


def _newsletter_preferences_page(env, contact, saved=False):
    """GET/POST page for the preferences link: per-list checkbox form."""
    state = _newsletter_preferences_state(env, contact)
    checkboxes = Markup("").join(
        Markup('<li><label><input type="checkbox" name="list_{key}"{checked}> {name}</label></li>').format(
            key=row["key"],
            checked=Markup(" checked") if row["subscribed"] else Markup(""),
            name=row["name"],
        )
        for row in state["lists"]
    )
    keys = ",".join(row["key"] for row in state["lists"])
    saved_banner = Markup('<p class="muted">Your preferences have been saved.</p>') if saved else Markup("")
    inner = (
        Markup("<h1>Email preferences</h1>")
        + saved_banner
        + Markup("<p>Choose which emails <strong>{email}</strong> receives:</p>").format(email=state["email"])
        + Markup('<form method="post" action="/grove/api/v1/newsletter/preferences"><ul>')
        + checkboxes
        + Markup("</ul>")
        + Markup('<input type="hidden" name="c" value="{c}">').format(c=str(contact.id))
        + Markup('<input type="hidden" name="t" value="{t}">').format(t=_newsletter_token(env, contact.id))
        + Markup('<input type="hidden" name="keys" value="{keys}">').format(keys=keys)
        + Markup('<button type="submit">Save preferences</button></form>')
    )
    return _newsletter_page("Email preferences", inner)


def _send_newsletter_welcome(env, company, contact, subscribed_keys):
    """Send the single-opt-in welcome email. Returns True if it was queued.

    Transactional (sent through the existing per-company mail server, NOT the
    bulk ``news.<brand>`` server — §3/§6), carrying RFC 8058 one-click
    unsubscribe headers so the welcome itself is unsubscribable. The CAN-SPAM
    footer address is rendered from ``res.company`` (§5), never hard-coded.

    COPY PENDING GOL-3456: the body/subject wording and consent copy are drafted
    on GOL-3456 (privacy notice attached there). The structure here — list
    names, company postal address, one-click unsubscribe — is final; swap the
    marked strings for the approved copy when GOL-3456 lands.
    """
    if not contact.email:
        return False
    base_url = env["ir.config_parameter"].sudo().get_param("web.base.url", "")
    token = _newsletter_token(env, contact.id)
    unsubscribe_url = f"{base_url}/grove/api/v1/newsletter/unsubscribe?c={contact.id}&t={token}"
    preferences_url = f"{base_url}/grove/api/v1/newsletter/preferences?c={contact.id}&t={token}"

    list_names = []
    for key in subscribed_keys:
        mailing_list = _newsletter_list_record(env, key)
        if mailing_list:
            list_names.append(mailing_list.name)
    names_html = ", ".join(html.escape(n) for n in list_names) or "the Grove newsletter"

    footer = _company_can_spam_address(company)
    # --- COPY PENDING GOL-3456 (interim) ---------------------------------
    subject = f"Welcome to {html.escape(company.name or 'the Grove')}"
    body = Markup(
        "<p>Thanks for subscribing. You're now on: <strong>{names}</strong>.</p>"
        '<p>You can <a href="{prefs}">manage your preferences</a> or '
        '<a href="{unsub}">unsubscribe</a> at any time.</p>'
        '<hr/><p style="color:#888;font-size:12px">{footer}</p>'
    ).format(
        names=Markup(names_html),
        prefs=Markup(html.escape(preferences_url, quote=True)),
        unsub=Markup(html.escape(unsubscribe_url, quote=True)),
        footer=Markup(footer),
    )
    # ---------------------------------------------------------------------

    headers = {
        "List-Unsubscribe": f"<{unsubscribe_url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }
    mail = (
        env["mail.mail"]
        .sudo()
        .create(
            {
                "subject": subject,
                "body_html": body,
                "email_to": contact.email,
                "auto_delete": True,
                "headers": repr(headers),
                **mail_from_vals(env, company),
            }
        )
    )
    mail.send(raise_exception=False)
    return True


def _company_can_spam_address(company):
    """One-line HTML CAN-SPAM postal footer from a res.company (GOL-3454 §5).

    The address lives on the company record (2291 Armstrong Road, Summersville,
    WV 26651 on companies 1/2/3) so a correction there flows to every mailing;
    nothing is hard-coded here.
    """
    if not company:
        return ""
    parts = [company.name, company.street, company.street2]
    locality = " ".join(
        p for p in [company.city, company.state_id.code if company.state_id else "", company.zip] if p
    ).strip()
    if locality:
        parts.append(locality)
    return html.escape(", ".join(p for p in parts if p))


def _partner_vals_from_payload(env, contact, address):
    """Build res.partner write/create vals from contact + address dicts."""
    vals = {
        "name": contact.get("name"),
        "email": contact.get("email"),
        "phone": contact.get("phone") or False,
    }
    if not address:
        return vals

    vals.update(
        {
            "street": address.get("street") or False,
            "street2": address.get("street2") or False,
            "city": address.get("city") or False,
            "zip": address.get("zip") or False,
        }
    )

    country_code = (address.get("country") or "").upper()
    if country_code:
        country = env["res.country"].sudo().search([("code", "=", country_code)], limit=1)
        if country:
            vals["country_id"] = country.id
            raw_state = (address.get("state") or "").strip()
            if raw_state:
                # Resolve the ship-to state robustly: a US state given as a full
                # name ("Ohio") or odd case must still bind to res.country.state,
                # or partner.state_id stays empty and downstream billing (shipping
                # zone, WV-nexus tax) + label buying all mis-fire. Canonicalize US
                # input to its 2-letter code; otherwise fall back to a
                # case-insensitive exact match on code or name.
                canonical = canonical_state_code(raw_state) if country_code == "US" else None
                if canonical:
                    domain = [("country_id", "=", country.id), ("code", "=", canonical)]
                else:
                    domain = [
                        ("country_id", "=", country.id),
                        "|",
                        ("code", "=ilike", raw_state),
                        ("name", "=ilike", raw_state),
                    ]
                state = env["res.country.state"].sudo().search(domain, limit=1)
                if state:
                    vals["state_id"] = state.id
    return vals


SHIPPING_PRODUCT_CODE = "GROVE-SHIP"


def _farm_pickup_zip(env, company):
    """Origin ZIP that keys the bareroot mailing window for FARM-PICKUP orders
    (GOL-1669).

    Farm pickup lifts trees on the farm, so the USDA hardiness zone that decides
    when a bareroot line can be filled must come from the FARM's ZIP, never the
    customer's — a warm-zone (say zone 8) buyer collecting at our zone-6 farm is
    bound by when WE can lift, not by their home zone's later window.

    Sourced from the pickup warehouse address (``stock.warehouse.partner_id.zip``)
    so a second farm binds its own origin without a code change; falls back to the
    company partner ZIP and finally the admin-editable ``grove_headless.farm_pickup_zip``
    system parameter (seeded to 26651 / Summersville WV in module data). Returns a
    stripped ZIP string, or None if nothing is configured — callers stay
    conservative on None (``ship_options`` treats an unknown ZIP as not-shippable).
    """
    warehouse = env["stock.warehouse"].sudo()
    wh = warehouse.search([("company_id", "=", company.id)], limit=1) if company else warehouse.browse()
    for candidate in (
        wh.partner_id.zip if wh and wh.partner_id else None,
        company.partner_id.zip if company and company.partner_id else None,
        env["ir.config_parameter"].sudo().get_param("grove_headless.farm_pickup_zip"),
    ):
        candidate = (candidate or "").strip()
        if candidate:
            return candidate
    return None


def _get_shipping_product(env, company):
    """Find (or lazily create) the service product the shipping charge rides on.

    Scoped per-company so each tenant's order carries its own shipping SKU.
    Only ever runs once the zone table is configured — until then
    `_apply_shipping_line` returns before reaching here.

    The SKU is created with the company's WV 6% state tax explicitly (GOL-2449):
    shipping is taxable at the same rate as goods for a WV shipment, and an
    untaxed create would otherwise inherit whatever company default was in place
    (the demo 15% on prod). A SKU that predates this fix — or that inherited the
    wrong company's tax — is repaired on read so every shipment prices shipping
    at 6%. Out-of-state orders are stripped later by `_apply_destination_tax`.
    """
    Product = env["product.product"].sudo().with_company(company)
    product = Product.search(
        [
            ("default_code", "=", SHIPPING_PRODUCT_CODE),
            ("company_id", "in", [company.id, False]),
        ],
        limit=1,
    )
    state = _get_company_wv_state_tax(env, company)
    if not product:
        product = Product.create(
            {
                "name": "Shipping",
                "default_code": SHIPPING_PRODUCT_CODE,
                "type": "service",
                "list_price": 0.0,
                "sale_ok": True,
                "purchase_ok": False,
                "company_id": company.id,
                "taxes_id": [(6, 0, state.ids)],
            }
        )
    elif set(product.taxes_id.ids) != set(state.ids):
        product.taxes_id = [(6, 0, state.ids)]
    return product


def _apply_shipping_line(env, order, shipping, company):
    """Add a shipping charge line to `order` from the tiered zone table.

    Returns the applied shipping charge (float) or ``None`` when no line was
    added. Fail-safe: returns None without adding a line when no rate is
    configured for the destination or any line's tier — never a guessed
    charge. The caller enforces the no-$0-shipping circuit breaker (GOL-1036
    defect 2) off this return value. The ship-to state is canonicalized to its
    2-letter code first, so a green-list state supplied as a full name ("Ohio")
    or in odd case is priced instead of silently dropped.
    """
    state = canonical_state_code((shipping or {}).get("state"))
    if not state:
        return None
    items = [
        (
            line.product_id.grove_effective_shipping_tier
            or line.product_id.product_tmpl_id.grove_shipping_tier
            or "potted",
            int(line.product_id.product_tmpl_id.grove_tree_length or "20"),
            line.product_uom_qty,
        )
        for line in order.order_line
        if not line.display_type and line.product_id
    ]
    if not items:
        return None
    mode = packing_mode(_date.today(), dormancy_window(env))
    # Live-ZIP quotes (GOL-3927, spec §5), default off. With the flag off this
    # branch never runs and the charge is the code zone table byte-for-byte.
    if live_quote.live_quotes_enabled(env):
        return _apply_live_shipping_line(env, order, shipping, state, items, mode, company)
    charge = compute_order_shipping(state, items, mode)
    if charge is None:
        # A destination outside the 32-state green list legitimately gets no
        # shipping line. But a *green* state that still can't be priced means a
        # rate-table gap is silently under-billing a customer we do ship to —
        # surface that rather than swallow it. The caller's circuit breaker
        # (GOL-1036 defect 2) turns this None into a hard error for a shipped
        # order so it can never reach Stripe with $0 shipping.
        if zone_for_state(state) is not None:
            _logger.warning(
                "grove_headless: shipping line dropped for order %s to green-list state %s "
                "(no rate for one or more line tiers) — customer under-billed for shipping",
                order.name,
                state,
            )
        return None

    return _add_shipping_line(env, order, charge, state, company)


def _add_shipping_line(env, order, charge, state, company):
    """Write the GROVE-SHIP line with the WV state tax forced (GOL-2449). Shared by
    the Box Engine path (`_apply_shipping_line`) and the Printify quote path (§5).

    Force the WV 6% state tax on the shipping line regardless of the product's tax
    data — shipping is taxable at the same rate as goods. For an out-of-state
    destination `_apply_destination_tax` strips it again right after this line is
    added.
    """
    product = _get_shipping_product(env, company)
    ship_line = (
        env["sale.order.line"]
        .sudo()
        .create(
            {
                "order_id": order.id,
                "product_id": product.id,
                "name": f"Shipping ({state})",
                "product_uom_qty": 1.0,
                "price_unit": charge,
            }
        )
    )
    wv_state = _get_company_wv_state_tax(env, company)
    if set(ship_line.tax_ids.ids) != set(wv_state.ids):
        ship_line.tax_ids = [(6, 0, wv_state.ids)]
    order.invalidate_recordset(["amount_untaxed", "amount_tax", "amount_total"])
    return charge


def _packed_box_weight(pb, mode):
    """Real packed billable weight (lb) of one ``PackedBox`` — what the live
    quote is priced at (spec §5: tare + trees × lb/tree)."""
    if pb.tier == "potted":
        return potted_billable_weight_lb(pb.box_id, pb.count)
    return billable_weight_lb(pb.box_id, pb.count, mode)


def _zip_area_rate(env, dest_zip, box_id):
    """The nightly ZIP-area table's ``highest`` for this 3-digit prefix + box, or
    None. The model is card 2 (GOL-3928, rollout step 2); until it exists this
    level of the chain is simply absent and the quote falls through to the zone
    table — the step-1 behaviour."""
    if not dest_zip or "grove.shipping.zip.rate" not in env:
        return None
    prefix = str(dest_zip).strip()[:3]
    if len(prefix) < 3:
        return None
    row = env["grove.shipping.zip.rate"].sudo().search([("prefix", "=", prefix), ("box_id", "=", box_id)], limit=1)
    return row.highest if row else None


def _apply_live_shipping_line(env, order, shipping, state, items, mode, company):
    """Price checkout shipping through the live -> ZIP-area -> zone fallback chain
    (GOL-3927, spec §5) and record the level used on the order.

    Each packed box is quoted live at its real packed weight; a miss falls back to
    the ZIP-area table (card 2), then the code zone table. Carrier-cost only per
    box; the flat $2.50-per-tree-order handling is added ONCE — but only when at
    least one box was priced off a carrier-only level (live / ZIP-area), because
    the code zone table already bakes the handling into each cell. A cart that
    falls all the way back to the zone table therefore charges exactly the zone
    total (never under-charges), the same number the flag-off path produces.

    Fail-safe mirrors ``_apply_shipping_line``: an unpriceable cart adds no line.
    """
    plan = pack_for_state(state, items, mode)
    if not plan:
        if zone_for_state(state) is not None:
            _logger.warning(
                "grove_headless: live shipping line dropped for order %s to green-list state %s "
                "(cart could not be packed/priced) — customer under-billed for shipping",
                order.name,
                state,
            )
        return None

    dest_zip = (shipping or {}).get("zip")
    resolved = []
    for pb in plan:
        weight_lb = _packed_box_weight(pb, mode)
        live = live_quote.quote_box(env, dest_zip, pb.box_id, weight_lb) if dest_zip else None
        resolved.append(
            live_quote_chain.resolve_box(
                pb.box_id,
                weight_lb,
                live=live,
                zip_area=_zip_area_rate(env, dest_zip, pb.box_id),
                zone=box_rate(state, pb.box_id),
            )
        )
    oq = live_quote_chain.quote_boxes(resolved)
    if oq is None:
        if zone_for_state(state) is not None:
            _logger.warning(
                "grove_headless: live shipping line dropped for order %s to green-list state %s "
                "(no rate at any chain level for one or more boxes) — customer under-billed",
                order.name,
                state,
            )
        return None

    any_carrier_only = any(
        b.source in (live_quote_chain.SOURCE_LIVE, live_quote_chain.SOURCE_ZIP_AREA) for b in oq.boxes
    )
    handling = _order_handling_fee(env, order) if any_carrier_only else 0.0
    charge = round(oq.carrier_total + handling, 2)

    order.sudo().write(
        {
            "grove_shipping_source": oq.source,
            "grove_shipping_fallback_reason": ("; ".join(oq.fallback_reasons)[:120] or False),
            "grove_shipping_quote_detail": json.dumps(
                [
                    {
                        "box_id": b.box_id,
                        "weight_lb": b.weight_lb,
                        "price": b.price,
                        "source": b.source,
                        "service": b.service,
                        "service_title": b.service_title,
                    }
                    for b in oq.boxes
                ]
            ),
        }
    )
    env["grove.shipping.quote.event"].sudo().log_order(order, dest_zip, oq.boxes)
    return _add_shipping_line(env, order, charge, state, company)


# ── Printify merch checkout (spec 2026-10-13-printify-merch-design.md §5) ──
PRINTIFY_MIXED_CART_MESSAGE = "Shirts check out separately from trees."
PRINTIFY_DESTINATION_MESSAGE = "Shirts ship to the 50 US states and DC."
PRINTIFY_SHIPPING_UNAVAILABLE = "Shipping is temporarily unavailable. Try again in a few minutes."
PRINTIFY_PICKUP_MESSAGE = "Shirts ship to you. Farm pickup isn't available for them."
PRINTIFY_FRACTIONAL_QTY_MESSAGE = "Shirts are sold in whole units. Enter a whole number quantity."


def _printify_address(contact, shipping, state):
    name = (contact.get("name") or "").strip()
    first, _, last = name.partition(" ")
    return {
        "first_name": first or name,
        "last_name": last or first or name,
        "email": contact.get("email") or "",
        "phone": contact.get("phone") or "",
        "country": "US",
        "region": state,
        "address1": shipping.get("street") or "",
        "address2": shipping.get("street2") or "",
        "city": shipping.get("city") or "",
        "zip": shipping.get("zip") or "",
    }


# Printify's shipping.json validates a complete address (first/last name,
# address1, city, phone) and 400s otherwise, but the rate depends only on
# country, region and ZIP. The pre-checkout quote knows just state + ZIP, so the
# rest carry placeholders. /checkout/session always quotes with the shopper's
# real address via _printify_address.
_PRINTIFY_QUOTE_PLACEHOLDERS = {
    "first_name": "Shipping",
    "last_name": "Quote",
    "address1": "Address pending",
    "city": "City pending",
    "phone": "0000000000",
}


def _printify_quote_address(shipping, state):
    address = _printify_address({}, shipping, state)
    for field, placeholder in _PRINTIFY_QUOTE_PLACEHOLDERS.items():
        if not address[field]:
            address[field] = placeholder
    return address


def _printify_line_items(order):
    return [
        {
            "product_id": line.product_id.product_tmpl_id.printify_product_id,
            "variant_id": line.product_id.printify_variant_id,
            "quantity": int(line.product_uom_qty),
        }
        for line in order.order_line
        if not line.display_type
        and line.product_id
        and line.product_id.product_tmpl_id.grove_fulfillment_route == "printify"
    ]


def _printify_quote(line_items, address):
    token = os.environ.get("PRINTIFY_API_TOKEN", "")
    shop_id = os.environ.get("PRINTIFY_SHOP_ID", "")
    if not token or not shop_id:
        raise printify_client.PrintifyError("Printify is not configured on this server")
    return printify_client.calculate_shipping(token, shop_id, line_items, address)


_PRINTIFY_QUOTE_TTL = 180  # seconds
_printify_quote_cache: dict = {}


def _printify_quote_cached(line_items, address):
    """Memoize the live Printify shipping quote briefly, keyed by (region, ZIP,
    lines), so the storefront's repeated /checkout/quote polls for the same cart
    and destination don't hit Printify on every keystroke (GOL-3314 review
    2026-10-14). Best-effort and per-worker; /checkout/session always takes a
    fresh authoritative quote (via _printify_quote) before charging."""
    key = (
        address.get("region") or "",
        address.get("zip") or "",
        tuple(sorted((li["product_id"], li["variant_id"], li["quantity"]) for li in line_items)),
    )
    now = time.monotonic()
    hit = _printify_quote_cache.get(key)
    if hit and now - hit[0] < _PRINTIFY_QUOTE_TTL:
        return hit[1]
    amount = _printify_quote(line_items, address)
    _printify_quote_cache[key] = (now, amount)
    return amount


# Printify sends the HMAC-SHA256 of the raw body as ``X-Pfy-Signature: sha256=...``
# (developers.printify.com, Webhooks; confirmed 2026-10-13). A shipment event only
# names the order, so the handler fetches the full order for shipment details and
# never depends on the event's own shipment fields.
PRINTIFY_SIGNATURE_HEADER = "X-Pfy-Signature"
_PRINTIFY_STATE_RANK = {"in_production": 1, "shipped": 2, "delivered": 3}


def _printify_set_state(order, state):
    """Never move a Printify state backwards (delivered stays delivered).

    canceled / on_hold are terminal signals that always apply (an order can be
    canceled after it was in production); the shipped/delivered ladder only ever
    advances so a late shipment:created after a delivered event can't regress it.
    """
    current = _PRINTIFY_STATE_RANK.get(order.printify_state or "", 0)
    if _PRINTIFY_STATE_RANK.get(state, 0) >= current or state in ("canceled", "on_hold"):
        order.sudo().write({"printify_state": state})


def _handle_printify_event(env, event):
    """Fold a Printify webhook event into the order (spec §7). Returns the action
    taken ("in_production" | "transit" | "delivered" | "canceled" | "on_hold" |
    "ignored"), for the route and tests."""
    kind = event.get("type") or ""
    resource = event.get("resource") or {}
    order = env["sale.order"].sudo().search([("printify_order_id", "=", str(resource.get("id") or ""))], limit=1)
    if not order:
        return "ignored"
    if kind == "order:sent-to-production":
        _printify_set_state(order, "in_production")
        return "in_production"
    if kind in ("order:shipment:created", "order:shipment:delivered"):
        token = os.environ.get("PRINTIFY_API_TOKEN", "")
        shop_id = os.environ.get("PRINTIFY_SHOP_ID", "")
        shipments = printify_client.get_order(token, shop_id, order.printify_order_id).get("shipments") or []
        numbers = [s.get("number") for s in shipments if s.get("number")]
        carriers = [(s.get("carrier") or "").upper() for s in shipments if s.get("number")]
        # Tracking numbers / carriers FIRST, then the shipment-email path (spec
        # §7). Guarded so a redelivery with the same tracking is a no-op write.
        if numbers and order.grove_tracking_numbers != "\n".join(numbers):
            order.sudo().write(
                {"grove_tracking_numbers": "\n".join(numbers), "grove_shipping_carriers": "\n".join(carriers)}
            )
        status = "delivered" if kind == "order:shipment:delivered" else "transit"
        _apply_delivery_status(env, order, status, "\n".join(numbers), source="printify")
        _printify_set_state(order, "delivered" if status == "delivered" else "shipped")
        return status
    if kind == "order:updated":
        data = resource.get("data") or {}
        status = data.get("status") or ""
        if status == "canceled":
            # Provider out of stock, address rejected, admin cancel — Printify
            # names the reason on the event when it has one (spec §7).
            reason = data.get("reason") or data.get("cancel_reason") or "canceled"
            return _printify_cancel_order(env, order, reason)
        if status == "on-hold":
            _printify_set_state(order, "on_hold")
            _notify_discord(
                f":warning: Printify put {order.name} on hold. Check the Printify dashboard.", channel="shipping"
            )
            return "on_hold"
    return "ignored"


# printify_state values that mean Printify has already committed the order to
# print; a cancel at or after this point is NOT auto-refunded (Josh 2026-10-14)
# because the merch may already have been produced or shipped.
_PRINTIFY_NO_REFUND_STATES = ("in_production", "shipped", "delivered")


def _printify_cancel_order(env, order, reason):
    """Handle a Printify-side order cancellation (spec §7 + Josh 2026-10-14).

    A cancel on a PAID, not-yet-in-production order is auto-refunded in full, the
    sale order is cancelled, the customer gets a short branded apology, and ops
    is pinged on Discord. A cancel once the order is in production/shipped is
    never auto-refunded (the merch may already exist) — ops is alerted to handle
    it by hand. Printify lines are non-storable, so there is no tree stock to
    restore in any branch.

    Idempotent two ways: a refund id already recorded on the order short-circuits
    a redelivered webhook, and the Stripe refund carries an Idempotency-Key keyed
    on the order + payment intent so a redelivery that races the first write
    still only refunds once. Returns "canceled" (refunded / already handled /
    refund failed), "canceled_in_production" (alert only), or "canceled_unpaid".
    """
    reason = reason or "canceled"
    # Already refunded (redelivered webhook): never refund or email a second time.
    if order.printify_refund_id:
        return "canceled"
    # In production / shipped: do not auto-refund, alert for manual handling.
    if order.printify_state in _PRINTIFY_NO_REFUND_STATES:
        _printify_set_state(order, "canceled")
        _notify_discord(
            f":rotating_light: Printify cancelled {order.name} ({reason}) after it went to "
            f"production/shipping. No auto-refund issued; review and refund by hand.",
            channel="shipping",
        )
        return "canceled_in_production"
    paid = order.grove_checkout_status in ("paid", "deposit_paid", "settled")
    payment_intent = order.grove_stripe_payment_intent
    if not paid or not payment_intent:
        # Checkout never completed a charge: cancel the order, nothing to refund.
        _printify_set_state(order, "canceled")
        _grove_cancel_sale_order(order)
        _notify_discord(
            f":warning: Printify cancelled {order.name} ({reason}); order was unpaid, no refund needed.",
            channel="shipping",
        )
        return "canceled_unpaid"
    # The payment_intent lives in the account that charged it, so the refund must
    # use that same tenant's key (GOL-1766). The order carries its originating
    # website, so resolve the tenant from it rather than the ambient env.
    tenant = order.website_id.grove_tenant_slug() if order.website_id else None
    secret_key = _tenant_secret_key(tenant)
    refunded = False
    try:
        refund = stripe_gateway.create_refund(
            secret_key,
            payment_intent,
            reason="requested_by_customer",
            metadata={"order_ref": order.name, "reason": f"printify_cancel:{reason}"},
            idempotency_key=f"printify-cancel-refund:{order.name}:{payment_intent}",
        )
        order.sudo().write({"printify_refund_id": refund.get("id") or payment_intent})
        refunded = True
    except stripe_gateway.StripeError as exc:
        _logger.error("Printify cancel refund failed for %s: %s", order.name, exc)
    _printify_set_state(order, "canceled")
    _grove_cancel_sale_order(order)
    if refunded:
        order.message_post(body=f"Printify cancelled this order ({reason}); payment refunded in full.")
        _notify_printify_cancel_customer(env, order)
        _notify_discord(
            f":warning: Printify cancelled {order.name} ({reason}); full refund issued.", channel="shipping"
        )
    else:
        order.message_post(body=f"Printify cancelled this order ({reason}); refund FAILED, needs manual action.")
        _notify_discord(
            f":rotating_light: Printify cancelled {order.name} ({reason}); refund FAILED, refund by hand.",
            channel="shipping",
        )
    return "canceled"


def _grove_cancel_sale_order(order):
    """Set a sale order to the cancelled state without the back-office wizard.

    Printify lines are non-storable services, so cancelling restores no tree
    stock (Josh 2026-10-14). Best-effort: a failure here must never break the
    webhook — the refund is already recorded on the order and in Stripe."""
    try:
        order.sudo().with_context(disable_cancel_warning=True)._action_cancel()
    except Exception:  # noqa: BLE001 — fall back to a direct state write
        _logger.warning(
            "Printify cancel: _action_cancel failed for %s; writing state directly", order.name, exc_info=True
        )
        try:
            order.sudo().write({"state": "cancel"})
        except Exception:  # noqa: BLE001
            _logger.exception("Printify cancel: could not cancel %s", order.name)


def _notify_printify_cancel_customer(env, order):
    """Short branded apology for a Printify-cancelled, fully-refunded order
    (Josh 2026-10-14). No em dashes. Best-effort: never fatal, the refund and
    chatter note stand on their own if outgoing mail is unconfigured."""
    email = order.partner_id.email
    if not email:
        return
    body = (
        f"<p>Hi {order.partner_id.name or 'there'},</p>"
        f"<p>We're sorry: your order {order.name} was cancelled and could not be printed, "
        f"so we have refunded your payment in full. The refund will appear on your original "
        f"payment method within a few business days.</p>"
        f"<p>If you have any questions, just reply to this email and we'll be glad to help.</p>"
        f"<p>Thank you,</p>"
        f"<p>Goldberry Grove</p>"
    )
    try:
        env["mail.mail"].sudo().create(
            {
                "subject": f"Your order {order.name} was cancelled and refunded",
                "email_to": email,
                **mail_from_vals(env, order.company_id),
                "body_html": body,
                "auto_delete": True,
            }
        ).send()
    except Exception:  # noqa: BLE001 — apology email is best-effort
        _logger.warning("Printify cancel apology email failed for %s", order.name, exc_info=True)


def _apply_destination_tax(env, order, shipping):
    """Strip EVERY sales tax from every line when the order ships out of state.

    The product default (hooks.setup_wv_sales_tax) puts the "WV State Sales Tax
    6%" tax on every line (GOL-2449: 6% state only, no municipal, no group),
    which is only lawful for a WV-destination shipment — Grove's sole sales-tax
    nexus. For any other ship-to state (e.g. Ohio) the destination tax is $0, so
    we remove ALL taxes from every line (goods and shipping), not only the
    WV-named ones. Matching on name alone (the pre-GOL-3074 behaviour) let a
    stray stock "15%" tax (account.tax id 6, left on a product or line) survive
    out of state and overcharge the customer at both checkout and the ship-time
    settlement recompute. Called after the shipping line is added so that line is
    de-taxed too when out of state.

    Ship-to state is canonicalized identically to the shipping path. If it can't
    be determined we conservatively leave the default WV tax in place rather than
    guess a zero-tax order.
    """
    dest = canonical_state_code((shipping or {}).get("state"))
    if dest is None or dest == WV_NEXUS_STATE:
        return
    changed = False
    for line in order.order_line:
        if line.display_type or not line.product_id:
            continue
        if line.tax_ids:
            line.tax_ids = [(5, 0, 0)]
            changed = True
    if changed:
        order.invalidate_recordset(["amount_untaxed", "amount_tax", "amount_total"])


def _partner_stripe_address(partner):
    """A res.partner's address as a Stripe address dict, empty keys dropped.
    Stripe Tax needs at least country + (state or postal_code)."""
    raw = {
        "line1": partner.street,
        "line2": partner.street2,
        "city": partner.city,
        "state": partner.state_id.code or None,
        "postal_code": partner.zip,
        "country": partner.country_id.code or "US",
    }
    return {k: v for k, v in raw.items() if v}


def _farm_stripe_address(env, company):
    """The WV farm address as a Stripe address dict, for PICKUP orders.

    A pickup order transacts at the farm, so Stripe Tax must tax it to WV —
    mirroring Odoo's WV-nexus rule (``_apply_destination_tax`` leaves WV tax on a
    pickup order). Sourced from the pickup warehouse / company partner, with WV +
    US + the farm ZIP guaranteed so the nexus state is charged even if the farm
    partner record is thin."""
    partner = None
    warehouse = env["stock.warehouse"].sudo().search([("company_id", "=", company.id)], limit=1) if company else None
    if warehouse and warehouse.partner_id:
        partner = warehouse.partner_id
    elif company and company.partner_id:
        partner = company.partner_id
    addr = _partner_stripe_address(partner) if partner else {}
    addr.setdefault("state", WV_NEXUS_STATE)
    addr.setdefault("country", "US")
    if "postal_code" not in addr:
        farm_zip = _farm_pickup_zip(env, company)
        if farm_zip:
            addr["postal_code"] = farm_zip
    return addr


def _stripe_ship_address(env, order):
    """The address Stripe Tax should tax against: the customer's shipping address
    for a SHIP order, the WV farm for a PICKUP order (GOL-2568)."""
    if order.grove_fulfillment == "pickup":
        return _farm_stripe_address(env, order.company_id)
    return _partner_stripe_address(order.partner_shipping_id or order.partner_id)


def _ensure_stripe_customer(env, order, secret_key):
    """Ensure a Stripe Customer carrying THIS order's ship-to, and return its id.

    Stripe Tax reads the destination from the Customer's shipping address (Josh's
    route, 2026-09-29: no shipping_address_collection — no double entry). Reused
    by email so a repeat buyer keeps one customer, its shipping refreshed to this
    order's address. Raises stripe_gateway.StripeError on failure so the caller's
    checkout path returns a clean 502 rather than silently charging $0 tax."""
    partner = order.partner_id
    shipping = {"name": partner.name or "", "address": _stripe_ship_address(env, order)}
    customer = stripe_gateway.ensure_customer(secret_key, email=partner.email, name=partner.name, shipping=shipping)
    return customer.get("id")


def _stripe_tax_code_for(product):
    """Stripe product tax code for a goods line (GOL-2568). Gift cards are
    non-taxable at sale (tax lands on redemption) so a product in a Gift Card
    category gets the gift-card code; everything else is General Tangible Goods.
    The storefront sells no gift cards today, so this is a forward-looking hook —
    plants always resolve to the goods code. Printify apparel uses the clothing
    code (spec 2026-10-13-printify-merch-design.md §5)."""
    if getattr(product, "grove_fulfillment_route", None) == "printify":
        return stripe_gateway.TAX_CODE_APPAREL
    categ = product.categ_id
    name = (getattr(categ, "complete_name", "") or categ.name or "").lower()
    if "gift card" in name:
        return stripe_gateway.TAX_CODE_GIFT_CARD
    return stripe_gateway.TAX_CODE_GOODS


def _stripe_tax_enabled(order):
    """True when Stripe Tax governs THIS order's sales tax (GOL-2568 cutover flag).

    Reads the per-tenant env flag ``GROVE_STRIPE_TAX_{TENANT}`` (``1``/``true``),
    keyed by the order's storefront tenant slug (``goldberry`` / ``ggg`` /
    ``nursery``) exactly like the ``SHIPPO_API_KEY`` / ``GROVE_PUBLISH_*``
    per-tenant env pattern. OFF is the default AND the rollback: every Stripe Tax
    branch (Customer + ``automatic_tax`` on the session, the dropped WV tax line,
    the webhook write-back, the settlement tax calculation) is skipped and the
    order keeps today's Odoo-computed WV tax line, byte for byte. Nursery flips on
    at Train #2 after the QA gate. An order with no resolvable tenant is treated
    as OFF — the safe, unchanged path."""
    tenant = order.website_id.grove_tenant_slug() if order.website_id else None
    if not tenant:
        return False
    val = (os.environ.get(f"GROVE_STRIPE_TAX_{tenant.upper()}") or "").strip().lower()
    return val in ("1", "true", "yes", "on")


def _order_tax_display(order):
    """The sales-tax figure the order summary / confirmation should SHOW (GOL-4144).

    After Stripe Tax has run for the order — the ``checkout.session.completed``
    write-back on a full charge, or the ship-time settlement on a deposit — the
    authoritative tax Stripe collected is recorded in ``grove_stripe_tax_amount``
    and ``grove_stripe_tax_recorded`` is flipped True. We surface THAT figure and
    mark it final. Before it exists (a draft/pending order, or the flag-OFF path
    where it is never written) we fall back to Odoo's computed ``amount_tax`` and
    flag it an ESTIMATE so the page labels it honestly.

    ``grove_stripe_tax_recorded`` — not ``grove_stripe_tax_amount`` being truthy —
    is the presence signal, because a legitimate out-of-WV charge records an
    authoritative **$0.00** that must read as final, not as a missing estimate.

    Returns ``{sales_tax, tax_is_estimate, tax_source}``; callers keep emitting the
    raw ``amount_tax`` key alongside for backward compatibility."""
    if order.grove_stripe_tax_recorded:
        return {
            "sales_tax": round(order.grove_stripe_tax_amount or 0.0, 2),
            "tax_is_estimate": False,
            "tax_source": "stripe",
        }
    return {
        "sales_tax": round(order.amount_tax or 0.0, 2),
        "tax_is_estimate": True,
        "tax_source": "odoo",
    }


def _format_payment_note(payment_method):
    """Render the chosen payment method as a human-readable order note.

    Real payment integration lands in a later sprint; for now we just record
    what the customer selected so staff can follow up.
    """
    if not payment_method:
        return False
    return f"Payment method requested: {payment_method}"


# Cap on the promo-code string accepted from the payload — defense-in-depth
# against an abusive bearer-API caller (the BFF bounds it too). Real loyalty
# codes are short; 64 is comfortably above any legitimate value.
MAX_PROMO_CODE = 64


def _apply_promo_code(order, code):
    """Apply a storefront promo/loyalty code to ``order`` via sale_loyalty.

    Thin wrapper kept for the /orders path and existing callers/tests; the code
    application itself lives in ``promotions.apply_code_reward`` (GOL-2431) so the
    preview endpoint and best-single-discount resolver share exactly one code
    path. Returns ``None`` on success or a shopper-facing error string; an invalid
    code is never silently ignored (GOL-2088).
    """
    return promotions.apply_code_reward(order, code)


def _write_bundle_substitution_note(kit_line, swaps, state_label):
    """Record a (precomputed) per-state component substitution signal on the order.

    Shared by the kit-BoM path (``_stamp_bundle_substitution``, GOL-2237) and the
    declared-component path (``grove_bundle_component_ids``, GOL-2952 item 1).
    When ``swaps`` is non-empty, posts an order chatter note, a printed
    ``line_note`` under the kit line, and accumulates onto
    ``sale.order.grove_substitution_note`` so the signal mirrors to the delivery
    transfer and prints on the slip the warehouse packs from (the chatter + SO
    line note stay on the sale order and never reach the picking). No-op when the
    destination needs no substitution. Takes swaps already computed by the caller
    so the compliance evaluation happens exactly once.
    """
    if not swaps:
        return
    note = bundle_substitution.packing_slip_note(swaps, state_label)
    order = kit_line.order_id
    order.message_post(body="<b>📦 Packing substitution</b><br/>" + html.escape(note).replace("\n", "<br/>"))
    order.order_line.create(
        {
            "order_id": order.id,
            "display_type": "line_note",
            "name": note,
            "sequence": (kit_line.sequence or 10) + 1,
        }
    )
    # Accumulate across bundle lines so an order with two substituting kits
    # carries both.
    prior = order.grove_substitution_note or ""
    order.grove_substitution_note = (prior + "\n\n" + note) if prior else note


def _stamp_bundle_substitution(kit_line, kit_bom, variant, dest, state_label):
    """Record the per-state component substitution signal for one kit-BoM bundle.

    Explodes the phantom BOM, works out which components must be swapped to ship
    the bundle into ``dest`` (canonical 2-letter state code), and — when any
    must — records it via ``_write_bundle_substitution_note`` so whoever packs
    the bundle ships the substituted components rather than the defaults
    (GOL-2237). No-op when the destination needs no substitution. Raises on a
    substitute-less data gap; the caller treats the whole signal as best-effort
    and logs. (Prod has zero ``mrp.bom``, so on prod this path is a no-op and the
    declared-component path below is what actually fires — GOL-2952 item 1.)
    """
    _boms, exploded = kit_bom.explode(variant, kit_line.product_uom_qty or 1)
    components = [
        (
            bom_line.product_id.product_tmpl_id.grove_botanical_name or "",
            bom_line.product_id.display_name,
        )
        for bom_line, _line_data in exploded
    ]
    swaps = bundle_substitution.swaps_for_state(components, dest)
    _write_bundle_substitution_note(kit_line, swaps, state_label)


def _declared_bundle_components(template):
    """``(botanical, label)`` pairs for a declared-composition bundle (GOL-2952 item 1).

    Component truth is each component template's OWN ``grove_botanical_name`` —
    already clean and single-sourced (GOL-2961) — never the bundle's own
    botanical string. A component with an empty/unparseable botanical is passed
    through unchanged (the engine leaves curated/unknown components as-is): only
    a NAMED restricted taxon can block or trigger a substitution.
    """
    return [(comp.grove_botanical_name or "", comp.name) for comp in template.grove_bundle_component_ids]


def _bundle_refusal_message(bundle_name, state_label):
    """Shopper-facing 400 when a declared bundle can't ship compliantly (GOL-2952).

    Said when ``swaps_for_state`` raised ``UnsatisfiableSubstitution``: a declared
    component is restricted into the destination and has no board-approved
    substitute that clears it. Same plain-English tone as the standalone
    carve-out block — the engine's refusal must reach the shopper, never a silent
    default-ship of a blocked taxon.
    """
    name = (bundle_name or "").strip() or "this bundle"
    return (
        f"We can't ship {name} to {state_label} — one of its plants is restricted there "
        "for plant-health compliance and we don't have an approved substitute for it. "
        "Choose farm pickup, or use “notify me” and we'll reach out if that changes."
    )


def _stamp_exempt_bundle_note(kit_line, state_label):
    """Manual-verify packing note for an exempt bundle with no kit BoM (GOL-2587).

    An admin-exempt "Bundle: …" line skips the per-line carve-out gate and has
    no phantom BOM on prod, so the GOL-2237 substitution engine can't tell the
    packer which components to swap for the destination state. Post a chatter
    note and a printed ``line_note`` under the kit line so whoever packs it
    verifies the components for ``state_label`` by hand. No-op-on-error is the
    caller's concern (best-effort).
    """
    note = f"COMPLIANCE: verify components for {state_label} by hand (no kit BoM)"
    order = kit_line.order_id
    order.message_post(body="<b>📦 Compliance check</b><br/>" + html.escape(note))
    order.order_line.create(
        {
            "order_id": order.id,
            "display_type": "line_note",
            "name": note,
            "sequence": (kit_line.sequence or 10) + 1,
        }
    )
    prior = order.grove_substitution_note or ""
    order.grove_substitution_note = (prior + "\n\n" + note) if prior else note


_SHIP_WAVES = ("fall", "spring")
_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _is_nursery_website(website):
    """True when ``website`` is the nursery tenant (At The Grove Nursery).

    The pre-order wave and potted-season rules are nursery business rules:
    ``grove_shipping_tier`` defaults to "potted" for every product, so applying
    them to the Goldberry / GGG storefronts would reject their carts after
    Oct 15. Tenant identity is the website, same as ``grove_tenant_slug``.
    """
    return bool(website) and website.grove_tenant_slug() == "nursery"


def _validate_ship_wave(
    env, payload, lines, fulfillment, zip_code, today, company=None, require_zone=True, website=None
):
    """Server-side pre-order wave / potted-season gate for ``_create_draft_order``.

    Returns ``(error_message, ship_wave)``; ``error_message`` is None when the
    cart passes, and ``ship_wave`` is the validated wave to store (None when the
    payload carried no ``ship_wave``).

    Nursery only: for any other tenant (``website`` not the nursery) every rule
    below is skipped and ``(None, None)`` is returned, so a stray ``ship_wave``
    is ignored and nothing is stored — EXCEPT the seed mixing refusal, which runs
    for every tenant (fail closed, GOL-3257).

    Always enforced (with or without ``ship_wave``): potted-tier lines only sell
    inside ``LEAFED_WINDOW`` (inclusive), and a cart never mixes a potted-tier
    line with a bareroot line. The wave checks apply only when the payload sends
    ``ship_wave``, so a legacy client keeps today's behaviour (nothing stored).
    ``fulfillment`` is "pickup" for farm pickup, anything else for ship.
    ``require_zone=False`` (the quote preview) skips ONLY the zone/open check for
    a ship cart that carries no ZIP yet.
    """
    real_lines = [
        line
        for line in lines
        if not line.display_type and line.product_id and line.product_id.product_tmpl_id.type != "service"
    ]
    tiers = {line.product_id.grove_effective_shipping_tier for line in real_lines}
    # Seed reservations check out on their own (GOL-3257 §6): refuse a cart that
    # mixes seeds with non-seed lines, or seeds from two harvest years. Checked
    # before the potted/bareroot gate so a seed+tree cart shows the seed copy,
    # and BEFORE the nursery short-circuit below so EVERY tenant gets it: the
    # seed bypass in _create_draft_order (green-list skip, compliance carve-out,
    # no shipping line, $1 deposit) must never be reachable by a mixed cart on
    # any storefront (fail closed, GOL-3257 security review).
    if "seed" in tiers:
        years = set()
        for line in real_lines:
            if line.product_id.grove_effective_shipping_tier != "seed":
                continue
            adding_lb = (line.product_id.grove_seed_pack_lb or 0.0) * float(getattr(line, "product_uom_qty", 0) or 0)
            years.add(seed_season(line.product_id.product_tmpl_id, today, adding_lb=adding_lb)["year"])
        seed_refusal = seed_cart_refusal(tiers, years)
        if seed_refusal:
            return seed_refusal, None
    if not _is_nursery_website(website):
        return None, None
    if "potted" in tiers:
        start, end = LEAFED_WINDOW
        if not (start <= (today.month, today.day) <= end):
            return "Potted trees are sold through Oct 15. Choose a bareroot pre-order.", None
        if "bareroot" in tiers:
            return (
                "Pre-orders check out on their own. Remove the trees that ship now, or check them out first.",
                None,
            )

    raw = payload.get("ship_wave")
    if raw is None:
        return None, None
    wave = raw.strip().lower() if isinstance(raw, str) else None
    if wave not in _SHIP_WAVES:
        return "Choose a fall or spring pre-order wave.", None
    if "bareroot" not in tiers:
        return "A pre-order wave only applies to bareroot pre-orders.", None

    if require_zone is False and fulfillment != "pickup" and not zip_code:
        return None, wave
    wave_zip = _farm_pickup_zip(env, company) if fulfillment == "pickup" else zip_code
    zone = usda_zone_for_zip(wave_zip)
    calendar = merge_calendar_override(_parse_calendar_override(env))
    if zone is None or int(zone) not in calendar["zones"]:
        return "We could not find a planting zone for that ZIP code.", None
    # Farm pickup runs on the fixed farm schedule (fall pickup Oct 20 to Oct 31,
    # order by Oct 15; spring on the farm zone), Josh 2026-10-07. Ship orders
    # keep the destination-zone calendar.
    if fulfillment == "pickup":
        waves = pickup_waves(today, calendar, farm_zone=int(zone))
        label = f"{wave} farm pickup pre-order"
    else:
        waves = preorder_waves(zone, today, calendar)
        label = f"{wave} pre-order for zone {int(zone)}"
    entry = next(w for w in waves if w["wave"] == wave)
    if not entry["open"]:
        if entry["reason"] == "opens_sep_1":
            return f"The {label} opens Sep 1.", None
        month, day = entry["order_by"]
        msg = f"The {label} closed on {_MONTH_ABBR[month - 1]} {day}."
        return (msg + " Choose spring." if wave == "fall" else msg), None
    return None, wave


def _consult_eligible_for_quote(website, env, lines, promo_code):
    """``consult_eligible`` for the checkout quote (GOL-3381 spec D.2), decided
    the same way ``_create_draft_order``'s gate will so the cart checkbox and the
    checkout never disagree.

    A ``grove_consult_built`` line is always eligible (that is how every
    agroforestry plan arrives). Otherwise the goods subtotal AFTER promotions
    must clear ``grove_headless.consult_threshold`` (0 disables the subtotal
    offer). The after-promo subtotal is measured by building the cart in a
    rolled-back savepoint through ``_create_draft_order`` — the same mechanism
    ``checkout_promo_preview`` uses — but only when a cheap pre-discount sum
    could possibly clear the threshold (a promo only lowers it), and a build
    error (e.g. a promo code on a deposit cart) degrades to not-eligible rather
    than failing the quote.
    """
    SaleOrder = env["sale.order"].sudo()
    if any(variant.product_tmpl_id.grove_consult_built for variant, _ in lines):
        return True
    threshold = SaleOrder._grove_consult_threshold()
    if threshold <= 0:
        return False
    # Pre-discount upper bound: a promo can only reduce the subtotal, so a cart
    # that cannot reach the threshold even at full price is never eligible and
    # needs no order build.
    gross = sum((variant.lst_price or 0.0) * qty for variant, qty in lines)
    if round(gross, 2) < threshold:
        return False

    class _Rollback(Exception):
        pass

    preview_payload = {
        "contact": {
            "name": "Consult eligibility",
            "email": "consult-eligibility@grove.invalid",
            "phone": "0000000000",
        },
        "items": [{"variant_id": variant.id, "quantity": qty} for variant, qty in lines],
        "fulfillment": "pickup",
    }
    if promo_code:
        preview_payload["promo_code"] = promo_code
    eligible = False
    try:
        with env.cr.savepoint():
            order, error = _create_draft_order(website, env, preview_payload)
            if error is None:
                eligible = order._grove_consult_eligible()
            raise _Rollback()
    except _Rollback:
        pass
    return eligible


def _consult_variant_id_for_quote(website, env):
    """The ``product.product`` id of the free planting consult (GOL-3541 spec
    D.2), so the storefront's consult checkbox can POST it without hardcoding a
    prod id. The consult product is ``website_published: False``, so the
    storefront never finds it in the catalog list and must be handed the id
    here. ``None`` when the ref is missing.

    The consult template carries no variant attributes, so its ``product.product``
    is the single ``product_variant_id``, resolved under the request website's
    company (the tenant _create_draft_order will accept the id for). Emitted on
    every quote for a uniform shape; the storefront only acts on it when
    ``consult_eligible`` is true.
    """
    consult_tmpl = env.ref("grove_headless.product_planting_consult", raise_if_not_found=False)
    if not consult_tmpl:
        return None
    return consult_tmpl.sudo().with_company(website.company_id).product_variant_id.id or None


def _attach_ship_delivery_partner(env, Partner, order, parent_partner, contact, shipping, dest, company):
    """Point ``order.partner_shipping_id`` at a per-checkout delivery contact (GOL-4007).

    ``_create_draft_order`` reuses an existing partner by email without mutating
    its stored address (deliberate: a public POST must never rewrite a customer
    record). For a repeat buyer that leaves ``partner_shipping_id`` on the
    partner's OLD address, so ship-time tax settlement — ``_stripe_ship_address``
    and ``_apply_destination_tax``, which both read ``partner_shipping_id`` —
    would tax the order against the first order's state instead of THIS
    checkout's ship-to. Give every shippable order a dedicated ``delivery`` child
    built from the checkout payload, the same fix the Printify branch already
    applies (GOL-3314).

    ``dest`` is the canonical 2-letter destination state code the caller's
    ship-to gate already validated. US + that state are forced explicitly so the
    ship partner carries the correct nexus state even when the payload omitted
    ``shipping.country`` (otherwise ``_partner_vals_from_payload`` can't resolve
    ``state_id`` and settlement would fall back to the default WV tax).
    """
    vals = _partner_vals_from_payload(env, contact, shipping)
    us_country = env["res.country"].sudo().search([("code", "=", "US")], limit=1)
    if us_country:
        vals["country_id"] = us_country.id
        dest_state = (
            env["res.country.state"].sudo().search([("country_id", "=", us_country.id), ("code", "=", dest)], limit=1)
            if dest
            else env["res.country.state"].sudo().browse()
        )
        vals["state_id"] = dest_state.id if dest_state else False
    delivery = Partner.create(
        {
            **vals,
            "parent_id": parent_partner.id,
            "type": "delivery",
            "company_id": company.id,
        }
    )
    order.partner_shipping_id = delivery.id
    return delivery


def _create_draft_order(website, env, payload, discount_out=None):
    """Build a draft sale.order from a posted cart payload.

    Shared by POST /orders and POST /checkout/session. Returns
    (order, None) on success or (None, error_response) on any validation
    failure — the caller returns the error response as-is. Never leaves a
    partial order persisted: every variant is validated before lines are
    written, and the order is unlinked on a late failure.
    """
    contact = payload.get("contact") or {}
    items = payload.get("items") or []

    if not contact.get("email") or not contact.get("name"):
        return None, _json_response({"error": "contact.name and contact.email are required"}, status=400)
    if not isinstance(items, list) or not items:
        return None, _json_response({"error": "items must be a non-empty list"}, status=400)

    # Defense in depth: re-validate email format and field lengths even though
    # the BFF already does. Anyone with a valid API key can POST here directly,
    # so we cannot trust the caller. `isinstance` before `fullmatch` because a
    # non-string email (e.g. int from a misbehaving client) would raise → 500.
    if not isinstance(contact["email"], str) or not EMAIL_RE.fullmatch(contact["email"]):
        return None, _json_response({"error": "contact.email is not a valid email address"}, status=400)

    contact_limits = {"name": MAX_NAME, "email": MAX_EMAIL, "phone": MAX_PHONE}
    err = _check_lengths(contact, contact_limits)
    if err:
        return None, _json_response({"error": f"contact.{err}"}, status=400)
    # Phone is required on every checkout (Josh, 2026-09-30): it lands on the
    # partner that shipping labels (label_batch) and pickup coordination read,
    # and Stripe's hosted page never writes one back. Same rule as the BFF.
    phone = contact.get("phone")
    if not isinstance(phone, str) or not phone.strip():
        return None, _json_response({"error": "contact.phone is required"}, status=400)

    address_limits = {
        "street": MAX_STREET,
        "street2": MAX_STREET,
        "city": MAX_CITY,
        "state": MAX_STATE,
        "zip": MAX_ZIP,
        "country": MAX_COUNTRY,
    }
    shipping = payload.get("shipping") or {}
    if shipping:
        err = _check_lengths(shipping, address_limits)
        if err:
            return None, _json_response({"error": f"shipping.{err}"}, status=400)
    billing = payload.get("billing") or {}
    if billing:
        err = _check_lengths(billing, address_limits)
        if err:
            return None, _json_response({"error": f"billing.{err}"}, status=400)

    current_company = website.company_id

    # Resolve partner: find an existing partner scoped to this company by email
    # so we don't read/write across tenants. We deliberately do NOT overwrite an
    # existing partner's attributes from a public POST — that would let anyone
    # with a customer's email mutate their record. Reuse as-is, or create fresh.
    Partner = env["res.partner"].sudo().with_company(current_company)
    existing_partner = Partner.search(
        [
            ("email", "=", contact["email"]),
            ("company_id", "in", [current_company.id, False]),
        ],
        limit=1,
    )
    partner_vals = _partner_vals_from_payload(env, contact, payload.get("shipping"))
    if existing_partner:
        partner = existing_partner
    else:
        partner = Partner.create({**partner_vals, "company_id": current_company.id})

    # Resolve billing partner: if a billing address is explicitly provided,
    # always create a child invoice contact. Otherwise reuse main partner.
    billing_partner = partner
    if payload.get("billing"):
        billing_vals = _partner_vals_from_payload(env, contact, payload["billing"])
        billing_partner = Partner.create(
            {**billing_vals, "parent_id": partner.id, "type": "invoice", "company_id": current_company.id}
        )

    # Pick the "Online" sales team if it exists for this company.
    team = (
        env["crm.team"]
        .sudo()
        .search(
            [("name", "=", "Online"), ("company_id", "=", current_company.id)],
            limit=1,
        )
    )

    order_vals = {
        "partner_id": partner.id,
        "partner_invoice_id": billing_partner.id,
        "partner_shipping_id": partner.id,
        "company_id": current_company.id,
        "website_id": website.id,
        "note": _format_payment_note(payload.get("payment_method")),
    }
    if team:
        order_vals["team_id"] = team.id

    SaleOrder = env["sale.order"].sudo().with_company(current_company)
    order = SaleOrder.create(order_vals)

    # Build order lines. Validate every variant up front so partial orders never
    # get persisted. Fetch all referenced variants in a single query rather than
    # one search per item — orders with many lines were doing N round trips.
    parsed_items: list[tuple[int, float]] = []
    for raw_item in items:
        try:
            # See the matching note in checkout_quote: `or 1` silently turned an
            # explicit `quantity: 0` into a CHARGED line of one tree here, and it
            # would also have split the quote from the charge. Default only when
            # the key is absent so an explicit 0 hits the positivity guard.
            parsed_items.append((int(raw_item.get("variant_id")), float(raw_item.get("quantity", 1))))
        except (TypeError, ValueError):
            order.unlink()
            return None, _json_response(
                {"error": "Each item needs numeric variant_id and quantity"},
                status=400,
            )

    if any(qty <= 0 for _, qty in parsed_items):
        order.unlink()
        return None, _json_response({"error": "Each item quantity must be positive"}, status=400)

    wanted_ids = {variant_id for variant_id, _ in parsed_items}
    variants = (
        env["product.product"]
        .sudo()
        .with_company(current_company)
        .search(
            [("id", "in", list(wanted_ids)), ("company_id", "in", [current_company.id, False])],
        )
    )
    found_ids = set(variants.ids)
    missing = wanted_ids - found_ids
    if missing:
        order.unlink()
        return None, _json_response(
            {"error": f"Product variant(s) not found: {sorted(missing)}"},
            status=404,
        )

    line_vals = [
        {
            "order_id": order.id,
            "product_id": variant_id,
            "product_uom_qty": quantity,
        }
        for variant_id, quantity in parsed_items
    ]

    env["sale.order.line"].sudo().create(line_vals)
    order.invalidate_recordset(["amount_untaxed", "amount_tax", "amount_total"])

    # ── Ship-to gate (GOL-1036 defects 1 & 2) ────────────────────────────────
    # A cart with a ship-to state must clear three server-side gates before it
    # can reach payment, or a compliance/revenue defect leaks to Stripe:
    #   (1) state gate — the destination must be on the 32-state green list.
    #       Everything else (FL, and every living-tree-cert / quarantine state)
    #       is rejected here, not just discouraged by product-page copy.
    #   (2) potted gate — potted trees are farm pickup only (Box Engine v2).
    #   (3) $0-shipping circuit breaker — a shippable order MUST end up with a
    #       positive shipping line; if shipping can't be resolved we fail loudly
    #       rather than let a shipped order settle with silent $0 shipping.
    # Fulfillment is explicit (GOL-1057): "pickup" is the ONLY legitimate
    # $0-shipping case — potted-and-pickup carts skip the ship-to gate and add no
    # shipping line. "ship" asserts a shippable order, so a missing ship-to state
    # is a hard error here, not a silent fall-through to $0-shipping pickup (the
    # collision the no-$0-ship breaker exists to catch). Absent `fulfillment`
    # keeps the pre-1057 inference (a ship-to state ⇒ ship) for back-compat with
    # callers that don't send the field yet.
    # Reject any explicit `fulfillment` that isn't exactly ship/pickup (GOL-1303).
    # An unrecognized value (typo, stale client, hand-rolled bearer-API caller)
    # would otherwise fall through to the pre-1057 inference below, which — with a
    # missing state — silently skips the green-list gate, the potted gate and the
    # $0-shipping breaker. Mirror the BFF validator: fail loudly at 400. Absent
    # `fulfillment` (None) still keeps back-compat inference.
    fulfillment = (payload.get("fulfillment") or "").strip().lower() or None
    if fulfillment is not None and fulfillment not in ("ship", "pickup"):
        order.unlink()
        return None, _json_response(
            {"error": "Invalid fulfillment — choose shipping or farm pickup."},
            status=400,
        )
    ship_state = (shipping or {}).get("state") if shipping else None
    is_pickup = fulfillment == "pickup"
    if fulfillment == "ship" and not ship_state:
        order.unlink()
        return None, _json_response(
            {"error": "Choose a ship-to state, or select farm pickup."},
            status=400,
        )
    is_ship_to = not is_pickup and bool(ship_state)
    # Potted-season, mixed-cart and pre-order wave gate (hotfix 2026-10-07).
    wave_error, ship_wave = _validate_ship_wave(
        env,
        payload,
        order.order_line,
        "pickup" if is_pickup else "ship",
        (shipping or {}).get("zip"),
        _today_utc(),
        current_company,
        website=website,
    )
    if wave_error:
        order.unlink()
        return None, _json_response({"error": wave_error}, status=400)
    # Stored before the promo gate below: ``_cart_has_preorder`` reads it, so a
    # wave pre-order is a deposit cart and a promo code on it is rejected.
    order.grove_ship_wave = ship_wave

    # Seed pre-orders (GOL-3257): seeds are exempt from the live-plant green-list
    # (the "Castanea seed into FL/WA/OR allowed" ruling), are not quoted at
    # checkout, and pay a $1 deposit with the balance settled at ship. So a
    # seed-only ship cart SKIPS the live-plant green-list state gate, the
    # per-line compliance carve-out, the shipping-rate line and the no-$0-shipping
    # breaker below. The mixing rule (_validate_ship_wave) has already guaranteed
    # a seed cart holds only seed lines, so this never lets a tree slip past those
    # gates. Harvest years are stamped at the end (the checkout re-check)
    # regardless of fulfilment.
    #
    # Seeds are NOT shippable literally anywhere, though: they ship to every US
    # state + DC except Hawaii and Alaska (Josh 2026-10-13). A seed ship-to
    # order to a non-allowed destination is refused here with a plain-English
    # 400, in place of the green-list gate it skips.
    # Fail closed (GOL-3257 security review): independently of the wave gate
    # above, refuse ANY cart that carries a seed line alongside a non-seed line
    # before a seed bypass can apply, and treat an order as seed ONLY when every
    # real line is seed (_order_is_seed). A mixed cart must never skip the
    # green-list, compliance or shipping-line gates, nor take the $1 deposit.
    if _order_has_seed_line(order) and not _order_is_seed(order):
        order.unlink()
        return None, _json_response({"error": SEED_MIX_REFUSAL}, status=400)
    is_seed_order = _order_is_seed(order)
    if is_ship_to and is_seed_order:
        dest = canonical_state_code(ship_state)
        if dest not in SEED_SHIP_STATES:
            order.unlink()
            if dest in SEED_SHIP_EXCLUDED_STATES:
                error = (
                    f"We can't ship seeds to {ship_state} — seed pre-orders ship to every "
                    "US state and DC except Hawaii and Alaska. Choose another ship-to "
                    "state or farm pickup."
                )
            else:
                error = (
                    f"We can't ship seeds to {ship_state}. Seed pre-orders ship to every "
                    "US state and DC except Hawaii and Alaska — choose a US ship-to state "
                    "or farm pickup."
                )
            return None, _json_response({"error": error}, status=400)

    # Printify merch (spec 2026-10-13-printify-merch-design.md §5): one fulfillment
    # route per order; shirts skip every plant rule and take a live Printify
    # shipping quote instead of the Box Engine. ``ship_items`` stays [] for a
    # Printify order so the no-$0 breaker below is a no-op (the quote is the line).
    goods_lines = [
        line
        for line in order.order_line
        if not line.display_type and line.product_id and line.product_id.product_tmpl_id.type != "service"
    ]
    printify_goods = [ln for ln in goods_lines if ln.product_id.product_tmpl_id.grove_fulfillment_route == "printify"]
    is_printify = bool(printify_goods)
    if is_printify and len(printify_goods) != len(goods_lines):
        order.unlink()
        return None, _json_response({"error": PRINTIFY_MIXED_CART_MESSAGE}, status=409)
    printify_charge = None
    ship_items = []
    if is_printify:
        # Printify prints whole shirts only. A fractional qty would charge the
        # customer for e.g. 1.5 in Odoo while Printify received int(1.5)=1, so the
        # buyer is billed for a unit that never prints (GOL-3314 review
        # 2026-10-14). Refuse a non-integer Printify line outright.
        if any(ln.product_uom_qty != int(ln.product_uom_qty) for ln in printify_goods):
            order.unlink()
            return None, _json_response({"error": PRINTIFY_FRACTIONAL_QTY_MESSAGE}, status=400)
        if is_pickup or not is_ship_to:
            order.unlink()
            return None, _json_response({"error": PRINTIFY_PICKUP_MESSAGE}, status=400)
        dest = canonical_state_code(ship_state)
        if dest not in printify_client.US_50_AND_DC:
            order.unlink()
            return None, _json_response({"error": PRINTIFY_DESTINATION_MESSAGE}, status=400)
        # Ship to the address quoted at THIS checkout, not a returning customer's
        # stored address: _create_draft_order reuses an existing partner by email
        # without mutating it (deliberate, for security), so a repeat buyer's
        # shirt would otherwise auto-ship to their OLD saved address. Printify
        # fulfilment is fully automatic — no human re-checks the address — so we
        # attach a dedicated delivery contact built from the checkout payload and
        # point the order's shipping partner at it (GOL-3314 review 2026-10-14;
        # generalized to every ship order in GOL-4007). The destination gate above
        # already refused a missing/out-of-region state.
        _attach_ship_delivery_partner(env, Partner, order, partner, contact, shipping, dest, current_company)
        try:
            printify_charge = _printify_quote(
                _printify_line_items(order), _printify_address(payload.get("contact") or {}, shipping, dest)
            )
        except printify_client.PrintifyError:
            _logger.warning("grove_headless: Printify shipping quote failed for draft %s", order.name, exc_info=True)
            order.unlink()
            return None, _json_response({"error": PRINTIFY_SHIPPING_UNAVAILABLE}, status=503)

    if is_ship_to and not is_seed_order and not is_printify:
        dest = canonical_state_code(ship_state)
        if dest is None or zone_for_state(dest) is None:
            # (1) Unsupported / non-green-list destination — reject at the source.
            order.unlink()
            return None, _json_response(
                {
                    "error": (
                        f"We can't ship live trees to {ship_state}. Shipping is limited to "
                        f"our {len(GREEN_STATES)}-state region for plant-health compliance — "
                        "choose a supported ship-to state or farm pickup."
                    )
                },
                status=400,
            )
        ship_items = [
            (
                line.product_id.grove_effective_shipping_tier
                or line.product_id.product_tmpl_id.grove_shipping_tier
                or "potted",
                int(line.product_id.product_tmpl_id.grove_tree_length or "20"),
                line.product_uom_qty,
            )
            for line in order.order_line
            if not line.display_type and line.product_id and line.product_id.product_tmpl_id.type != "service"
        ]
        # (2) Potted (or otherwise non-shippable) lines block the ship-to order.
        reason = unshippable_reason(ship_items)
        if reason:
            order.unlink()
            return None, _json_response({"error": reason}, status=400)

        # (2a) Farm-pickup-only lines block the ship-to order (GOL-2587). This is
        # an explicit per-product override, independent of the shipping tier: a
        # Bareroot product that would otherwise ship can still be pickup-only.
        # Same plain-English 400 as the potted gate — pick the first offender.
        pickup_only_line = next(
            (
                line
                for line in order.order_line
                if not line.display_type
                and line.product_id
                and line.product_id.product_tmpl_id.grove_pickup_only
                and float(line.product_uom_qty or 0) > 0
            ),
            None,
        )
        if pickup_only_line:
            name = pickup_only_line.product_id.display_name
            order.unlink()
            return None, _json_response(
                {"error": f"{name} is farm pickup only — choose farm pickup or remove it."},
                status=400,
            )

        # (2b) Per-product genus/species compliance carve-out (GOL-2132). Even on
        # a green-list destination, specific taxa are restricted into specific
        # states (NPB Oct-2025). Evaluate every standalone line against the
        # destination and hard-reject with a plain-English message (the same 400
        # pattern as the potted gate) rather than silently dropping a line.
        # Bundles (phantom-BOM kits, e.g. Remembrance Grove) are exempt — they
        # ship everywhere via per-state component substitution — so we skip any
        # line whose product resolves to a phantom BOM. Fail-safe: an empty or
        # unparseable botanical name can't be cleared into a regulated state and
        # is logged loudly (never guessed, never a silent drop).
        bundle_lines = []  # (line, kit_bom, variant) — stamped after the loop
        declared_bundle_lines = []  # (line, swaps) — stamped after the loop (GOL-2952)
        exempt_bundle_lines = []  # line — packing note stamped after the loop (GOL-2587)
        for line in order.order_line:
            if line.display_type or not line.product_id:
                continue
            variant = line.product_id
            if variant.product_tmpl_id.type == "service" or float(line.product_uom_qty or 0) <= 0:
                continue
            # (2b-i) Admin compliance exemption (GOL-2587). Prod has no kit BoMs,
            # so a bundle looks like a standalone line to `_bom_find` and the
            # fail-safe below blocks it into every regulated state. When Josh has
            # cleared the components by hand he ticks grove_compliance_exempt;
            # skip the carve-out evaluation entirely (ships anywhere on the green
            # list). Log at INFO with the note so the bypass is auditable, and —
            # for a "Bundle: …" line with no kit BoM — stamp a packing note so
            # the packer still verifies the components for the destination state.
            template = variant.product_tmpl_id
            if template.grove_compliance_exempt:
                _logger.info(
                    "GOL-2587 compliance exemption: variant %s (%s) skipped carve-out gate into %s — note: %s",
                    variant.id,
                    variant.display_name,
                    dest,
                    template.grove_compliance_note or "(no note)",
                )
                botanical = template.grove_botanical_name or ""
                if botanical.strip().lower().startswith("bundle:"):
                    # Defer the line-note create to after the loop — mutating
                    # order.order_line while iterating it would skip entries.
                    exempt_bundle_lines.append(line)
                continue
            # (2b-ia) Declared-composition bundle (GOL-2952 item 1). A bundle that
            # names its components as data is evaluated and substituted from THOSE
            # components' own botanical names — not from the bundle's own
            # grove_botanical_name (display-only for a bundle now) and not from a
            # kit BoM (prod has none). swaps_for_state evaluates the union of the
            # component taxa against plant_compliance and, for each restricted one,
            # either plans a board-approved substitute or — when no approved swap
            # clears the destination — raises UnsatisfiableSubstitution. This is
            # the load-bearing half of the issue: UNLIKE the GOL-2237 kit path
            # below (best-effort, which swallows a refusal), a refusal here is a
            # HARD 400 so the engine's "no compliant carton" decision reaches the
            # shopper instead of silently shipping a blocked taxon. The refusal
            # must happen in-loop (before the order is kept); stamping mutates
            # order.order_line so it is deferred — evaluate here, stamp after.
            if template.grove_bundle_component_ids:
                try:
                    swaps = bundle_substitution.swaps_for_state(_declared_bundle_components(template), dest)
                except bundle_substitution.UnsatisfiableSubstitution as exc:
                    _logger.warning(
                        "GOL-2952 declared-bundle refusal: variant %s (%s) cannot ship compliantly into %s — %s",
                        variant.id,
                        variant.display_name,
                        dest,
                        exc,
                    )
                    order.unlink()
                    return None, _json_response(
                        {"error": _bundle_refusal_message(variant.display_name, ship_state)},
                        status=400,
                    )
                declared_bundle_lines.append((line, swaps))
                continue
            # Same phantom-BoM lookup the storefront's ships_all_green_states
            # flag reads (GOL-2988) — shared so advertise and fulfil can't drift.
            kit_bom = _phantom_kit_boms(variant).get(variant)
            if kit_bom:
                # Bundle — ships everywhere, exempt from the block gate. Defer the
                # per-state substitution signal to after this loop so we never
                # mutate order.order_line while iterating it (GOL-2237).
                bundle_lines.append((line, kit_bom, variant))
                continue
            # (2b-iii) Consult-built deferral (GOL-3019) — decide compliance at
            # mix time, not deposit time. A consult-built mix (grove_consult_built,
            # e.g. 134/135) has nothing true to declare at checkout: the species
            # list is agreed with the customer AFTER the deposit, so the botanical
            # is correctly empty (GOL-2972) and the fail-safe below would otherwise
            # hard-block every regulated state (FL/IN/OH/WI of the green list). Now
            # that GOL-3007 refuses the balance/label at ship-commit until the
            # mix-build check is recorded, the real compliance decision has a home
            # at mix time — so take the $10 deposit and RECORD a deferral here
            # instead of blocking. This is a distinct branch from the two escapes
            # above on purpose: NOT grove_compliance_exempt (which skips evaluate
            # and leaves no trace) and NOT type=="service" (which drops the line
            # from the gate for every purpose and breaks the deposit modelling).
            # Keys on grove_consult_built + empty botanical ONLY — a non-consult
            # empty botanical still hits the fail-safe and hard-blocks (AC3). Self-
            # guarded: _grove_consult_deferral_armed() is True only while the flag
            # is on AND the GOL-3007 assert is live, else we fall through to the
            # fail-safe so a 3007 revert re-blocks the regulated states (§3).
            if (
                template.grove_consult_built
                and not (template.grove_botanical_name or "").strip()
                and order._grove_consult_deferral_armed()
            ):
                order._grove_record_consult_deferral(dest, excluded_taxa_for_state(dest))
                continue
            botanical = variant.product_tmpl_id.grove_botanical_name or ""
            block_msg, is_failsafe = compliance_evaluate_line(
                botanical, dest, ship_state, tier=variant.grove_effective_shipping_tier
            )
            if block_msg:
                if is_failsafe:
                    _logger.warning(
                        "GOL-2132 compliance fail-safe: blocked variant %s (%s) — empty/unparseable "
                        "botanical name %r into regulated state %s",
                        variant.id,
                        variant.display_name,
                        botanical,
                        dest,
                    )
                order.unlink()
                return None, _json_response({"error": block_msg}, status=400)

        # (2b-ii) Exempt bundle packing note (GOL-2587). An exempt "Bundle: …"
        # line has no kit BoM on prod, so the GOL-2237 substitution engine can't
        # run — stamp a manual-verify note so the packer checks the components
        # for the destination state by hand. Best-effort: never break checkout.
        for line in exempt_bundle_lines:
            try:
                _stamp_exempt_bundle_note(line, ship_state)
            except Exception:  # noqa: BLE001 — packing signal is best-effort
                _logger.warning(
                    "GOL-2587 exempt-bundle packing note failed for variant %s into %s",
                    line.product_id.id,
                    dest,
                    exc_info=True,
                )

        # (2c) Bundle per-state component substitution (GOL-2237). Bundles never
        # block; where a component's taxon is restricted into the destination we
        # ship a compliant substitute instead and stamp a packing-slip signal so
        # whoever packs the bundle ships the substituted components. Best-effort:
        # a data gap or explode hiccup must never break checkout, so it logs and
        # moves on (the order still ships — worst case with the default parts).
        for kit_line, kit_bom, variant in bundle_lines:
            try:
                _stamp_bundle_substitution(kit_line, kit_bom, variant, dest, ship_state)
            except Exception:  # noqa: BLE001 — packing signal is best-effort
                _logger.warning(
                    "GOL-2237 bundle substitution signal failed for variant %s (%s) into %s",
                    variant.id,
                    variant.display_name,
                    dest,
                    exc_info=True,
                )

        # (2c-ii) Declared-composition bundle substitution (GOL-2952 item 1). The
        # compliance DECISION (ship-with-swap vs. refuse-with-400) already ran
        # in-loop above; here we only record the approved swaps it computed, so
        # the packer ships the substituted components. Only the note write is
        # best-effort — a chatter/line-note hiccup must never break a checkout
        # whose compliance was already resolved — but no refusal is ever
        # swallowed here, because an unshippable bundle never reaches this list.
        for kit_line, swaps in declared_bundle_lines:
            try:
                _write_bundle_substitution_note(kit_line, swaps, ship_state)
            except Exception:  # noqa: BLE001 — packing signal write is best-effort
                _logger.warning(
                    "GOL-2952 declared-bundle packing note failed for variant %s into %s",
                    kit_line.product_id.id,
                    dest,
                    exc_info=True,
                )

    # Ship-to delivery contact (GOL-4007): a shippable order settles tax at ship
    # time against order.partner_shipping_id, so it must carry THIS checkout's
    # ship-to — not a repeat buyer's stored first address, which
    # _create_draft_order deliberately never overwrites. The Printify branch
    # attached its own delivery child above; do the same for every other ship
    # order (nursery trees and seeds) so settlement taxes the right state.
    if is_ship_to and not is_printify:
        _attach_ship_delivery_partner(
            env, Partner, order, partner, contact, shipping, canonical_state_code(ship_state), current_company
        )

    # Apply the per-box 32-state shipping charge (Box Engine v2). Rates load
    # from data/shipping_rates.json (models/shipping_zones.py) and are
    # maintained by the daily rate-checker. Fail-safe: no rate → no line added.
    # Farm pickup never gets a shipping line even if the buyer left an address on
    # the form — pickup is the one legitimate $0-shipping fulfillment (GOL-1057).
    # Seeds are not quoted at checkout (GOL-3257) — the actual label cost is
    # billed at ship-time settlement — so a seed-only cart adds no rate line and
    # is exempt from the no-$0-shipping breaker below. Printify shirts carry the
    # live Printify quote as their ship line (GOL-3314) instead of the Box Engine.
    if is_printify:
        shipping_charge = _add_shipping_line(
            env, order, printify_charge, canonical_state_code(ship_state), current_company
        )
    else:
        shipping_charge = (
            None if (is_pickup or is_seed_order) else _apply_shipping_line(env, order, shipping, current_company)
        )

    # (3) No-$0-shipping circuit breaker: a ship-to order with shippable goods
    # that produced no positive shipping line is a rate-table gap — never let it
    # reach Stripe under-billed. (unshippable_reason above already cleared potted
    # carts, so reaching here with shippable items and no charge is a real gap.)
    if is_ship_to and not is_seed_order:
        has_shippable = any(qty > 0 for _tier, _length, qty in ship_items)
        if has_shippable and (shipping_charge is None or shipping_charge <= 0):
            order.unlink()
            return None, _json_response(
                {
                    "error": (
                        "We couldn't calculate shipping for this order right now. "
                        "No payment was taken — please try again shortly or contact us."
                    )
                },
                status=409,
            )

    # ── Promo / loyalty code (GOL-2088) ──────────────────────────────────────
    # Apply an optional storefront promo code (e.g. FLATWOODS) through
    # sale_loyalty. Placed here — after the ship/potted/$0-shipping gates that
    # can unlink the order, and after the shipping line exists so an order-level
    # discount is split across the same tax groups — but BEFORE the destination
    # tax step so the reward line is de-taxed with the goods when shipping out of
    # state. An invalid or ineligible code is a shopper-facing 400, never a
    # silent no-op; the cart is unlinked so no partial order persists.
    promo_code = payload.get("promo_code")
    code_supplied = promo_code is not None and promo_code != ""
    if code_supplied and (not isinstance(promo_code, str) or len(promo_code) > MAX_PROMO_CODE):
        order.unlink()
        return None, _json_response({"error": "That promo code isn't valid."}, status=400)

    # Deposit/preorder carts get NEITHER a promo code NOR an automatic volume
    # tier (CEO directive 2026-09-06, GOL-2088; extended to tiers by GOL-2431):
    # the flat $10 deposit defers all goods/shipping/tax, so no discount can ride
    # it. A supplied code on such a cart is a hard 400 (the cart shape, not the
    # code, is the reason); a tier is simply not applied. Same predicate as the
    # line-item builder so the money path never diverges.
    if _cart_has_preorder(env, order, payload):
        if code_supplied:
            order.unlink()
            return None, _json_response(
                {
                    "error": (
                        "Promo codes can't be applied to preorder (deposit) carts. "
                        "Remove the code or the preorder items to continue."
                    )
                },
                status=400,
            )
    else:
        # Ships-now cart: apply the best single discount (automatic volume tier vs
        # promo code, whichever saves more — never both). Runs after the shipping
        # line exists so an order-level discount splits across the same tax groups
        # and BEFORE the destination-tax step so the reward line is de-taxed with
        # the goods when shipping out of state. When a code was supplied but
        # nothing applied (neither it nor a better tier), it is a shopper-facing
        # 400 with the specific shortfall reason — never a silent no-op (GOL-2088).
        result = promotions.resolve_discounts(order, promo_code if code_supplied else None)
        if discount_out is not None:
            discount_out.update(result)
        if code_supplied and result["applied"] is None:
            order.unlink()
            return None, _json_response(
                {"error": result["message"] or "This promo code can't be applied to your cart."},
                status=400,
            )
        order.invalidate_recordset(["amount_untaxed", "amount_tax", "amount_total"])

    # WV sales tax is destination-based for SHIPPED orders (GOL-1021): keep it
    # only for WV-bound orders, strip it from every line (incl. shipping) for any
    # other ship-to state. Runs after the shipping line so it is de-taxed too when
    # out of state. Farm pickup always transfers at the WV farm, so WV tax applies
    # regardless of any (possibly stale out-of-state) address the buyer left in the
    # payload before toggling to pickup — skip destination de-taxing entirely so
    # the collected tax matches the pickup UI's "West Virginia sales tax applies"
    # promise (GOL-1303).
    if not is_pickup:
        _apply_destination_tax(env, order, shipping)

    # Persist the resolved fulfilment intent (GOL-1933) for the post-purchase
    # chain. A non-ship, non-pickup order (absent `fulfillment` with no ship-to
    # state → the pre-1057 $0-shipping local case) carries no shipping line and
    # is never labelled, so it collapses to "pickup" for alerting/label-gating.
    order.grove_fulfillment = "ship" if is_ship_to else "pickup"

    # Re-check (and stamp) the seed harvest year each line reserves from, as of
    # now (GOL-3257 §6). This is the checkout re-check: the season may have
    # rolled since the shopper added to cart. No-op for a non-seed order.
    if is_seed_order:
        _stamp_seed_harvest_years(order, _today_utc())

    # $0 planting-consult gate (GOL-3381 spec D.2). An eligible cart is the ONLY
    # way to get the consult line onto an order — reject it here (after promos, so
    # eligibility is measured on the after-promo goods subtotal) with the same 400
    # pattern as the blank-phone check. This runs for every caller of
    # _create_draft_order, so a hand-rolled bearer-API POST can't slip it in.
    consult_tmpl = env.ref("grove_headless.product_planting_consult", raise_if_not_found=False)
    if consult_tmpl and any(line.product_template_id == consult_tmpl for line in order.order_line):
        if not order._grove_consult_eligible():
            order.unlink()
            return None, _json_response(
                {"error": "The free planting consult isn't available on this order."},
                status=400,
            )

    # Carry the storefront planner's mix onto a consult-built order (spec C.4) so
    # Wesley starts the SOP from the customer's own plan. Only stored when the
    # cart actually carries a grove_consult_built line (the planner only sends a
    # plan with such a line) and the payload is a well-formed object.
    plan = payload.get("plan")
    if isinstance(plan, dict) and any(
        line.product_template_id.grove_consult_built for line in order.order_line if line.product_template_id
    ):
        order.grove_planner_plan = plan

    # Order attribution (GOL-4077): capture where the buyer came from so revenue
    # by channel / campaign / post reads straight out of Odoo. Best-effort and
    # last, after every gate that could unlink the order — a malformed payload
    # writes nothing and never fails the checkout.
    _apply_order_attribution(order, payload)

    return order, None


# ── Stripe checkout helpers ──────────────────────────────────────────────────


def _bareroot_tier(product) -> bool:
    """Is this product a shippable bareroot tier (the tier the ship calendar
    governs)? Mirrors the tier resolution used by the ship-to gate and the
    shipping-charge builder: per-variant effective tier first, then the template
    tier, defaulting to potted (non-shippable)."""
    tier = product.grove_effective_shipping_tier or product.product_tmpl_id.grove_shipping_tier or "potted"
    return tier == "bareroot"


def _bareroot_ships_now(window_zip, tier, today, window=None):
    """``ships_now`` for a bareroot line (GOL-1666 §2), with the unknown-zone
    fallback (GOL-2145).

    NOTE (GOL-2233): no longer drives the CHARGE decision — the flat-per-order
    deposit rule (``_order_takes_deposit``) uses sold-out stock + the season
    cutover, not the ship window. Retained as the ship-window predicate and for
    the /shipping/options display; slated for removal with
    ``_calendar_preorder_variant_ids`` once the display path is reconfirmed.

    ``window`` is the resolved dormancy window (``dormancy_window(env)``); the
    caller holds ``env`` and passes it so this gate tracks the Odoo-editable
    dates. ``None`` falls back to the seed default for pure/legacy callers.

    ``ship_options`` is conservative on a ZIP absent from the PHZM matrix
    (``ships_now`` False) — the right default for the display feed, but on the
    money path it mispriced an in-stock leafed-season tree bound for a valid US
    ZIP simply missing from the table as a $10 deposit. When the destination
    zone is unknown, fall back to the calendar's current global season
    (``unknown_zone_ships_now``) instead of forcing a deposit; only when the
    season itself is dormant (all zones frozen) does the unknown ZIP still
    defer. A resolvable zone is unchanged — its ``ships_now`` is honored
    verbatim, so a genuine dormant-window bareroot still deposits.

    Kept as one helper so ``_build_stripe_line_items`` and ``_cart_has_preorder``
    stay in lockstep on the ships-now axis.

    Nursery-dormancy override (GOL-1906, Josh 2026-09-07): bareroot NEVER ships
    outside the nursery dormancy window, whatever the destination zone's Arbor
    Day window says — a zone window overridden past the Apr 15 dormancy end (the defaults
    now all end Apr 15) would otherwise ship a leafed
    (~2x heavier) parcel now and buy a leafed label against the dormant-priced
    rate table (a systematic undercharge, and the label path now refuses it
    outright). So when the nursery cannot ship bareroot today, the line fails
    CLOSED to the preorder deposit path — the order is NOT rejected, it ships in
    the next dormant wave and settles shipping at actual cost then (GOL-2053).
    This gate is first because the origin constraint is absolute."""
    if not can_ship_bareroot(today, window):
        return False
    opts = ship_options(window_zip, tier, today)
    ships_now = opts.get("ships_now", True)
    if not ships_now and opts.get("usda_zone") is None:
        return unknown_zone_ships_now(today)
    return ships_now


def _calendar_preorder_variant_ids(env, order, payload, today=None):
    """Variant ids whose bareroot ship wave has not opened yet (GOL-1309).

    NOTE (GOL-2233): no longer wired into checkout charging — the flat-per-order
    deposit rule replaced calendar-window charge-forcing with the sold-out /
    cutover triggers. Kept for now (and its unit tests) pending a cleanup pass;
    the ship-window gate it modeled lives on in the fulfillment path.

    The checkout path had zero shipping-calendar awareness: an in-stock bareroot
    tree ordered in the shopper's dormant winter (its ship wave months away) was
    charged in FULL for immediate fulfillment, even though it physically cannot
    leave the nursery until spring/fall. This re-resolves the destination USDA
    zone + today to exactly one mode via the rev-2 calendar
    (shipping_calendar.resolve_fulfillment) and returns the bareroot variants to
    reprice when that mode is ``bareroot-preorder``: those units become a flat
    per-unit deposit now, with the balance captured off-session at ship time
    (the same deposit machinery short-stock preorders already use).

    Only ``bareroot-preorder`` changes charging. ``bareroot-in-window`` and
    ``peat-and-bagged`` both ship now, so they keep stock-based charging.

    Scope / conservative fallbacks:
      * SHIP orders only — farm pickup transfers at the WV farm, off the ship
        calendar, so it is never calendar-repriced.
      * An unresolvable destination zone (zip absent from the ~15k-row PHZM
        matrix, or a zone the calendar does not configure → mode None) is left
        on stock-based charging: we neither block the order nor reseason it off
        a zone we cannot place. The frontend already surfaced the mode
        pre-checkout; this backend gate is defense-in-depth against a stale or
        hand-rolled client, not the primary UX.
      * The rev-2 model has no hard "frozen / cannot ship" mode for bareroot —
        every dormant date is a chargeable preorder, so there is no reject path
        here (unlike the older ship_options freeze model). See the PR notes.

    Date basis is UTC (``_today_utc``) to match the frontend and the
    /shipping/options preview; ``today`` is injectable for tests.
    """
    fulfillment = (payload.get("fulfillment") or "").strip().lower() or None
    shipping = payload.get("shipping") or {}
    ship_state = shipping.get("state")
    is_pickup = fulfillment == "pickup"
    is_ship_to = not is_pickup and bool(ship_state)
    if not is_ship_to:
        return frozenset()
    zone = usda_zone_for_zip(shipping.get("zip"))
    if zone is None:
        return frozenset()
    calendar = merge_calendar_override(_parse_calendar_override(env))
    mode = resolve_fulfillment(zone, today or _today_utc(), calendar).get("mode")
    if mode != MODE_PREORDER:
        return frozenset()
    return frozenset(
        line.product_id.id
        for line in order.order_line
        if not line.display_type and line.product_id and _bareroot_tier(line.product_id)
    )


DEPOSIT_CUTOVER_PARAM = "grove_headless.deposit_cutover_md"
DEFAULT_DEPOSIT_CUTOVER_MD = (10, 15)  # Oct 15 — the ratified season cutover (GOL-2233)


def _deposit_cutover_md(env):
    """The season cutover ``(month, day)`` after which every order takes the flat
    deposit (GOL-2233). Configurable like the dormancy window via
    ir.config_parameter ``grove_headless.deposit_cutover_md`` as ``MM-DD``; falls
    back to Oct 15 on an absent or malformed value."""
    raw = (env["ir.config_parameter"].sudo().get_param(DEPOSIT_CUTOVER_PARAM) or "").strip()
    if raw:
        try:
            month, day = (int(p) for p in raw.split("-", 1))
            if 1 <= month <= 12 and 1 <= day <= 31:
                return (month, day)
        except (ValueError, TypeError):
            _logger.warning("Malformed %s=%r; using Oct 15 default", DEPOSIT_CUTOVER_PARAM, raw)
    return DEFAULT_DEPOSIT_CUTOVER_MD


def _after_deposit_cutover(env, today):
    """True when ``today`` is strictly after the season cutover (default Oct 15).

    GOL-2233 (scope ratified 2026-09-09): after the cutover a SHIPPED order
    containing bareroot takes the flat $10 deposit, its balance settled
    off-session at ship (the trees ship in the next dormant wave) — see
    ``_order_takes_deposit`` for the fulfillment/tier gate. Potted-only and
    farm-pickup orders keep charging in full year-round. The comparison is
    annual ``(month, day)`` so it fires for the tail of the calendar year
    (Oct 16 – Dec 31); winter/early-spring orders are governed by the
    sold-out-bareroot trigger and the ship-window gate, not this cutover."""
    return (today.month, today.day) > _deposit_cutover_md(env)


def _deposit_lines(order):
    """The ``(product, qty)`` pairs the deposit rule judges on ``order``: real
    product lines only — no sections/notes, no loyalty reward lines, and never
    the synthetic shipping product."""
    pairs = []
    for line in order.order_line:
        if line.display_type or not line.product_id or line.reward_id:
            continue
        product = line.product_id
        if product.default_code == SHIPPING_PRODUCT_CODE:
            continue
        pairs.append((product, line.product_uom_qty))
    return pairs


def _line_tier(product):
    """The line's effective shipping tier, per-variant first then the template
    default (mirrors the ship-to gate / shipping-charge builder)."""
    if not product:
        return None
    return product.grove_effective_shipping_tier or product.product_tmpl_id.grove_shipping_tier


def _real_seed_tiers(pairs):
    """Tiers of the real (qty > 0) ``(product, qty)`` pairs — the population the
    seed gate judges (shipping/reward/section lines already excluded by
    ``_deposit_lines``)."""
    return [_line_tier(product) for product, qty in pairs if float(qty or 0) > 0]


def _order_has_seed_line(order):
    """True when ``order`` carries at least one real (qty > 0) seed-tier line."""
    return "seed" in _real_seed_tiers(_deposit_lines(order))


def _order_is_seed(order):
    """True when ``order`` is a seed pre-order — EVERY real (qty > 0) product
    line is tier ``seed`` (GOL-3257). Fail closed: a single non-seed line (or no
    real line at all) makes it NOT a seed order, so a mixed cart can never ride
    the seed bypass (green-list skip, compliance carve-out, no shipping line,
    $1 deposit, $0 handling at settlement) even if the mixing refusal were
    somehow skipped."""
    return is_seed_only(_real_seed_tiers(_deposit_lines(order)))


def _order_deposit_amount(order):
    """The flat per-order deposit this order takes: $1 for a seed pre-order
    (GOL-3257), else the $10 bareroot deposit (GOL-2233). A cart never mixes the
    two (the seed mixing rule), so the choice is unambiguous."""
    return stripe_gateway.SEED_DEPOSIT if _order_is_seed(order) else stripe_gateway.PREORDER_DEPOSIT


def _order_seed_info(order, today=None):
    """``(harvest_year, ship_start, ship_end)`` for a seed order's emails/UI, or
    ``None`` when the order carries no seed line. Harvest year is the stamped
    ``grove_seed_harvest_year`` on the first seed line (the mixing rule keeps
    one year per cart); the ship window comes from that template's resolved
    season as of ``today``."""
    if today is None:
        today = _date.today()
    for line in order.order_line:
        if line.display_type or not line.product_id or line.reward_id:
            continue
        if _line_tier(line.product_id) != "seed":
            continue
        template = line.product_id.product_tmpl_id
        season = seed_season(template, today)
        return (line.grove_seed_harvest_year or season["year"], season["ship_start"], season["ship_end"])
    return None


def _stamp_seed_harvest_years(order, today=None):
    """Stamp ``grove_seed_harvest_year`` on every seed line (GOL-3257 §6).

    Each seed line's harvest year is ``seed_season(template, today,
    adding_lb=pack_lb × qty)['year']`` — the season this line reserves from,
    rolled to next fall if this line alone would push past the order-by date or
    the season cap. Runs at order create (checkout), which is the re-check the
    spec asks for; the catalog payload is the shopper's earlier estimate.
    Non-seed lines are left untouched (default 0)."""
    if today is None:
        today = _date.today()
    for line in order.order_line:
        if line.display_type or not line.product_id or line.reward_id:
            continue
        variant = line.product_id
        if _line_tier(variant) != "seed":
            continue
        adding_lb = (variant.grove_seed_pack_lb or 0.0) * (line.product_uom_qty or 0.0)
        line.grove_seed_harvest_year = seed_season(variant.product_tmpl_id, today, adding_lb=adding_lb)["year"]


def _line_sold_out(product, qty):
    """Is this bareroot line short on free (shared-pool) stock? Free stock is the
    shared pool (GOL-2031: bareroot draws on the potted pool). A shortfall
    (``free < qty``), unknown, or negative free stock all count as sold out.
    Returns ``(bareroot, sold_out, free)``; a potted line is never sold out for
    the rule's purposes (potted is pickup-only and full-charge unless the
    cutover fired)."""
    if not _bareroot_tier(product):
        return False, False, None
    free = product.grove_shared_pool_qty("free_qty")
    return True, (free is None or free < qty), free


def _has_bareroot_line(order):
    """True when ``order`` carries at least one real bareroot product line
    (same line filter as ``_sold_out_bareroot``, without the stock check)."""
    return any(_bareroot_tier(product) for product, _qty in _deposit_lines(order))


def _sold_out_bareroot(order):
    """True when any bareroot line in ``order`` cannot be fully filled from free
    (shared-pool) stock — the "sold out of the tree" deposit trigger (GOL-2233).
    Routes the WHOLE order to the flat deposit; see ``_line_sold_out``."""
    return any(_line_sold_out(product, qty)[1] for product, qty in _deposit_lines(order))


def _deposit_reason_for_lines(env, lines, fulfillment, today, ship_wave=None):
    """GOL-2233 as amended 2026-10-07, over bare ``(product, qty)`` pairs,
    independent of any sale.order: the single predicate behind
    ``_order_takes_deposit`` (the checkout session) and ``/checkout/quote`` (the
    pre-checkout preview), so the two can never disagree.

    Returns ``"preorder"`` (a bareroot line with a customer-chosen wave: the flat
    deposit for ship or pickup, before or after the cutover, in stock or not),
    ``"sold-out"`` (legacy, no wave: a bareroot line short on free stock, any
    fulfillment, any date), ``"off-season"`` (legacy, no wave: after the cutover
    on a shipped order carrying bareroot; unset fulfillment counts as ship), or
    ``None`` (charged in full today). Legacy callers that pass no wave keep the
    original rule; sold-out is checked before off-season so the stated reason
    matches the trigger a shopper can act on.

    Seed pre-orders (GOL-3257) short-circuit to ``"seed"`` first: a seed line
    makes the WHOLE order a flat $1 deposit (``stripe_gateway.SEED_DEPOSIT``),
    on the same ship-time-settlement path as the tree deposit but a different
    amount. The mixing rule guarantees a seed cart carries no trees, so the
    bareroot branches below never fire for it."""
    # All-lines-seed only (fail closed): a mixed seed+tree cart is NOT a $1
    # seed deposit; it falls through to the tree rules (and is refused upstream
    # by the mixing rule anyway).
    if is_seed_only(_real_seed_tiers(lines)):
        return "seed"
    has_bareroot = False
    for product, qty in lines:
        bareroot, sold_out, _free = _line_sold_out(product, qty)
        if not bareroot:
            continue
        has_bareroot = True
        if ship_wave:
            return "preorder"
        if sold_out:
            return "sold-out"
    if not has_bareroot or not _after_deposit_cutover(env, today) or fulfillment == "pickup":
        return None
    return "off-season"


def _order_takes_deposit(order, today=None):
    """Does this order take the flat $10 deposit (GOL-2233)?

    True when ANY trigger fires:
      * pre-order (2026-10-07) — the order stores a customer-chosen
        ``grove_ship_wave`` and carries a bareroot line (ship or pickup, any
        date, in stock or not), OR
      * sold-out bareroot — a bareroot line short on free stock (any
        fulfillment, any date), OR
      * the order is placed after the season cutover (default Oct 15) AND is a
        SHIPPED order carrying at least one bareroot line (CEO scope ruling
        2026-09-09: potted-only and farm-pickup orders charge in full
        year-round; an unset fulfillment counts as ship, mirroring the
        GOL-1906 label gate's skip-pickup idiom).

    Either one makes the WHOLE order a single flat $10 deposit regardless of cart
    contents (see ``_build_stripe_line_items``); the balance settles at ship.
    Kept as the one predicate both the line-item builder and the promo gate
    (``_cart_has_preorder``) call, so they never diverge. Ship timing is a
    separate axis: the dormancy ship-window gate (GOL-1906) still decides WHEN
    bareroot leaves the nursery, but no longer forces an in-stock, pre-cutover
    tree onto the deposit path."""
    if today is None:
        today = _date.today()
    reason = _deposit_reason_for_lines(
        order.env,
        _deposit_lines(order),
        order.grove_fulfillment,
        today,
        ship_wave=order.grove_ship_wave or None,
    )
    return reason is not None


def _cart_has_preorder(env, order, payload=None, today=None):
    """True when ``order`` charges as a deposit (GOL-2233) — the boolean the promo
    gate uses to reject a discount code on a deposit cart (GOL-2088, CEO directive
    2026-09-06): the flat $10 deposit defers all goods/shipping/tax, so a discount
    cannot ride it. Delegates to ``_order_takes_deposit`` to stay in lockstep with
    the line-item builder. ``payload`` is accepted for call-site compatibility;
    the deposit decision is stock + date only, no destination zone. ``today`` is
    injectable for tests (defaults to ``_date.today()``)."""
    return _order_takes_deposit(order, today)


def _wv_tax_label(order):
    """The Review & pay summary's tax-line label, e.g. ``WV Sales Tax (6%)``
    (GOL-2450). The percent is read off the account.tax records the goods lines
    actually carry — summing a legacy group tax's children — so the label always
    tells the truth about the rate charged, whatever the WV binding is set to.
    Falls back to the plain label if nothing legible is found. Used only on the
    Stripe-Tax-OFF path (GOL-2568), where Odoo still emits the explicit WV line."""
    seen = order.env["account.tax"]
    for line in order.order_line:
        if line.display_type or not line.product_id or line.reward_id:
            continue
        if line.product_id.default_code == SHIPPING_PRODUCT_CODE:
            continue
        seen |= line.tax_ids
    pct = 0.0
    for tax in seen:
        if tax.amount_type == "group":
            pct += sum(child.amount for child in tax.children_tax_ids if child.amount_type == "percent")
        elif tax.amount_type == "percent":
            pct += tax.amount
    return f"WV Sales Tax ({pct:g}%)" if pct else "Sales tax (WV)"


def _build_stripe_line_items(order, today=None, tax_enabled=False):
    """Turn a draft order's lines into Stripe Checkout line items.

    Returns (line_items, preorder_variant_ids, charged_cents). ``today`` is
    injectable for tests (defaults to ``_date.today()``) so the season-cutover
    branch is deterministic regardless of the wall clock.

    ``tax_enabled`` is the per-tenant Stripe Tax cutover flag (GOL-2568,
    ``_stripe_tax_enabled``). When FALSE (today's behaviour and the rollback),
    goods/shipping lines carry NO Stripe tax code and an explicit WV ``tax`` line
    is appended on the discounted base — byte-identical to the pre-GOL-2568 path.
    When TRUE, Stripe Tax computes destination tax on the session: each goods and
    shipping line carries its Stripe tax code and no ``tax`` line is sent.

    GOL-2233 (ratified by Josh, 2026-09-07 release-train session): an order that
    triggers a deposit — sold-out bareroot OR placed after the season cutover
    (default Oct 15) — is charged ONE flat $10 deposit for the WHOLE order, no
    matter what is in the cart (100 trees = $10 for the same order). Every product
    variant is recorded as a preorder so the oversell guard never refunds a
    deferred line and the ship-time settlement (GOL-2053) collects the entire
    balance (goods + real shipping + recomputed tax = ``amount_total − $10``)
    off-session, with ``setup_future_usage=off_session`` saved at checkout.

    A non-deposit order (in-stock bareroot before the cutover, potted, pickup)
    ships now and is charged in full today, exactly as a fully-in-stock order
    always was: every good at full price, plus the shipping line and any loyalty
    discount. Sales tax is NO LONGER an explicit line (GOL-2568, Josh 2026-09-29)
    — Stripe Tax computes destination tax on the Checkout Session, so each goods
    line carries its Stripe tax code and no "Sales tax" item is sent to Stripe.

    Ship timing is decoupled from this charge decision (GOL-2233 ask): the
    dormancy ship-window gate (GOL-1906) still governs WHEN bareroot leaves the
    nursery, but it no longer forces an in-stock, pre-cutover tree onto the
    deposit path.
    """
    product_lines = [
        line
        for line in order.order_line
        if not line.display_type
        and line.product_id
        and not line.reward_id
        and line.product_id.default_code != SHIPPING_PRODUCT_CODE
    ]

    if _order_takes_deposit(order, today):
        # One flat deposit for the entire cart, regardless of contents/quantity.
        # The amount is $1 for a seed pre-order (GOL-3257), else the $10 bareroot
        # deposit (GOL-2233); a cart never mixes the two.
        deposit = _order_deposit_amount(order)
        line_items = [
            {
                "name": "Seed reservation deposit" if _order_is_seed(order) else "Deposit",
                "kind": "deposit",
                "amount_cents": stripe_gateway.to_cents(deposit),
                "quantity": 1,
            }
        ]
        # Record EVERY product variant as a preorder: none was charged in full
        # today, so the oversell guard must skip them all and the ship-time
        # settlement must collect their whole balance.
        preorder_variant_ids = [line.product_id.id for line in product_lines]
        charged_cents = stripe_gateway.to_cents(deposit)
        return line_items, preorder_variant_ids, charged_cents

    # Ships-now full-charge path: every good at full price + shipping + any
    # loyalty discount, collected today; Stripe Tax adds destination tax on top
    # (no explicit tax line — GOL-2568). The Review & pay summary renders this
    # array verbatim, so it is assembled in the ruling's exact order (GOL-2450 —
    # Josh 2026-09-22): goods, then Discount, then Shipping. Each goods line
    # carries its Stripe tax code so Stripe applies the right per-line rule.
    goods_items = []
    tax_today = 0.0
    for line in product_lines:
        item = {
            "name": line.product_id.display_name,
            "kind": "goods",
            "amount_cents": stripe_gateway.to_cents(line.price_unit),
            "quantity": int(line.product_uom_qty),
        }
        if tax_enabled:
            item["tax_code"] = _stripe_tax_code_for(line.product_id)
        else:
            tax_today += line.price_tax
        goods_items.append(item)
    # Loyalty reward discount (GOL-2088 / GOL-2450): collapse EVERY reward line
    # into ONE negative `discount` line item at pre-tax face value.
    # promotions.normalize_reward_line already puts the whole face on a single
    # line for the common homogeneous-WV cart; sale_loyalty can still split a
    # fixed reward into one line per tax group, so we sum the reward lines here
    # to guarantee the Review & pay summary renders exactly one "Discount" line
    # regardless (Josh saw "$10 on your order" twice). Stripe Tax computes tax on
    # the discounted base itself (the coupon applies before Stripe's tax step), so
    # we no longer net the discount's tax into an explicit line. A deposit cart
    # never reaches here: _create_draft_order rejects a promo code on a deposit
    # cart upstream (CEO directive 2026-09-06), and the deposit branch above
    # ignores reward lines entirely, so no discount ever leaks onto a flat deposit
    # charge.
    discount_items = []
    discount_subtotal = 0.0
    discount_name = None
    discount_low = 0.0  # track the most-negative line so the label is the survivor's
    for line in order.order_line:
        if not line.reward_id or line.display_type:
            continue
        discount_subtotal += line.price_subtotal  # negative, pre-tax face
        if not tax_enabled:
            tax_today += line.price_tax  # negative → reduces the WV tax owed today
        if discount_name is None or line.price_subtotal < discount_low:
            discount_low = line.price_subtotal
            discount_name = line.name or "Discount"
    if discount_name is not None:
        cents = stripe_gateway.to_cents(discount_subtotal)
        if cents != 0:
            discount_items.append({"name": discount_name, "kind": "discount", "amount_cents": cents, "quantity": 1})
    shipping_items = []
    for line in order.order_line:
        if line.display_type or not line.product_id:
            continue
        if line.product_id.default_code != SHIPPING_PRODUCT_CODE:
            continue
        amount = stripe_gateway.to_cents(line.price_unit)
        if amount <= 0:
            continue
        ship_item = {
            "name": line.product_id.display_name,
            "kind": "shipping",
            "amount_cents": amount,
            "quantity": 1,
        }
        if tax_enabled:
            # Shipping code so Stripe applies each state's shipping-taxability
            # rule (GOL-2568). WV taxes shipping; some green-list states don't.
            ship_item["tax_code"] = stripe_gateway.TAX_CODE_SHIPPING
        else:
            tax_today += line.price_tax
        shipping_items.append(ship_item)
    # Stripe Tax OFF (flag off / rollback): one WV tax line on the discounted base,
    # emitted only when positive so an out-of-state (de-taxed) cart never sprouts a
    # spurious line; the label reads the real applied rate (GOL-2450). Stripe Tax ON:
    # no explicit tax line — Stripe adds destination tax on top of the tax-exclusive
    # lines on the hosted page, so charged_cents is the pre-tax amount taken today.
    tax_items = []
    if not tax_enabled and tax_today > 0:
        tax_items.append(
            {
                "name": _wv_tax_label(order),
                "kind": "tax",
                "amount_cents": stripe_gateway.to_cents(tax_today),
                "quantity": 1,
            }
        )
    line_items = goods_items + discount_items + shipping_items + tax_items
    charged_cents = sum(li["amount_cents"] * li["quantity"] for li in line_items)
    return line_items, [], charged_cents


def _find_order_for_session(env, session):
    """Reconcile a Stripe session back to its sale.order by stored session id,
    falling back to the order_id carried in session metadata."""
    SaleOrder = env["sale.order"].sudo()
    session_id = session.get("id")
    if session_id:
        order = SaleOrder.search([("grove_stripe_session_id", "=", session_id)], limit=1)
        if order:
            return order
    meta_order_id = (session.get("metadata") or {}).get("order_id")
    if meta_order_id:
        try:
            return SaleOrder.browse(int(meta_order_id)).exists()
        except (TypeError, ValueError):
            return SaleOrder
    return SaleOrder


def _oversold_lines(order):
    """Product lines that were charged in full but can no longer be fulfilled.

    Excludes the shipping line and any variant recorded as a preorder deposit
    at session time — a preorder is legitimately short on stock, only a line we
    took full payment for and now cannot ship is an oversell.

    Availability is read as ``free_qty`` (on-hand minus stock already reserved
    for other orders) in the *order's own company* — GOL-711. The session-build
    path evaluates stock via ``with_company(current_company)`` (the branch that
    owns the nursery warehouse), but this runs from the public webhook with no
    company in context, so a branch-warehouse quant is invisible in the ambient
    company and ``qty_available`` read 0 → a full-stock line (24 on-hand, 0
    reserved) was refunded as oversold. Pinning the company makes the quant
    visible; ``free_qty`` is the correct "can we still ship this" measure and,
    because draft/sent carts never reserve, accumulated test orders can't drive
    it falsely negative.
    """
    preorder_ids = set()
    for raw in (order.grove_preorder_variant_ids or "").split(","):
        raw = raw.strip()
        if raw.isdigit():
            preorder_ids.add(int(raw))
    oversold = []
    for line in order.order_line:
        if line.display_type or not line.product_id:
            continue
        product = line.product_id
        if product.default_code == SHIPPING_PRODUCT_CODE or product.id in preorder_ids:
            continue
        # Printify merch is printed to order: there is no stock to oversell, and
        # free_qty on a non-storable print-on-demand product is always 0, which
        # would otherwise auto-refund a legitimately paid shirt (spec Review
        # Focus 1, GOL-3314).
        if product.product_tmpl_id.grove_fulfillment_route == "printify":
            continue
        # Shared pool (GOL-2031): count the potted sibling too, or a paid
        # peat-and-bagged order gets auto-refunded as "oversold" while the
        # trees it ships sit potted on the bench.
        available = product.with_company(order.company_id).grove_shared_pool_qty("free_qty")
        if available < line.product_uom_qty:
            oversold.append(line)
    return oversold


# ── Ship-time settlement (GOL-2053) ─────────────────────────────────────────
#
# A deposit-only preorder takes ONLY grove_amount_charged_today at checkout; the
# balance — tree prices + ACTUAL shipping (the labels we bought) + WV tax
# recomputed on that real cost — is captured off-session when the box ships.
#
# Product knobs (CEO-tunable via ir.config_parameter, no code change):
#   grove_headless.settlement_max_retries — automatic retries of a declined card
#     before it drops to manual-only (default 3; the retry cron enforces it).
# Ratified retry/dunning policy (CEO ruling GOL-2054): a declined ship-time
# charge flags the order settlement_failed, duns the customer (hosted Stripe
# pay-link email) + alerts ops on Discord, then AUTO-RETRIES the saved card
# DAILY up to settlement_max_retries. After the final decline the order HOLDS
# in settlement_failed for a human (Josh/Wesley) — it is never auto-cancelled.


def _settlement_shipping_line(order):
    """The GROVE-SHIP line whose price the settlement rewrites to ACTUAL cost,
    or an empty recordset for a pickup order that never carried one."""
    return order.order_line.filtered(lambda ol: ol.product_id and ol.product_id.default_code == SHIPPING_PRODUCT_CODE)[
        :1
    ]


SHIPPING_HANDLING_FEE_PARAM = "grove_headless.shipping_handling_fee"
DEFAULT_SHIPPING_HANDLING_FEE = 2.50  # Josh 2026-10-13 (GOL-2923): flat per-ORDER S&H (was $5 GOL-2895)


def _shipping_handling_fee(env):
    """The shipping & handling fee (USD) added to the ACTUAL carrier cost at
    settlement, on top of the raw Pirate Ship label cost (GOL-2895, Josh
    2026-10-02). Odoo-editable via ir.config_parameter
    ``grove_headless.shipping_handling_fee`` (default $2.50, Josh 2026-10-13
    GOL-2923; was $5.00); a blank or malformed value falls back to the default
    rather than silently dropping the fee.

    Applied PER ORDER — one fee on the single GROVE-SHIP line, NOT per box. Josh
    ruled "assume per order unless I say per box" (2026-10-02); flip to per-box
    here (× number of packed boxes) only on his word. ``grove_actual_shipping_cost``
    is deliberately left as the raw carrier spend so reporting still shows true
    label cost — the fee lives only on the customer-facing shipping line."""
    raw = (env["ir.config_parameter"].sudo().get_param(SHIPPING_HANDLING_FEE_PARAM) or "").strip()
    if raw:
        try:
            fee = float(raw)
            if fee >= 0:
                return round(fee, 2)
        except (ValueError, TypeError):
            pass
        _logger.warning(
            "Malformed %s=%r; using $%.2f default", SHIPPING_HANDLING_FEE_PARAM, raw, DEFAULT_SHIPPING_HANDLING_FEE
        )
    return DEFAULT_SHIPPING_HANDLING_FEE


def _order_handling_fee(env, order):
    """The flat shipping-handling fee this order bills at settlement: $0 for a
    seed pre-order (GOL-3257, Josh 2026-10-13 — seeds carry the actual label
    cost only, no $2.50 handling) and $0 for a Printify order (GOL-3314, Josh
    2026-10-14 — shirts pass the live Printify shipping quote through at cost,
    never the tree handling fee), the standard ``_shipping_handling_fee`` for a
    tree order."""
    if order.grove_is_printify or _order_is_seed(order):
        return 0.0
    return _shipping_handling_fee(env)


def _recompute_ship_total(env, order):
    """Rewrite the GROVE-SHIP line to the ACTUAL packed shipping cost plus the
    flat S&H fee so settlement bills what really shipped, not the checkout
    estimate.

    The customer-facing GROVE-SHIP line becomes ``grove_actual_shipping_cost +
    _order_handling_fee`` (GOL-2895, Josh 2026-10-02) — the handling fee is $2.50
    for a tree order (GOL-2923, Josh 2026-10-13; was $5) and $0 for a seed
    pre-order (GOL-3257, Josh 2026-10-13: a
    seed balance is goods + actual label + tax, no handling). The raw carrier
    spend stays on ``grove_actual_shipping_cost`` for reporting; because the fee rides
    on the line price_unit, both ``amount_total`` and the Stripe Tax line items
    (which read ``price_subtotal``) include it, so the balance and tax are
    computed on actual shipping + fee.

    The authoritative sales tax now comes from Stripe Tax at settlement
    (GOL-2568, ``_settlement_tax_line_items`` + ``create_tax_calculation``), so
    this no longer recomputes Odoo's tax — but we still re-run
    ``_apply_destination_tax`` for a SHIP order so Odoo's own ``amount_total``
    stays a sane fallback (used only when the Stripe Tax calc can't run) and the
    invoice's line taxes remain destination-correct. PICKUP orders transfer at
    the WV farm and keep WV tax."""
    ship_line = _settlement_shipping_line(order)
    if not ship_line and order.grove_fulfillment == "ship" and (order.grove_actual_shipping_cost or 0.0) > 0:
        # A seed pre-order (GOL-3257) is never quoted at checkout, so it reaches
        # settlement with NO GROVE-SHIP line. This is where its actual label cost
        # + handling first lands on the order, so create the line now (WV-taxed;
        # re-taxed to destination by _apply_destination_tax just below). Priced
        # on the next statement, so start it at 0.
        product = _get_shipping_product(env, order.company_id)
        ship_line = (
            order.env["sale.order.line"]
            .sudo()
            .create(
                {
                    "order_id": order.id,
                    "product_id": product.id,
                    "name": "Shipping",
                    "product_uom_qty": 1.0,
                    "price_unit": 0.0,
                }
            )
        )
        wv_state = _get_company_wv_state_tax(env, order.company_id)
        if set(ship_line.tax_ids.ids) != set(wv_state.ids):
            ship_line.tax_ids = [(6, 0, wv_state.ids)]
    if ship_line:
        ship_line.price_unit = (order.grove_actual_shipping_cost or 0.0) + _order_handling_fee(env, order)
    if order.grove_fulfillment == "ship":
        state = order.partner_shipping_id.state_id.code or None
        _apply_destination_tax(env, order, {"state": state})
    order.invalidate_recordset(["amount_untaxed", "amount_tax", "amount_total"])


def _settlement_tax_line_items(order):
    """Stripe Tax calc GOODS line items for the ship-time settlement (GOL-2568).

    Each goods line at its pre-tax subtotal, tagged with its Stripe tax code, so
    ``/v1/tax/calculations`` returns the same destination tax Stripe would have
    charged on a Checkout Session. The ACTUAL shipping line is NOT returned here
    — Stripe rejects the shipping tax code on a ``line_items`` entry, so it rides
    ``create_tax_calculation``'s ``shipping_cost`` param instead (GOL-3992, see
    ``_settlement_shipping_cost``). Reward/discount lines are excluded — a deposit
    cart carries no promo (rejected upstream)."""
    items = []
    for line in order.order_line:
        if line.display_type or not line.product_id or line.reward_id:
            continue
        product = line.product_id
        if product.default_code == SHIPPING_PRODUCT_CODE:
            continue  # shipping goes through shipping_cost, never a line item (GOL-3992)
        amount = stripe_gateway.to_cents(line.price_subtotal)  # whole-line, pre-tax
        if amount <= 0:
            continue
        items.append(
            {
                "amount": amount,
                "reference": product.default_code or f"line-{line.id}",
                "tax_code": _stripe_tax_code_for(product),
                "quantity": 1,
            }
        )
    return items


def _settlement_shipping_cost(order):
    """The ACTUAL shipping line as a Stripe Tax ``shipping_cost`` (GOL-3992).

    ``/v1/tax/calculations`` takes shipping only through ``shipping_cost[amount]``
    / ``shipping_cost[tax_code]`` — the shipping tax code (txcd_92010001) is
    rejected on a ``line_items`` entry, which silently sent every settlement back
    to Odoo's fallback tax (GOL-3992). The shipping line's price_unit was already
    rewritten to grove_actual_shipping_cost + S&H fee upstream. Returns
    {"amount": cents, "tax_code": TAX_CODE_SHIPPING} for the first positive
    shipping line, or None when the order has none (e.g. a pickup order)."""
    for line in order.order_line:
        if line.display_type or not line.product_id or line.reward_id:
            continue
        if line.product_id.default_code != SHIPPING_PRODUCT_CODE:
            continue
        amount = stripe_gateway.to_cents(line.price_subtotal)  # whole-line, pre-tax
        if amount > 0:
            return {"amount": amount, "tax_code": stripe_gateway.TAX_CODE_SHIPPING}
    return None


# ── Checkout tax-estimate endpoint (GOL-4144) ───────────────────────────────
# A per-process TTL cache keyed by (tenant, cart, address). The storefront calls
# the estimate once per COMPLETED address/pickup choice (not per keystroke), but a
# shopper may step back and forward, or two tabs may race; caching the Stripe Tax
# result for an identical (cart, address) keeps us from re-billing
# ``/v1/tax/calculations`` for the same question. Best-effort and per-worker (Odoo
# runs several gevent/prefork workers): a miss just re-asks Stripe, never a wrong
# number. Bounded + TTL'd so it can't grow unboundedly or serve a stale rate.
_TAX_ESTIMATE_CACHE = collections.OrderedDict()
_TAX_ESTIMATE_CACHE_TTL = 15 * 60  # seconds — a quote the shopper is mid-checkout on
_TAX_ESTIMATE_CACHE_MAX = 256


def _tax_estimate_cache_key(tenant, payload):
    """Hashable identity of a (tenant, cart, address, fulfillment, promo) request.

    Only the inputs that move the tax: the goods (variant_id + quantity, order-
    independent), the ship-to address, pickup vs ship, and the promo code (it
    changes the taxable base). Contact details are deliberately excluded — they do
    not affect destination tax and would fragment the cache per shopper."""
    items = sorted((int(i.get("variant_id") or 0), int(i.get("quantity") or 0)) for i in (payload.get("items") or []))
    ship = payload.get("shipping") or {}
    addr = (
        (ship.get("street") or "").strip(),
        (ship.get("street2") or "").strip(),
        (ship.get("city") or "").strip(),
        (ship.get("state") or "").strip(),
        (ship.get("zip") or "").strip(),
        (ship.get("country") or "").strip(),
    )
    fulfillment = (payload.get("fulfillment") or "").strip().lower()
    promo = (payload.get("promo_code") or "").strip().upper()
    return (tenant, tuple(items), addr, fulfillment, promo)


def _tax_estimate_cache_get(key):
    entry = _TAX_ESTIMATE_CACHE.get(key)
    if not entry:
        return None
    stamped, value = entry
    if time.time() - stamped > _TAX_ESTIMATE_CACHE_TTL:
        _TAX_ESTIMATE_CACHE.pop(key, None)
        return None
    _TAX_ESTIMATE_CACHE.move_to_end(key)
    return value


def _tax_estimate_cache_put(key, value):
    _TAX_ESTIMATE_CACHE[key] = (time.time(), value)
    _TAX_ESTIMATE_CACHE.move_to_end(key)
    while len(_TAX_ESTIMATE_CACHE) > _TAX_ESTIMATE_CACHE_MAX:
        _TAX_ESTIMATE_CACHE.popitem(last=False)


def _compute_tax_estimate(website, env, payload):
    """Core of POST /checkout/tax/estimate (GOL-4144): Stripe's destination tax on
    a cart + ship-to (or pickup), so the storefront can fill the "Sales tax" row
    BEFORE the redirect instead of waiting for the Stripe page.

    Request-object-free (takes ``website``/``env``/``payload``) so it is unit-
    testable exactly like ``_create_draft_order``. Returns ``(body, error)`` — a
    JSON-ready dict and ``None`` on success, or ``(None, Response)`` to surface.

    We build a draft order inside a rolled-back savepoint (the shopper may not have
    entered contact details yet, so we graft on a synthetic contact and keep the
    REAL shipping/fulfillment — only the address drives tax), reuse the settlement
    building blocks ``_settlement_tax_line_items`` / ``_settlement_shipping_cost``
    for the exact line/shipping shapes Stripe will tax, and call
    ``create_tax_calculation`` against ``_stripe_ship_address`` (ship-to for a ship
    order, the WV farm for pickup). A DEPOSIT order charges a flat deposit today
    with NO tax, so its whole tax is returned as due WITH THE BALANCE at ship, not
    due today (GOL-2233/2568).

    Entirely behind ``_stripe_tax_enabled(order)``: with the flag OFF we never call
    Stripe and return ``{"enabled": False}`` — the checkout still emits its own WV
    tax line, so the page shows nothing new and the flag-off path is byte-identical
    to today."""
    tenant = website.grove_tenant_slug()
    cache_key = _tax_estimate_cache_key(tenant, payload)
    cached = _tax_estimate_cache_get(cache_key)
    if cached is not None:
        return {**cached, "cached": True}, None

    # Synthetic contact so the estimate works before the shopper fills contact
    # (phone is a hard checkout requirement that tax does not depend on); the real
    # shipping/fulfillment is preserved because the ship-to is what Stripe taxes.
    est_payload = dict(payload)
    est_payload["contact"] = {"name": "Tax estimate", "email": "tax-estimate@grove.invalid", "phone": "0000000000"}
    est_payload.pop("billing", None)

    class _Unwind(Exception):
        def __init__(self, body, error):
            self.body = body
            self.error = error

    try:
        # Roll the whole thing back: _create_draft_order writes a partner + order
        # rows we never want to persist for a mere estimate.
        with env.cr.savepoint():
            order, error = _create_draft_order(website, env, est_payload)
            if error is not None:
                raise _Unwind(None, error)

            if not _stripe_tax_enabled(order):
                raise _Unwind({"enabled": False}, None)

            secret_key = _tenant_secret_key(tenant)
            if not secret_key:
                raise _Unwind(None, _json_response({"error": "Checkout is not configured yet"}, status=503))

            tax_line_items = _settlement_tax_line_items(order)
            tax_shipping_cost = _settlement_shipping_cost(order)
            is_deposit = _order_takes_deposit(order)
            if not tax_line_items and not tax_shipping_cost:
                raise _Unwind(
                    {
                        "enabled": True,
                        "tax": 0.0,
                        "is_deposit": is_deposit,
                        "tax_due_today": 0.0,
                        "tax_due_at_ship": 0.0,
                        "currency": order.currency_id.name,
                        "jurisdictions": [],
                    },
                    None,
                )

            try:
                calc = stripe_gateway.create_tax_calculation(
                    secret_key,
                    line_items=tax_line_items,
                    shipping_cost=tax_shipping_cost,
                    address=_stripe_ship_address(env, order),
                )
            # Best-effort: a gateway/network error must degrade to the checkout's
            # own figure, not 500.
            except Exception as exc:  # noqa: BLE001
                _logger.warning("Checkout tax estimate failed for tenant %s: %s", tenant, exc)
                err = _json_response({"error": "Tax provider error computing estimate"}, status=502)
                raise _Unwind(None, err) from exc

            tax = round(int(calc.get("tax_amount_exclusive") or 0) / 100.0, 2)
            body = {
                "enabled": True,
                "tax": tax,
                "is_deposit": is_deposit,
                # A deposit order takes a flat deposit today with NO tax; the entire
                # tax rides the ship-time balance. A ships-now order is charged in
                # full today, tax included.
                "tax_due_today": 0.0 if is_deposit else tax,
                "tax_due_at_ship": tax if is_deposit else 0.0,
                "currency": order.currency_id.name,
                "jurisdictions": calc.get("tax_breakdown") or [],
            }
            raise _Unwind(body, None)
    except _Unwind as unwound:
        if unwound.error is not None:
            return None, unwound.error
        if unwound.body.get("enabled") and "tax" in unwound.body:
            _tax_estimate_cache_put(cache_key, unwound.body)
        return unwound.body, None


def _resolve_saved_card(secret_key, order):
    """(customer, payment_method) for the off-session charge.

    Prefers the ids already persisted on the order; otherwise reads them back
    from the DEPOSIT intent (setup_future_usage attached the method to the
    customer) and caches them so a retry does not re-hit Stripe. Returns
    (None, None) when neither the order nor a retrievable intent yields a card —
    the caller then duns for a manual payment instead of charging."""
    customer = order.grove_stripe_customer or None
    payment_method = order.grove_stripe_payment_method or None
    if customer and payment_method:
        return customer, payment_method
    pi_id = order.grove_stripe_payment_intent
    if not pi_id:
        return customer, payment_method
    try:
        intent = stripe_gateway.retrieve_payment_intent(secret_key, pi_id)
    except stripe_gateway.StripeError as exc:
        _logger.error("Could not retrieve deposit intent %s for %s: %s", pi_id, order.name, exc)
        return customer, payment_method
    customer = customer or intent.get("customer")
    payment_method = payment_method or intent.get("payment_method")
    vals = {}
    if customer and not order.grove_stripe_customer:
        vals["grove_stripe_customer"] = customer
    if payment_method and not order.grove_stripe_payment_method:
        vals["grove_stripe_payment_method"] = payment_method
    if vals:
        order.write(vals)
    return customer, payment_method


def _settlement_pay_link(env, order, secret_key, amount_cents):
    """A hosted Stripe Checkout URL for the customer to pay the balance manually
    after an off-session decline (GOL-2053 acceptance 4). Best-effort: returns
    None if the session can't be created, so the dunning email still sends with
    a 'contact us' fallback. The session is tagged purpose=settlement so its
    completion webhook settles the order without re-confirming it."""
    base = (env["ir.config_parameter"].sudo().get_param("web.base.url") or "").rstrip("/")
    try:
        session = stripe_gateway.create_checkout_session(
            secret_key,
            line_items=[{"name": f"Balance due — order {order.name}", "amount_cents": amount_cents, "quantity": 1}],
            success_url=f"{base}/shop/confirmation?order={order.id}",
            cancel_url=f"{base}/shop/cart",
            customer_email=order.partner_id.email,
            metadata={"order_id": order.id, "order_ref": order.name, "purpose": "settlement"},
        )
    except stripe_gateway.StripeError as exc:
        _logger.error("Dunning pay-link creation failed for %s: %s", order.name, exc)
        return None
    return session.get("url")


def _send_dunning_email(env, order, amount_due, pay_url):
    """Best-effort dunning email after a ship-time decline. Copy is deliberately
    plain and honest (the plant already shipped); the ratified final wording is
    a CEO decision on GOL-2052 — this is the functional default."""
    email = order.partner_id.email
    if not email:
        return
    if pay_url:
        cta = f'<p><a href="{pay_url}">Pay your balance securely here</a>.</p>'
    else:
        cta = "<p>Please reply to this email and we'll send you a secure payment link.</p>"
    body = (
        f"<p>Hi {order.partner_id.name or 'there'},</p>"
        f"<p>Your order {order.name} has shipped! We tried to collect the remaining "
        f"balance of ${amount_due:.2f} (your tree total plus actual shipping and tax) "
        f"on the card you used at checkout, but it didn't go through.</p>"
        f"{cta}"
        f"<p>Thank you — Goldberry Grove Nursery</p>"
    )
    subject = f"Payment needed for your shipped order {order.name}"
    env["grove.email.log"].sudo().log_and_send(
        order,
        "dunning",
        email,
        subject,
        mail_vals={
            "subject": subject,
            "email_to": email,
            **mail_from_vals(env, order.company_id),
            "body_html": body,
            "auto_delete": True,
        },
    )


def _settlement_max_retries(env):
    """CEO-tunable automatic-retry cap (ir.config_parameter, default 3)."""
    return int(env["ir.config_parameter"].sudo().get_param("grove_headless.settlement_max_retries", 3))


def _mark_settlement_failed(env, order, secret_key, amount_cents, *, reason, needs_customer=False):
    """BUCKET 1 — the card could not be charged (GOL-3011).

    A decline / expired card / insufficient funds / no saved card / SCA
    (``authentication_required``). Flag the status, post chatter, alert ops on
    Discord, and email the customer a hosted payment link. The order STAYS shipped
    — the decline never rolls back the fulfilment (GOL-2053 acceptance 4).

    The chatter/alert now state what ACTUALLY happens next (GOL-3011) rather than a
    blanket 'will retry': an SCA decline needs the customer to authenticate, so an
    off-session auto-retry is disabled and we wait on the pay link; an ordinary
    decline auto-retries daily until ``settlement_max_retries`` is hit, after which
    it is manual-only."""
    balance = round(amount_cents / 100.0, 2)
    order.write({"grove_checkout_status": "settlement_failed"})
    attempts = order.grove_settlement_attempts or 0
    max_retries = _settlement_max_retries(env)
    if needs_customer:
        next_action = (
            "authentication (SCA) is required — an automatic retry cannot clear this; "
            "awaiting the customer's payment via the link"
        )
    elif attempts < max_retries:
        next_action = f"will auto-retry on the next daily run (attempt {attempts} of {max_retries})"
    else:
        next_action = (
            f"auto-retries exhausted ({attempts} of {max_retries}); awaiting the "
            "customer's payment via the link or a manual Retry settlement"
        )
    note = (
        f"Ship-time settlement of ${balance:.2f} failed ({reason}). Order stays "
        f"SHIPPED; customer has been emailed a payment link. {next_action.capitalize()}."
    )
    order.message_post(body=note)
    _notify_discord(
        f":rotating_light: Settlement FAILED on {order.name} — ${balance:.2f} unpaid "
        f"({reason}). Shipped but unsettled; customer dunned. {next_action.capitalize()}."
    )
    pay_url = _settlement_pay_link(env, order, secret_key, amount_cents)
    _send_dunning_email(env, order, balance, pay_url)


# Stripe ``error.type`` values that mean Stripe REJECTED the request before any
# charge was attempted — no money moved, so a retry (with a fresh idempotency key)
# is safe and the customer must NOT be dunned (GOL-3011 bucket 2). Everything else
# with a received-but-failed response, plus a transport error where we got no
# response at all, leaves the outcome UNKNOWN (bucket 3 — reconcile first).
_KNOWN_NOT_CHARGED_TYPES = frozenset({"invalid_request_error", "authentication_error", "idempotency_error"})


def _classify_gateway_error(exc):
    """Split a non-card ``StripeError`` into 'known_not_charged' | 'unknown' (GOL-3011).

    known_not_charged — Stripe rejected the request before processing it (4xx
    invalid_request / authentication / permission / config, e.g. the restricted
    rk_live key that lacked Payment Intents: Write on S00357). No charge exists.

    unknown — no response (timeout / connection reset), a 5xx, a rate-limit, or an
    ``api_error``: Stripe may have processed the charge before we lost the answer,
    so we must reconcile before ever retrying. Default to 'unknown' when unsure —
    the safe side is never to double-charge."""
    status = exc.http_status
    etype = exc.error_type
    if status is None:  # no response received at all → outcome unverifiable
        return "unknown"
    if status >= 500 or status == 429 or etype == "api_error":
        return "unknown"
    if etype in _KNOWN_NOT_CHARGED_TYPES or 400 <= status < 500:
        return "known_not_charged"
    return "unknown"


def _mark_settlement_error(env, order, amount_cents, *, reason, reconcile):
    """BUCKET 2 & 3 — an error where no charge was made (known_not_charged) or the
    outcome is UNKNOWN (reconcile) (GOL-3011).

    Distinct from ``settlement_failed``: the customer is NOT at fault, so we do NOT
    dun them. The order parks in ``settlement_error`` (``grove_settlement_reconcile``
    flags the unknown-outcome case for ops), the retry cron picks it up with
    backoff, and Discord names the order / amount / error once and escalates to ops
    once auto-retries are exhausted."""
    balance = round(amount_cents / 100.0, 2)
    order.write({"grove_checkout_status": "settlement_error"})
    attempts = order.grove_settlement_attempts or 0
    max_retries = _settlement_max_retries(env)
    exhausted = attempts >= max_retries
    if reconcile:
        next_action = "outcome UNKNOWN — the retry will reconcile with Stripe before charging (never double-charges)"
    elif exhausted:
        next_action = f"auto-retries exhausted ({attempts} of {max_retries}); needs a manual Retry settlement"
    else:
        next_action = f"will auto-retry on the next daily run (attempt {attempts} of {max_retries})"
    order.message_post(
        body=(
            f"Ship-time settlement ERROR on ${balance:.2f} ({reason}). Order stays "
            f"SHIPPED; the customer was NOT charged and was NOT dunned (not their "
            f"fault). {next_action.capitalize()}."
        )
    )
    if exhausted and not reconcile:
        _notify_discord(
            f":rotating_light: Settlement ERROR on {order.name} — ${balance:.2f} ({reason}). "
            f"Auto-retries EXHAUSTED ({attempts} of {max_retries}); ops must run Retry settlement."
        )
    else:
        _notify_discord(
            f":warning: Settlement error on {order.name} — ${balance:.2f} ({reason}). {next_action.capitalize()}."
        )


def _reconcile_settlement(env, order, secret_key):
    """Look an outcome-UNKNOWN order up at Stripe and decide whether it is safe to
    (re-)charge (GOL-3011 bucket 3). Returns one of:

      settled       — a prior settlement charge already SUCCEEDED; the order is
                      marked settled and NO new charge must be made.
      still_pending — a prior charge exists but is not yet final, OR Stripe could
                      not be reached; hold and do not charge.
      none          — Stripe confirms no settlement charge exists; safe to charge.

    Searches by the metadata we stamp on every off-session settlement intent
    (``order_ref`` + ``purpose=ship_settlement``). Search has no 24h TTL so it
    stays authoritative past the idempotency window; its ~1 min indexing lag is
    covered by the stable idempotency key the caller reuses for the fresh charge."""
    query = f"metadata['order_ref']:'{order.name}' AND metadata['purpose']:'ship_settlement'"
    try:
        intents = stripe_gateway.search_payment_intents(secret_key, query)
    except Exception as exc:  # noqa: BLE001 — any search failure means we cannot confirm; stay parked
        _logger.warning("Settlement reconcile search failed for %s; staying parked: %s", order.name, exc)
        order.message_post(
            body=f"Settlement reconcile could not reach Stripe; still reconciling (no charge made): {exc}"
        )
        return "still_pending"
    succeeded = next((pi for pi in intents if pi.get("status") == "succeeded"), None)
    if succeeded:
        order.write(
            {
                "grove_checkout_status": "settled",
                "grove_settlement_payment_intent": succeeded.get("id") or order.grove_settlement_payment_intent,
                "grove_settlement_reconcile": False,
                "grove_settlement_needs_customer": False,
            }
        )
        order.message_post(
            body=(
                f"Reconciled with Stripe: a prior settlement charge already SUCCEEDED "
                f"(intent {succeeded.get('id')}); marked settled, no new charge made."
            )
        )
        _notify_discord(
            f":white_check_mark: Settlement reconciled on {order.name} — prior charge succeeded; no double-charge."
        )
        return "settled"
    not_final = {"processing", "requires_capture", "requires_action", "requires_confirmation"}
    if any(pi.get("status") in not_final for pi in intents):
        order.message_post(
            body="Reconciled with Stripe: a prior settlement charge is still processing; holding, no new charge."
        )
        return "still_pending"
    return "none"


def settle_order_at_ship(env, order):
    """Capture a preorder's deferred balance off-session at ship (GOL-2053).

    Idempotent and safe to call from either ship trigger (label purchase or the
    operator mark-shipped path): an order already ``settled`` is a no-op, and the
    order-scoped Idempotency-Key means a replayed charge returns the original
    intent instead of double-billing. Never raises — a decline or gateway error
    is recorded on the order (the plant has shipped), never propagated.

    Returns a short status string for the caller/tests:
      settled | already_settled | not_applicable | nothing_due | no_key |
      settlement_failed | settlement_error
    """
    order.ensure_one()
    # Serialise this order's settlement so a retry cron run and a manual "Retry
    # settlement" (or two cron ticks) can never charge concurrently (GOL-3011):
    # the second caller blocks on FOR UPDATE, then re-reads the committed status
    # below and short-circuits if the first already settled it. Re-locking a row
    # already locked earlier in the same txn (the mark-shipped / collect paths)
    # is a harmless no-op.
    env.cr.execute("SELECT id FROM sale_order WHERE id = %s FOR UPDATE", (order.id,))
    order.invalidate_recordset(
        [
            "state",
            "grove_fulfillment_state",
            "grove_fulfillment_stage",
            "grove_checkout_status",
            "grove_settlement_attempts",
            "grove_settlement_reconcile",
            "grove_settlement_idem_key",
            "grove_settlement_needs_customer",
            "grove_settlement_payment_intent",
        ]
    )
    # Backstop for every caller: a cancelled order is never charged. Checked after
    # the lock so a cancel that landed while this waited is honoured. Writes
    # nothing, so the order is not marked paid or settled.
    if order.state == "cancel" or order.grove_fulfillment_stage == "cancelled":
        _logger.warning("Ship-time settlement refused for %s: the order is cancelled", order.name)
        return "not_applicable"
    status = order.grove_checkout_status
    if status == "settled":
        return "already_settled"
    # Only a deposit-only order (or one whose earlier settlement failed/errored)
    # has a deferred balance. A fully-in-stock order already collected
    # shipping+tax at checkout, and a non-checkout order has nothing to settle.
    if status not in ("deposit_paid", "settlement_failed", "settlement_error"):
        return "not_applicable"

    # Consult-built backstop (GOL-3007), non-raising half. The operator ship-commit
    # actions already raise UserError before a label is bought, but the automated
    # settlement callers — the retry cron (_cron_retry_settlements) and the Pirate
    # Ship batch reconcile — call here directly and must NEVER raise (one order
    # cannot wedge a bulk loop, and _grove_settle_at_ship swallows anyway). So here
    # we HOLD rather than raise: a consult mix with no recorded compliance check
    # does not get its balance charged. The deposit already taken at checkout is
    # untouched; status stays deposit_paid so settlement re-runs once the check is
    # recorded. Loud chatter + Discord so ops knows to fill the note, not silent.
    if order._grove_consult_compliance_missing():
        _logger.warning("Ship-time settlement HELD for %s: consult mix has no recorded compliance check", order.name)
        order.message_post(body=f"⏸️ Balance settlement HELD. {order.GROVE_CONSULT_COMPLIANCE_MSG}")
        _notify_discord(
            f"Balance settlement HELD on {order.name}: consult-built mix with no recorded compliance check. "
            f"Record the species check in 'Compliance check / substitutions' on the order, then re-settle."
        )
        return "compliance_hold"

    _recompute_ship_total(env, order)

    tenant = order.website_id.grove_tenant_slug() if order.website_id else None
    secret_key = _tenant_secret_key(tenant)

    # Ask Stripe Tax for the authoritative settlement tax on the ACTUAL shipped
    # goods + real shipping (GOL-2568), only when the tenant flag is ON. Best-effort:
    # a calc failure falls back to Odoo's amount_total so settlement still runs. With
    # the flag OFF, tax_calc stays None and the balance is Odoo's amount_total minus
    # the deposit — byte-identical to the pre-GOL-2568 settlement.
    tax_calc = None
    tax_line_items = _settlement_tax_line_items(order)
    tax_shipping_cost = _settlement_shipping_cost(order)
    if _stripe_tax_enabled(order) and secret_key and (tax_line_items or tax_shipping_cost):
        try:
            tax_calc = stripe_gateway.create_tax_calculation(
                secret_key,
                line_items=tax_line_items,
                shipping_cost=tax_shipping_cost,
                address=_stripe_ship_address(env, order),
            )
        except Exception as exc:  # noqa: BLE001 — tax calc is best-effort; a gateway/network error must not break settlement
            # Safe (the customer is still taxed, on Odoo's own amount_total) but a
            # degraded tax source on a money path — so it must be VISIBLE, not a log
            # line nobody reads (GOL-2910). Chatter for the order's audit trail,
            # Discord so ops knows Stripe Tax is not the source of this balance.
            _logger.warning("Ship-time Stripe Tax calc failed for %s; using Odoo tax: %s", order.name, exc)
            order.message_post(
                body=(
                    f"Stripe Tax calculation failed at ship-time settlement ({exc}); the balance "
                    f"fell back to Odoo's computed tax (${order.amount_tax or 0.0:.2f})."
                )
            )
            _notify_discord(
                f":warning: Stripe Tax FALLBACK on {order.name}: ship-time tax calc failed ({exc}); "
                f"settling on Odoo's tax ${order.amount_tax or 0.0:.2f} instead. Reconcile in Stripe Tax."
            )

    if tax_calc:
        # Base = goods line_items + the shipping_cost that now rides its own param
        # (GOL-3992); tax_amount_exclusive already covers both goods and shipping.
        base_cents = sum(int(li["amount"]) * int(li.get("quantity", 1)) for li in tax_line_items)
        if tax_shipping_cost:
            base_cents += int(tax_shipping_cost["amount"])
        stripe_tax_cents = int(tax_calc.get("tax_amount_exclusive") or 0)
        order.write(
            {
                "grove_stripe_tax_amount": round(stripe_tax_cents / 100.0, 2),
                "grove_stripe_tax_jurisdictions": json.dumps(tax_calc.get("tax_breakdown") or []),
                "grove_stripe_tax_recorded": True,
            }
        )
        balance = round((base_cents + stripe_tax_cents) / 100.0 - (order.grove_amount_charged_today or 0.0), 2)
    else:
        balance = round((order.amount_total or 0.0) - (order.grove_amount_charged_today or 0.0), 2)
    if balance <= 0:
        order.write({"grove_checkout_status": "settled"})
        order.message_post(body=f"Ship-time settlement: nothing further due (balance ${balance:.2f}).")
        return "nothing_due"
    amount_cents = stripe_gateway.to_cents(balance)

    if not secret_key:
        _logger.error("Ship-time settlement: no Stripe key for %s (tenant %s)", order.name, tenant)
        order.message_post(body="Ship-time settlement could not run: Stripe key is not configured.")
        return "no_key"

    now = fields.Datetime.now()
    attempts = (order.grove_settlement_attempts or 0) + 1
    customer, payment_method = _resolve_saved_card(secret_key, order)
    if not customer or not payment_method:
        # Bucket 1 (card could not be charged): no card on file. No charge was
        # attempted, so no reconcile and no idempotency key to preserve.
        order.write(
            {
                "grove_settlement_attempts": attempts,
                "grove_settlement_last_attempt": now,
                "grove_settlement_reconcile": False,
            }
        )
        _mark_settlement_failed(env, order, secret_key, amount_cents, reason="no saved card on file")
        return "settlement_failed"

    # Reconcile-before-charge (GOL-3011 bucket 3): if a prior attempt left the
    # outcome UNKNOWN, confirm with Stripe that no charge landed before we ever
    # create another one. A confirmed success settles here; a pending charge or an
    # unreachable Stripe keeps the order parked (no second charge).
    if order.grove_settlement_reconcile:
        verdict = _reconcile_settlement(env, order, secret_key)
        if verdict == "settled":
            return "settled"
        if verdict == "still_pending":
            order.write({"grove_settlement_last_attempt": now})
            return "settlement_error"
        # verdict == "none": Stripe confirms no charge exists → safe to charge.

    # Idempotency key (GOL-2053/2054/3011). Stripe caches a response against an
    # Idempotency-Key for 24h, so replaying the SAME key returns the ORIGINAL
    # result instead of charging again. We exploit that two ways:
    #   • While reconciling an unknown outcome, REUSE the stored key so a replay
    #     within 24h dedupes even if Search's ~1 min index lag hid a just-created
    #     intent — the belt to Search's suspenders.
    #   • Otherwise a per-ATTEMPT key gives each retry of a clean decline /
    #     known-not-charged a genuinely new charge, while still deduping a
    #     concurrent double-fire of the SAME attempt (label-purchase + mark-shipped
    #     compute the same attempts=N → identical key).
    # The primary double-charge guard remains the status=="settled" short-circuit
    # above, now under a row lock.
    if order.grove_settlement_reconcile and order.grove_settlement_idem_key:
        idem = order.grove_settlement_idem_key
    else:
        idem = f"grove-settle-{order.id}-{attempts}"
    try:
        intent = stripe_gateway.create_payment_intent(
            secret_key,
            amount_cents=amount_cents,
            customer=customer,
            payment_method=payment_method,
            metadata={"order_ref": order.name, "order_id": order.id, "purpose": "ship_settlement"},
            idempotency_key=idem,
            description=f"Ship-time balance for {order.name}",
        )
    except stripe_gateway.StripeCardError as exc:
        # Bucket 1: the card could not be charged. An authentication_required (SCA)
        # decline can NEVER clear off-session, so it goes straight to the pay link
        # with auto-retry disabled; any other decline keeps the daily auto-retry.
        sca = "authentication_required" in (exc.code or "", exc.decline_code or "")
        order.write(
            {
                "grove_settlement_attempts": attempts,
                "grove_settlement_last_attempt": now,
                "grove_settlement_idem_key": idem,
                "grove_settlement_reconcile": False,
                "grove_settlement_needs_customer": sca,
                "grove_settlement_payment_intent": exc.payment_intent or order.grove_settlement_payment_intent,
            }
        )
        decline_reason = f"card declined ({exc.decline_code or exc.code or 'declined'})"
        reason = "authentication required (SCA)" if sca else decline_reason
        _mark_settlement_failed(env, order, secret_key, amount_cents, reason=reason, needs_customer=sca)
        return "settlement_failed"
    except stripe_gateway.StripeError as exc:
        # Bucket 2 (known not charged) vs bucket 3 (outcome unknown). Keep the order
        # retryable in settlement_error; never dun the customer (not their fault).
        bucket = _classify_gateway_error(exc)
        reconcile = bucket == "unknown"
        order.write(
            {
                "grove_settlement_attempts": attempts,
                "grove_settlement_last_attempt": now,
                "grove_settlement_idem_key": idem,
                "grove_settlement_reconcile": reconcile,
            }
        )
        _logger.error("Ship-time settlement gateway error for %s (%s): %s", order.name, bucket, exc)
        _mark_settlement_error(env, order, amount_cents, reason=str(exc), reconcile=reconcile)
        return "settlement_error"

    # Record a tax/transaction from the calculation (GOL-2568) so Stripe Tax's
    # reports include the settled tax. Best-effort — the charge already
    # succeeded, so a reporting-record failure must not fail settlement.
    if tax_calc and tax_calc.get("id"):
        try:
            stripe_gateway.create_tax_transaction(secret_key, calculation=tax_calc["id"], reference=order.name)
        except Exception as exc:  # noqa: BLE001 — reporting record is best-effort; the charge already succeeded
            _logger.warning("Ship-time tax transaction record failed for %s: %s", order.name, exc)

    order.write(
        {
            "grove_checkout_status": "settled",
            "grove_settlement_payment_intent": intent.get("id") or order.grove_settlement_payment_intent,
            "grove_settlement_attempts": attempts,
            "grove_settlement_last_attempt": now,
            "grove_settlement_reconcile": False,
            "grove_settlement_needs_customer": False,
        }
    )
    # Name the tax source honestly: only call it "Stripe tax" when Stripe Tax
    # actually ran (tax_calc present). With the flag OFF the figure is Odoo's own
    # destination-rule tax, so label it "sales tax" (GOL-3074).
    settled_tax = order.grove_stripe_tax_amount if tax_calc else order.amount_tax
    tax_label = "Stripe tax" if tax_calc else "sales tax"
    # Only describe shipping + handling when the order actually carried a GROVE-SHIP
    # line (GOL-3011): a PICKUP order has none — it transfers at the farm — so the
    # old blanket "actual shipping $0.00 + $5.00 handling" wording misled ops into
    # thinking a handling line existed. For pickup, report just the captured balance
    # and tax. Label the tax honestly (GOL-3074): "Stripe tax" only when Stripe Tax
    # actually ran, else Odoo's own destination-rule "sales tax". Handling is
    # order-aware (GOL-3257): $0 for a seed pre-order, so omit the clause when zero.
    if _settlement_shipping_line(order):
        handling = _order_handling_fee(env, order)
        handling_note = f" + ${handling:.2f} handling" if handling else ""
        breakdown = (
            f" — actual shipping ${order.grove_actual_shipping_cost or 0.0:.2f}"
            f"{handling_note}, {tax_label} ${settled_tax or 0.0:.2f}"
        )
    else:
        breakdown = f" (farm pickup — no shipping), {tax_label} ${settled_tax or 0.0:.2f}"
    order.message_post(body=f"Ship-time settlement captured ${balance:.2f} off-session{breakdown}.")
    return "settled"


def _handle_settlement_paid(env, order, session):
    """A customer paid the dunning link (purpose=settlement): mark the order
    settled and record the intent, WITHOUT re-running the oversell / confirm /
    receipt path a first-time checkout does."""
    if order.grove_checkout_status != "settled":
        order.write(
            {
                "grove_checkout_status": "settled",
                "grove_settlement_payment_intent": session.get("payment_intent")
                or order.grove_settlement_payment_intent,
            }
        )
        order.message_post(body="Ship-time balance paid by the customer via the payment link.")
    return "settled"


def _writeback_stripe_tax(env, order, session):
    """Record the tax Stripe actually charged on the Checkout Session as the
    authoritative figure (GOL-2568, write-back approach B).

    Sales tax now rides Stripe Tax, so Stripe's ``total_details.amount_tax`` (not
    Odoo's computed estimate) is what the customer paid. We store it — plus the
    per-jurisdiction breakdown when the webhook payload carries it — so the order
    and its invoice reflect the real charge. In Grove's model (WV registered, $0
    out of state — the same shape as the retired ``_apply_destination_tax``)
    Odoo's computed tax already equals Stripe's, so the sale order's amount_tax,
    hence the invoice, matches the charge. A divergence beyond a cent is surfaced
    for manual reconciliation rather than silently rewriting line taxes in the
    webhook hot path."""
    details = session.get("total_details") or {}
    amount_tax_cents = details.get("amount_tax")
    if amount_tax_cents is None:
        return
    stripe_tax = round(int(amount_tax_cents) / 100.0, 2)
    vals = {"grove_stripe_tax_amount": stripe_tax, "grove_stripe_tax_recorded": True}
    breakdown = (details.get("breakdown") or {}).get("taxes")
    if breakdown:
        vals["grove_stripe_tax_jurisdictions"] = json.dumps(breakdown)
    order.write(vals)
    odoo_tax = round(order.amount_tax or 0.0, 2)
    if abs(odoo_tax - stripe_tax) > 0.01:
        delta = abs(odoo_tax - stripe_tax)
        order.message_post(
            body=(
                f"Stripe Tax charged ${stripe_tax:.2f} but Odoo computed ${odoo_tax:.2f} "
                f"(Δ ${delta:.2f}). Stripe is authoritative; the invoice tax may need manual "
                f"reconciliation."
            )
        )
        _notify_discord(f":warning: Tax mismatch on {order.name}: Stripe ${stripe_tax:.2f} vs Odoo ${odoo_tax:.2f}.")


def _handle_session_completed(env, session):
    """checkout.session.completed: record the payment intent, then either
    refund an oversell or mark the order paid/deposit-paid and confirm it."""
    order = _find_order_for_session(env, session)
    if not order:
        return "order_not_found"

    # A dunning payment (customer clearing a failed ship-time settlement) settles
    # the order directly — it must not re-run oversell/confirm/receipt (GOL-2053).
    if (session.get("metadata") or {}).get("purpose") == "settlement":
        return _handle_settlement_paid(env, order, session)

    payment_intent = session.get("payment_intent")
    vals = {}
    if payment_intent:
        vals["grove_stripe_payment_intent"] = payment_intent
    # Persist the saved-card handle for the ship-time off-session settlement
    # (GOL-2053): setup_future_usage=off_session attaches the payment method to a
    # Customer, whose id the completed session carries. The payment_method id is
    # resolved from the deposit intent at settlement (it is not on the session).
    customer = session.get("customer")
    if customer:
        vals["grove_stripe_customer"] = customer

    oversold = _oversold_lines(order)
    if oversold:
        names = ", ".join(line.product_id.display_name for line in oversold)
        refunded = False
        if payment_intent:
            # The payment_intent lives in the account that CHARGED it, so the
            # refund must use that same tenant's key (GOL-1766). The order
            # carries its originating website, so resolve the tenant from it
            # rather than the ambient env (this runs from the public webhook
            # with no website in context).
            tenant = order.website_id.grove_tenant_slug() if order.website_id else None
            secret_key = _tenant_secret_key(tenant)
            try:
                stripe_gateway.create_refund(
                    secret_key,
                    payment_intent,
                    reason="requested_by_customer",
                    metadata={"order_ref": order.name, "reason": "oversold"},
                )
                refunded = True
            except stripe_gateway.StripeError as exc:
                _logger.error("Oversell refund failed for %s: %s", order.name, exc)
        vals["grove_checkout_status"] = "refunded_oversell"
        order.write(vals)
        note = (
            f"Oversold: on-hand stock can no longer fulfil {names}. Payment has been "
            f"{'refunded' if refunded else 'flagged for a MANUAL refund'} with our apologies."
        )
        order.message_post(body=note)
        _notify_customer_apology(env, order, names, refunded)
        _notify_discord(
            f":warning: Oversold order {order.name}: {names} — "
            f"refund {'issued' if refunded else 'FAILED, needs manual action'}.",
            channel="shipping",
        )
        return "refunded_oversell" if refunded else "oversell_refund_failed"

    has_preorder = bool((order.grove_preorder_variant_ids or "").strip())
    if not has_preorder and _stripe_tax_enabled(order):
        # Stripe Tax write-back (GOL-2568): the ships-now session let Stripe
        # compute destination tax, so record what Stripe actually charged as the
        # authoritative figure. (A deposit order charged $0 tax; its tax lands at
        # ship-time settlement, so there is nothing to write back here.) With the
        # flag OFF the session carried no Stripe tax, so Odoo's own WV tax stands.
        _writeback_stripe_tax(env, order, session)
    vals["grove_checkout_status"] = "deposit_paid" if has_preorder else "paid"
    order.write(vals)
    try:
        if order.state in ("draft", "sent"):
            order.action_confirm()
    except Exception:  # noqa: BLE001 — payment is already recorded; don't fail the webhook
        _logger.exception("action_confirm failed for %s (payment recorded, confirm deferred)", order.name)
    _send_order_confirmation_email(env, order)
    # Booking link alongside the receipt for an order that added the free $0
    # planting consult (GOL-3381 spec D.3). Best-effort, like the deposit
    # explainer; never fails the webhook.
    _notify_consult_booking(env, order)
    # Post-purchase ops chain (GOL-1933): alert staff on EVERY new paid order —
    # both fulfilment types, deposit or full. Pickup orders get no label but must
    # still notify (Josh). Both are best-effort and must never fail the webhook.
    _notify_new_order(env, order, has_preorder)
    _notify_sales_order(env, order)
    _notify_merchant_email(env, order, has_preorder)
    # Printify merch is printed and shipped by Printify with no human step
    # (GOL-3314 §6): queue the paid order for the 5-minute push cron. Best-effort
    # — the payment is already recorded, so a queue hiccup must never fail the
    # Stripe webhook (the order can be retried from the back office).
    if order.grove_is_printify:
        try:
            order.sudo().write({"printify_state": "queued"})
        except Exception:  # noqa: BLE001 — never fail the Stripe webhook
            _logger.exception("grove_headless: could not queue Printify push for %s", order.name)
    if has_preorder:
        # Deposit explainer alongside the branded receipt (GOL-1666): the
        # standard sale template lists the charged-today totals; this line
        # spells out the deposit/balance arrangement in the ratified voice.
        _notify_preorder_deposit(env, order)
    return vals["grove_checkout_status"]


def _handle_session_expired(env, session):
    """checkout.session.expired: mark the draft order's checkout as expired."""
    order = _find_order_for_session(env, session)
    if not order:
        return "order_not_found"
    order.write({"grove_checkout_status": "expired"})
    return "expired"


def _parse_calendar_override(env):
    """Parsed `grove_headless.shipping_calendar` override dict, or None.

    Module-level twin of the controller's `_shipping_calendar_override` so the
    webhook/notify path (which has `env` but no `request`) can resolve the same
    admin-editable calendar. Malformed JSON is ignored (fall back to defaults).
    """
    raw = env["ir.config_parameter"].sudo().get_param("grove_headless.shipping_calendar")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        _logger.warning("grove_headless.shipping_calendar is not valid JSON; using calendar defaults")
        return None


def _preorder_ship_season(env, order):
    """Best-effort ship season ('spring' | 'fall') for the order's destination,
    or None when the shipping ZIP/zone is unknown. Used only to word the
    preorder-deposit emails ("...ships this spring"); a None just drops the
    season word, never blocks the email. A wave the shopper chose at checkout
    (``grove_ship_wave``) always wins over the date-based recompute."""
    if order.grove_ship_wave:
        return order.grove_ship_wave
    partner = order.partner_shipping_id or order.partner_id
    zip_code = partner.zip if partner else None
    zone = usda_zone_for_zip(zip_code)
    if zone is None:
        return None
    calendar = merge_calendar_override(_parse_calendar_override(env))
    return resolve_fulfillment(zone, _date.today(), calendar).get("season")


def consult_booking_block(order_name, booking_url):
    """HTML "Book your planting consult" block for the confirmation email
    (GOL-3381 spec D.3). The booking link carries ``?order=<name>`` so the
    calendar description shows which order the call is for (an existing query on
    the URL is preserved with ``&``). Returns "" when no booking URL is
    configured, so the email simply omits the block rather than linking nowhere.
    Pure — unit-tested without a DB."""
    if not booking_url:
        return ""
    sep = "&" if "?" in booking_url else "?"
    link = f"{html.escape(booking_url)}{sep}order={html.escape(order_name or '')}"
    return (
        "<p><strong>Book your planting consult</strong><br/>"
        "You added a free 15-minute planting consult. "
        f'<a href="{link}">Pick a time that works for you</a> and we will review your '
        "plan before it ships.</p>"
    )


def _notify_consult_booking(env, order):
    """Best-effort "book your planting consult" email sent alongside the
    confirmation receipt when the order requested the $0 consult (GOL-3381 spec
    D.3). The standard Odoo sale receipt template can't be block-extended
    cleanly, so the booking link rides its own branded email, logged in
    grove.email.log like the preorder-deposit explainer. Never fatal: the
    payment is recorded and the receipt stands on its own. Skipped (and logged)
    when the booking URL system parameter is unset."""
    if not order.grove_consult_requested:
        return
    email = order.partner_id.email
    if not email:
        return
    booking_url = env["ir.config_parameter"].sudo().get_param("grove_headless.consult_booking_url", "")
    block = consult_booking_block(order.name, booking_url)
    if not block:
        _logger.warning(
            "Consult requested on %s but grove_headless.consult_booking_url is unset; no booking email",
            order.name,
        )
        return
    body = f"<p>Hi {html.escape(order.partner_id.name or 'there')},</p>{block}<p>Goldberry Grove Nursery</p>"
    subject = f"Book your planting consult for {order.name}"
    env["grove.email.log"].sudo().log_and_send(
        order,
        "consult",
        email,
        subject,
        mail_vals={
            "subject": subject,
            "email_to": email,
            **mail_from_vals(env, order.company_id),
            "body_html": body,
            "auto_delete": True,
        },
    )


def _notify_preorder_deposit(env, order):
    """Best-effort preorder-deposit explainer emailed alongside the standard
    order-confirmation receipt (GOL-1666). Only sent for orders that took a
    deposit (grove_preorder_variant_ids set). Never fatal: the payment and the
    branded receipt already stand on their own if outgoing mail is unconfigured.
    """
    email = order.partner_id.email
    if not email:
        return
    # Seed pre-orders (GOL-3257 §8) carry their own wording: one $1 deposit, a
    # harvest year + ship window, and "the rest of the pack price and shipping
    # are charged when it ships" (no handling fee on seeds, Josh 2026-10-13) —
    # not the per-tree spring/fall copy.
    seed_info = _order_seed_info(order)
    if seed_info is not None:
        harvest_year, ship_start, ship_end = seed_info
        body = (
            f"<p>Hi {order.partner_id.name or 'there'},</p>"
            f"<p>Thanks for reserving with us! Your order <strong>{order.name}</strong> "
            f"is a seed pre-order.</p>"
            f"<p>{seed_confirmation_line(harvest_year, ship_start, ship_end)}</p>"
            f"<p>We'll email you again when it ships.</p>"
            f"<p>Goldberry Grove Nursery</p>"
        )
        subject = f"Your seed reservation for {order.name}"
    else:
        season = _preorder_ship_season(env, order)
        body = (
            f"<p>Hi {order.partner_id.name or 'there'},</p>"
            f"<p>Thanks for reserving with us! Your order <strong>{order.name}</strong> "
            f"includes preorder trees.</p>"
            f"<p>{confirmation_deposit_line(season)}</p>"
            f"<p>We'll email you again when your trees ship.</p>"
            f"<p>Goldberry Grove Nursery</p>"
        )
        subject = f"Your preorder deposit for {order.name}"
    env["grove.email.log"].sudo().log_and_send(
        order,
        "deposit",
        email,
        subject,
        mail_vals={
            "subject": subject,
            "email_to": email,
            **mail_from_vals(env, order.company_id),
            "body_html": body,
            "auto_delete": True,
        },
    )


def _notify_customer_apology(env, order, product_names, refunded):
    """Best-effort customer apology email for an oversell. Never fatal — the
    refund + chatter note stand on their own if outgoing mail is unconfigured."""
    email = order.partner_id.email
    if not email:
        return
    body = (
        f"<p>Hi {order.partner_id.name or 'there'},</p>"
        f"<p>We're very sorry — we sold out of {product_names} before your order "
        f"{order.name} could be fulfilled, so we've "
        f"{'refunded your payment in full' if refunded else 'begun refunding your payment'}. "
        f"Please reach out and we'll help you find an alternative.</p>"
        f"<p>— Goldberry Grove Nursery</p>"
    )
    subject = f"About your order {order.name}"
    env["grove.email.log"].sudo().log_and_send(
        order,
        "oversell_apology",
        email,
        subject,
        mail_vals={
            "subject": subject,
            "email_to": email,
            **mail_from_vals(env, order.company_id),
            "body_html": body,
            "auto_delete": True,
        },
    )


# Topic channels (Josh 2026-10-30): sales = leads, back-in-stock requests and
# notable paid orders; shipping = carrier, Printify and oversell problems. Each
# falls back to the orders webhook, then ops, so an unset topic webhook leaves
# the alert where it landed before instead of dropping it.
def _notify_discord(message, channel=None, env=None):
    """Best-effort order-ops ping. Order/pickup summaries go to their own
    channel (DISCORD_ORDERS_WEBHOOK_URL — Josh 2026-09-03), separate from the
    bot-logs/observability channel CI posts to; ``channel`` routes sales and
    shipping alerts to their topic channels (see ``_discord_webhook_url``).
    Falls back to DISCORD_OPS_WEBHOOK_URL so a missing orders webhook surfaces
    alerts in the ops channel (visibly misrouted) instead of dropping them
    silently; all unset, or a failed POST, never breaks webhook processing.

    The message is prefixed with the instance tag (``discord_tag``): ``env`` from
    the caller (model/cron code), else the bound HTTP request's env. With
    neither — nothing to resolve the tag against — the message posts as-is."""
    url = _discord_webhook_url(channel)
    if not url:
        return
    if env is None and request:
        env = request.env
    if env is not None:
        message = tag_discord_message(env, message)
    try:
        # allowed_mentions parse:[] disarms every mention — a customer named
        # "@everyone"/"@here" reaching the ops channel via order alerts (GOL-1933)
        # must not ping staff.
        requests.post(
            url,
            json={"content": message, "allowed_mentions": {"parse": []}},
            timeout=10,
        )
    except Exception:  # noqa: BLE001
        _logger.warning("Discord ops notify failed", exc_info=True)


def _order_alert_context(order):
    """Primitive values the pure alert formatters need, read off the order once
    (GOL-1933). Kept together so the Discord ping and the merchant email describe
    the same order identically. Carrier names each carrier once, in box order."""
    lines = [
        (line.product_id.display_name, line.product_uom_qty)
        for line in order.order_line
        if not line.display_type and line.product_id and line.product_id.product_tmpl_id.type != "service"
    ]
    tracking = (order.grove_tracking_numbers or "").strip().replace("\n", ", ") or None
    carriers = [name.strip() for name in (order.grove_shipping_carriers or "").splitlines() if name.strip()]
    carrier = ", ".join(dict.fromkeys(carriers)) or None
    return {
        "order_ref": order.name,
        "customer": order.partner_id.name,
        "customer_email": order.partner_id.email,
        "fulfillment": order.grove_fulfillment,
        "lines": lines,
        "total": order.amount_total,
        "currency": order.currency_id.name or "USD",
        "carrier": carrier,
        "tracking": tracking,
    }


def _shipping_address_text(order):
    """One-line ship-to for the merchant email, or None for pickup/no address.

    Each partner field is HTML-escaped before the ``<br/>`` join so untrusted
    address input can't inject markup into the staff email (GOL-1933 review);
    the caller inserts the result as pre-escaped HTML and must not re-escape it."""
    if order.grove_fulfillment != "ship":
        return None
    p = order.partner_shipping_id or order.partner_id
    if not p:
        return None
    bits = [p.name, p.street, p.street2, p.city]
    tail = " ".join(x for x in [p.state_id.code, p.zip] if x)
    if tail:
        bits.append(tail)
    return "<br/>".join(html.escape(x) for x in bits if x) or None


def _order_card_payload(order, is_deposit=None, context=None):
    """The one place an order becomes a Discord card body. The alert post, the
    mark-shipped response and every order-action route all call this, so Odoo
    stays the single source of what a card shows.

    ``is_deposit`` defaults to whether the order carries preorder variants (the
    same signal the new-order alert uses). The suggested hold date only pre-fills
    a form, so a failure to work it out is logged and sent as null: the card
    must still build."""
    if is_deposit is None:
        is_deposit = bool((order.grove_preorder_variant_ids or "").strip())
    if context is None:
        context = _order_alert_context(order)
    try:
        suggested = order._grove_suggested_hold().isoformat()
    except Exception:  # noqa: BLE001 — a form pre-fill must never stop a card posting
        _logger.warning("Suggested hold date failed for %s", order.name, exc_info=True)
        suggested = None
    hold = None
    if order.grove_hold_until:
        hold = {
            "until": order.grove_hold_until.isoformat(),
            "reason": order.grove_hold_reason or "",
            "setBy": order.grove_hold_set_by or "",
        }
    return build_order_card_payload(
        order_id=order.id,
        company_id=order.company_id.id,
        is_deposit=is_deposit,
        context=context,
        lane=order.grove_lane or None,
        zone=order.grove_usda_zone or None,
        ship_wave=order.grove_ship_wave or None,
        suggested_hold=suggested,
        label_cost=order.grove_actual_shipping_cost if order.grove_actual_shipping_cost else None,
        hold=hold,
        shipped=order.grove_fulfillment_stage in ("shipped", "delivered"),
    )


# "Today" for card dates and typed hold dates is the shop's, never UTC.
ORDER_CARD_TZ = "America/New_York"


def _safe_order_card(order):
    """The card for a response sent after an action already succeeded. If building
    it fails, log it and return None: the action's result stands, so the caller
    answers success with ``card: null`` and never reports a failure. The savepoint
    keeps a database error here from aborting the transaction that holds the
    action."""
    try:
        with order.env.cr.savepoint():
            return _order_card_payload(order.with_context(tz=ORDER_CARD_TZ))
    except Exception:  # noqa: BLE001 — the action already succeeded; never fail the reply
        _logger.exception("Order card build failed for %s", order.name)
        return None


def _store_card_message_id(order, response):
    """Keep the Discord message id the bridge answered with, so the card can be
    edited in place later. The post already happened, so a problem here is logged
    and never reported as a failed post."""
    try:
        message_id = response.json().get("message_id")
        if isinstance(message_id, str) and message_id.isdigit():
            with order.env.cr.savepoint():
                order.sudo().write({"grove_card_message_id": message_id})
    except Exception:  # noqa: BLE001 — the card is posted; only a later edit is lost
        _logger.warning("Could not store the Discord card id for %s", order.name, exc_info=True)


def _post_order_alert_card(order, context, is_deposit):
    """POST the order to the Discord bridge's ``/orders/alert`` endpoint so the
    bridge bot-posts the *interactive* order card — the one carrying the
    Mark-Shipped button (GOL-1980) — into the brand's order channel. A plain
    incoming webhook (the GOL-1933 fallback below) cannot carry a ``custom_id``
    button, so the interactive path has to go through the bridge bot.

    Returns True only when the bridge accepts the alert (HTTP 200), so the caller
    can skip the plain fallback ping and avoid a double-post. Inert when the
    bridge is unconfigured (``ORDER_ALERT_SECRET`` / ``DISCORD_BRIDGE_BASE_URL``
    unset) — returns False so the plain ping still fires. Never raises: order
    alerts are best-effort and must not break webhook processing."""
    secret = os.environ.get("ORDER_ALERT_SECRET", "")
    base = os.environ.get("DISCORD_BRIDGE_BASE_URL", "").rstrip("/")
    if not secret or not base:
        return False
    payload = _order_card_payload(order, is_deposit, context)
    try:
        resp = requests.post(
            f"{base}/orders/alert",
            json=payload,
            headers={"X-Order-Alert-Secret": secret},
            timeout=10,
        )
    except Exception:  # noqa: BLE001 — bridge alert is best-effort
        _logger.warning("Order-card bridge POST failed for %s", order.name, exc_info=True)
        return False
    if resp.status_code == 200:
        _store_card_message_id(order, resp)
        return True
    # 422 (no channel mapped for this company_id yet), 401, or 5xx: log it and
    # let the caller fall back to the plain ping so staff still get *some* alert.
    _logger.warning(
        "Order-card bridge POST for %s returned %s; falling back to plain ping",
        order.name,
        resp.status_code,
    )
    return False


def _notify_new_order(env, order, is_deposit):
    """Best-effort Discord ops alert on a new paid order. When the Discord bridge
    is configured (GOL-1980) this posts the interactive order card (with the
    Mark-Shipped button) to the brand's order channel; otherwise — or on any
    bridge failure — it falls back to the plain content ping (GOL-1933). Fires
    for both fulfilment types and never breaks webhook processing."""
    try:
        context = _order_alert_context(order)
        if _post_order_alert_card(order, context, is_deposit):
            return
        message = format_new_order_discord(is_deposit=is_deposit, **context)
        _notify_discord(message, env=env)
    except Exception:  # noqa: BLE001 — ops alert is best-effort
        _logger.warning("New-order Discord alert failed for %s", order.name, exc_info=True)


def _notify_sales_order(env, order):
    """Best-effort sales-channel note for a notable paid order (Josh 2026-10-30):
    total at or above the large-order threshold, a promo code redeemed, or the
    planting consult added. Silent for an ordinary order; never breaks webhook
    processing."""
    try:
        threshold_param = env["ir.config_parameter"].sudo().get_param("grove_headless.sales_large_order_threshold", "")
        try:
            threshold = float(threshold_param) if threshold_param else SALES_LARGE_ORDER_THRESHOLD
        except ValueError:
            threshold = SALES_LARGE_ORDER_THRESHOLD
        reward_lines = order.order_line.filtered(lambda ln: ln.reward_id and not ln.display_type)
        codes = promo_codes_from_line_names(reward_lines.mapped("name"))
        message = format_sales_order_note(
            order_ref=order.name,
            brand=order.company_id.name or None,
            total=order.amount_total,
            currency=order.currency_id.name or "USD",
            large_threshold=threshold,
            promo_codes=codes,
            promo_discount=-sum(reward_lines.mapped("price_subtotal")) if codes else 0.0,
            consult=bool(order.grove_consult_requested),
        )
        if message:
            _notify_discord(message, channel="sales", env=env)
    except Exception:  # noqa: BLE001 — sales note is best-effort
        _logger.warning("Sales Discord note failed for %s", order.name, exc_info=True)


def _notify_merchant_email(env, order, is_deposit):
    """Best-effort internal merchant notification to order.company_id.email
    (GOL-1933), separate from the customer receipt. Never fatal — the payment is
    already recorded. A missing company email is logged loudly (it means staff
    get no alert) rather than silently dropped."""
    recipient = order.company_id.email
    if not recipient:
        _logger.warning(
            "No company email on %s; merchant order alert not sent for %s",
            order.company_id.display_name,
            order.name,
        )
        return
    try:
        subject, body_html = format_merchant_email(
            is_deposit=is_deposit,
            shipping_address=_shipping_address_text(order),
            **_order_alert_context(order),
        )
        env["mail.mail"].sudo().create(
            {
                "subject": subject,
                "email_to": recipient,
                **mail_from_vals(env, order.company_id),
                "body_html": body_html,
                "auto_delete": True,
            }
        ).send()
    except Exception:  # noqa: BLE001 — merchant alert is best-effort
        _logger.warning("Merchant order alert failed for %s", order.name, exc_info=True)


def _send_order_confirmation_email(env, order):
    """Best-effort order-confirmation receipt once payment is recorded (GOL-988).

    Uses the standard Odoo sale confirmation template so the receipt is branded
    and lists the order lines + totals, and so Odoo's outgoing mail server
    (Mailgun SMTP in QA/prod) applies the configured From/from_filter. Never
    fatal: the payment is already recorded and the chatter/webhook stand on
    their own if outgoing mail is unconfigured."""
    if not order.partner_id.email:
        return
    template = env.ref("sale.mail_template_sale_confirmation", raise_if_not_found=False)
    if not template:
        _logger.warning("sale confirmation template missing; skipping receipt for %s", order.name)
        return
    # Subject here is only the log label — the branded subject is rendered by
    # the sale template. The helper tags the template-created mail with our
    # X-Mailgun-Variables header via email_values (GOL-2903).
    env["grove.email.log"].sudo().log_and_send(
        order,
        "receipt",
        order.partner_id.email,
        f"Order confirmation {order.name}",
        template=template,
        template_res_id=order.id,
    )


# Progress order of the notify-worthy carrier statuses. A carrier event that is
# not MORE advanced than the status already recorded is dropped (GOL-2429): the
# poll re-delivers the same scan every 2 h, a multi-box order's least-advanced
# status can dip when one box lags, and a stale Shippo retry can land after the
# poll. Without this, delivered -> transit would re-send the "shipped" notice.
_DELIVERY_PROGRESS_RANK = {"transit": 1, "out_for_delivery": 2, "delivered": 3}

# Fulfilment stages a carrier event may never touch (GOL-2429 mode gate, per
# GOL-1982): a preorder deposit before its wave opens has shipped nothing of its
# own, so a stray label/tracking event must neither email the customer nor
# close the order; terminal-by-other-path orders are done.
_CARRIER_EVENT_BLOCKED_STAGES = ("deposit_paid", "wave_assigned", "collected", "cancelled")


def _shipment_notice_key(order, status, tracking):
    """Dedupe key for one customer shipment notice: event type + the order's
    tracking set (sorted, so box order never matters). Read from the persisted
    per-box numbers so the operator button, the Shippo webhook (one number per
    call) and the carrier poll all agree on the same key; falls back to the
    event's own number when nothing is persisted. A relabel (new tracking
    numbers) is a new shipment and yields a new key."""
    numbers = sorted({n.strip() for n in (order.grove_tracking_numbers or "").splitlines() if n.strip()})
    if not numbers and tracking:
        numbers = [str(tracking).strip()]
    return f"{status}:{','.join(numbers)}"


# Carrier-poll stale-event suppression (GOL-3681). A carrier scan that arrives
# for a label bought more than this many days ago — or for an order with no
# recorded label-purchase date (the Shippo-era orders) — is a backlog catch-up,
# not a fresh shipment: the status, the fulfilment-state move and the notice key
# are still applied (so it can never email later) but the customer email is
# replaced by an operator chatter note. Shipping creds go live AFTER this lands,
# so without the rule, switching them on would email every stuck order at once
# (incl. a "delivered" for 10-05 labels). Operator-tunable via ir.config_parameter
# without a deploy; the constant is only the missing-row fallback.
_CARRIER_NOTICE_MAX_AGE_PARAM = "grove_headless.carrier_notice_max_age_days"
_CARRIER_NOTICE_MAX_AGE_DAYS_DEFAULT = 10


def _carrier_notice_max_age_days(env):
    """The operator-tunable stale-label cut-off in days (ir.config_parameter
    ``grove_headless.carrier_notice_max_age_days``), falling back to the default
    when the row is missing or unparseable/negative."""
    raw = (
        env["ir.config_parameter"].sudo().get_param(_CARRIER_NOTICE_MAX_AGE_PARAM, _CARRIER_NOTICE_MAX_AGE_DAYS_DEFAULT)
    )
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return _CARRIER_NOTICE_MAX_AGE_DAYS_DEFAULT
    return days if days >= 0 else _CARRIER_NOTICE_MAX_AGE_DAYS_DEFAULT


def _carrier_notice_is_stale(order):
    """True when a ``carrier_poll`` notice for this order must be suppressed: the
    label was bought more than N days ago, or there is no recorded purchase date
    (Shippo-era orders count as stale, per Josh's GOL-3681 ruling)."""
    purchased_at = order.grove_label_purchased_at
    if not purchased_at:
        return True
    max_age = timedelta(days=_carrier_notice_max_age_days(order.env))
    return (fields.Datetime.now() - purchased_at) > max_age


def _apply_delivery_status(env, order, new_status, tracking, source="shippo"):
    """Fold one carrier event (Shippo webhook, carrier poll, operator button)
    into the order: record the delivery status, advance the GOL-1981 fulfilment
    state, and email the customer the branded notice. Returns True when the
    status changed.

    Every step is at-most-once per order (GOL-2429), because the poll re-delivers
    events and several sources can report the same scan:
      * pickup orders and pre-wave preorder deposits are skipped outright (no
        email, no state move, no status write);
      * a status that is not more advanced than the recorded one is a no-op;
      * transit / out-for-delivery / delivered advance the watermark to
        ``shipped`` (and delivered on to the terminal ``delivered``) through the
        idempotent transition methods, which also refuse illegal jumps;
      * each notice is keyed on event type + tracking set in
        ``grove_shipment_notices_sent``, so it goes out once even if a status
        write is replayed.
    """
    if not order.grove_should_send_shipment_email():
        _logger.info("Ignoring %s carrier event %r on pickup order %s", source, new_status, order.name)
        return False
    # Serialise racing sources (poll cron vs Shippo webhook vs operator button)
    # on this row, then re-read what the winner committed.
    env.cr.execute("SELECT id FROM sale_order WHERE id = %s FOR UPDATE", (order.id,))
    order.invalidate_recordset(
        ["grove_delivery_status", "grove_shipment_notices_sent", "grove_fulfillment_state", "grove_fulfillment_stage"]
    )
    if order.grove_fulfillment_stage in _CARRIER_EVENT_BLOCKED_STAGES:
        _logger.info(
            "Ignoring %s carrier event %r on %s: stage %s does not take carrier events",
            source,
            new_status,
            order.name,
            order.grove_fulfillment_stage,
        )
        return False
    if new_status == order.grove_delivery_status:
        return False
    new_rank = _DELIVERY_PROGRESS_RANK.get(new_status)
    current_rank = _DELIVERY_PROGRESS_RANK.get(order.grove_delivery_status)
    if new_rank is not None and current_rank is not None and new_rank <= current_rank:
        return False
    order.grove_delivery_status = new_status

    if new_rank is not None:
        # Any progress scan means the parcel is with the carrier. A first scan
        # that is already "delivered" still walks shipped -> delivered so the
        # machine never skips a state.
        order.action_grove_mark_shipped(source=source)
        if new_status == "delivered":
            order.action_grove_mark_delivered(source=source)
        # Close the order out in Odoo itself: validate the reserved delivery
        # quantities, and lock a delivered, fully paid order. Best-effort, never
        # raises, and skipped for statuses with no rank (exceptions).
        order._grove_close_out_on_carrier_event(new_status)

    if new_status in NOTIFY_STATUSES:
        key = _shipment_notice_key(order, new_status, tracking)
        sent = (order.grove_shipment_notices_sent or "").splitlines()
        if key not in sent:
            order.grove_shipment_notices_sent = "\n".join([*sent, key])
            if source == "carrier_poll" and _carrier_notice_is_stale(order):
                # Durable catch-up rule (GOL-3681): the notice key is marked above
                # so this scan can never email later, but a label this old is
                # already-shipped history — tell the operator via chatter instead
                # of emailing the customer a "shipped"/"delivered" out of the blue.
                order.message_post(
                    body=(
                        f"Carrier reported “{new_status}”; customer email suppressed, "
                        f"label older than {_carrier_notice_max_age_days(env)} days (GOL-3681)."
                    )
                )
            else:
                _notify_shipping_status(env, order, new_status, tracking)
    return True


def _operator_mark_shipped(env, order, actor=None, source="discord"):
    """Operator "packed & shipped" orchestration (GOL-1980).

    Shared by the Discord-bridge endpoint (``order_mark_shipped``) and unit-
    tested directly — the house idiom, since the settlement and shipment-email
    helpers it composes (``settle_order_at_ship`` / ``_apply_delivery_status``)
    are module functions taking ``env``, not request-bound. The caller has
    already resolved + company-scoped ``order`` and rejected farm pickup.

    Drives the canonical GOL-1981 terminal transition and, ONLY on the real
    move, does the two things a ship event now owns — both idempotent and
    best-effort so neither can roll back the shipped state:

      1. **Ship-time settlement (GOL-2053).** Ship is exactly when a deposit-only
         preorder's deferred balance (tree prices + ACTUAL shipping + recomputed
         WV tax) is captured off-session. Fired here so a mark-shipped that never
         ran the Odoo label flow still settles — a shipped-but-uncaptured deposit
         order would strand money uncollected (CEO directive 2026-09-07). An
         order already ``settled`` (labels bought earlier) is a no-op.
      2. **Branded shipment email (GOL-1979).** Routed through the same
         ``_apply_delivery_status(..., "transit", ...)`` the Shippo webhook uses,
         so the customer gets exactly ONE "shipped" notice across both signals:
         the button sets the raw substatus to ``transit`` and a later Shippo
         transit scan then finds no change and re-sends nothing.

    A double-click / retry (``newly_shipped`` False) re-runs neither. Returns a
    dict for the endpoint's JSON body: ``{"newly_shipped": bool, "settlement":
    <status str> | None}``.
    """
    newly_shipped = order.action_grove_mark_shipped(operator=actor, source=source)
    settlement = None
    if newly_shipped:
        settlement = order._grove_settle_at_ship()
        _apply_delivery_status(env, order, "transit", order.grove_tracking_numbers or "", source="discord")
    return {"newly_shipped": newly_shipped, "settlement": settlement}


def _order_shipments(order, fallback_tracking=None):
    """(carrier, tracking) pairs for the branded shipment notice, read from the
    per-box fields Shippo persists (grove_shipping_carriers index-aligned with
    grove_tracking_numbers, GOL-1906). Falls back to the single webhook tracking
    number when the order carries no persisted boxes."""
    trackings = (order.grove_tracking_numbers or "").splitlines()
    carriers = (order.grove_shipping_carriers or "").splitlines()
    pairs = []
    for i, number in enumerate(trackings):
        number = number.strip()
        if not number:
            continue
        carrier = carriers[i].strip() if i < len(carriers) else ""
        pairs.append((carrier, number))
    if not pairs and fallback_tracking:
        pairs.append(("", fallback_tracking))
    return pairs


def _notify_shipping_status(env, order, status, tracking):
    """Best-effort branded shipment-notification email (GOL-988 / GOL-1979).
    Never fatal — the delivery-status write has already landed, and a mail
    failure must not make Shippo retry the webhook. Only notify-worthy statuses
    (NOTIFY_STATUSES) produce an email; everything else is a silent status
    update. Renders the carrier and a clickable per-carrier tracking link for
    each packed box."""
    if status not in NOTIFY_STATUSES or not order.partner_id.email:
        return
    # Pre-ship balance reminder (GOL-1666): only on the "shipped"/transit notice
    # and only for orders that took a preorder deposit, so a full-charge order
    # never sees a balance line it does not owe.
    balance_line = None
    if status == "transit" and (order.grove_preorder_variant_ids or "").strip():
        seed_info = _order_seed_info(order)
        if seed_info is not None:
            balance_line = seed_preship_balance_line(seed_info[0])
        else:
            balance_line = preship_balance_line(_preorder_ship_season(env, order))
    subject, body = shipment_notice_copy(
        status=status,
        order_name=order.name,
        customer_name=order.partner_id.name,
        shipments=_order_shipments(order, fallback_tracking=tracking),
        balance_line=balance_line,
    )
    # Reply-To to the selling company's formatted address so a customer reply
    # lands with the operator, not the no-reply envelope sender.
    reply_to = getattr(order.company_id, "email_formatted", False) or order.company_id.email or None
    # Carrier status → customer-email kind for the delivery log (GOL-2903).
    kind = {"transit": "shipped", "out_for_delivery": "out_for_delivery", "delivered": "delivered"}[status]
    env["grove.email.log"].sudo().log_and_send(
        order,
        kind,
        order.partner_id.email,
        subject,
        mail_vals={
            "subject": subject,
            "email_to": order.partner_id.email,
            **mail_from_vals(env, order.company_id),
            "reply_to": reply_to,
            "body_html": body,
            "auto_delete": True,
        },
    )


# ── Capture helpers (2026-10-15 hotfix) ─────────────────────────────────────


def _upsert_capture_partner(env, company, email, name="", phone=""):
    """Find the contact by email within the storefront's company (or shared),
    else create it. Never overwrites an existing name/email from a bearer POST
    (same stance as newsletter_subscribe / order_create)."""
    Partner = env["res.partner"].sudo().with_company(company)
    partner = Partner.search([("email", "=", email), ("company_id", "in", [company.id, False])], limit=1)
    if not partner:
        vals = {"name": name or email, "email": email, "company_id": company.id}
        if phone:
            vals["phone"] = phone
        partner = Partner.create(vals)
    return partner


def _crm_tags(env, names):
    Tag = env["crm.tag"].sudo()
    tags = Tag.browse()
    for name in names:
        tags |= Tag.search([("name", "=", name)], limit=1) or Tag.create({"name": name})
    return tags


def _upsert_capture_lead(env, company, clean, source=""):
    """Create (or, within 24 h for the same email + kind, append to) a CRM lead.
    Returns (lead, partner, created)."""
    partner = _upsert_capture_partner(env, company, clean["email"], clean["name"], clean["phone"])
    product_name = None
    if clean.get("product_id"):
        product = env["product.template"].sudo().browse(clean["product_id"]).exists()
        product_name = product.name if product else None

    # A department waitlist resolves its slug to the real department name so the
    # lead title and the ``Waitlist: <Department>`` contact tag read the same as
    # the newsletter waitlist path (GOL-2744/GOL-3494) — Josh's launch pull
    # filters res.partner.category by that exact tag. Unknown slugs fall back to
    # a title-cased slug, identical to newsletter_tag_names.
    dept_name = None
    if clean["kind"] == "dept_waitlist" and clean.get("department"):
        resolved = _resolve_waitlist_dept_names(env, [WAITLIST_INTEREST_PREFIX + clean["department"]])
        dept_name = resolved.get(clean["department"]) or _humanize_slug(clean["department"])
        waitlist_category_ids = _get_or_create_partner_categories(env, [f"Waitlist: {dept_name}"])
        if waitlist_category_ids:
            partner.write({"category_id": [(4, cid) for cid in waitlist_category_ids]})

    tags = _crm_tags(env, capture_leads.lead_tag_names(clean["kind"], clean["label"]))
    kind_tag = tags[:1]
    description = capture_leads.lead_description(clean, source=source)

    Lead = env["crm.lead"].sudo().with_company(company)
    since = fields.Datetime.subtract(fields.Datetime.now(), hours=24)
    existing = Lead.search(
        [
            ("partner_id", "=", partner.id),
            ("tag_ids", "in", kind_tag.ids),
            ("create_date", ">=", since),
            ("active", "=", True),
        ],
        limit=1,
    )
    if existing:
        existing.write({"tag_ids": [(4, t.id) for t in tags]})
        note = html.escape(description or "Submitted the form again.").replace("\n", "<br/>")
        existing.message_post(body=Markup(note))
        return existing, partner, False

    lead = Lead.create(
        {
            "name": capture_leads.lead_title(
                clean["kind"],
                clean["name"],
                clean["email"],
                product_name=product_name,
                state=clean["state"] or None,
                dept_name=dept_name,
            ),
            "type": "opportunity",
            "partner_id": partner.id,
            "contact_name": clean["name"] or False,
            "email_from": clean["email"],
            "phone": clean["phone"] or False,
            "description": description,
            "tag_ids": [(6, 0, tags.ids)],
            "company_id": company.id,
        }
    )
    return lead, partner, True
