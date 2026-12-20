import base64
import logging
import os
import re
from datetime import timedelta

import requests
from markupsafe import Markup, escape
from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

# Plant-fact enrichment providers (GOL-2383/B). The pure mapping + the USDA
# provider are wrapped by the Fetch-facts handler below; Perenual is never
# called from this file — it is enqueued as a grove.enrich.job and drained by
# the budgeted cron (models/grove_enrich_job.py).
from ..services.plant_data import mapping as plant_mapping
from ..services.plant_data.usda import USDAProvider
from . import printify_client, printify_sync
from .discord_tag import tag_discord_message

_logger = logging.getLogger(__name__)

# ── Preorder cap (GOL-2171) ──────────────────────────────────────────────
# The global default preorder cap lives in ir.config_parameter under this key
# (seeded to 50 by data/grove_config_params.xml, noupdate so an admin edit
# survives upgrades). A per-template override (grove_preorder_cap) wins when
# set; 0/unset means "inherit this global". Kept as a named constant so the
# controller and tests reference the same key.
PREORDER_CAP_PARAM = "grove_headless.preorder_cap_default"
PREORDER_CAP_SEED = 50

# ── Enrichment / draft status UX (GOL-2541) ──────────────────────────────
# Login of the Odoo user the grove-content-drafter routine authenticates as.
# We read that user's res.users.login_date to tell whether the routine is live;
# an unset param (or a missing user) is surfaced on the form as "not configured"
# so a request never silently sits forever (today QA has no drafter user).
CONTENT_DRAFTER_LOGIN_PARAM = "grove_headless.content_drafter_login"
# A "requested" draft older than this (minutes) shows an amber "stalled" banner.
DRAFT_STALE_MINUTES = 60
# The drafter counts as active only if it signed in within this many hours.
DRAFTER_ACTIVE_HOURS = 24

# ── Listing-content gate (GOL-2382, spec 2026-09-21) ─────────────────────
# The 12 growing facts every plant listing must carry before it can be
# published, in the order the missing-items banner and the form field group use.
# kind drives the "is set" test: ints count when > 0, chars/selections when
# non-blank after strip. The other three completeness requirements (storefront
# description, approved care guide, facts reviewed) are checked separately with
# custom labels so the banner reads the way Josh signed off on ("Plant Spacing,
# Chill Hours, Care guide approval, Facts reviewed").
_GROVE_REQUIRED_FACTS = [
    ("grove_botanical_name", "char"),
    ("grove_zone_min", "int"),
    ("grove_zone_max", "int"),
    ("grove_layer", "char"),
    ("grove_sun", "char"),
    ("grove_mature_size", "char"),
    ("grove_mature_spread", "char"),
    ("grove_spacing", "char"),
    ("grove_soil", "char"),
    ("grove_pollination", "char"),
    ("grove_years_to_fruit", "char"),
    ("grove_chill_hours", "char"),
]

# Scalar storefront fact fields. Every one gets tracking=True (chatter shows
# who/what changed it) — safe here because these are Char/Integer/Selection, not
# Html (see GOL-2677: html tracking raises at flush). A machine write to any of
# them — one that stamps
# grove_facts_provenance in the same vals, i.e. the enrichment (B) or drafter (C)
# path — clears the human "Facts reviewed" sign-off, per the field's contract.
_GROVE_CONTENT_FACT_FIELDS = frozenset(name for name, _kind in _GROVE_REQUIRED_FACTS) | frozenset(
    {
        "grove_growth_rate",
        "grove_watering",
        "grove_bloom_season",
        "grove_harvest_season",
        "grove_wildlife",
    }
)

# Human labels for the three non-fact completeness requirements. Kept explicit
# (not derived from field.string) so the banner text matches the spec exactly.
_GROVE_LABEL_DESCRIPTION = "Description"
_GROVE_LABEL_GUIDE = "Care guide approval"
_GROVE_LABEL_REVIEWED = "Facts reviewed"

# Trigger fields for both listing-status computes; shared so the stored
# `complete` flag and the display-only `missing` string stay in lock-step.
_GROVE_LISTING_DEPENDS = (
    "grove_botanical_name",
    "grove_zone_min",
    "grove_zone_max",
    "grove_layer",
    "grove_sun",
    "grove_mature_size",
    "grove_mature_spread",
    "grove_spacing",
    "grove_soil",
    "grove_pollination",
    "grove_years_to_fruit",
    "grove_chill_hours",
    # The remaining spec-text fields are not required, but the format gate
    # (GOL-2906) inspects them, so a change to any must re-run the computes.
    "grove_wildlife",
    "grove_bloom_season",
    "grove_harvest_season",
    "description_ecommerce",
    "website_description",
    "grove_guide_ready",
    "grove_facts_reviewed",
)


# ── Planner catalog version (GOL-3548 §A.3) ──────────────────────────────────
# A monotonic integer in ir.config_parameter, bumped whenever a write (or a
# create) touches a planner-relevant field, so a planner signal can record which
# catalog snapshot it was made against. Global, not per-record: the feed is one
# document and the storefront only needs to know the catalog moved.
_GROVE_PLANNER_CATALOG_VERSION_PARAM = "grove_headless.planner_catalog_version"


# ── Spec-text format gate (GOL-2906) ─────────────────────────────────────────
# The PDP "Growing specs" table prints these grove_* fields verbatim — the field
# value IS the customer-facing string, with no formatter between Odoo and the
# page. These checks flag values that render badly (a bare number with no unit, a
# Wildlife value that says nothing, a double space). They are warnings only: they
# surface in grove_listing_missing and the nightly audit, but are kept OUT of
# _grove_missing_items() so the publish gate never blocks and a live, selling
# listing never goes dark over a missing " ft" (GOL-2896 found all three defects
# on published records; warn-only was the signed-off call). Values are never
# auto-rewritten — "30" could be feet or inches, so a human types the fix.

# Dimension fields that must carry a unit. A value made entirely of digits,
# whitespace and separators (no letters at all) renders as a bare number next to
# a label that does not supply the unit — e.g. "30" under "Plant Spacing".
_GROVE_DIMENSION_FIELDS = ("grove_mature_size", "grove_mature_spread", "grove_spacing")
_GROVE_UNITLESS_RE = re.compile(r"^[\d\s.,–-]+$")

# Char spec fields rendered verbatim in the specs table; a double space in any of
# them renders. Selection facts (sun, layer, growth rate, watering) are excluded
# — their values come from a fixed key set and cannot carry stray spaces. Ordered
# so the banner string is stable.
_GROVE_SPEC_TEXT_FIELDS = (
    "grove_botanical_name",
    "grove_mature_size",
    "grove_mature_spread",
    "grove_spacing",
    "grove_soil",
    "grove_pollination",
    "grove_years_to_fruit",
    "grove_chill_hours",
    "grove_bloom_season",
    "grove_harvest_season",
    "grove_wildlife",
)

# Generic words that carry no information in a Wildlife value (the field is
# already named "Wildlife"). A value that reduces to nothing but these — or that
# has fewer than three words — says nothing and is worse than empty, because
# empty hides the row while a generic value renders a useless one. Lowercased.
_GROVE_WILDLIFE_STOPWORDS = frozenset(
    {"wildlife", "all", "various", "many", "yes", "n/a", "none", "butterflies", "birds", "bees", "and", "&"}
)


def _html_is_blank(value):
    """True when an HTML field has no visible text after stripping tags.

    Odoo stores an "empty" rich-text field as markup like ``<p><br></p>`` or
    ``<p>\xa0</p>`` rather than a falsy value, so a bare truthiness check would
    wrongly count those as filled. Strip tags and non-breaking spaces, then look
    for any remaining non-whitespace text.
    """
    if not value:
        return True
    text = re.sub(r"<[^>]+>", " ", value)
    text = text.replace("\xa0", " ").replace("&nbsp;", " ")
    return not text.strip()


def _dimension_missing_unit(value):
    """True when a dimension value is a bare number with no unit (GOL-2906).

    Only letters supply a unit ("ft", "in"), so a value made entirely of digits,
    whitespace and separators ("30", "25 - 35") renders next to a label that does
    not name the unit. Prose carries letters and passes — "up to 100 ft" and
    "30 to 60 ft" are correct and must not trip. A blank value is handled by the
    required-fact check, not here.
    """
    text = (value or "").strip()
    return bool(text) and bool(_GROVE_UNITLESS_RE.match(text))


def _wildlife_is_junk(value):
    """True when a non-blank Wildlife value says nothing specific (GOL-2906).

    Flags a value with fewer than three words, or one that reduces to nothing but
    the generic stop-words ("All", "Wildlife and butterflies"). Blank is NOT junk
    — an empty value hides the PDP row, while a generic one renders a useless row.
    Good values ("Deer, turkey, raccoons, opossums, foxes & many birds") keep
    several specific tokens after the stop-words are stripped.
    """
    text = (value or "").strip()
    if not text:
        return False
    if len(text.split()) < 3:
        return True
    remaining = [
        token
        for token in (re.sub(r"[^\w&/]", "", word.lower()) for word in text.split())
        if token and token not in _GROVE_WILDLIFE_STOPWORDS
    ]
    return not remaining


def _parse_preorder_variant_ids(raw):
    """Parse a sale.order.grove_preorder_variant_ids Char into a set of ints.

    The field is a comma-separated list of the variant ids charged as a $10
    deposit at checkout ("trees owed"). Mirrors the webhook's own parse
    (controllers/main.py) so the count and the refund logic agree on which
    lines are preorders.
    """
    ids = set()
    for token in (raw or "").split(","):
        token = token.strip()
        if token.isdigit():
            ids.add(int(token))
    return ids


try:
    from .image_resolution import GROVE_MIN_IMAGE_LONG_EDGE, is_low_res, read_image_dimensions
except ImportError:  # loaded standalone (tests import by file path)
    import importlib.util as _ilu
    import os as _os

    _ir_path = _os.path.join(_os.path.dirname(__file__), "image_resolution.py")
    _spec = _ilu.spec_from_file_location("grove_image_resolution", _ir_path)
    _ir = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_ir)
    GROVE_MIN_IMAGE_LONG_EDGE = _ir.GROVE_MIN_IMAGE_LONG_EDGE
    is_low_res = _ir.is_low_res
    read_image_dimensions = _ir.read_image_dimensions


class ProductTemplate(models.Model):
    _inherit = "product.template"

    # Availability fields that live on the template itself (GOL-1896). A flip of
    # any of these changes what the /shop grid shows — sale_ok toggles
    # purchasable vs "Coming soon", website_published / active add or remove the
    # card — so snapshot before the write and let grove.publish.event emit a
    # `product.availability` webhook if the state actually crossed. qty_available
    # is deliberately NOT here: on-hand never changes via a template write, it
    # crosses through stock.quant (see stock_quant.py). list_price is here so a
    # price change reaches the storefront caches within seconds (2026-11-09);
    # variant price_extra is hooked on product.template.attribute.value.
    _GROVE_AVAILABILITY_FIELDS = frozenset({"sale_ok", "website_published", "is_published", "active", "list_price"})

    # Planner-relevant fields whose value is served in the planner catalog feed
    # (GOL-3548 §A.3). A write to any of them moves the catalog, so it bumps the
    # global catalog version. Includes the prose facts nitrogen_fixer/living_mulch
    # derive from (grove_wildlife, grove_soil) because a change there changes the
    # served row. Over-bumping is harmless (a monotonic counter signals read);
    # under-bumping would leave a signal pointing at a stale snapshot.
    _GROVE_PLANNER_VERSIONED_FIELDS = frozenset(
        {
            "grove_years_to_fruit_min",
            "grove_pollination_min",
            "grove_harvest_months",
            "grove_tolerates_wet",
            "grove_tolerates_poor_soil",
            "grove_tolerates_shade",
            "grove_wildlife_value",
            "grove_planner_priority",
            "grove_zone_min",
            "grove_zone_max",
            "grove_layer",
            "grove_planner_role",
            "grove_succession",
            "grove_living_mulch",
            "grove_substrate",
            "grove_planner_flagged",
            "grove_wildlife",
            "grove_soil",
            # Consultant facts served in the consult feed (GOL-3574 §B); a write
            # to any moves the catalog. grove_nitrogen_fixer is computed from
            # wildlife/soil (already versioned) but is editable, so a manual
            # override must bump too.
            "grove_syntropic_stratum",
            "grove_succession_stage",
            "grove_nitrogen_fixer",
            "grove_mature_height_m",
            "grove_canopy_closure_years",
            "grove_coppice_tolerant",
            "grove_pruning_response",
            "grove_root_type",
            "grove_allelopathy",
            "grove_log_suitability",
        }
    )

    @api.model
    def _grove_planner_catalog_version(self):
        """Current planner catalog version (GOL-3548 §A.3); 0 until first bump."""
        raw = self.env["ir.config_parameter"].sudo().get_param(_GROVE_PLANNER_CATALOG_VERSION_PARAM, "0")
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0

    @api.model
    def _grove_bump_planner_catalog_version(self):
        """Increment the global planner catalog version by one (GOL-3548 §A.3)."""
        param = self.env["ir.config_parameter"].sudo()
        param.set_param(_GROVE_PLANNER_CATALOG_VERSION_PARAM, str(self._grove_planner_catalog_version() + 1))

    @api.model_create_multi
    def create(self, vals_list):
        # grove_succession is an editable stored-computed projection (§B): once
        # both consultant facts are set it is projected from the stage and read
        # only. Odoo lets an explicit value for an editable computed field win at
        # create time and skips the compute, so a create that carries both facts
        # *and* a stale grove_succession (data import / XML-RPC) would keep the
        # stale word. Drop it there so the projection owns the value; the form
        # can't send it in that case because it is read-only once both are set.
        vals_list = [
            {k: v for k, v in vals.items() if k != "grove_succession"}
            if (vals.get("grove_syntropic_stratum") and vals.get("grove_succession_stage"))
            else vals
            for vals in vals_list
        ]
        records = super().create(vals_list)
        # A create that publishes a gated plant must still pass the gate.
        for record in records:
            if record.website_published:
                record._grove_check_publish_gate()
        # A create that sets any planner field moves the catalog (GOL-3548 §A.3).
        if records and any(self._GROVE_PLANNER_VERSIONED_FIELDS.intersection(vals) for vals in vals_list):
            records._grove_bump_planner_catalog_version()
        return records

    def write(self, vals):
        # An enrichment/agent write stamps grove_facts_provenance alongside the
        # fact it wrote; that invalidates the human "Facts reviewed" sign-off
        # unless the write is itself (re)setting the flag. Human form edits never
        # touch provenance, so their sign-off survives.
        fact_fields_written = _GROVE_CONTENT_FACT_FIELDS.intersection(vals)
        machine_write = "grove_facts_provenance" in vals
        if "grove_facts_reviewed" not in vals and machine_write and fact_fields_written:
            vals = dict(vals, grove_facts_reviewed=False)
        # When the content-drafter routine flips the state to 'drafted' (over
        # XML-RPC), stamp who/when so the form can show "Drafted at <t> by <u>"
        # (GOL-2541). An explicit stamp in vals (e.g. a data import) wins.
        if vals.get("grove_draft_state") == "drafted" and "grove_drafted_at" not in vals:
            vals = dict(vals, grove_drafted_at=fields.Datetime.now(), grove_drafted_by=self.env.uid)
        if self._GROVE_AVAILABILITY_FIELDS.intersection(vals):
            self.env["grove.publish.event"].sudo().note_availability_candidates(self)
        # Snapshot which records are crossing the publish transition BEFORE the
        # write, so an already-published incomplete product editing one field is
        # never re-gated. `website_published` is the stored related of
        # `is_published`; a direct `is_published=True` write (data import,
        # XML-RPC, list-view toggle, server action) must be gated too.
        publishing = vals.get("website_published") or vals.get("is_published")
        transitioning = self.filtered(lambda r: not r.website_published) if publishing else self.browse()
        res = super().write(vals)
        # GOL-2543: a human/manual edit of a content-fact field carries no
        # grove_facts_provenance write alongside it. Without a provenance stamp,
        # that field keeps whatever machine source (usda/perenual/agent) filled it
        # first, and _grove_should_autofill would later treat the human's edit as
        # an upgradeable machine value — letting a strictly-preferred source
        # overwrite the human's correction. Stamp the edited fields `human` so
        # they are protected. Done per-record (provenance is per-record) via
        # super().write to avoid recursing into this override.
        if fact_fields_written and not machine_write:
            now_iso = fields.Datetime.now().isoformat()
            for record in self:
                provenance = dict(record.grove_facts_provenance or {})
                changed = False
                for name in fact_fields_written:
                    if (provenance.get(name) or {}).get("source") != "human":
                        provenance[name] = {"source": "human", "at": now_iso}
                        changed = True
                if changed:
                    super(ProductTemplate, record).write({"grove_facts_provenance": provenance})
        for record in transitioning:
            record._grove_check_publish_gate()
        # A write that changed any planner field moves the catalog (GOL-3548
        # §A.3) — once per write, after a successful super().write().
        if self._GROVE_PLANNER_VERSIONED_FIELDS.intersection(vals):
            self._grove_bump_planner_catalog_version()
        return res

    grove_featured = fields.Boolean(
        string="Grove Featured",
        default=False,
        help="Mark this product as featured in the headless storefront.",
    )
    grove_seo_description = fields.Text(
        string="Grove SEO Description",
        translate=True,
        help="SEO-optimized description used by the headless frontend meta tags.",
    )
    grove_seo_title = fields.Char(
        string="Grove SEO Title",
        translate=True,
        help="Per-product <title>/og:title override for the headless storefront "
        "(GOL-2884). Leave blank to let the frontend fall back to its default "
        "title template. Deliberately a grove_-owned field rather than Odoo's "
        "website_meta_title: the latter is scoped to Odoo's own website SEO "
        "machinery (is_seo_optimized, the SEO promote wizard) which can rewrite "
        "it, whereas this is marketing-owned copy the headless feed owns outright.",
    )
    grove_slug = fields.Char(
        string="Grove Slug",
        compute="_compute_grove_slug",
        store=True,
        index=True,
        help=(
            "URL-safe slug derived from name. Stored + indexed so /grove/api/v1/products?slug=X "
            "is an indexed lookup. Recomputes on name change."
        ),
    )

    @api.depends("name", "company_id")
    def _compute_grove_slug(self):
        # The slug is auto-derived. If a name collides with another product in the
        # same company, append the id to break the tie deterministically. Hub URLs
        # stay stable because the id is also stable.
        for record in self:
            base = self._slugify(record.name or "")
            if not base:
                record.grove_slug = False
                continue
            domain = [
                ("grove_slug", "=", base),
                ("id", "!=", record.id),
                ("company_id", "in", [record.company_id.id, False]),
            ]
            collision = record.search(domain, limit=1)
            record.grove_slug = f"{base}-{record.id}" if collision else base

    # ── Preorder cap (GOL-2171) ─────────────────────────────────────────
    # A product also sells out once its preorder count *exceeds* its cap — the
    # 51st deposit against a cap of 50 flips it (strict >, ratified by Josh
    # 2026-09-07). Two knobs, both editable in Odoo (Josh's explicit
    # requirement): a global default in ir.config_parameter and this per-
    # template override. The override WINS when > 0; 0/unset means "inherit the
    # global", never "cap of zero" — so a freshly created product with no value
    # set behaves as the global 50, not as instantly sold out. That inherit
    # case is the obvious production trap, so it is covered explicitly by
    # test_preorder_cap.
    grove_preorder_cap = fields.Integer(
        string="Preorder Cap (override)",
        default=0,
        help="Maximum preorders before this product shows as sold out on the "
        "storefront. Leave 0 to inherit the global default (System Parameter "
        f"'{PREORDER_CAP_PARAM}', seeded to {PREORDER_CAP_SEED}). Set a positive "
        "value to override for this product only (e.g. 100 for elderberry, 20 "
        "for persimmon). The product sells out once its preorder count exceeds "
        "this number.",
    )
    # Live derived state, non-stored so it always reflects current orders. The
    # compute is batched (one query per recordset) so the /shop grid can read
    # it for a whole page without an N+1 — the controller warms the cache with a
    # single mapped() before serialising.
    grove_preorder_count = fields.Integer(
        string="Preorders (deposit paid)",
        compute="_compute_grove_preorder_state",
        help="Trees owed: sum of deposit-paid preorder line quantities for this product across all orders.",
    )
    grove_preorder_cap_effective = fields.Integer(
        string="Effective Preorder Cap",
        compute="_compute_grove_preorder_state",
        help="The cap actually applied: the per-product override if set, else "
        "the global default. 0 means the cap is disabled (never sells out).",
    )
    grove_preorder_cap_reached = fields.Boolean(
        string="Preorder Cap Reached",
        compute="_compute_grove_preorder_state",
        help="True once the preorder count exceeds the effective cap — the "
        "storefront then shows this product as sold out.",
    )

    def _compute_grove_preorder_state(self):
        counts = self._grove_preorder_counts()
        global_cap = self._grove_global_preorder_cap()
        for record in self:
            count = counts.get(record.id, 0)
            override = record.grove_preorder_cap or 0
            cap = override if override > 0 else global_cap
            record.grove_preorder_count = count
            record.grove_preorder_cap_effective = cap
            record.grove_preorder_cap_reached = cap > 0 and count > cap

    @api.model
    def _grove_global_preorder_cap(self):
        """Global default preorder cap from ir.config_parameter, falling back to
        the seed (50) when the parameter is missing or non-numeric. A parameter
        explicitly set to 0 (or negative) is honoured as 'cap disabled' — the
        deliberate off switch for the site-wide cap."""
        # get_param returns the default (here the seed) as an int when the row
        # is absent, and False in older signatures — both must land on the seed,
        # never on int(False)==0, which would silently disable the cap
        # site-wide if the parameter row were ever deleted.
        raw = self.env["ir.config_parameter"].sudo().get_param(PREORDER_CAP_PARAM, PREORDER_CAP_SEED)
        if raw is None or raw is False or str(raw).strip() == "":
            return PREORDER_CAP_SEED
        try:
            return int(raw)
        except (TypeError, ValueError):
            return PREORDER_CAP_SEED

    def _grove_preorder_counts(self):
        """Preorder units per template in ``self`` in a single query.

        Counts sale.order.line where the order is grove_checkout_status =
        'deposit_paid' AND the line's variant is in that order's
        grove_preorder_variant_ids (the deposit variants). Rolled up to the
        template and summed by quantity — the number of trees owed. Cancelled,
        expired, unpaid and refunded_oversell orders are excluded by
        construction (only deposit_paid is matched). Returns {template_id: units}
        with every id in ``self`` present (0 when none).

        v1 limitation (accepted by Josh 2026-09-07): grove_preorder_variant_ids
        is order-scoped, not line-scoped, so a mixed order that both stocks and
        preorders the *same* variant over-counts. Per-line deposit-unit
        persistence is a fast-follow, not v1.
        """
        counts = dict.fromkeys(self.ids, 0)
        variant_to_tmpl = {}
        for tmpl in self:
            for variant in tmpl.product_variant_ids:
                variant_to_tmpl[variant.id] = tmpl.id
        if not variant_to_tmpl:
            return counts
        lines = (
            self.env["sale.order.line"]
            .sudo()
            .search(
                [
                    ("order_id.grove_checkout_status", "=", "deposit_paid"),
                    ("product_id", "in", list(variant_to_tmpl)),
                ]
            )
        )
        for line in lines:
            preorder_ids = _parse_preorder_variant_ids(line.order_id.grove_preorder_variant_ids)
            if line.product_id.id in preorder_ids:
                tmpl_id = variant_to_tmpl.get(line.product_id.id)
                if tmpl_id is not None:
                    counts[tmpl_id] += line.product_uom_qty
        return {tmpl_id: int(units) for tmpl_id, units in counts.items()}

    # ── Guide publishing gate (GATH-130 / GATH-121) ─────────────────────
    # The species "guide" body lives in the standard eCommerce field
    # website_description ("Description for the website"), drafted by the
    # Paperclip guide-drafting routine. Agent-authored HTML is a weaker trust
    # story than the human prose Wes wrote in Ghost, so it stays invisible to
    # the storefront until Wes reviews the draft and ticks this box. The detail
    # serializer withholds the body while this is False
    # (controllers/main.py:_gate_guide_fields), so an un-approved draft never
    # crosses the API boundary — defense in depth behind the frontend GuideBlock
    # sanitizer. CREATE-ONLY: the routine refuses to overwrite a non-empty
    # description, so re-drafting means a human clears the field first.
    grove_guide_ready = fields.Boolean(
        string="Guide Approved for Storefront",
        default=False,
        help="Tick once the website description (species guide) has been "
        "reviewed and is ready to show on the storefront. Until then the "
        "storefront shows a 'coming soon' guide placeholder instead of the body.",
    )

    grove_publish_event_ids = fields.One2many("grove.publish.event", "product_tmpl_id", string="Publish Events")
    grove_publish_event_count = fields.Integer(compute="_compute_grove_publish_event_count")

    def _compute_grove_publish_event_count(self):
        Event = self.env["grove.publish.event"]
        for record in self:
            # _origin.id is the real DB id (0/False for an unsaved record in
            # create mode), so the stat button computes without hitting a NewId.
            origin_id = record._origin.id
            record.grove_publish_event_count = (
                Event.search_count([("product_tmpl_id", "=", origin_id)]) if origin_id else 0
            )

    def action_view_grove_publish_events(self):
        """Open the publish-webhook delivery log for this product (stat button)."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Publish Events"),
            "res_model": "grove.publish.event",
            "view_mode": "list,form",
            "domain": [("product_tmpl_id", "=", self.id)],
            "context": {"search_default_product_tmpl_id": self.id},
        }

    def action_publish_guide(self):
        """Publish the approved species guide: emit a signed webhook to grove-sites.

        The "Draft-guide" publish action (GOL-985). Fires an HMAC-signed
        `guide.publish` event so the tenant's Next.js storefront revalidates the
        product page, and records the delivery in `grove.publish.event` for
        audit/replay. Gated on the same approval flag the API serializer honours
        (`grove_guide_ready`) — you cannot push an un-reviewed draft live.

        Delivery failures do NOT raise (the event row is kept for retry); we
        surface the outcome as a UI notification instead.
        """
        self.ensure_one()
        if not self.grove_guide_ready:
            raise UserError(
                _("Approve the guide first: tick 'Guide Approved for Storefront' before publishing it to the site.")
            )
        # Audit rows are system-owned: publishing writes the ledger + delivers
        # regardless of the approver's group, same as the Stripe event ledger.
        event = self.env["grove.publish.event"].sudo().publish_guide(self)
        if event.state == "delivered":
            message = _("Guide published — storefront revalidation triggered.")
            level = "success"
        else:
            message = _("Publish webhook failed: %s. Retry from the Publish Events log.") % (
                event.error or _("unknown error")
            )
            level = "warning"
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": _("Publish Guide"), "message": message, "type": level, "sticky": False},
        }

    # Shipping tier drives the per-tree zone rate at checkout
    # (models/shipping_zones.py). Default "potted" = the higher tier, so an
    # untagged product can never be undercharged.
    grove_shipping_tier = fields.Selection(
        [("bareroot", "Bareroot"), ("potted", "Potted"), ("seed", "Seed")],
        string="Grove Shipping Tier",
        default="potted",
        help="Bareroot ships (per-box zone rates, Box Engine v2); potted is "
        "farm pickup only — it cannot ship. Seed is a pre-order seed nut: it "
        "bypasses the leafed-season, zone and wave rules and the plant-shipping "
        "compliance block, pays a $1 deposit at checkout and settles the "
        "balance (pack price + actual label + tax, no handling fee) at ship time. An "
        "untagged product defaults to potted so it can never ship undercharged.",
    )

    # Tree length class (Box Engine v2): the minimum box length in inches this
    # tree's height requires when packed. Both descoped boxes are 24" long, so
    # length is now only a fit GATE (a tree over 24" has no box) — it no longer
    # picks between boxes. The tall 3-5 yr classes (32"/46") left the near-term
    # catalog with their boxes (CEO directive 2026-09-07); a product still tagged
    # over 24" fails safe at checkout (no shippable box) until one is restocked.
    # Values mirror shipping_boxes.LENGTH_CLASSES.
    grove_tree_length = fields.Selection(
        [("16", '16" (small whip)'), ("20", '20"')],
        string="Grove Tree Length Class",
        default="20",
        help='Height class this tree needs. Both current shipping boxes are 24" '
        'long; a tree over 24" has no box and cannot ship until one is restocked.',
    )

    # ── Compliance & fulfillment overrides (GOL-2587 hotfix) ─────────────────
    # Prod has ZERO mrp.bom records, so the GOL-2132 checkout gate can't tell a
    # bundle (phantom kit) from a standalone line and fail-safe blocks every
    # bundle into all 9 regulated states. This admin escape hatch lets Josh mark
    # a template as cleared for the whole green list by hand, bypassing the
    # per-line botanical carve-out evaluation at checkout.
    grove_compliance_exempt = fields.Boolean(
        string="Exempt from state plant-health carve-outs",
        default=False,
        tracking=True,
        help="Skip the per-line genus/species carve-out gate for this product at "
        "checkout — it ships anywhere on the green list. Use only when the "
        "components have been cleared by hand (e.g. a bundle with no kit BoM). "
        "Record why in the note below.",
    )
    grove_compliance_note = fields.Char(
        string="Compliance exemption note",
        tracking=True,
        help="Why this product is exempt from the plant-health carve-out gate "
        "(who cleared it, when, for which components). Logged at checkout.",
    )
    # Declared bundle composition (GOL-2952 item 1). A curated bundle (Mountain
    # Mama, Heirloom Fruit, …) is a collection of real plants; this m2m names the
    # component product templates it is made of. When it is set, THOSE components
    # — each via its own grove_botanical_name, which is already clean and
    # single-sourced — are the compliance truth at checkout: the bundle is
    # evaluated and per-state-substituted from them (bundle_substitution), NOT
    # from the bundle's own grove_botanical_name string (now display-only for a
    # bundle) and NOT from a kit BoM (prod has zero mrp.bom). A bundle declared
    # this way ships without needing grove_compliance_exempt — that flag stays a
    # true admin override, not the mechanism. Component master data is Wesley's
    # call (GOL-2972); the field can land empty (no behaviour change) and be
    # populated later. Self-referential (template → template), so component
    # templates are ordinary products that can also sell standalone.
    grove_bundle_component_ids = fields.Many2many(
        "product.template",
        relation="grove_bundle_component_rel",
        column1="bundle_tmpl_id",
        column2="component_tmpl_id",
        string="Bundle components",
        help="The plants this bundle is made of. When set, checkout evaluates and "
        "substitutes the bundle from these components' own botanical names — the "
        "bundle's own Botanical Name becomes display-only and the compliance "
        "exemption is no longer needed to ship it.",
    )
    # Consult-built mix (GOL-3007). The contents of the carton are chosen AFTER
    # the sale, by a human: the customer pays a flat deposit, then Wesley and the
    # customer agree the species list, then the balance is charged and it ships.
    # The checkout taxon gate therefore has nothing to evaluate (the box does not
    # exist yet) and correctly fail-safe-blocks the regulated states for these
    # SKUs. The control that makes a real mix safe is a human check at mix-build
    # time, recorded on the order (sale.order.grove_substitution_note). This flag
    # is the master-data switch that arms that backstop: an order carrying a
    # consult-built line cannot settle its balance / ship until the compliance
    # check is recorded (see sale_order._grove_assert_consult_compliance). A flag
    # rather than a hardcoded (134, 135) id list so the next consult SKU — a
    # custom orchard, a restoration mix — inherits the control by being ticked.
    grove_consult_built = fields.Boolean(
        string="Consult-built mix",
        default=False,
        tracking=True,
        help="The species list is chosen with the customer AFTER the sale (deposit "
        "now, balance at ship). An order with this product cannot be invoiced / "
        "shipped until the mix-build compliance check is recorded in 'Compliance "
        "check / substitutions' on the order. See the SOP in Internal Notes.",
    )
    # Farm-pickup-only override, independent of the shipping tier. A Bareroot
    # product (which normally ships) can still be pickup-only for reasons the
    # tier doesn't capture (e.g. a large potted specimen, live-dig stock). The
    # checkout gate rejects any ship order containing such a line, same 400
    # pattern as the potted gate.
    grove_pickup_only = fields.Boolean(
        string="Farm pickup only",
        default=False,
        tracking=True,
        help="This product can only be collected at the farm — the checkout "
        "rejects any shipping order that contains it, regardless of shipping "
        "tier. The customer must choose farm pickup or remove it.",
    )

    # ── Seed pre-orders (GOL-3257, Train #3) ────────────────────────────
    # Per-product season settings for tier="seed" products. Each seed template
    # carries its own ship window, order-by date and season cap; after the
    # order-by date or at the cap the season rolls over to next fall (see
    # models/seed_season.py). No cron: the "current season" is derived from
    # grove_seed_ship_start and moves when Josh edits the dates forward.
    grove_seed_open = fields.Boolean(
        string="Seed pre-orders open",
        default=False,
        help='Master switch. Off = not purchasable; the page says "Not taking reservations right now".',
    )
    grove_seed_ship_start = fields.Date(
        string="Seed ship window start",
        help="First day of this season's ship window.",
    )
    grove_seed_ship_end = fields.Date(
        string="Seed ship window end",
        help="Last day of this season's ship window.",
    )
    grove_seed_order_by = fields.Date(
        string="Seed order-by date",
        help="Last day an order reserves this season. After it, the page rolls over to next fall's harvest.",
    )
    grove_seed_cap_lb = fields.Float(
        string="Seed season cap (lb)",
        default=10.0,
        help="Season cap in pounds. Confirmed pre-orders count against it by "
        "pack weight; once reached the season rolls over to next fall.",
    )
    grove_seed_reserved_lb = fields.Float(
        string="Seed reserved this season (lb)",
        compute="_compute_grove_seed_reserved_lb",
        help="Sum of pack weight × qty over confirmed, not-cancelled seed order "
        "lines whose harvest year equals the current season year.",
    )

    @api.depends("grove_seed_ship_start", "grove_shipping_tier")
    def _compute_grove_seed_reserved_lb(self):
        """Reserved weight against this season's cap.

        Current season year is the year of ``grove_seed_ship_start`` (not
        ``seed_season`` — that would be circular, since it reads this field).
        Count only confirmed, not-cancelled seed lines stamped with that
        harvest year; a cancelled or refunded line drops out, so the weight
        returns to the cap (spec §3). Fail to 0.0 for a template with no season
        start or whose tier is not ``seed``.
        """
        SaleOrderLine = self.env["sale.order.line"]
        for template in self:
            if template.grove_shipping_tier != "seed" or not template.grove_seed_ship_start:
                template.grove_seed_reserved_lb = 0.0
                continue
            season_year = template.grove_seed_ship_start.year
            lines = SaleOrderLine.search(
                [
                    ("product_id.product_tmpl_id", "=", template.id),
                    ("grove_seed_harvest_year", "=", season_year),
                    ("state", "=", "sale"),
                    ("product_uom_qty", ">", 0),
                ]
            )
            template.grove_seed_reserved_lb = sum(
                (line.product_id.grove_seed_pack_lb or 0.0) * line.product_uom_qty for line in lines
            )

    # ── Growing facts (2026-07-13 catalog spec) ─────────────────────────
    # Filterable facts live here (typed); display-only facts stay Char.
    # Narrative content deliberately does NOT live in Odoo (Ghost, keyed
    # by grove_slug — see the nursery product-pages spec).
    grove_botanical_name = fields.Char(string="Botanical Name", tracking=True)
    grove_zone_min = fields.Integer(string="USDA Zone Min", tracking=True)
    grove_zone_max = fields.Integer(string="USDA Zone Max", tracking=True)
    grove_layer = fields.Selection(
        [
            ("canopy", "Canopy"),
            ("understory", "Understory"),
            ("shrub", "Shrub"),
            ("ground", "Ground cover"),
            ("vine", "Vine"),
            # Mushroom spawn is a planner plant (GOL-3548 §A): a spawn product
            # carries a substrate line and lands in a mushroom slot. Existing
            # values are untouched.
            ("fungal", "Fungal"),
        ],
        string="Food Forest Layer",
        tracking=True,
    )
    grove_sun = fields.Selection(
        [("full", "Full sun"), ("partial", "Partial sun"), ("shade", "Shade")],
        string="Sun Requirement",
        tracking=True,
    )
    grove_mature_size = fields.Char(string="Mature Size", tracking=True)
    grove_spacing = fields.Char(string="Plant Spacing", tracking=True)
    grove_soil = fields.Char(string="Soil", tracking=True)

    # ── Listing content gate: new required + optional facts (GOL-2382) ──
    # Required chars joining the 12-fact required set. "Not applicable" is a
    # valid non-blank value for non-fruiting/ornamental plants (chill hours,
    # pollination, years to fruit).
    grove_mature_spread = fields.Char(string="Mature Spread", tracking=True, help='Display-only, e.g. "6–8 ft".')
    grove_chill_hours = fields.Char(
        string="Chill Hours",
        tracking=True,
        help='e.g. "450–550"; enter "Not applicable" for non-fruiting plants.',
    )
    grove_pollination = fields.Char(
        string="Pollination",
        tracking=True,
        help='e.g. "Self-fertile" / "Needs a second variety".',
    )
    grove_years_to_fruit = fields.Char(
        string="Years to Fruit",
        tracking=True,
        help='e.g. "2–4 years"; "Not applicable" for ornamentals.',
    )
    # Optional facts (auto-filled by enrichment in GOL-2383/B); not gated.
    grove_growth_rate = fields.Selection(
        [("slow", "Slow"), ("moderate", "Moderate"), ("fast", "Fast")],
        string="Growth Rate",
        tracking=True,
    )
    grove_bloom_season = fields.Char(string="Bloom Season", tracking=True, help='e.g. "Late spring".')
    grove_harvest_season = fields.Char(string="Harvest Season", tracking=True, help='e.g. "Summer–winter".')
    grove_watering = fields.Selection(
        [("low", "Low"), ("moderate", "Moderate"), ("high", "High")],
        string="Watering",
        tracking=True,
    )
    grove_wildlife = fields.Char(string="Wildlife", tracking=True, help='e.g. "Attracts bees, birds".')

    # ── Planner facts (GOL-3378, order-builder spec 2026-10-14 §A) ───────────
    # The scoreable subset the order-builder planner reads. The display Char
    # facts above (grove_years_to_fruit, grove_pollination, grove_harvest_season,
    # grove_wildlife) stay put as the human-readable values; nothing moves. These
    # eight editable fields hold the typed subset a client-side scorer can use,
    # plus one computed/stored "ready" flag the catalog feed filters on. All eight
    # editable fields get tracking=True like the other facts.
    grove_years_to_fruit_min = fields.Integer(
        string="Years to first crop (min)",
        tracking=True,
        help='Scoreable: the first integer in Years to Fruit (e.g. 4 for "4–6 '
        'years"). 1–30; 0 = unset. Drives timing scoring and the "first crop" '
        "row; the prose stays in Years to Fruit.",
    )
    grove_pollination_min = fields.Integer(
        string="Pollination partners (min)",
        tracking=True,
        help="Scoreable: 1 = self-fertile, 2+ = needs that many partner varieties; "
        "0 = unset. The planner uses it as the per-line quantity floor.",
    )
    grove_harvest_months = fields.Char(
        string="Harvest months",
        tracking=True,
        help='Comma list of month numbers, e.g. "9,10,11". Drives the harvest calendar and deer-season slots.',
    )
    grove_tolerates_wet = fields.Boolean(
        string="Tolerates wet ground",
        tracking=True,
        help="Site filter: suited to a low, wet spot.",
    )
    grove_tolerates_poor_soil = fields.Boolean(
        string="Tolerates poor soil",
        tracking=True,
        help="Site filter: suited to rough, rocky or thin ground.",
    )
    grove_tolerates_shade = fields.Boolean(
        string="Tolerates shade",
        tracking=True,
        compute="_compute_grove_tolerates_shade",
        store=True,
        readonly=False,
        help="Site filter: suited to a woods edge. Defaults from Sun Requirement "
        "(partial / shade) and stays editable — a manual value persists until "
        "Sun Requirement changes.",
    )
    grove_wildlife_value = fields.Selection(
        [("high", "High"), ("medium", "Medium"), ("low", "Low")],
        string="Wildlife value",
        tracking=True,
        help="Scoreable wildlife rating for the deer track; blank = unset. The prose stays in Wildlife.",
    )
    grove_planner_priority = fields.Integer(
        string="Planner priority",
        default=50,
        tracking=True,
        help="Merchandising order inside a planner slot; lower wins.",
    )
    grove_planner_ready = fields.Boolean(
        string="Planner ready",
        compute="_compute_grove_planner_ready",
        store=True,
        compute_sudo=True,
        help="True when the listing is complete and the scoreable planner facts "
        "(years to first crop, pollination partners, harvest months) are set, and "
        "the template is not a bundle / consult-built mix. The order-builder "
        "catalog feed only serves ready plants. A separate flag from the publish "
        "gate on purpose: a plant can be published and not recommendable.",
    )

    # ── Syntropic framing (GOL-3548, planner winter-beta spec 2026-10-21 §A) ──
    # Every planner plant carries a role (what it is there to do), a succession
    # word (how fast/long it lives) and a stratum word (which layer it occupies),
    # projections of the consultant vocabularies the retail planner reads. The
    # stratum is derived from the existing Food Forest Layer (§A.1); the rest are
    # editable facts the backfill seeds (§A.2) and the review sitting confirms.
    grove_planner_role = fields.Selection(
        [("anchor", "Anchor"), ("companion", "Companion")],
        string="Planner role",
        tracking=True,
        help="Anchor = a long-lived tree the system is built around; companion = "
        "feeds the soil, pollinators and the person while anchors grow. Blank = "
        "unset; a plant without a role is not planner-ready.",
    )
    grove_succession = fields.Selection(
        [("fast", "Fast"), ("mid", "Mid"), ("long", "Long-lived")],
        string="Succession",
        tracking=True,
        compute="_compute_grove_succession",
        store=True,
        readonly=False,
        help="How quickly the plant matures and how long it holds its slot. Orders "
        "plants within a stratum and drives the succession badge. Blank = unset; a "
        "plant without a succession word is not planner-ready. When the consultant "
        "facts (Syntropic stratum AND Succession stage) are both set this becomes a "
        "read-only projection of the 4-value stage (GOL-3574 §B); otherwise it is the "
        "editable planner-beta value and a manual value persists.",
    )
    grove_living_mulch = fields.Boolean(
        string="Living mulch",
        tracking=True,
        help="Marks a ground cover as living mulch; it fills the ground slot in the planner.",
    )
    grove_substrate = fields.Char(
        string="Substrate",
        tracking=True,
        help='Shown on spawn picks, e.g. "oak or maple logs from your thinnings". '
        "Required for planner-ready when the layer is Fungal.",
    )
    grove_planner_stratum = fields.Selection(
        [
            ("overstory", "Overstory"),
            ("midstory", "Midstory"),
            ("shrub", "Shrub"),
            ("ground", "Ground"),
        ],
        string="Planner stratum",
        compute="_compute_grove_planner_stratum",
        store=True,
        help="Derived from the Food Forest Layer by the fixed mapping (Josh "
        "2026-11-06, four layers as the planting reads top-down): canopy→"
        "overstory; understory→midstory; shrub→shrub; ground/vine/fungal→ground. "
        "Vines live in the ground stratum for now (the layer still records "
        "'vine', so a vine stratum later is a one-line split). Ginseng slips, "
        "black cohosh, ferns, wildflowers and mushroom spawn are all ground. "
        "Computed and stored, not edited directly.",
    )
    grove_planner_flagged = fields.Boolean(
        string="Needs review (planner)",
        tracking=True,
        help="Set by the nightly planner audit when a fact has three open "
        'contradictions; shown on the result card as "Needs review". Cleared by '
        "staff once the fact is checked.",
    )

    # ── Consultant facts (GOL-3574, consult-dashboard spec 2026-10-22 §B) ─────
    # The consultant depth behind the retail planner. The eight-value stratum and
    # the four-value succession stage are the full farm_syntropic vocabularies;
    # the retail grove_planner_stratum / grove_succession become read-only
    # projections of them once both are set (see the computes below). The rest
    # are typed syntropic-design facts the consult feed serves and the generator
    # (phases 3+) reads. Editable facts are tracked like every other fact.
    grove_syntropic_stratum = fields.Selection(
        [
            ("emergent", "Emergent"),
            ("high_canopy", "High canopy"),
            ("low_canopy", "Low canopy"),
            ("shrub", "Shrub"),
            ("herbaceous", "Herbaceous"),
            ("ground_cover", "Ground cover"),
            ("root_tuber", "Root / tuber"),
            ("fungal", "Fungal"),
        ],
        string="Syntropic stratum",
        tracking=True,
        help="The full eight-value syntropic stratum, matching the farm_syntropic "
        "vocabulary one to one. Required (with the succession stage) for "
        "consult-ready; once both are set the retail Planner stratum becomes a "
        "read-only projection of this.",
    )
    grove_succession_stage = fields.Selection(
        [
            ("placenta", "Placenta"),
            ("accumulation_1", "Accumulation I"),
            ("accumulation_2", "Accumulation II"),
            ("abundance", "Abundance"),
        ],
        string="Succession stage",
        tracking=True,
        help="The four-value syntropic succession stage. Required (with the "
        "syntropic stratum) for consult-ready; once both are set the retail "
        "Succession word becomes a read-only projection of this (placenta→fast, "
        "both accumulation stages→mid, abundance→long).",
    )
    grove_nitrogen_fixer = fields.Boolean(
        string="Nitrogen fixer",
        tracking=True,
        compute="_compute_grove_nitrogen_fixer",
        store=True,
        readonly=False,
        help="Whether the plant fixes nitrogen. Defaults from the Wildlife/Soil "
        "prose (the retail feed's old text match, now a seed) and stays editable "
        "so a consultant can correct it; a manual value persists until the prose "
        "changes. The retail and consult feeds read this field (GOL-3574 §B).",
    )
    grove_mature_height_m = fields.Float(
        string="Mature height (m)",
        tracking=True,
        help="Mature height in metres; drives the schematic and the canopy model.",
    )
    grove_canopy_closure_years = fields.Integer(
        string="Canopy closure (years)",
        tracking=True,
        help="Years to canopy closure at the design spacing.",
    )
    grove_coppice_tolerant = fields.Boolean(
        string="Coppice tolerant",
        tracking=True,
        help="Whether the plant resprouts from the stump; drives chop-and-drop and coppice rotations.",
    )
    grove_pruning_response = fields.Selection(
        [("strong", "Strong"), ("moderate", "Moderate"), ("none", "None")],
        string="Pruning response",
        tracking=True,
        help="How vigorously the plant responds to pruning; drives the chop-and-drop and log-yield rules.",
    )
    grove_root_type = fields.Selection(
        [("tap", "Tap"), ("fibrous", "Fibrous"), ("runner", "Runner")],
        string="Root type",
        tracking=True,
        help="Dominant root habit; drives spacing, competition and the swale/berm placement rules.",
    )
    grove_allelopathy = fields.Selection(
        [("none", "None"), ("minor", "Minor"), ("notable", "Notable")],
        string="Allelopathy",
        tracking=True,
        help="How strongly the plant suppresses neighbours. Juglone (walnut, "
        "pecan) stays 'minor' — never worded as poison.",
    )
    grove_log_suitability = fields.Selection(
        [("oak_maple", "Oak / maple"), ("poplar_soft", "Poplar / softwood"), ("none", "None")],
        string="Log suitability",
        tracking=True,
        help="Whether the wood suits mushroom logs, and which class — for the mushroom layer.",
    )
    grove_consult_ready = fields.Boolean(
        string="Consult ready",
        compute="_compute_grove_consult_ready",
        store=True,
        compute_sudo=True,
        help="True when the plant is planner-ready AND both consultant required "
        "facts (Syntropic stratum, Succession stage) are set. The consult feed and "
        "the nightly consult-ready audit filter on it.",
    )

    # Fixed layer→stratum projection (§A.1). A layer with no mapping (or unset)
    # leaves the stratum blank.
    _GROVE_STRATUM_BY_LAYER = {
        "canopy": "overstory",
        "understory": "midstory",
        "shrub": "shrub",
        "vine": "ground",
        "ground": "ground",
        "fungal": "ground",
    }

    # Consultant eight-value stratum → retail four-value planner stratum
    # (GOL-3574 §B, re-mapped onto the four strata from #393, which follow the
    # Food Forest Layer mapping: low canopy reads as midstory, and everything
    # at or below herbaceous, fungal included, reads as ground).
    _GROVE_STRATUM_BY_SYNTROPIC = {
        "emergent": "overstory",
        "high_canopy": "overstory",
        "low_canopy": "midstory",
        "shrub": "shrub",
        "herbaceous": "ground",
        "ground_cover": "ground",
        "root_tuber": "ground",
        "fungal": "ground",
    }

    # Consultant four-value succession stage → retail three-value word (§B).
    _GROVE_SUCCESSION_BY_STAGE = {
        "placenta": "fast",
        "accumulation_1": "mid",
        "accumulation_2": "mid",
        "abundance": "long",
    }

    def _grove_has_consult_projection(self):
        """True when both consultant required facts are set (GOL-3574 §B).

        When true, the retail stratum and succession words are projections of the
        eight-value stratum and four-value stage and are read-only on the form;
        when false the template keeps the planner-beta editable behaviour, so
        nothing in flight breaks.
        """
        self.ensure_one()
        return bool(self.grove_syntropic_stratum) and bool(self.grove_succession_stage)

    @api.depends("grove_layer", "grove_syntropic_stratum", "grove_succession_stage")
    def _compute_grove_planner_stratum(self):
        for record in self:
            if record._grove_has_consult_projection():
                record.grove_planner_stratum = self._GROVE_STRATUM_BY_SYNTROPIC.get(
                    record.grove_syntropic_stratum, False
                )
            else:
                record.grove_planner_stratum = self._GROVE_STRATUM_BY_LAYER.get(record.grove_layer, False)

    @api.depends("grove_syntropic_stratum", "grove_succession_stage")
    def _compute_grove_succession(self):
        # Editable computed projection (store + readonly=False): when both
        # consultant facts are set the word is projected from the four-value stage
        # and the form makes it read-only; otherwise it keeps the planner-beta
        # editable value — the else branch reassigns the current value so a manual
        # edit persists and the compute never wipes it.
        for record in self:
            if record._grove_has_consult_projection():
                record.grove_succession = self._GROVE_SUCCESSION_BY_STAGE.get(record.grove_succession_stage, False)
            else:
                record.grove_succession = record.grove_succession

    @api.depends("grove_wildlife", "grove_soil")
    def _compute_grove_nitrogen_fixer(self):
        # Editable computed default: seeds from the Wildlife/Soil prose (the retail
        # feed's old text match) and recomputes when the prose changes, but a
        # manual value persists in between — same idiom as grove_tolerates_shade.
        for record in self:
            text = f"{record.grove_wildlife or ''} {record.grove_soil or ''}".lower()
            record.grove_nitrogen_fixer = "nitrogen" in text

    @api.depends("grove_planner_ready", "grove_syntropic_stratum", "grove_succession_stage")
    def _compute_grove_consult_ready(self):
        for record in self:
            record.grove_consult_ready = bool(
                record.grove_planner_ready and record.grove_syntropic_stratum and record.grove_succession_stage
            )

    @api.depends("grove_sun")
    def _compute_grove_tolerates_shade(self):
        # Editable computed default (store + readonly=False): seeds from the sun
        # requirement and recomputes when it changes, but a manual edit persists
        # in between — the standard Odoo "default from X, still editable" idiom.
        for record in self:
            record.grove_tolerates_shade = record.grove_sun in ("partial", "shade")

    @api.depends(
        "grove_listing_complete",
        "grove_years_to_fruit_min",
        "grove_pollination_min",
        "grove_harvest_months",
        "grove_tolerates_wet",
        "grove_consult_built",
        # Syntropic framing now also gates readiness (GOL-3548 §A): role and
        # succession are always required; substrate is required when fungal.
        "grove_planner_role",
        "grove_succession",
        "grove_substrate",
        "grove_layer",
    )
    def _compute_grove_planner_ready(self):
        # Recomputes on grove_listing_complete (itself stored/computed) plus the
        # planner fields, so it re-runs on the same triggers as the listing flag
        # without duplicating its long depends list. BoM membership is not an
        # @api.depends trigger (mrp.bom is a separate model and prod carries none),
        # so it is evaluated by lookup in the helper each recompute.
        for record in self:
            record.grove_planner_ready = record._grove_planner_ready_value()

    # The scoreable planner fields whose unset state gates readiness and that the
    # audit's "not planner-ready" section names. grove_tolerates_wet is the fourth
    # planner field in the spec table, but a stored Boolean has no unset sentinel
    # (False is a valid answer), so it is trivially set and never blocks — these
    # three typed-unset fields are the effective gate.
    _GROVE_PLANNER_CORE_FIELDS = (
        "grove_years_to_fruit_min",
        "grove_pollination_min",
        "grove_harvest_months",
        # Role and succession are always required for a recommendable plant
        # (GOL-3548 §A). Both are Selections, so the char "non-blank" branch
        # below treats an unset (falsy) value as missing.
        "grove_planner_role",
        "grove_succession",
    )

    def _grove_planner_core_missing(self):
        """Labels of the scoreable planner fields still unset (ordered).

        Appends ``grove_substrate`` only for a Fungal (spawn) plant — a spawn
        product is not recommendable without the substrate line it is grown on
        (§A), but the field is irrelevant for every other layer.
        """
        self.ensure_one()
        missing = []
        for name in self._GROVE_PLANNER_CORE_FIELDS:
            value = self[name]
            if self._fields[name].type == "integer":
                is_set = bool(value) and value > 0
            else:
                is_set = bool(str(value or "").strip())
            if not is_set:
                missing.append(self._fields[name].string)
        if self.grove_layer == "fungal" and not (self.grove_substrate or "").strip():
            missing.append(self._fields["grove_substrate"].string)
        return missing

    def _grove_has_bom(self):
        """True when this template (or any variant) carries a bill of materials.

        A bundle/kit is defined by its BoM, so it is never planner-ready as a
        species (§A): the planner recommends the components, then offers the
        bundle when the set matches. Looked up rather than stored — prod carries
        zero mrp.bom today and BoM membership is static, so there is no fact-write
        to hang an @api.depends on.
        """
        self.ensure_one()
        if "mrp.bom" not in self.env.registry:
            return False
        return bool(
            self.env["mrp.bom"]
            .sudo()
            .search_count(
                [
                    "|",
                    ("product_tmpl_id", "=", self.id),
                    ("product_id", "in", self.product_variant_ids.ids),
                ]
            )
        )

    def _grove_planner_ready_value(self):
        """True when this template is recommendable by the order-builder planner.

        Needs the listing complete, the scoreable planner facts set, and the
        template not a bundle (BoM) or consult-built mix.
        """
        self.ensure_one()
        if not self.grove_listing_complete:
            return False
        if self.grove_consult_built or self._grove_has_bom():
            return False
        return not self._grove_planner_core_missing()

    # eCommerce marketing description + care guide are content fields too. The
    # storefront description becomes description_ecommerce (the PDP renders it as
    # description_html); description_sale reverts to its Odoo quotation/invoice
    # role and is no longer the storefront copy. website_description carries the
    # care guide, gated on the storefront by grove_guide_ready as before.
    #
    # NOTE: no tracking=True on these two (GOL-2677). Odoo 19's
    # mail.tracking.value._create_tracking_values raises NotImplementedError for
    # html column types, so tracking here makes *every* write to them explode at
    # flush on a mail-thread record — breaking the content drafter and manual
    # admin edits alike. Provenance is not lost: the drafter/enrich paths post a
    # chatter note recording their sources when they apply content.
    description_ecommerce = fields.Html()
    website_description = fields.Html()

    # ── Provenance and workflow (GOL-2382) ──────────────────────────────
    grove_facts_provenance = fields.Json(
        string="Facts Provenance",
        help="Per-field {source, ref, at} record of each auto-fill/draft write, e.g. "
        '{"grove_soil": {"source": "perenual", "ref": "1234", "at": "2026-09-21T..."}}. '
        "Writing this (an enrichment/agent write) clears the Facts Reviewed sign-off.",
    )
    grove_usda_symbol = fields.Char(string="USDA PLANTS Symbol", help='Resolved PLANTS symbol, e.g. "DIVI5"; editable.')
    grove_perenual_id = fields.Integer(string="Perenual Species Id", help="Resolved Perenual species id; editable.")
    grove_facts_reviewed = fields.Boolean(
        string="Facts reviewed for storefront",
        default=False,
        tracking=True,
        help="Tick once the growing facts have been reviewed for the storefront. "
        "Cleared automatically by any enrichment or agent write to a fact.",
    )
    grove_gate_exempt = fields.Boolean(
        string="Exempt from listing-content gate",
        default=False,
        tracking=True,
        help="Bundles, gift cards and supplies are not plant listings — tick to "
        "let them publish without the growing-facts / description / guide gate.",
    )
    grove_draft_state = fields.Selection(
        [("none", "None"), ("requested", "Draft requested"), ("drafted", "Draft ready")],
        string="Content Draft State",
        default="none",
        help="Tracks the Paperclip content-drafter workflow (GOL-2384/C).",
    )
    grove_consult_step_ok = fields.Boolean(
        string="Consult service step",
        default=False,
        help="Tick to offer this service as a consult pipeline step in the "
        "dashboard step picker (GOL-4093, spec C.6). Set on the seeded consult "
        "menu products; add it to any new service Josh wants to appear there.",
    )

    # Printify print-on-demand merch (spec 2026-10-13-printify-merch-design.md).
    # ``printify`` products skip every plant rule at checkout and are fulfilled by
    # Printify; ``in_house`` (default) is every existing product, unchanged.
    grove_fulfillment_route = fields.Selection(
        [("in_house", "In-house"), ("printify", "Printify")],
        string="Fulfillment route",
        default="in_house",
        required=True,
        tracking=True,
        help="Printify products are printed and shipped by Printify and skip plant shipping rules.",
    )
    printify_product_id = fields.Char(string="Printify product ID", index=True, copy=False, readonly=True)
    printify_lead_time = fields.Char(
        string="Printify production time",
        default="3 to 7 business days",
        help="Shown on the product page and confirmation: 'Printed to order, ships in ...'.",
    )

    # ── Enrichment / draft status UX (GOL-2541) ─────────────────────────
    # Josh could not tell from the form whether Fetch-facts / Request-draft were
    # running, how long they would take, or whether they succeeded. These fields
    # surface that on the form (panels + banners), computed live from the latest
    # grove.enrich.job, provenance, the drain cron's nextcall and the budget
    # counter — none of it stored, so a form re-open always shows the truth.
    grove_enrich_job_ids = fields.One2many("grove.enrich.job", "product_tmpl_id", string="Enrichment Jobs")
    # USDA runs synchronously in the button, so its outcome is fully known then
    # and persisted here (a candidates/no-match result leaves no job or
    # provenance to reconstruct from later).
    grove_usda_fetch_note = fields.Char(
        string="USDA fetch result",
        readonly=True,
        help="Outcome of the last USDA fetch (filled N / matched / no match + candidates).",
    )
    # Zone/spacing hint lines each provider posts — persisted so they show inline
    # on the form, not only in chatter. Shape: {"usda": [...], "perenual": [...]}.
    grove_enrich_hints = fields.Json(string="Enrichment hints", readonly=True)
    grove_draft_requested_at = fields.Datetime(string="Draft requested at", readonly=True)
    grove_drafted_at = fields.Datetime(string="Drafted at", readonly=True)
    grove_drafted_by = fields.Many2one("res.users", string="Drafted by", readonly=True)

    grove_enrich_status_usda = fields.Char(string="USDA enrichment", compute="_compute_grove_enrich_status")
    grove_enrich_status_perenual = fields.Char(string="Perenual enrichment", compute="_compute_grove_enrich_status")
    grove_enrich_usda_fields = fields.Char(string="USDA filled fields", compute="_compute_grove_enrich_status")
    grove_enrich_perenual_fields = fields.Char(string="Perenual filled fields", compute="_compute_grove_enrich_status")
    grove_enrich_hints_display = fields.Char(string="Enrichment notes", compute="_compute_grove_enrich_status")
    grove_enrich_failed = fields.Boolean(compute="_compute_grove_enrich_status")
    grove_enrich_failed_note = fields.Char(compute="_compute_grove_enrich_status")
    grove_draft_status = fields.Char(string="Draft status", compute="_compute_grove_draft_status")
    grove_draft_stale = fields.Boolean(string="Draft stalled", compute="_compute_grove_draft_status")
    grove_listing_complete = fields.Boolean(
        string="Listing complete",
        compute="_compute_grove_listing_complete",
        store=True,
        compute_sudo=True,
        help="True when every required fact, the storefront description, the "
        "approved care guide and the Facts Reviewed sign-off are present.",
    )
    grove_listing_missing = fields.Char(
        string="Missing for storefront",
        compute="_compute_grove_listing_missing",
        compute_sudo=True,
        help="Human-readable list of the items still needed before this plant can "
        "be published; empty when the listing is complete.",
    )

    # Both halves derive from _grove_missing_items(), but they are computed by
    # separate methods so Odoo does not warn about the store/compute_sudo mismatch
    # between the stored `complete` flag (used in domain searches) and the
    # display-only `missing` string (GOL-2481). compute_sudo is pinned identically.
    @api.depends(*_GROVE_LISTING_DEPENDS)
    def _compute_grove_listing_complete(self):
        for record in self:
            record.grove_listing_complete = not (record._grove_missing_items() or record._grove_format_warnings())

    @api.depends(*_GROVE_LISTING_DEPENDS)
    def _compute_grove_listing_missing(self):
        for record in self:
            record.grove_listing_missing = ", ".join(record._grove_missing_items() + record._grove_format_warnings())

    def _grove_missing_items(self):
        """Ordered list of human labels for every unmet completeness requirement.

        Empty means the listing is complete. Order follows the spec so the banner
        reads facts first, then description, care guide, facts reviewed.
        """
        self.ensure_one()
        missing = []
        for name, kind in _GROVE_REQUIRED_FACTS:
            value = self[name]
            if kind == "int":
                is_set = bool(value) and value > 0
            else:
                is_set = bool(str(value or "").strip())
            if not is_set:
                missing.append(self._fields[name].string)
        if _html_is_blank(self.description_ecommerce):
            missing.append(_GROVE_LABEL_DESCRIPTION)
        if _html_is_blank(self.website_description) or not self.grove_guide_ready:
            missing.append(_GROVE_LABEL_GUIDE)
        if not self.grove_facts_reviewed:
            missing.append(_GROVE_LABEL_REVIEWED)
        return missing

    def _grove_format_warnings(self):
        """Ordered labels for spec values that render badly on the PDP (GOL-2906).

        Warnings, not hard-missing items: deliberately kept out of
        _grove_missing_items() so the publish gate never blocks and a live listing
        never goes dark, but folded into grove_listing_missing and (via
        grove_listing_complete) the nightly audit so a human is chased to fix
        them. Order: unitless dimensions, generic wildlife, then double spaces.
        """
        self.ensure_one()
        warnings = []
        for name in _GROVE_DIMENSION_FIELDS:
            if _dimension_missing_unit(self[name]):
                warnings.append(_("%s (needs a unit)") % self._fields[name].string)
        if _wildlife_is_junk(self.grove_wildlife):
            warnings.append(_("%s (too generic)") % self._fields["grove_wildlife"].string)
        for name in _GROVE_SPEC_TEXT_FIELDS:
            if "  " in (self[name] or ""):
                warnings.append(_("%s (double space)") % self._fields[name].string)
        return warnings

    # ── Enrichment / draft status panels (GOL-2541) ──────────────────────
    def _grove_latest_job(self, provider):
        """Most-recent grove.enrich.job for this product+provider (or empty)."""
        self.ensure_one()
        jobs = self.grove_enrich_job_ids.filtered(lambda j: j.provider == provider)
        # _order on the job model is create_date asc, id asc — take the last.
        return jobs.sorted(key=lambda j: (j.create_date or fields.Datetime.now(), j.id))[-1:]

    def _grove_provenance_fields(self, source):
        """Sorted field names whose provenance was written by ``source``."""
        prov = self.grove_facts_provenance or {}
        return sorted(name for name, meta in prov.items() if isinstance(meta, dict) and meta.get("source") == source)

    def _grove_provenance_latest_at(self, source):
        """ISO timestamp of the most recent write by ``source`` (or None)."""
        prov = self.grove_facts_provenance or {}
        stamps = [
            meta.get("at")
            for meta in prov.values()
            if isinstance(meta, dict) and meta.get("source") == source and meta.get("at")
        ]
        return max(stamps) if stamps else None

    def _grove_enrich_cron_eta(self):
        """(nextcall HH:MM in user tz, minutes-from-now) for the drain cron."""
        cron = self.env.ref("grove_headless.process_enrich_jobs", raise_if_not_found=False)
        if not cron or not cron.nextcall:
            return None, None
        delta = (cron.nextcall - fields.Datetime.now()).total_seconds()
        minutes = max(0, int(round(delta / 60)))
        local = fields.Datetime.context_timestamp(self, cron.nextcall)
        return local.strftime("%H:%M"), minutes

    def _grove_next_utc_midnight_local(self):
        """The next UTC-midnight (budget rollover), formatted in the user tz."""
        now = fields.Datetime.now()
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return fields.Datetime.context_timestamp(self, midnight).strftime("%Y-%m-%d %H:%M")

    @api.depends(
        "grove_facts_provenance",
        "grove_usda_symbol",
        "grove_usda_fetch_note",
        "grove_enrich_hints",
        "grove_enrich_job_ids",
        "grove_enrich_job_ids.state",
        "grove_enrich_job_ids.note",
    )
    def _compute_grove_enrich_status(self):
        Job = self.env["grove.enrich.job"].sudo()
        perenual_configured = Job._provider_configured()
        for record in self:
            # ── USDA (synchronous; persisted note is authoritative) ──
            usda_fields = record._grove_provenance_fields("usda")
            record.grove_enrich_usda_fields = ", ".join(usda_fields)
            if record.grove_usda_fetch_note:
                record.grove_enrich_status_usda = record.grove_usda_fetch_note
            elif usda_fields:
                at = record._grove_provenance_latest_at("usda")
                sym = f" (symbol {record.grove_usda_symbol})" if record.grove_usda_symbol else ""
                record.grove_enrich_status_usda = (
                    f"Filled {len(usda_fields)} field(s) at {record._grove_fmt_dt(at)}{sym}."
                )
            else:
                record.grove_enrich_status_usda = "Not run — press Fetch facts."

            # ── Perenual (async queue) ──
            perenual_fields = record._grove_provenance_fields("perenual")
            record.grove_enrich_perenual_fields = ", ".join(perenual_fields)
            job = record._grove_latest_job("perenual")
            record.grove_enrich_failed = bool(job) and job.state == "failed"
            record.grove_enrich_failed_note = job.note if record.grove_enrich_failed else False
            record.grove_enrich_status_perenual = record._grove_perenual_status_text(
                job, perenual_fields, perenual_configured, Job
            )

            # ── Hints (zone/spacing), persisted per provider ──
            hints = record.grove_enrich_hints or {}
            lines = []
            for provider in ("usda", "perenual"):
                for hint in hints.get(provider, []) or []:
                    lines.append(f"{provider.upper()}: {hint}")
            record.grove_enrich_hints_display = " · ".join(lines)

    def _grove_perenual_status_text(self, job, perenual_fields, configured, Job):
        """Human status line for the Perenual half, from its latest job."""
        self.ensure_one()
        if not job:
            return "Not run — press Fetch facts to queue Perenual enrichment."
        if job.state == "done":
            at = self._grove_provenance_latest_at("perenual")
            when = f" at {self._grove_fmt_dt(at)}" if at else ""
            return f"Done — filled {len(perenual_fields)} field(s){when}."
        if job.state == "running":
            return "Running now…"
        if job.state == "failed":
            return f"Failed: {job.note or 'see chatter'}"
        # queued
        if not configured:
            return "Waiting for API key — Perenual is unkeyed, so the queue is paused."
        key = Job._counter_key_today()
        if Job._counter(key) >= Job._budget():
            return f"Budget exhausted — resumes at {self._grove_next_utc_midnight_local()} (00:00 UTC)."
        pos, total = job._grove_queue_position()
        nextcall, minutes = self._grove_enrich_cron_eta()
        base = f"Queued — position {pos} of {total}"
        if nextcall is not None:
            base += f", next run at {nextcall} (~{minutes} min)"
        return base + "."

    @api.depends("grove_draft_state", "grove_draft_requested_at", "grove_drafted_at", "grove_drafted_by")
    def _compute_grove_draft_status(self):
        routine_note = self._grove_drafter_routine_note()  # env-wide, computed once
        now = fields.Datetime.now()
        for record in self:
            stale = False
            if record.grove_draft_state == "requested":
                when = record.grove_draft_requested_at
                text = (
                    f"Requested at {record._grove_fmt_dt(when)} — the drafter polls every 15 min; "
                    "expect a draft within ~20 min."
                    if when
                    else "Requested — the drafter polls every 15 min; expect a draft within ~20 min."
                )
                if routine_note:
                    text = f"{text} {routine_note}"
                # A requested draft with no timestamp predates this field; treat
                # as stalled so the "sits forever" case is never invisible.
                stale = (not when) or (now - when) > timedelta(minutes=DRAFT_STALE_MINUTES)
            elif record.grove_draft_state == "drafted":
                who = record.grove_drafted_by.name or "the content-drafter"
                when = record.grove_drafted_at
                text = f"Drafted at {record._grove_fmt_dt(when)} by {who}." if when else f"Drafted by {who}."
            else:
                text = "No draft requested."
            record.grove_draft_status = text
            record.grove_draft_stale = stale

    def _grove_drafter_routine_note(self):
        """Warning string when the content-drafter routine is not live, else ''.

        Reads the drafter user's login_date. An unset param or missing user is
        surfaced explicitly — that is the whole point (a request must never sit
        with no indication that nothing will pick it up)."""
        icp = self.env["ir.config_parameter"].sudo()
        login = (icp.get_param(CONTENT_DRAFTER_LOGIN_PARAM) or "").strip()
        if not login:
            return (
                "Routine not configured — no content-drafter login is set "
                f"(System Parameter {CONTENT_DRAFTER_LOGIN_PARAM}), so requests will not be picked up."
            )
        user = self.env["res.users"].sudo().search([("login", "=", login)], limit=1)
        if not user:
            return (
                f"Routine not configured — no content-drafter user '{login}' exists, so requests will not be picked up."
            )
        if not user.login_date or (fields.Datetime.now() - user.login_date) > timedelta(hours=DRAFTER_ACTIVE_HOURS):
            return "Routine not active — the content-drafter has not signed in for over 24 h."
        return ""

    @staticmethod
    def _grove_fmt_dt(value):
        """Format an ISO string or datetime as 'YYYY-MM-DD HH:MM' (or '?')."""
        if not value:
            return "?"
        if isinstance(value, str):
            try:
                value = fields.Datetime.from_string(value)
            except (ValueError, TypeError):
                return value
        return fields.Datetime.to_string(value)[:16] if value else "?"

    # ── Fetch facts: USDA sync + enqueue Perenual (GOL-2391/B) ───────────
    def action_fetch_facts(self):
        """Form button: fill empty growing facts from USDA now, queue Perenual.

        USDA (free, no key) runs synchronously and fills every empty field it can
        (Josh ruling 2026-09-23, GOL-2542) — including the ones Perenual is
        preferred for (sun/soil/watering/harvest/wildlife, provenance ``usda``),
        the zones derived from minimum temperature (``usda_temp``) and the spacing
        derived from planting density (``usda_density``). Perenual, drained later
        by the budgeted cron, overwrites the fields it owns when it answers; if it
        fails or has no match the USDA values stand.
        """
        messages = []
        for record in self:
            messages.append(record._grove_fetch_facts_sync())
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Fetch facts"),
                # Summarise the real result on click (GOL-2541): how many USDA
                # fields filled and where Perenual sits in the queue, instead of
                # a silent reload that hid whether anything happened.
                "message": " ".join(messages) if len(self) > 1 else (messages[0] if messages else ""),
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.act_window_close"},
            },
        }

    def _grove_fetch_facts_sync(self):
        """Run USDA now, persist its outcome, queue Perenual. Return a summary line."""
        self.ensure_one()
        provider = USDAProvider()
        facts = provider.lookup(self.grove_botanical_name, cached_id=self.grove_usda_symbol or None)
        if facts.resolved_id and not self.grove_usda_symbol:
            self.grove_usda_symbol = facts.resolved_id
        applied = self._grove_apply_facts(facts, "usda")
        # Persist the USDA outcome: a no-match/candidates result leaves no job or
        # provenance to reconstruct the status from later (GOL-2541).
        if applied:
            sym = f" (symbol {self.grove_usda_symbol})" if self.grove_usda_symbol else ""
            usda_note = f"Filled {len(applied)} field(s) at {self._grove_fmt_dt(fields.Datetime.now())}{sym}."
        elif self.grove_usda_symbol:
            usda_note = f"Matched (symbol {self.grove_usda_symbol}) — no empty fields to fill."
        elif facts.candidates:
            usda_note = "No exact USDA match — candidates: " + ", ".join(facts.candidates)
        else:
            usda_note = "No USDA match."
        self.grove_usda_fetch_note = usda_note

        job = self._grove_enqueue_perenual()
        return f"USDA: {usda_note} {self._grove_perenual_enqueue_summary(job)}"

    def _grove_perenual_enqueue_summary(self, job):
        """One-line 'where does Perenual stand now' summary for the click toast."""
        self.ensure_one()
        if not self.env["grove.enrich.job"].sudo()._provider_configured():
            return "Perenual queued (waiting for API key)."
        pos, total = job._grove_queue_position()
        nextcall, _minutes = self._grove_enrich_cron_eta()
        if pos and nextcall is not None:
            return f"Perenual queued (#{pos} of {total} in line, next run {nextcall})."
        if pos:
            return f"Perenual queued (#{pos} of {total} in line)."
        return "Perenual queued."

    def _grove_enqueue_perenual(self):
        """Queue one Perenual enrich job for this product, reusing any pending one.

        Returns the queued/running job (existing or freshly created) so callers
        can report its queue position on click (GOL-2541)."""
        self.ensure_one()
        Job = self.env["grove.enrich.job"].sudo()
        existing = Job.search(
            [
                ("product_tmpl_id", "=", self.id),
                ("provider", "=", "perenual"),
                ("state", "in", ("queued", "running")),
            ],
            limit=1,
        )
        if existing:
            return existing
        return Job.create({"product_tmpl_id": self.id, "provider": "perenual"})

    def _grove_field_empty(self, name):
        """True when a growing-fact field holds no usable value.

        Integers (zones) count as empty at 0/False; chars and selections count
        as empty when blank after strip.
        """
        value = self[name]
        if self._fields[name].type == "integer":
            return not value
        return not str(value or "").strip()

    def _grove_should_autofill(self, name, incoming_source, provenance):
        """Whether an auto-fill/enrichment write should land on ``name``.

        Josh ruling 2026-09-23 (GOL-2542): fill every field a source can, but
        never clobber a human. An empty field is always filled. A field already
        holding a machine value (provenance source in MACHINE_SOURCES) is upgraded
        only by a strictly-preferred source — so USDA fills the Perenual-preferred
        fields as a fallback, Perenual later overwrites those specific usda/agent
        values, and a re-run of the same source is a no-op. A value with no machine
        provenance (human form edit, data import, seed) is protected.
        """
        self.ensure_one()
        if self._grove_field_empty(name):
            return True
        existing_source = (provenance.get(name) or {}).get("source")
        if existing_source not in plant_mapping.MACHINE_SOURCES:
            return False  # human / manual / imported value — never auto-overwrite
        return plant_mapping.source_outranks(name, incoming_source, existing_source)

    def _grove_apply_facts(self, facts, provider_name):
        """Apply a provider's PlantFacts to this template (GOL-2542 auto-fill).

        A field is written when it is empty, or when the value's source strictly
        outranks the machine source that filled it before (see
        _grove_should_autofill); human/unstamped values are never touched. Every
        write is recorded in grove_facts_provenance and echoed to chatter one line
        per field; hints/candidates are chatter-only. Writing provenance alongside
        a content field clears the human "Facts reviewed" sign-off (see write()).
        Returns the sorted list of field names actually written (empty list when
        none) — a truthy/falsy list, so existing boolean callers still work, and
        the enrich-job note can report what was really filled rather than the
        provider's raw proposals. ``provider_name`` labels the chatter block; the
        per-field provenance uses each value's own source.
        """
        self.ensure_one()
        writes = {}
        lines = []
        provenance = dict(self.grove_facts_provenance or {})
        now_iso = fields.Datetime.now().isoformat()
        for name, fv in facts.fields.items():
            if name not in self._fields:
                continue  # provider proposed a field this model does not have
            if not self._grove_should_autofill(name, fv.source, provenance):
                continue
            writes[name] = fv.value
            provenance[name] = {"source": fv.source, "ref": fv.ref, "at": now_iso}
            lines.append(f"{escape(self._fields[name].string)}: {escape(str(fv.value))} (source: {escape(fv.source)})")

        # Hints/candidates are never written to a growing-fact field, but the
        # hint lines (zone/spacing) are persisted per provider so the form can
        # show them inline, not only in chatter (GOL-2541).
        if facts.hints:
            stored = dict(self.grove_enrich_hints or {})
            stored[provider_name] = list(facts.hints)
            self.grove_enrich_hints = stored
        if facts.hints:
            self.message_post(
                body=Markup("<b>{}</b> notes:<br/>{}").format(
                    provider_name.upper(),
                    Markup("<br/>").join(escape(h) for h in facts.hints),
                )
            )
        if facts.candidates:
            self.message_post(
                body=Markup("<b>{}</b> found no exact match. Candidates:<br/>{}").format(
                    provider_name.upper(),
                    Markup("<br/>").join(escape(c) for c in facts.candidates),
                )
            )
        if not writes:
            return []

        applied = sorted(writes)  # content field names only (provenance not yet added)
        writes["grove_facts_provenance"] = provenance
        self.write(writes)
        self.message_post(
            body=Markup("Auto-filled {} field(s) from <b>{}</b>:<br/>{}").format(
                len(lines), provider_name.upper(), Markup("<br/>").join(Markup(line) for line in lines)
            )
        )
        return applied

    # ── Request content draft (GOL-2384/C) ──────────────────────────────
    def action_request_draft(self):
        """Form button: hand this listing to the Paperclip content-drafter.

        Flips ``grove_draft_state`` to ``requested`` and posts a chatter note.
        The AgenticOS routine ``grove-content-drafter`` polls Odoo over XML-RPC
        for ``[('grove_draft_state','=','requested')]`` and writes the storefront
        description + care guide from the recorded facts, one product per run.

        Guard: a botanical name AND at least one fact fetched into provenance are
        required, so the agent never drafts from nothing — run **Fetch facts**
        first. A gate-exempt product (bundle/gift card/supply) is not a plant
        listing and cannot request a draft.
        """
        for record in self:
            record._grove_request_draft_one()
        # Surface the drafter-routine health on click: if no drafter user is
        # configured/active, the request would otherwise sit forever with no
        # indication (GOL-2541) — warn instead of a plain success toast.
        routine_note = self._grove_drafter_routine_note()
        base = _(
            "Draft requested. The content-drafter routine will pick this up on its next "
            "run (every 15 min) and write the storefront description and care guide from the "
            "recorded facts."
        )
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Request content draft"),
                "message": f"{base} {routine_note}" if routine_note else base,
                "type": "warning" if routine_note else "success",
                "sticky": bool(routine_note),
                "next": {"type": "ir.actions.act_window_close"},
            },
        }

    def _grove_request_draft_one(self):
        self.ensure_one()
        if self.grove_gate_exempt:
            raise UserError(
                _("This product is exempt from the listing-content gate, so it does not take a content draft.")
            )
        if not (self.grove_botanical_name or "").strip():
            raise UserError(_("Set the Botanical Name before requesting a content draft."))
        if not self.grove_facts_provenance:
            raise UserError(
                _(
                    "Run Fetch facts first: the drafter needs at least one fetched fact "
                    "(with its source) recorded in provenance so it never drafts from nothing."
                )
            )
        self.grove_draft_state = "requested"
        # Stamp the request time so the form can show "Requested at <t>" and flag
        # a stalled draft; clear any prior drafted-by attribution (GOL-2541).
        self.grove_draft_requested_at = fields.Datetime.now()
        self.grove_drafted_at = False
        self.grove_drafted_by = False
        self.message_post(
            body=Markup("<b>Content draft requested.</b> Queued for the grove-content-drafter routine (GOL-2384/C).")
        )

    def action_retry_enrich(self):
        """Form button (failed banner): re-enqueue Perenual enrichment (GOL-2541)."""
        queued = []
        for record in self:
            job = record._grove_latest_job("perenual")
            if job and job.state == "failed":
                new_job = record._grove_enqueue_perenual()
                queued.append(record)
                record.message_post(body=Markup("<b>Perenual enrichment re-queued</b> after a failure (GOL-2541)."))
                new_job  # noqa: F841 — created for its side effect (queued row)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Retry enrichment"),
                "message": _("Perenual enrichment re-queued — it runs on the next budgeted drain.")
                if queued
                else _("No failed enrichment to retry."),
                "type": "success" if queued else "warning",
                "sticky": False,
                "next": {"type": "ir.actions.act_window_close"},
            },
        }

    # ── Publish gate (GOL-2382) ─────────────────────────────────────────
    def _grove_is_gated(self):
        """True when this template must pass the listing-content gate to publish.

        Gated == a consumable plant: type 'consu', not exempt, and categorised
        under the Plants root from data/grove_product_categories.xml. Services,
        supplies, bundles (exempt) and anything outside the Plants tree publish
        freely.
        """
        self.ensure_one()
        if self.grove_gate_exempt or self.type != "consu":
            return False
        plants_root = self.env.ref("grove_headless.categ_plants", raise_if_not_found=False)
        categ = self.categ_id
        if not plants_root or not categ:
            return False
        # parent_path is the materialised root→node id path (e.g. "1/7/"); a
        # descendant's path is prefixed by its ancestor's, and the root's own
        # path is a prefix of itself, so this covers "under Plants, inclusive".
        return bool(
            categ.parent_path and plants_root.parent_path and categ.parent_path.startswith(plants_root.parent_path)
        )

    def _grove_check_publish_gate(self):
        """Raise UserError if a gated template is being published while incomplete.

        Called only for records that just transitioned website_published False →
        True, so an already-published incomplete product keeps selling and can be
        edited field by field (the nightly audit, GOL-2385/D, chases it instead).
        """
        self.ensure_one()
        if not self.website_published or not self._grove_is_gated():
            return
        missing = self._grove_missing_items()
        if missing:
            raise UserError(
                _(
                    "Cannot publish %(name)s: missing %(items)s",
                    name=self.display_name,
                    items=", ".join(missing),
                )
            )

    # ── Nightly listing-content audit (GOL-2385/D, spec 2026-09-21) ──────
    @api.model
    def cron_audit_listing_content(self):
        """Daily 06:00 America/New_York: chase published-but-incomplete plants.

        Selects every gated (plant) template that is published yet still missing
        a required fact, description, care guide or sign-off, posts one Discord
        summary to the ops webhook and schedules one open "To Do" activity (due
        today) per product on its responsible user — skipping any product that
        already carries an open audit activity so nightly runs never pile up.

        This never unpublishes anything: an already-selling incomplete plant
        keeps selling (the publish gate only blocks the False→True transition);
        the audit is the follow-up that gets a human to finish the listing.
        """
        incomplete = self._grove_audit_incomplete_listings()
        not_planner_ready = self._grove_audit_not_planner_ready()
        not_consult_ready = self._grove_audit_not_consult_ready()
        if not incomplete and not not_planner_ready and not not_consult_ready:
            _logger.info(
                "listing-content audit: every published plant listing is complete, planner-ready and consult-ready"
            )
            return
        scheduled = 0
        if incomplete:
            self._grove_audit_post_discord(incomplete)
            scheduled = self._grove_audit_schedule_activities(incomplete)
        if not_planner_ready:
            # Second section (GOL-3378): same ops channel, same format. Discord
            # only — the listing audit above already schedules a To-Do per
            # product, and a plant that is published but not yet recommendable
            # is a softer nudge than a dark listing.
            self._grove_audit_post_discord(not_planner_ready, planner=True)
        if not_consult_ready:
            # Third section (GOL-3574 §B): a recommendable plant that still lacks
            # its consultant depth (syntropic stratum / succession stage). Discord
            # only, same as the planner section — the consultant fills these in
            # the dashboard, no storefront listing is dark.
            self._grove_audit_post_discord(not_consult_ready, consult=True)
        _logger.info(
            "listing-content audit: %d incomplete published listing(s), %d new activity(ies) scheduled; "
            "%d published plant(s) not planner-ready; %d not consult-ready",
            len(incomplete),
            scheduled,
            len(not_planner_ready),
            len(not_consult_ready),
        )

    @api.model
    def _grove_audit_incomplete_listings(self):
        """Published, gated, incomplete plant templates, ordered by name.

        grove_listing_complete is stored, so the completeness half is a plain
        domain; gating (under the Plants category, consu, not exempt) needs the
        parent_path prefix check, so it is filtered in Python — the published +
        incomplete pre-filter keeps that set tiny.
        """
        candidates = self.sudo().search(
            [("website_published", "=", True), ("grove_listing_complete", "=", False)],
            order="name",
        )
        return candidates.filtered(lambda t: t._grove_is_gated())

    @api.model
    def _grove_audit_not_planner_ready(self):
        """Published, gated plant templates that are not planner-ready (GOL-3378).

        The second audit section: plants a customer can buy, whose listing is
        otherwise complete, but the order-builder planner will not recommend
        because a scoreable planner fact is missing. Three exclusions:
        - listing-incomplete plants are already chased by section 1 (and scheduled
          a To-Do there); reporting them here too would double-chase, so the
          domain requires grove_listing_complete. That also keeps the reported
          "missing field names" purely the planner facts, not listing items.
        - bundles and consult-built mixes are *never* planner-ready as a species
          by design (the planner offers them via their components), so chasing one
          to become ready would be wrong.
        grove_planner_ready and grove_listing_complete are both stored, so the
        core of the selection is a plain domain; the bundle exclusion filters the
        already-tiny set in Python.
        """
        candidates = self.sudo().search(
            [
                ("website_published", "=", True),
                ("grove_listing_complete", "=", True),
                ("grove_planner_ready", "=", False),
            ],
            order="name",
        )
        return candidates.filtered(
            lambda t: t._grove_is_gated() and not t.grove_consult_built and not t._grove_has_bom()
        )

    @api.model
    def _grove_audit_not_consult_ready(self):
        """Published, gated, planner-ready plants that are not consult-ready (§B).

        The third audit section: a plant the retail planner already recommends
        (grove_planner_ready) whose consultant facts are still incomplete, so the
        consult dashboard and feed will not treat it as consult-ready. Requiring
        grove_planner_ready keeps this from double-chasing plants already named by
        sections 1/2 and keeps the reported missing names purely the consultant
        required facts. Bundles and consult-built mixes are never recommendable as
        a species, so they are excluded like the planner section.
        """
        candidates = self.sudo().search(
            [
                ("website_published", "=", True),
                ("grove_planner_ready", "=", True),
                ("grove_consult_ready", "=", False),
            ],
            order="name",
        )
        return candidates.filtered(
            lambda t: t._grove_is_gated() and not t.grove_consult_built and not t._grove_has_bom()
        )

    @api.model
    def _grove_audit_discord_text(self, products, planner=False, consult=False):
        """Build the ops-channel summary line (kept pure for payload-shape tests).

        Listing section mirrors the spec example: "3 published listing(s)
        incomplete: Apple — Plant Spacing, Soil, Description, Care guide; ...".
        The planner section (GOL-3378) uses the same shape with the missing
        planner-fact names: "2 published plant(s) not planner-ready: Pawpaw —
        Years to first crop (min), Harvest months; ...".
        """
        if consult:
            parts = [f"{p.display_name} — {', '.join(p._grove_consult_missing())}" for p in products]
            return f"{len(products)} published plant(s) not consult-ready: " + "; ".join(parts)
        if planner:
            parts = [f"{p.display_name} — {', '.join(p._grove_planner_missing())}" for p in products]
            return f"{len(products)} published plant(s) not planner-ready: " + "; ".join(parts)
        parts = [f"{p.display_name} — {p.grove_listing_missing}" for p in products]
        return f"{len(products)} published listing(s) incomplete: " + "; ".join(parts)

    def _grove_planner_missing(self):
        """Human labels for why this template is not planner-ready (ordered).

        The audit only surfaces listing-complete, non-bundle plants here, so the
        only remaining gap is one or more unset scoreable planner facts.
        """
        self.ensure_one()
        return self._grove_planner_core_missing()

    def _grove_consult_missing(self):
        """Human labels for the consultant required facts still unset (ordered).

        The audit only surfaces planner-ready, non-bundle plants here, so the gap
        is one or both of the two consult-ready required facts.
        """
        self.ensure_one()
        missing = []
        if not self.grove_syntropic_stratum:
            missing.append(self._fields["grove_syntropic_stratum"].string)
        if not self.grove_succession_stage:
            missing.append(self._fields["grove_succession_stage"].string)
        return missing

    @api.model
    def _grove_audit_post_discord(self, products, planner=False, consult=False):
        """Post an audit summary to the ops Discord webhook (best-effort).

        Reuses the same env-var mechanism as grove.order.rollup._discord_digest;
        this is a data-quality/ops report so it targets DISCORD_OPS_WEBHOOK_URL
        (not the orders channel). A missing webhook logs and no-ops rather than
        raising — the activities are the durable half of the audit. ``planner``
        selects the "not planner-ready" section (GOL-3378); ``consult`` selects
        the "not consult-ready" section (GOL-3574) on the same channel.
        """
        url = os.environ.get("DISCORD_OPS_WEBHOOK_URL", "")
        if not url:
            _logger.info("listing-content audit: DISCORD_OPS_WEBHOOK_URL unset — skipping Discord post")
            return
        text = tag_discord_message(self.env, self._grove_audit_discord_text(products, planner=planner, consult=consult))
        try:
            requests.post(url, json={"content": text[:2000]}, timeout=10)
        except Exception:
            _logger.warning("listing-content audit: Discord notify failed", exc_info=True)

    @api.model
    def _grove_audit_schedule_activities(self, products):
        """One open To-Do per incomplete product, deduped; returns count created.

        Assigned to the product's responsible user (falling back to the admin
        user, then the current user). A product that already carries an open
        activity of this type is skipped, so re-running the audit is idempotent.
        """
        todo_type = self.env.ref("mail.mail_activity_data_todo")
        model_id = self.env["ir.model"]._get_id("product.template")
        deadline = fields.Date.context_today(self)
        fallback = self.env.ref("base.user_admin", raise_if_not_found=False) or self.env.user
        Activity = self.env["mail.activity"].sudo()
        created = 0
        for product in products:
            existing = Activity.search_count(
                [
                    ("res_model_id", "=", model_id),
                    ("res_id", "=", product.id),
                    ("activity_type_id", "=", todo_type.id),
                ]
            )
            if existing:
                continue
            user = product.responsible_id or fallback
            Activity.create(
                {
                    "res_model_id": model_id,
                    "res_id": product.id,
                    "activity_type_id": todo_type.id,
                    "summary": _("Complete storefront listing"),
                    "note": Markup("<p>{}</p>").format(
                        _("Missing before this plant is a complete listing: %s") % product.grove_listing_missing
                    ),
                    "date_deadline": deadline,
                    "user_id": user.id,
                }
            )
            created += 1
        return created

    # ── Untaxed sellable-goods audit (GOL-4143) ─────────────────────────
    @api.model
    def _grove_audit_untaxed_goods(self):
        """Sellable goods (non-service) carrying no sales tax, across companies.

        The promote money guard (odoocker ``prod-modules-promote.sh``) only
        verifies each company's default ``account_sale_tax_id`` and the GROVE-SHIP
        product, so a goods product created later — e.g. via the admin UI — with an
        empty ``taxes_id`` sails straight through it (prod order S11535: template 87
        "Black Walnut (Bareroot)" had no customer tax, GOL-4143). This finds those.

        ``taxes_id`` is resolved in the company context — ``_retrofit_product_taxes``
        converges it per company — so a template shared across companies
        (``company_id`` = False) can be taxed in one and untaxed in another; a
        template is flagged when it is untaxed in ANY company that may sell it.
        Service products are excluded: consult services and other services
        legitimately carry no sales tax (GOL-4143). Returns the distinct offending
        templates, ordered by name.
        """
        Template = self.env["product.template"].sudo()
        offending_ids = set()
        for company in self.env["res.company"].sudo().search([]):
            bad = Template.with_company(company).search(
                [
                    ("sale_ok", "=", True),
                    ("type", "!=", "service"),
                    ("company_id", "in", [company.id, False]),
                    ("taxes_id", "=", False),
                ]
            )
            offending_ids.update(bad.ids)
        return Template.browse(sorted(offending_ids)).sorted("name")

    @api.model
    def cron_audit_untaxed_goods(self):
        """Daily: report sellable goods with no sales tax to ops (GOL-4143).

        The nightly soft counterpart to the promote money guard — it catches a
        goods product created *between* promotes (the guard only runs at promote).
        Discord-only, like the planner/consult sections of the listing audit; the
        hard gate is the money guard + ``test_untaxed_goods_audit``. Never changes
        any product.
        """
        offending = self._grove_audit_untaxed_goods()
        if not offending:
            _logger.info("untaxed-goods audit: every sellable goods product carries a sales tax")
            return
        self._grove_audit_post_untaxed_discord(offending)
        _logger.warning(
            "untaxed-goods audit: %d sellable goods product(s) with no sales tax: %s",
            len(offending),
            ", ".join(offending.mapped("display_name")),
        )

    @api.model
    def _grove_audit_untaxed_text(self, products):
        """Ops-channel summary for the untaxed-goods audit (pure, for shape tests)."""
        names = ", ".join(products.mapped("display_name"))
        return f"{len(products)} sellable goods product(s) with no sales tax: {names}"

    @api.model
    def _grove_audit_post_untaxed_discord(self, products):
        """Post the untaxed-goods summary to the ops Discord webhook (best-effort).

        Reuses the same env-var mechanism as the listing audit; a missing webhook
        logs and no-ops (the WARNING log line in ``cron_audit_untaxed_goods`` is
        the durable half). Targets the ops channel — this is a data-quality report.
        """
        url = os.environ.get("DISCORD_OPS_WEBHOOK_URL", "")
        if not url:
            _logger.info("untaxed-goods audit: DISCORD_OPS_WEBHOOK_URL unset — skipping Discord post")
            return
        text = tag_discord_message(self.env, self._grove_audit_untaxed_text(products))
        try:
            requests.post(url, json={"content": text[:2000]}, timeout=10)
        except Exception:
            _logger.warning("untaxed-goods audit: Discord notify failed", exc_info=True)

    # ── Product-photo resolution guardrail (GOL-837) ────────────────────
    # The storefront can't add resolution a source lacks, so we surface the
    # stored photo's pixel size here and flag anything below the storefront
    # minimum at upload time. Stored + computed off image_1920 so the flag is
    # queryable/searchable in the admin without re-reading the image bytes.
    grove_image_width = fields.Integer(
        string="Photo Width (px)",
        compute="_compute_grove_image_resolution",
        store=True,
        readonly=True,
        help="Pixel width of the stored product photo (image_1920). 0 if none set.",
    )
    grove_image_height = fields.Integer(
        string="Photo Height (px)",
        compute="_compute_grove_image_resolution",
        store=True,
        readonly=True,
        help="Pixel height of the stored product photo (image_1920). 0 if none set.",
    )
    grove_image_low_res = fields.Boolean(
        string="Low-resolution Photo",
        compute="_compute_grove_image_resolution",
        store=True,
        readonly=True,
        help=(
            "True when a photo is set but its long edge is below the "
            f"{GROVE_MIN_IMAGE_LONG_EDGE}px storefront minimum — it will render "
            "blurry on the product page. Re-shoot / re-upload a larger source."
        ),
    )

    @api.depends("image_1920")
    def _compute_grove_image_resolution(self):
        for record in self:
            width, height = read_image_dimensions(record.image_1920)
            record.grove_image_width = width
            record.grove_image_height = height
            record.grove_image_low_res = is_low_res(width, height, GROVE_MIN_IMAGE_LONG_EDGE)

    @api.onchange("image_1920")
    def _onchange_grove_image_low_res_warning(self):
        # Non-blocking upload-time guardrail: warn (don't reject) so content
        # owners can still stage a placeholder, but can't silently regress
        # storefront photo quality. Fires on the raw upload before Odoo's 1920
        # store-cap, so it sees the true source resolution.
        if not self.image_1920:
            return
        width, height = read_image_dimensions(self.image_1920)
        if is_low_res(width, height, GROVE_MIN_IMAGE_LONG_EDGE):
            long_edge = max(width, height)
            return {
                "warning": {
                    "title": _("Low-resolution product photo"),
                    "message": _(
                        "This photo is %(w)s×%(h)spx (long edge %(edge)spx), below the "
                        "%(minimum)spx storefront minimum. It will look blurry on the product "
                        "page hero (~1056px) and grid cards. Upload a higher-resolution source "
                        "before publishing.",
                        w=width,
                        h=height,
                        edge=long_edge,
                        minimum=GROVE_MIN_IMAGE_LONG_EDGE,
                    ),
                }
            }

    @api.constrains("grove_zone_min", "grove_zone_max")
    def _check_zone_range(self):
        for record in self:
            if record.grove_zone_min and record.grove_zone_max and record.grove_zone_min > record.grove_zone_max:
                raise ValidationError("USDA zone min cannot exceed zone max.")

    @staticmethod
    def _slugify(value: str) -> str:
        # Lowercase → strip non-alphanumeric → collapse runs of non-alphanumeric
        # to a single dash → trim leading/trailing dashes.
        lowered = (value or "").lower()
        collapsed = re.sub(r"[^a-z0-9]+", "-", lowered)
        return collapsed.strip("-")

    # ── Printify print-on-demand sync (spec 2026-10-13-printify-merch-design.md §3) ──

    @api.model
    def _grove_printify_attribute_value(self, attr_name, value_name):
        Attribute = self.env["product.attribute"].sudo()
        # Bind only to an attribute that actually spins up variants. A pre-existing
        # "Color"/"Size" attribute configured with create_variant != "always" (a
        # no-variant or dynamic attribute) would leave the shirt with NO variants
        # to price or push (GOL-3314 review 2026-10-14), so we scope the match to
        # create_variant="always" and create our own if none qualifies.
        attribute = Attribute.search(
            [("name", "=", attr_name), ("create_variant", "=", "always")], limit=1
        ) or Attribute.create({"name": attr_name, "create_variant": "always"})
        Value = self.env["product.attribute.value"].sudo()
        value = Value.search([("attribute_id", "=", attribute.id), ("name", "=", value_name)], limit=1)
        return attribute, value or Value.create({"attribute_id": attribute.id, "name": value_name})

    @api.model
    def _grove_printify_sync(self, fetch=None):
        """Upsert every Printify shop product (spec §3). New templates land unpublished
        on the farm company; Odoo's sale price wins after the first create."""
        token = os.environ.get("PRINTIFY_API_TOKEN", "")
        shop_id = os.environ.get("PRINTIFY_SHOP_ID", "")
        if not token or not shop_id:
            raise UserError("PRINTIFY_API_TOKEN and PRINTIFY_SHOP_ID must be configured on this server.")
        fetch = fetch or requests.get
        company = self.env.ref("base.main_company")
        Template = self.sudo().with_context(active_test=False)
        result = {"created": 0, "updated": 0, "archived": 0}
        try:
            raws = printify_client.list_products(token, shop_id)
        except printify_client.PrintifyError as exc:
            raise UserError(f"Printify sync failed: {exc}") from exc

        for raw in raws:
            mapped = printify_sync.map_product(raw)
            enabled = [v for v in mapped["variants"] if v["enabled"]]
            if not enabled:
                continue
            values = {}
            for v in enabled:
                for axis in ("Color", "Size"):
                    name = v[axis.lower()]
                    if name:
                        attribute, value = self._grove_printify_attribute_value(axis, name)
                        values.setdefault(attribute, self.env["product.attribute.value"])
                        values[attribute] |= value

            tmpl = Template.search([("printify_product_id", "=", mapped["printify_product_id"])], limit=1)
            if not tmpl:
                tmpl = Template.create(
                    {
                        "name": mapped["name"],
                        "description_sale": mapped["description"],
                        "type": "consu",
                        "is_storable": False,
                        "company_id": company.id,
                        "website_published": False,
                        "grove_fulfillment_route": "printify",
                        "grove_gate_exempt": True,
                        "printify_product_id": mapped["printify_product_id"],
                        "list_price": min(v["price"] for v in enabled),
                        "attribute_line_ids": [
                            (0, 0, {"attribute_id": attribute.id, "value_ids": [(6, 0, vals.ids)]})
                            for attribute, vals in values.items()
                        ],
                    }
                )
                result["created"] += 1
                if mapped["image_url"]:
                    resp = fetch(mapped["image_url"], timeout=15)
                    if resp.status_code == 200:
                        tmpl.image_1920 = base64.b64encode(resp.content)
            else:
                for attribute, vals in values.items():
                    line = tmpl.attribute_line_ids.filtered(lambda ln, a=attribute: ln.attribute_id == a)
                    missing = vals - line.value_ids
                    if line and missing:
                        line.value_ids = [(4, val.id) for val in missing]
                result["updated"] += 1

            by_combo = {(v["color"], v["size"]): v for v in mapped["variants"]}
            # Anchor per-variant upcharges to PRINTIFY's own base (its cheapest
            # enabled variant), not tmpl.list_price: that keeps the extra an
            # upcharge ABOVE whatever base the operator has set (spec §3, "Odoo
            # price wins after first sync") while still pricing 2XL/3XL correctly.
            printify_base = min(v["price"] for v in enabled)
            for variant in tmpl.with_context(active_test=False).product_variant_ids:
                axis = {ptav.attribute_id.name: ptav.name for ptav in variant.product_template_attribute_value_ids}
                pv = by_combo.get((axis.get("Color", ""), axis.get("Size", "")))
                if not pv or not pv["enabled"]:
                    if variant.active:
                        variant.active = False
                        if variant.printify_variant_id:
                            result["archived"] += 1
                    continue
                vals = {}
                if variant.printify_variant_id != pv["printify_variant_id"]:
                    vals["printify_variant_id"] = pv["printify_variant_id"]
                if variant.standard_price != pv["cost"]:
                    vals["standard_price"] = pv["cost"]
                if not variant.active:
                    vals["active"] = True
                if vals:
                    variant.write(vals)
                # Keep every enabled variant's upcharge in lockstep with Printify's
                # variant price on EVERY sync, not just first create: a size or
                # colour added in Printify after the first sync (2XL, 3XL) would
                # otherwise sell at the base price, possibly below cost (GOL-3314
                # review 2026-10-14). The base list_price stays Odoo's (spec §3,
                # "Odoo price wins after first sync") — only the per-variant extra
                # tracks Printify. The extra sits on the Size axis when present
                # (shirt pricing is size-driven), else Colour, so colour-driven
                # price differences are captured too rather than only Size.
                extra = round(pv["price"] - printify_base, 2)
                target_ptav = (
                    variant.product_template_attribute_value_ids.filtered(lambda p: p.attribute_id.name == "Size")
                    or variant.product_template_attribute_value_ids.filtered(lambda p: p.attribute_id.name == "Color")
                )[:1]
                if target_ptav and target_ptav.price_extra != extra:
                    target_ptav.price_extra = extra
        return result

    def action_grove_printify_sync(self):
        result = self._grove_printify_sync()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Printify sync",
                "message": f"Created {result['created']}, updated {result['updated']}, archived {result['archived']}.",
                "sticky": False,
            },
        }
