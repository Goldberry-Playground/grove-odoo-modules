#!/usr/bin/env python3
"""Seed the QA Playwright E2E **test-inventory fixtures** (GOL-1148 + GOL-1154 + GOL-2464).

Parent: GOL-1074 (nursery checkout E2E). This is the gating data fixture for a
green run: the suite's ``findProductByCta(page, "Add to Cart")`` walks the
``/shop`` grid, opens each product's detail page, and looks for an **enabled
"Add to Cart"** button *as rendered on first paint* (it does not switch the
Format dropdown).

Why the real catalog isn't enough
---------------------------------
The live nursery catalog does carry in-stock potted variants (e.g. American
Plum's Potted variant has stock), but every real template carries a two-value
``Format`` axis (**Bareroot** + **Potted**) where **Bareroot is the default-
selected format** and, in preorder season, has **0 on hand**. So the buy box's
``buyStateFor`` (grove-sites ``apps/nursery/lib/buy-state.ts``) resolves the
*initial* selection to ``reservable`` -> the CTA reads **"Reserve"**. A shopper
must manually flip Format -> Potted to reach "Add to Cart"; the E2E helper never
flips it, so it sees zero "Add to Cart" buttons and specs 1/2/5/6 (+ the happy
Stripe pay) can't add a purchasable line. This is expected preorder-season data,
not a checkout regression.

What these fixtures guarantee
-----------------------------
TWO single-value ("Format"-only) templates with stock on hand, so each one's
*default* (only) variant renders **"Add to Cart"** on first paint with no
dropdown interaction. Both are ``sale_ok`` + ``website_published`` (appear in
``/shop``, purchasable — not "coming soon"), carry exactly one ``Format`` value
(no Bareroot/Potted sibling, so the default selection IS the in-stock variant ->
``buyStateFor`` mode ``in-stock`` -> CTA "Add to Cart"), and are named ``AAA ...``
so they sort FIRST under the ``/shop`` grid's ``name asc`` order.

  1. **Potted-ONLY pickup fixture** (``E2E-POTTED-INSTOCK``, GOL-1148)
     ``grove_shipping_tier = "potted"`` -> exercises the **pickup-only**
     fulfillment path (GOL-1057/1114). A *ship* submit for a potted line 400s
     ("...available for farm pickup only..."), so this fixture is the pickup
     leg, NOT the shippable happy-path.

  2. **Bareroot-ONLY shippable fixture** (``E2E-BAREROOT-INSTOCK``, GOL-1154)
     ``grove_shipping_tier = "bareroot"`` + a ``grove_tree_length`` (so Box
     Engine v2 can size a box) -> a genuinely **shippable** in-stock line. This
     is what the ``@stripe`` ship-flow specs (1 happy-path, 5 declined, 6
     cart-clear) assert against: itemized goods + a non-$0 **shipping** line +
     "Ships now" (no reserve badge, no pickup gate). The potted fixture cannot
     satisfy these because a ship submit 400s on it.
     ``categ_id`` is deliberately LEFT UNSET so ``is_qualifying_plant()`` is
     False and 5–6 of these count as ZERO qualifying trees — the deterministic
     Train #1 cart totals must never trip the promo/volume tiers.

  3. **Plants-category qualifying fixture** (``E2E-PLANTS-INSTOCK``, GOL-2464)
     A second **shippable** bareroot line, identical to #2 EXCEPT its
     ``categ_id`` is set under the Plants root (``grove_headless.categ_trees``,
     child of ``grove_headless.categ_plants`` = categ 29 on QA). So
     ``is_qualifying_plant()`` returns True and N in-cart count as N qualifying
     trees. This is the Train #2 promo/volume-tier fixture: the Apply-preview,
     discount-summary row and volume-tier nudge specs (GOL-2432 / #800,
     GOL-2436) assert against it. Kept SEPARATE from #2 so 797 stays a
     deterministic non-qualifying gate fixture (do NOT mutate 797). Stocked
     ``E2E_PLANTS_QTY`` (default 500) — deep enough that the 5+ (10%) and 10+
     (20%) tiers keep firing run after run. 50 (``E2E_QTY``) is enough for ONE
     run but drains after ~5-10 confirmed tier orders, and a drained fixture
     silently becomes a deposit cart, which reds the tier specs for a reason
     that has nothing to do with tiers (GOL-2463, same trap as 797/GOL-2375).
     ``public_categ_ids`` is still left empty (like all three) so it does not
     inflate a storefront ``?cat=<slug>`` facet — the INTERNAL accounting
     ``categ_id`` is what `is_qualifying_plant()` reads, not the public categs.

The ``Reserve`` (bareroot preorder) and ``Coming soon`` states the other specs
need are ALREADY present in the real catalog, so these fixtures only add the
missing "enabled Add to Cart" states (pickup + shippable + qualifying).

Determinism
-----------
* Each fixture is matched by its own ``default_code``, so a converged fixture is
  a no-op re-run. On an existing template it **reconciles** the fields the specs
  depend on (published / sale_ok / list_price / shipping tier / tree length /
  sale taxes) rather than forking a duplicate.
* Given NO ``public_categ_ids``, so neither inflates a ``?cat=<slug>`` facet
  count (keeps the catalog-browse specs' facet targets honest); they still show
  in the unfiltered grid the helper scans.
* Stock is set idempotently: the variant's quant is looked up and its
  ``inventory_quantity`` is **written to a fixed target** (not blind-created),
  so a re-run converges to the target on hand regardless of prior test churn.

Coordinate the exact product identity / price / stock level with Ada (E2E spec
fixture design, GOL-1074) via the env knobs below — the defaults are sensible
but the SKU/name/price/qty are the single source of truth the specs assert
against.

Prod safety (GOL-1310)
----------------------
This script publishes buyable ``AAA …`` fixtures that sort FIRST in ``/shop``
and stocks them 50-on-hand — pointing it at production would drop fake,
genuinely purchasable test trees at the top of the live storefront. Two guards:

* **Dry run is the DEFAULT** (opt-out). It reports the plan and writes nothing.
  A live run requires an explicit ``DRY_RUN=0``.
* A live run is **REFUSED** unless BOTH the URL host is a known QA host
  (``localhost`` / ``127.0.0.1`` / ``odoo.qa.gatheringatthegrove.com``) AND the
  DB is a known QA DB (``odoo``). Override only with ``--force-i-know-this-is-not-qa``.

Usage
-----
    # Dry run (read-only, DEFAULT): resolves company/warehouse/axis, reports the
    # plan for ALL fixtures. Writes nothing.
    ODOO_URL=https://odoo.qa.gatheringatthegrove.com \\
    ODOO_DB=odoo \\
    ODOO_USER=josh@goldberrygrove.farm \\
    ODOO_PASSWORD=<admin-or-api-key> \\
    python3 scripts/seed_e2e_test_inventory.py

    # Live: add DRY_RUN=0 -> creates/reconciles both fixtures and applies stock.
    # (Only permitted against a known-QA host+DB; otherwise refused.)
    DRY_RUN=0 ODOO_URL=... ODOO_DB=odoo ... python3 scripts/seed_e2e_test_inventory.py

    # Seed only one fixture: FIXTURE=potted | bareroot | plants.

    # Verify the plants fixture really earns a volume tier, through the real
    # storefront BFF (the GOL-2463 done-criterion). Runs after the seed,
    # read-only, and FAILS the run on qualifyingUnits: 0:
    E2E_TIERS_URL=https://nursery.qa.gatheringatthegrove.com/api/cart/tiers \\
    DRY_RUN=0 ODOO_URL=... FIXTURE=plants python3 scripts/seed_e2e_test_inventory.py

Knobs (env, all optional):
    DRY_RUN           default "1" (dry)      set "0" for a LIVE run (opt-out)
    FIXTURE           default "" (all)       "potted" | "bareroot" | "plants" to seed one
    E2E_POTTED_SKU    default "E2E-POTTED-INSTOCK"
    E2E_BAREROOT_SKU  default "E2E-BAREROOT-INSTOCK"
    E2E_PLANTS_SKU    default "E2E-PLANTS-INSTOCK"  (Plants-category qualifying, GOL-2464)
    E2E_PRICE         default "42.00"        list_price (USD), all fixtures
    E2E_QTY           default "50"           on-hand target, potted + bareroot
    E2E_PLANTS_QTY    default "500"          on-hand target, plants fixture ONLY.
                                             Deeper because each volume-tier run
                                             buys 5-10 units and confirms them, so
                                             a 50-deep fixture drains after ~5-10
                                             runs, flips to a deposit cart and goes
                                             false-red (GOL-2463 / GOL-2375).
    E2E_TIERS_URL     default "" (skip)      storefront /api/cart/tiers endpoint. When
                                             set, the plants fixture is probed after
                                             seeding and a 0 qualifyingUnits FAILS.
    E2E_TIERS_QTY     default "6"            cart qty used for that probe.
    E2E_TREE_LENGTH   default "20"           grove_tree_length for the bareroot
                                             (shippable) fixture: 16|20|32|46

Flags (argv):
    --force-i-know-this-is-not-qa   allow a LIVE run against a non-QA target

Exit codes: 0 ok, 1 auth/data failure OR refused non-QA live target (fails loudly).
"""

from __future__ import annotations

import json as _json
import os
import sys
import urllib.request as _ureq
import xmlrpc.client
from typing import Any
from urllib.parse import urlsplit as _urlsplit

ODOO_URL = os.getenv("ODOO_URL", "http://localhost:8069")
# QA `odoo` DB by default (NOT the prod-style "Goldberry") — see guard_environment().
ODOO_DB = os.getenv("ODOO_DB", "odoo")
ODOO_USER = os.getenv("ODOO_USER", "josh@goldberrygrove.farm")
ODOO_PASSWORD = os.getenv("ODOO_PASSWORD")
# Dry run is the DEFAULT (opt-out), matching the repo's dry-run-default convention.
# A live run requires an explicit DRY_RUN=0 *and* passes guard_environment().
DRY_RUN = os.getenv("DRY_RUN", "1") != "0"

# --- Prod-safety allowlist (GOL-1310) -------------------------------------
# This script publishes buyable "AAA …" fixtures that sort FIRST in /shop and
# stocks them 50-on-hand. A live run against prod would put fake, genuinely
# purchasable test trees at the top of the real storefront. So a live run is
# REFUSED unless BOTH the URL host and the DB are known-QA, or the operator
# passes --force-i-know-this-is-not-qa.
QA_HOSTS = {"localhost", "127.0.0.1", "odoo.qa.gatheringatthegrove.com"}
QA_DBS = {"odoo"}
FORCE_FLAG = "--force-i-know-this-is-not-qa"
FORCE_NOT_QA = FORCE_FLAG in sys.argv

COMPANY_NAME = "At The Grove Nursery"
# State-only, to match the REAL nursery money path (GOL-2476). Post-#261
# root/branch tax convergence, real nursery products carry ONLY the nursery's
# "WV State Sales Tax 6%" (QA tax id 13) — proven live on order S01876
# (GOL-2470, 6% state-only). The "WV Municipal Tax 1%" (QA id 12, on the
# Goldberry Grove company) is NOT part of that path; carrying it here anchored
# the e2e gate to a 7% (state+muni) total that no real product produces, a
# latent way to mask/false-flag a WV-tax regression. Keep this list == the real
# product tax set so gate fixtures track real behavior.
SALE_TAXES = ["WV State Sales Tax 6%"]
FORMAT_ATTR = "Format"

E2E_PRICE = float(os.getenv("E2E_PRICE", "42.00"))
E2E_QTY = int(os.getenv("E2E_QTY", "50"))
# The Plants fixture is stocked much DEEPER than the other two (GOL-2463). Every
# volume-tier run buys 5-10 units of it and the gate's @stripe specs CONFIRM those
# orders, so on-hand only ever ratchets down between seeds. At E2E_QTY=50 that is
# ~5-10 runs before free_qty hits 0, the cart silently flips to a deposit cart and
# the tier assertions go false-red — the exact trap that bit variant 797 (GOL-2375).
E2E_PLANTS_QTY = int(os.getenv("E2E_PLANTS_QTY", "500"))

# Optional post-seed verification through the real storefront BFF (GOL-2463's
# done-criterion). Empty = skip; set it and a 0-qualifying-unit answer FAILS.
E2E_TIERS_URL = os.getenv("E2E_TIERS_URL", "").strip()
E2E_TIERS_QTY = int(os.getenv("E2E_TIERS_QTY", "6"))
# grove_tree_length is a selection on product.template; only these ship (16|20|32|46).
E2E_TREE_LENGTH = os.getenv("E2E_TREE_LENGTH", "20")

# The fixtures — the single source of truth the E2E specs assert against.
# Each is a one-Format-value template so its default (only) variant is the
# in-stock line and the CTA renders "Add to Cart" on first paint.
FIXTURES: list[dict[str, Any]] = [
    {
        "key": "potted",  # GOL-1148 — pickup-only leg
        "sku": os.getenv("E2E_POTTED_SKU", "E2E-POTTED-INSTOCK"),
        "name": "AAA QA E2E Potted Tree (automated test fixture)",
        "format_value": "Potted",
        "shipping_tier": "potted",  # farm-pickup only (GOL-1114) — ship submit 400s
        "tree_length": None,  # irrelevant for pickup; leave unset
        # categ_id LEFT UNSET on purpose: the deterministic Train #1 gate specs
        # (@stripe / test:e2e:gate) add 5–6 of these and MUST NOT trip the
        # promo/volume tiers, so this fixture must NOT be a qualifying plant.
        "categ_xmlid": None,
    },
    {
        "key": "bareroot",  # GOL-1154 — shippable happy-path leg
        "sku": os.getenv("E2E_BAREROOT_SKU", "E2E-BAREROOT-INSTOCK"),
        "name": "AAA QA E2E Bareroot Tree (automated test fixture)",
        "format_value": "Bareroot",
        "shipping_tier": "bareroot",  # genuinely shippable -> Box Engine sizes a box
        "tree_length": E2E_TREE_LENGTH,  # required so shipping isn't $0 (breaker trips otherwise)
        # categ_id LEFT UNSET (see potted note): product.product 797 is the
        # deterministic Train #1 cart-total fixture. Terra kept it out of Plants
        # so `is_qualifying_plant()` returns False and 6×797 counts as ZERO
        # qualifying trees — a green Train #1 gate stays green. DO NOT categorize.
        "categ_xmlid": None,
    },
    {
        "key": "plants",  # GOL-2464 — promo/volume-tier leg (Train #2 e2e)
        "sku": os.getenv("E2E_PLANTS_SKU", "E2E-PLANTS-INSTOCK"),
        "name": "AAA QA E2E Plants Tier Tree (automated test fixture)",
        "format_value": "Bareroot",
        "shipping_tier": "bareroot",  # shippable so the tier specs can drive a real ship checkout
        "tree_length": E2E_TREE_LENGTH,
        # THE distinguishing field: categ_id under the Plants root
        # (grove_headless.categ_plants, categ 29 on QA) via its Trees child, so
        # `is_qualifying_plant()` returns True and N in-cart count as N qualifying
        # trees. This is the fixture the promo Apply-preview, discount-summary row
        # and volume-tier nudge specs (GOL-2432/#800, GOL-2436) assert against.
        # Kept SEPARATE from the bareroot fixture (797) so Train #1 stays
        # deterministic and Train #2 has qualifying units. Stocked E2E_PLANTS_QTY
        # (default 500) rather than E2E_QTY: 50 covers the 5+ (10%) and 10+ (20%)
        # tiers for ONE run, but drains after ~5-10 confirmed tier runs and the
        # drained cart then reads as a deposit cart -> false red (GOL-2463).
        "qty": E2E_PLANTS_QTY,
        "categ_xmlid": "grove_headless.categ_trees",
        # Under Plants -> the listing-content publish gate (GOL-2382) would
        # demand the full botanical field set (botanical name, USDA zones, food-
        # forest layer, care guide, facts sign-off, …) that a synthetic fixture
        # has no honest values for. `grove_gate_exempt` lets it publish without
        # them; `is_qualifying_plant()` (promotions.py) ignores gate_exempt, so
        # the fixture STAYS a qualifying plant for the volume/promo tiers. The
        # potted/bareroot fixtures don't need this — they aren't under Plants so
        # they were never gated.
        "gate_exempt": True,
    },
    # ── Rule fixtures ────────────────────────────────────────────────────────
    # One per storefront rule that no real QA listing carries, so its spec skipped on
    # every train (12 skips a run at the Train #7 gate, 2026-12-16). All bareroot, because
    # bareroot is on sale outside the potted season; uncategorised, so never a qualifying
    # plant; and named "Rule ..." to sort after the three fixtures above, which the other
    # specs pick by "first match in name order".
    {
        "key": "pickup_only",  # prod twin: American Chestnut (93)
        "sku": "E2E-RULE-PICKUP-ONLY",
        "name": "AAA QA E2E Rule Pickup Only (automated test fixture)",
        "format_value": "Bareroot",
        "shipping_tier": "bareroot",
        "tree_length": E2E_TREE_LENGTH,
        "categ_xmlid": None,
        "fields": {"grove_pickup_only": True},
    },
    {
        "key": "exempt_bundle",  # an unparseable botanical, let through only by the exemption
        "sku": "E2E-RULE-EXEMPT-BUNDLE",
        "name": "AAA QA E2E Rule Exempt Bundle (automated test fixture)",
        "format_value": "Bareroot",
        "shipping_tier": "bareroot",
        "tree_length": E2E_TREE_LENGTH,
        "categ_xmlid": None,
        "fields": {"grove_compliance_exempt": True, "grove_botanical_name": "Bundle: five native seedlings"},
    },
    {
        "key": "chestnut",  # Castanea: blocked into FL/OR/WA; also needs a pollination partner
        "sku": "E2E-RULE-CHESTNUT",
        "name": "AAA QA E2E Rule Chestnut (automated test fixture)",
        "format_value": "Bareroot",
        "shipping_tier": "bareroot",
        "tree_length": E2E_TREE_LENGTH,
        "categ_xmlid": None,
        "fields": {
            "grove_compliance_exempt": False,
            "grove_botanical_name": "Castanea dentata",
            "grove_pollination": "Needs a second tree",
        },
    },
]


def fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def guard_environment() -> None:
    """Refuse a LIVE run unless the target is known-QA (GOL-1310).

    A live run is allowed only when BOTH the URL host is in ``QA_HOSTS`` AND the
    DB is in ``QA_DBS``. Anything else exits non-zero with a refusal, unless the
    operator passes ``--force-i-know-this-is-not-qa``. Dry runs are always
    allowed (read-only, no writes). Runs before any network call.
    """
    if DRY_RUN:
        return
    host = (_urlsplit(ODOO_URL).hostname or "").lower()
    host_ok = host in QA_HOSTS
    db_ok = ODOO_DB in QA_DBS
    if host_ok and db_ok:
        return
    if FORCE_NOT_QA:
        print(
            f"WARNING: {FORCE_FLAG} set — live seed against non-QA target host={host!r} db={ODOO_DB!r}. Proceeding.",
            file=sys.stderr,
        )
        return
    reasons = []
    if not host_ok:
        reasons.append(f"host {host!r} not in QA_HOSTS {sorted(QA_HOSTS)}")
    if not db_ok:
        reasons.append(f"db {ODOO_DB!r} not in QA_DBS {sorted(QA_DBS)}")
    fail(
        "REFUSED live seed against a non-QA target (" + "; ".join(reasons) + "). "
        "This script publishes buyable 'AAA …' fixtures that sort first in /shop. "
        f"Point it at QA, run with DRY_RUN=1, or pass {FORCE_FLAG} if you are "
        "certain this is not production."
    )


def authenticate() -> tuple[xmlrpc.client.ServerProxy, int]:
    if not ODOO_PASSWORD:
        fail("ODOO_PASSWORD env var is required (admin password or a user API key)")
    common = xmlrpc.client.ServerProxy(f"{ODOO_URL}/xmlrpc/2/common")
    uid = common.authenticate(ODOO_DB, ODOO_USER, ODOO_PASSWORD, {})
    if not uid:
        fail(f"Authentication failed for user {ODOO_USER} on db {ODOO_DB}")
    models = xmlrpc.client.ServerProxy(f"{ODOO_URL}/xmlrpc/2/object")
    print(f"Authenticated as uid={uid} on db={ODOO_DB}")
    return models, uid


def call(models, uid, model: str, method: str, args: list, kwargs: dict | None = None):
    return models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, model, method, args, kwargs or {})


def find_or_create(models, uid, model: str, domain: list, vals: dict, label: str) -> int:
    ids = call(models, uid, model, "search", [domain], {"limit": 1})
    if ids:
        print(f"  = {model} '{label}' exists (id={ids[0]})")
        return ids[0]
    if DRY_RUN:
        print(f"  + WOULD CREATE {model} '{label}'")
        return 0
    new_id = call(models, uid, model, "create", [vals])
    print(f"  + created {model} '{label}' (id={new_id})")
    return new_id


def resolve_xmlid(models, uid, xmlid: str) -> int:
    """Resolve ``module.name`` external id to its integer ``res_id``.

    Used for the Plants-category fixture (GOL-2464): the qualifying category is
    module-seeded with a stable xmlid (``grove_headless.categ_trees`` under the
    ``grove_headless.categ_plants`` root), so we key on that instead of a name
    lookup that a tenant rename could break. Fails loudly if the record was
    never installed on the target DB.
    """
    module, _, name = xmlid.partition(".")
    rows = call(
        models,
        uid,
        "ir.model.data",
        "search_read",
        [[("module", "=", module), ("name", "=", name)]],
        {"fields": ["res_id"], "limit": 1},
    )
    if not rows:
        fail(f"External id {xmlid!r} not found on this DB (is grove_headless installed?)")
    return rows[0]["res_id"]


def resolve_sale_taxes(models, uid, company_id: int) -> list[int]:
    """Branch-aware sale-tax resolution (mirrors seed_variety_products.py).

    The nursery can be a *branch* whose sale taxes live on a parent company, so
    resolve each expected tax to the nearest company up the parent chain.
    """
    chain = []
    cid = company_id
    while cid:
        chain.append(cid)
        parent = call(models, uid, "res.company", "read", [[cid], ["parent_id"]])[0]["parent_id"]
        cid = parent[0] if parent else False
    tax_ids: list[int] = []
    for name in SALE_TAXES:
        matches = call(
            models,
            uid,
            "account.tax",
            "search_read",
            [[("name", "=", name), ("type_tax_use", "=", "sale"), ("company_id", "in", chain)]],
            {"fields": ["id", "company_id"]},
        )
        by = {t["company_id"][0]: t["id"] for t in matches if t.get("company_id")}
        chosen = next((by[c] for c in chain if c in by), None)
        tax_ids.append(chosen)
    if len(tax_ids) != len(SALE_TAXES) or any(t is None for t in tax_ids):
        fail(f"Expected sale taxes {SALE_TAXES} for company {company_id} (chain {chain}); got {tax_ids}")
    return tax_ids


def probe_volume_tiers(url: str, template_id: int, variant_id: int, qty: int) -> dict:
    """POST one cart to the storefront BFF's ``/api/cart/tiers`` and return the body.

    This is the GOL-2463 done-criterion, made executable. A fixture that is not
    under the Plants root answers ``qualifyingUnits: 0`` no matter how many units
    are in the cart — precisely the bug GOL-2463 reported against variant 797.
    Read-only: the endpoint prices a hypothetical cart and creates nothing.
    """
    payload = {"items": [{"variantId": variant_id, "templateId": template_id, "quantity": qty}]}
    req = _ureq.Request(url, data=_json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    with _ureq.urlopen(req, timeout=30) as resp:
        return _json.loads(resp.read())


def verify_plant_tiers(tmpl_id: int, variant_id: int) -> None:
    """Prove the Plants fixture really earns a tier, through the real storefront.

    ``qualifyingUnits == 0`` means the fixture is still not counted as a plant
    (wrong category, grove_headless not upgraded on the target, tier feed scoped
    elsewhere). That is a FAILURE, not a warning: the volume-tier specs would
    otherwise assert against a silently non-qualifying cart and "pass" for the
    wrong reason.
    """
    print(f"\n\u2500\u2500 Volume-tier probe \u2500\u2500 POST {E2E_TIERS_URL} (qty {E2E_TIERS_QTY})")
    try:
        body = probe_volume_tiers(E2E_TIERS_URL, tmpl_id, variant_id, E2E_TIERS_QTY)
    except Exception as exc:  # noqa: BLE001 - any failure here must be loud
        fail(f"tier probe against {E2E_TIERS_URL} failed: {exc}")
    units = body.get("qualifyingUnits")
    print(f"  qualifyingUnits={units}  tiers={body.get('tiers')}")
    if not units:
        fail(
            f"tier probe returned qualifyingUnits={units!r} for {E2E_TIERS_QTY} units of variant "
            f"{variant_id}: the fixture is still NOT a qualifying plant (GOL-2463)."
        )
    print(f"  OK: {E2E_TIERS_QTY} units counted as {units} qualifying units.")


def apply_stock(models, uid, ctx, variant_id: int, location_id: int, qty: float) -> None:
    """Idempotently set on-hand ``qty`` for ``variant_id`` at ``location_id``.

    Look up the existing quant and WRITE ``inventory_quantity`` to the fixed
    target (converges regardless of prior test churn) instead of blind-creating,
    then apply. The write must carry ``inventory_mode`` context or Odoo's quant
    access rule rejects it. ``action_apply_inventory`` returns None, which the
    XML-RPC marshaller rejects, so it goes over JSON-RPC (mirrors
    seed_variety_products).
    """
    quant = call(
        models,
        uid,
        "stock.quant",
        "search",
        [[("product_id", "=", variant_id), ("location_id", "=", location_id)]],
        {"limit": 1, "context": ctx["context"]},
    )
    if quant:
        quant_id = quant[0]
        call(
            models,
            uid,
            "stock.quant",
            "write",
            [[quant_id], {"inventory_quantity": qty}],
            {"context": {"inventory_mode": True, **ctx["context"]}},
        )
    else:
        quant_id = call(
            models,
            uid,
            "stock.quant",
            "create",
            [{"product_id": variant_id, "location_id": location_id, "inventory_quantity": qty}],
            {"context": {"inventory_mode": True, **ctx["context"]}},
        )
    payload = {
        "jsonrpc": "2.0",
        "method": "call",
        "params": {
            "service": "object",
            "method": "execute_kw",
            "args": [ODOO_DB, uid, ODOO_PASSWORD, "stock.quant", "action_apply_inventory", [[quant_id]], ctx],
        },
    }
    resp = _json.loads(
        _ureq.urlopen(
            _ureq.Request(
                f"{ODOO_URL}/jsonrpc",
                data=_json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            ),
            timeout=30,
        ).read()
    )
    if resp.get("error"):
        fail(f"action_apply_inventory jsonrpc error: {resp['error']}")


def seed_fixture(models, uid, ctx, company_id, tax_ids, stock_location_id, format_attr, spec) -> tuple[int, int] | None:
    """Create or reconcile one single-Format fixture template + its stock."""
    sku = spec["sku"]
    print(f"\n════ Fixture: {spec['key']} ({sku!r}) ════")

    format_value_id = find_or_create(
        models,
        uid,
        "product.attribute.value",
        [("name", "=", spec["format_value"]), ("attribute_id", "=", format_attr)],
        {"name": spec["format_value"], "attribute_id": format_attr},
        f"{FORMAT_ATTR}:{spec['format_value']}",
    )

    # The qualifying-plant category (GOL-2464). None for the potted/bareroot
    # fixtures (must stay non-qualifying); resolved to a categ under the Plants
    # root for the ``plants`` fixture so `is_qualifying_plant()` returns True.
    categ_id = resolve_xmlid(models, uid, spec["categ_xmlid"]) if spec.get("categ_xmlid") else None

    # Fields the E2E specs depend on; reconciled on an existing fixture so a
    # re-run converges even if a prior run (or a manual poke) drifted them.
    want: dict[str, Any] = {
        "name": spec["name"],
        "list_price": E2E_PRICE,
        "sale_ok": True,
        "purchase_ok": True,
        "is_published": True,
        "grove_shipping_tier": spec["shipping_tier"],
    }
    if spec["tree_length"] is not None:
        want["grove_tree_length"] = spec["tree_length"]
    if spec.get("gate_exempt"):
        # Must be reconciled alongside categ_id so a qualifying-Plants fixture can
        # publish past the listing-content gate (see the plants spec note).
        want["grove_gate_exempt"] = True
    want.update(spec.get("fields", {}))

    existing = call(
        models,
        uid,
        "product.template",
        "search",
        [[("default_code", "=", sku), ("company_id", "in", [company_id, False])]],
        {"limit": 1},
    )
    if existing:
        tmpl_id = existing[0]
        cur = call(models, uid, "product.template", "read", [[tmpl_id], list(want) + ["taxes_id", "categ_id"]])[0]
        drift = {k: v for k, v in want.items() if cur.get(k) != v}
        # Sale taxes are a m2m; reconcile them to the resolved set if they differ
        # (an existing fixture created outside this script may lack them).
        if sorted(cur.get("taxes_id", [])) != sorted(tax_ids):
            drift["taxes_id"] = [(6, 0, tax_ids)]
        # categ_id is a m2o (read returns [id, name] or False). Only the
        # ``plants`` fixture reconciles it; the others leave it untouched so an
        # unset non-qualifying fixture is never silently pulled into Plants.
        if categ_id is not None and (cur.get("categ_id") or [None])[0] != categ_id:
            drift["categ_id"] = categ_id
        if DRY_RUN:
            print(f"  = fixture exists (id={tmpl_id}); would reconcile {drift or 'nothing'}")
            # Read-only dry run: skip the variant default_code write + apply_stock
            # below (they mutate). Mirrors the create branch's early return so
            # DRY_RUN never touches Odoo, per the docstring's "Dry run (read-only)".
            return
        elif drift:
            call(models, uid, "product.template", "write", [[tmpl_id], drift], ctx)
            print(f"  ~ reconciled fixture (id={tmpl_id}) fields: {list(drift)}")
        else:
            print(f"  = fixture converged (id={tmpl_id}); nothing to reconcile")
    elif DRY_RUN:
        categ_note = (
            f", categ_id={categ_id} (qualifying plant)" if categ_id is not None else ", no categ (non-qualifying)"
        )
        print(
            f"  + WOULD CREATE template {sku!r} ({spec['name']!r}) "
            f"[{spec['format_value']}-only, tier={spec['shipping_tier']}{categ_note}] @ ${E2E_PRICE:.2f}"
        )
        return
    else:
        vals: dict[str, Any] = {
            "name": spec["name"],
            "default_code": sku,
            "list_price": E2E_PRICE,
            "company_id": company_id,
            "type": "consu",
            "is_storable": True,
            "is_published": True,
            "sale_ok": True,
            "purchase_ok": True,
            "grove_shipping_tier": spec["shipping_tier"],
            "taxes_id": [(6, 0, tax_ids)],
            # One Format value only. No Cultivar axis -> exactly one variant, so
            # the detail page's default selection IS the in-stock variant and
            # the CTA renders "Add to Cart" on first paint.
            "attribute_line_ids": [(0, 0, {"attribute_id": format_attr, "value_ids": [(6, 0, [format_value_id])]})],
            "description_sale": (
                f"Automated QA E2E test fixture ({spec['key']}, GOL-1148/GOL-1154). "
                f"Guarantees one in-stock {spec['format_value'].lower()} product so the "
                "Playwright checkout suite can add a purchasable line. Safe to archive "
                "when the E2E fixture is retired."
            ),
        }
        if spec["tree_length"] is not None:
            vals["grove_tree_length"] = spec["tree_length"]
        if categ_id is not None:
            # Under the Plants root -> a qualifying plant for the promo/volume tiers.
            vals["categ_id"] = categ_id
        if spec.get("gate_exempt"):
            # Set in the SAME create as is_published so the listing-content gate
            # sees the exemption and lets a botanical-field-less fixture publish.
            vals["grove_gate_exempt"] = True
        vals.update(spec.get("fields", {}))
        tmpl_id = call(models, uid, "product.template", "create", [vals], ctx)
        print(f"  + created template {sku} -> id={tmpl_id}")

    variants = call(
        models,
        uid,
        "product.product",
        "search_read",
        [[("product_tmpl_id", "=", tmpl_id)]],
        {"fields": ["id", "display_name", "default_code"]},
    )
    if len(variants) != 1:
        fail(
            f"Expected exactly 1 variant for the {spec['format_value']}-only fixture, found {len(variants)}: {variants}"
        )
    variant = variants[0]
    variant_id = variant["id"]
    # The single variant's default_code MUST equal the fixture SKU: on a one-
    # variant template Odoo's ``product.template.default_code`` is a related
    # mirror of the variant's, and that template field is what this script
    # searches on to stay idempotent. Renaming the variant would move the
    # template's code too and fork a duplicate on the next run.
    if variant["default_code"] != sku:
        call(models, uid, "product.product", "write", [[variant_id], {"default_code": sku}])
        print(f"  ~ variant {variant_id} default_code -> {sku}")
    else:
        print(f"  = variant {variant_id} default_code {sku} ok")

    # Per-fixture on-hand target: the Plants/tier fixture carries its own (deeper)
    # ``qty`` so a tier run can never drain it into a deposit cart (GOL-2463).
    qty_target = spec.get("qty", E2E_QTY)
    apply_stock(models, uid, ctx, variant_id, stock_location_id, float(qty_target))

    on_hand = call(models, uid, "product.product", "read", [[variant_id], ["qty_available"]])[0]["qty_available"]
    print(f"  stock: variant {sku} on hand = {on_hand} @ location {stock_location_id}")
    if on_hand < 1:
        fail(f"Post-apply on-hand is {on_hand}; fixture would still render 'Sold out'")
    print(
        f"  Done: {spec['key']} template id={tmpl_id}, variant id={variant_id} "
        f"({on_hand} on hand). /shop/{tmpl_id} should render an enabled 'Add to Cart'."
    )
    return tmpl_id, variant_id


def main() -> None:
    only = os.getenv("FIXTURE", "").strip().lower()
    specs = [f for f in FIXTURES if not only or f["key"] == only]
    if only and not specs:
        fail(f"FIXTURE={only!r} matches no fixture; choose one of {[f['key'] for f in FIXTURES]}")
    print(
        f"Target: {ODOO_URL} db={ODOO_DB} company={COMPANY_NAME}  "
        f"fixtures={[f['sku'] for f in specs]} qty={E2E_QTY} price=${E2E_PRICE:.2f}  "
        f"DRY_RUN={'yes' if DRY_RUN else 'NO — LIVE'}"
    )
    guard_environment()
    models, uid = authenticate()

    company_ids = call(models, uid, "res.company", "search", [[("name", "=", COMPANY_NAME)]], {"limit": 1})
    if not company_ids:
        fail(f"Company '{COMPANY_NAME}' not found")
    company_id = company_ids[0]
    ctx = {"context": {"allowed_company_ids": [company_id], "company_id": company_id}}

    tax_ids = resolve_sale_taxes(models, uid, company_id)

    wh = call(
        models,
        uid,
        "stock.warehouse",
        "search_read",
        [[("company_id", "=", company_id)]],
        {"fields": ["lot_stock_id"], "limit": 1},
    )
    if not wh:
        fail(f"No warehouse for company {company_id}")
    stock_location_id = wh[0]["lot_stock_id"][0]

    print("\n── Format axis ──")
    format_attr = find_or_create(
        models,
        uid,
        "product.attribute",
        [("name", "=", FORMAT_ATTR)],
        {"name": FORMAT_ATTR, "display_type": "radio", "create_variant": "always"},
        FORMAT_ATTR,
    )

    seeded: dict[str, tuple[int, int]] = {}
    for spec in specs:
        ids = seed_fixture(models, uid, ctx, company_id, tax_ids, stock_location_id, format_attr, spec)
        if ids:
            seeded[spec["key"]] = ids

    print(f"\nDone. Seeded {len(specs)} fixture(s): {[f['sku'] for f in specs]}")
    for key, (tmpl_id, variant_id) in seeded.items():
        # Printed so the ids paste straight into an e2e spec or an issue comment.
        print(f"  ids: {key} templateId={tmpl_id} variantId={variant_id}")

    if E2E_TIERS_URL and "plants" in seeded:
        verify_plant_tiers(*seeded["plants"])
    elif E2E_TIERS_URL:
        print("E2E_TIERS_URL set but the plants fixture was not seeded this run — skipping the tier probe.")


if __name__ == "__main__":
    main()
