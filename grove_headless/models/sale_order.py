import logging
import os
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import config

from . import carrier_tracking, printify_client, promotions, shippo_client
from .shipment_email import normalize_carrier
from .shipping_boxes import can_ship_bareroot, dormancy_window, packing_mode
from .shipping_calendar import (
    USDA_ZONE_SELECTION,
    merge_calendar_override,
    preorder_waves,
    spring_build_window,
    usda_zone_for_zip,
)
from .shipping_zones import pack_for_state, unshippable_reason

_logger = logging.getLogger(__name__)

# How long an anonymous headless-API cart may sit before the autovacuum deletes it.
GROVE_API_CART_TTL = timedelta(days=1)


# Backward moves, accepted only when a caller passes allow_backward=True. Only
# Label refunded does. Kept out of _GROVE_TRANSITIONS so no forward path (wave
# assignment, webhooks) can walk a labelled order back.
_GROVE_BACKWARD_TRANSITIONS = {
    "awaiting_label": ("label_purchased",),
    "wave_assigned": ("label_purchased",),
}


class SaleOrder(models.Model):
    _inherit = "sale.order"

    grove_tracking_numbers = fields.Text(readonly=True, copy=False)
    grove_label_urls = fields.Text(readonly=True, copy=False)
    grove_delivery_status = fields.Char(readonly=True, copy=False)
    # Which carrier + ground service actually shipped each packed box, newline-
    # joined and index-aligned with grove_tracking_numbers (GOL-1906). Labels are
    # bought least-cost across UPS Ground / USPS Ground Advantage, so the carrier
    # can differ per box and per order; fulfilment and cost reconciliation read
    # these to audit the live label cost against the quoted rate table.
    grove_shipping_carriers = fields.Text(readonly=True, copy=False)
    grove_shipping_services = fields.Text(readonly=True, copy=False)
    # The open/exported Pirate Ship label batch this order was rolled into
    # (GOL-2271). Set when the batch CSV is built; the round-trip tracking import
    # matches an order's rows back to it. Cleared to nothing on a cancelled batch.
    grove_label_batch_id = fields.Many2one(
        "grove.label.batch", readonly=True, copy=False, index=True, ondelete="set null"
    )

    # Carrier-tracking poll bookkeeping (GOL-2272, Pirate Ship C). Set when the
    # label milestone lands (see _grove_advance_state) so the 2-hourly poll can
    # stop chasing an order 30 days after its label was bought. The two booleans
    # keep the poll's Discord notes once-only: the cap note fires once, then the
    # order drops out of the poll domain, and the exception note fires once per
    # order rather than every 2 hours a carrier keeps reporting a problem.
    grove_label_purchased_at = fields.Datetime(readonly=True, copy=False)
    grove_carrier_poll_stopped = fields.Boolean(default=False, readonly=True, copy=False)
    grove_carrier_exception_noted = fields.Boolean(default=False, readonly=True, copy=False)
    # Customer shipment notices already sent, one "<event>:<tracking set>" key
    # per line (GOL-2429). The once-only ledger the carrier poll, Shippo webhook
    # and operator button all check, so a re-delivered event never re-emails.
    grove_shipment_notices_sent = fields.Text(readonly=True, copy=False)

    # Which pricing level set this order's checkout shipping charge (GOL-3927,
    # spec §5): the live Pirate Ship quote, the nightly ZIP-area table (card 2),
    # or the code zone table (the 10-14 hotfix rates). Recorded so the label tool
    # can show quoted-vs-purchased and the fallback rate is auditable. Unset for
    # orders quoted before the live path shipped and for pickup/seed orders that
    # carry no checkout quote. "zone" is what every order reads while the live
    # flag is off — the step-1 default.
    grove_shipping_source = fields.Selection(
        [("live", "Live quote"), ("zip_area", "ZIP-area table"), ("zone", "Zone table")],
        readonly=True,
        copy=False,
    )
    # Why a box fell back from the live quote (the typed Pirate Ship error, e.g.
    # "Timeout" / "Blocked" / "NoService"), de-duplicated across the order's
    # boxes. Empty when every box was quoted live.
    grove_shipping_fallback_reason = fields.Char(readonly=True, copy=False)
    # Per-box quoted service + price JSON (GOL-3927): a list of
    # {box_id, weight_lb, price, source, service, service_title}, so the label
    # batch can pre-select the quoted service and show quoted vs purchased.
    grove_shipping_quote_detail = fields.Text(readonly=True, copy=False)

    # Fulfilment intent resolved at draft creation (GOL-1057/GOL-1933). Persisted
    # so the post-purchase chain has an unambiguous source of truth instead of
    # re-inferring "did this ship?" from the presence of a shipping line: the
    # new-order Discord/merchant alert words itself off it, and the auto-label
    # gate (GOL-1906) skips "pickup" orders (no label is ever owed on pickup).
    grove_fulfillment = fields.Selection(
        [("ship", "Shipping"), ("pickup", "Farm pickup")],
        readonly=True,
        copy=False,
    )

    # Bareroot pre-order wave the shopper chose at checkout (hotfix 2026-10-07).
    # Validated server-side in _create_draft_order against the zone's order-by
    # deadline; False for immediate orders and for legacy payloads that sent no
    # ship_wave.
    grove_ship_wave = fields.Selection(
        [("fall", "Fall"), ("spring", "Spring")],
        readonly=True,
        copy=False,
    )

    # Per-state bundle component substitution the warehouse MUST honour when
    # packing (GOL-2237). Written at checkout by _stamp_bundle_substitution when
    # a bundle (phantom-BOM kit) ships into a state that restricts one of its
    # default components: the box must contain the compliant substitute, not the
    # default part. Persisted here as the single source of truth and mirrored
    # onto the delivery transfer (stock.picking.grove_substitution_note) so it
    # prints on the delivery slip Josh packs from — otherwise the legal
    # composition and the contents of the box diverge in the barn, where no CI or
    # e2e check catches it. Empty on the overwhelming common case (no swap) and
    # on every non-bundle order. Plain text, newline-joined across bundle lines.
    #
    # Reused as the consult-built compliance-recording surface (GOL-3007): for a
    # consult-built mix (product.grove_consult_built) Wesley records the mix-build
    # check here — destination state, species list checked against the carve-outs,
    # any substitutions, who cleared it — and the balance cannot settle / ship
    # until it is non-empty (see _grove_assert_consult_compliance). Hence NOT
    # readonly at the model level: the sale.order form exposes it editable so a
    # human can satisfy the gate (the stock.picking mirror stays read-only).
    grove_substitution_note = fields.Text(copy=False)

    # Consult-built deposit deferral (GOL-3019). Set at checkout when a
    # consult-built mix (product.grove_consult_built, empty botanical) took its
    # $10 deposit into a destination where the taxon-level compliance decision
    # was DEFERRED to mix time instead of hard-blocked at the deposit. Recorded
    # (never implied): grove_consult_deferred_state is the canonical 2-letter
    # destination so Wesley can read the constraint at consult time without
    # asking anyone, and a chatter note names the taxa constrained there. These
    # are audit fields ONLY — deliberately separate from grove_substitution_note
    # so the deferral never satisfies the GOL-3007 ship-commit gate (see
    # _grove_record_consult_deferral). copy=False so a duplicated order never
    # inherits a stale deferral.
    grove_consult_compliance_deferred = fields.Boolean(readonly=True, copy=False)
    grove_consult_deferred_state = fields.Char(readonly=True, copy=False)

    # ── $0 advice-only planting consult (GOL-3381, spec D) ──────────────────
    # The additive, advice-only consult line is a SEPARATE product from the
    # grove_consult_built mix (134/135): a $0 service a shopper may add at
    # checkout when the cart is eligible (sale.order._grove_consult_eligible).
    # grove_consult_requested is computed-stored so the order list, the morning
    # digest and the confirmation-email block can filter / word off it without
    # re-walking the lines on every read.
    grove_consult_requested = fields.Boolean(
        string="Consult requested",
        compute="_compute_grove_consult_requested",
        store=True,
        help="A free 15-minute planting consult was added to this order (the "
        "grove_headless.product_planting_consult service line). Advice-only; it "
        "is separate from the consult-built mix invoice gate.",
    )
    # The storefront planner's mix carried onto a consult-built order (spec C.4)
    # so Wesley starts the SOP from the customer's own plan. The raw quiz payload
    # {url, lines:[{id, qty}], zone, state, site, track, subgoal, timing};
    # rendered read-only on the order form under "Compliance check / substitutions".
    grove_planner_plan = fields.Json(readonly=True, copy=False)
    grove_planner_plan_url = fields.Char(
        string="Planner quiz link",
        compute="_compute_grove_planner_plan_display",
        help="Shareable quiz URL from the carried planner plan (spec C.4).",
    )
    grove_planner_plan_summary = fields.Text(
        string="Planner plan",
        compute="_compute_grove_planner_plan_display",
        help="Human-readable summary of the carried planner plan (spec C.4).",
    )

    # ── Order attribution (GOL-4077, part of the GOL-4074 analytics strategy) ──
    # Where the buyer came from, captured at checkout so revenue by channel /
    # campaign / post reads straight out of Odoo with no third party involved
    # (the design of record is the GOL-4074 analytics-and-tracking note). Written
    # once, best-effort, by controllers.main._apply_order_attribution from the
    # storefront `attribution` payload — a malformed value is dropped, never a
    # 400, because tracking metadata must never lose a sale. The five UTM values
    # are lowercased + trimmed on write so "Email" and "email" don't split a
    # report; landing page, referrer and the ad-platform ids keep their original
    # case (URL paths and ids are case-sensitive). source / medium / campaign are
    # ALSO mirrored onto Odoo's built-in utm.mixin m2o fields when this build
    # exposes them on sale.order (website_sale + crm + mass_mailing all pull in
    # `utm`), so native Odoo UTM pivots line up — but these dedicated Char fields
    # stay the source of truth for the Sunday revenue read regardless of whether
    # the built-ins are present. source + campaign are indexed because the read
    # groups by them. copy=False so a duplicated order never inherits attribution.
    grove_utm_source = fields.Char(string="UTM Source", readonly=True, copy=False, index=True)
    grove_utm_medium = fields.Char(string="UTM Medium", readonly=True, copy=False)
    grove_utm_campaign = fields.Char(string="UTM Campaign", readonly=True, copy=False, index=True)
    grove_utm_content = fields.Char(string="UTM Content", readonly=True, copy=False)
    grove_utm_term = fields.Char(string="UTM Term", readonly=True, copy=False)
    grove_landing_page = fields.Char(string="Landing page", readonly=True, copy=False)
    grove_referrer = fields.Char(string="Referrer", readonly=True, copy=False)
    grove_ga_client_id = fields.Char(string="GA client id", readonly=True, copy=False)
    grove_ga_session_id = fields.Char(string="GA session id", readonly=True, copy=False)
    grove_fbp = fields.Char(string="Meta _fbp", readonly=True, copy=False)
    grove_fbc = fields.Char(string="Meta _fbc", readonly=True, copy=False)
    grove_marketing_tags_eligible = fields.Boolean(
        string="Marketing tags eligible",
        readonly=True,
        copy=False,
        help="The buyer consented to marketing tags at capture time. The "
        "server-side purchase conversion (a later issue) only fires when true.",
    )

    # Stripe Checkout linkage (GOL-642). Written when a checkout session is
    # created; read by the webhook to reconcile session.completed/expired back
    # to this order. copy=False so a duplicated order never inherits a payment.
    grove_stripe_session_id = fields.Char(readonly=True, copy=False, index=True)
    grove_stripe_payment_intent = fields.Char(readonly=True, copy=False)
    # Variant ids charged as a preorder deposit at session creation, comma-
    # separated. The webhook reads this to tell a legitimate preorder (stock
    # was always short → deposit taken) apart from a true oversell (a line we
    # charged in full can no longer be fulfilled), so it only refunds the latter.
    grove_preorder_variant_ids = fields.Char(readonly=True, copy=False)
    grove_checkout_status = fields.Selection(
        [
            ("pending", "Awaiting payment"),
            ("paid", "Paid"),
            ("deposit_paid", "Deposit paid (balance due at ship)"),
            ("settled", "Settled (balance charged at ship)"),
            ("settlement_failed", "Shipped — settlement failed (card declined)"),
            ("settlement_error", "Shipped — settlement error (retrying)"),
            ("expired", "Checkout expired"),
            ("refunded_oversell", "Refunded (oversold)"),
        ],
        readonly=True,
        copy=False,
    )

    # Ship-time settlement linkage (GOL-2053). A deposit-only preorder charges
    # ONLY grove_amount_charged_today at checkout; the balance (tree prices +
    # ACTUAL shipping + recomputed WV tax) is captured off-session at ship.
    #
    # grove_amount_charged_today  — dollars actually taken by the checkout
    #   session (persisted at session creation) so settlement charges exactly
    #   order.amount_total − this, never a re-derived guess.
    # grove_actual_shipping_cost  — summed cost of the labels actually bought
    #   (Shippo `amount` per box), so settlement bills the REAL packed cost, not
    #   the stale quoted rate table.
    # grove_stripe_customer / grove_stripe_payment_method — the saved card the
    #   off-session charge runs against (customer from the checkout session, the
    #   method resolved from the deposit intent at settlement).
    # grove_settlement_payment_intent — the off-session balance charge, for audit
    #   and so a re-trigger references the same object.
    # grove_settlement_attempts — settlement tries so far; the retry cron stops
    #   auto-charging a declined card after grove_headless.settlement_max_retries.
    grove_amount_charged_today = fields.Monetary(readonly=True, copy=False)
    grove_actual_shipping_cost = fields.Monetary(readonly=True, copy=False)
    grove_stripe_customer = fields.Char(readonly=True, copy=False)
    grove_stripe_payment_method = fields.Char(readonly=True, copy=False)
    grove_settlement_payment_intent = fields.Char(readonly=True, copy=False)
    grove_settlement_attempts = fields.Integer(readonly=True, copy=False, default=0)
    # Settlement-failure classification scaffolding (GOL-3011). Every settlement
    # outcome falls into one of three buckets and these three fields record which:
    #   • card declined       → status settlement_failed  (dun + daily auto-retry)
    #   • known-not-charged   → status settlement_error, reconcile=False
    #   • outcome UNKNOWN     → status settlement_error, reconcile=True (+ idem_key)
    # grove_settlement_idem_key — the Stripe Idempotency-Key of the last charge
    #   attempt. It is REUSED (not regenerated) while an outcome is unknown so a
    #   replay within Stripe's 24h window returns the original result instead of
    #   creating a second charge; it rotates to a fresh key only once we KNOW no
    #   charge was made (a clean decline or a known-not-charged rejection).
    # grove_settlement_reconcile — the "outcome unknown, reconciling" ops flag: the
    #   retry path must look the order up at Stripe and confirm no charge landed
    #   before it may re-charge.
    # grove_settlement_needs_customer — an SCA / authentication_required decline an
    #   off-session retry can never clear; the cron skips it and the customer pays
    #   via the dunning link.
    # grove_settlement_last_attempt — when the last charge ran, so the retry cron
    #   backs off (does not re-hit the same order more than once per backoff window).
    grove_settlement_idem_key = fields.Char(readonly=True, copy=False)
    grove_settlement_reconcile = fields.Boolean(readonly=True, copy=False, default=False)
    grove_settlement_needs_customer = fields.Boolean(readonly=True, copy=False, default=False)
    grove_settlement_last_attempt = fields.Datetime(readonly=True, copy=False)
    # Stripe Tax authoritative charge record (GOL-2568, Josh ruling 2026-09-29).
    # Sales tax moved to Stripe Tax: Stripe computes destination tax on the
    # Checkout Session (and on the ship-time /v1/tax/calculations), and we record
    # what Stripe actually charged here so the order/invoice reflect the real
    # charge rather than only Odoo's estimate. grove_stripe_tax_amount is the
    # total tax Stripe collected; grove_stripe_tax_jurisdictions is the raw
    # per-jurisdiction breakdown JSON (WV state 6% today; more once a 2nd state
    # registers) for filing/audit.
    grove_stripe_tax_amount = fields.Monetary(readonly=True, copy=False)
    grove_stripe_tax_jurisdictions = fields.Text(readonly=True, copy=False)
    # Presence flag for grove_stripe_tax_amount (GOL-4144): True once Stripe Tax has
    # recorded the authoritative tax for this order — the checkout write-back on a
    # full charge, or the ship-time settlement on a deposit. Needed because a
    # legitimate out-of-WV charge records an authoritative $0.00, indistinguishable
    # from the Monetary default; the order summary keys "show Stripe's figure vs.
    # label Odoo's as an estimate" off THIS, not off the amount being truthy.
    grove_stripe_tax_recorded = fields.Boolean(readonly=True, copy=False, default=False)

    # Order-level seed harvest year (GOL-3257), stored so the back-office saved
    # filters can group seed reservations by harvest year. A seed cart holds one
    # harvest year (the mixing rule), so this is the first non-zero line value;
    # 0 for a non-seed order. Mirrors the per-line grove_seed_harvest_year.
    grove_seed_harvest_year = fields.Integer(
        string="Seed Harvest Year",
        compute="_compute_grove_seed_harvest_year",
        store=True,
        copy=False,
        help="Harvest year this seed reservation ships from (0 for non-seed orders).",
    )

    @api.depends("order_line.grove_seed_harvest_year")
    def _compute_grove_seed_harvest_year(self):
        for order in self:
            order.grove_seed_harvest_year = next(
                (y for y in order.order_line.mapped("grove_seed_harvest_year") if y), 0
            )

    # ── Printify merch (spec 2026-10-13-printify-merch-design.md §6-8) ──────
    # grove_is_printify gates every Printify branch: it keeps these orders out of
    # in-house fulfillment (label batch, carrier poll) and routes checkout/push.
    grove_is_printify = fields.Boolean(compute="_compute_grove_is_printify", store=True, index=True)
    printify_order_id = fields.Char(readonly=True, copy=False, index=True)
    printify_state = fields.Selection(
        [
            ("queued", "Queued"),
            ("created", "Created"),
            ("in_production", "In production"),
            ("shipped", "Shipped"),
            ("delivered", "Delivered"),
            ("canceled", "Canceled"),
            ("on_hold", "On hold"),
            ("push_failed", "Push failed"),
        ],
        readonly=True,
        copy=False,
        index=True,
    )
    printify_push_attempts = fields.Integer(readonly=True, copy=False, default=0)
    printify_push_last_attempt = fields.Datetime(readonly=True, copy=False)
    # Stripe refund id for a Printify-side cancellation (Josh 2026-10-14). Set
    # the moment an auto-refund succeeds so a redelivered cancel webhook is a
    # no-op and the customer is never refunded twice.
    printify_refund_id = fields.Char(readonly=True, copy=False)

    @api.depends("order_line.product_id")
    def _compute_grove_is_printify(self):
        for order in self:
            order.grove_is_printify = any(
                line.product_id.product_tmpl_id.grove_fulfillment_route == "printify"
                for line in order.order_line
                if not line.display_type and line.product_id
            )

    # Push cadence (spec §6): a paid Printify order is pushed by the 5-minute
    # cron with a widening backoff (0, 5, 30, 120 minutes) and capped at three
    # attempts, after which it parks as push_failed with a Discord alert. The
    # cron never loops: it calls _grove_printify_push once per due order.
    _PRINTIFY_BACKOFF_MINUTES = (0, 5, 30, 120)
    _PRINTIFY_MAX_ATTEMPTS = 3
    # Printify order statuses that still need send_to_production; anything else
    # (already in-production, fulfilled, canceled) is treated as already sent.
    _PRINTIFY_SENDABLE = ("pending", "on-hold")

    def _printify_push_due(self, now=None):
        """True when this queued order's backoff window has elapsed."""
        last = self.printify_push_last_attempt
        if not last:
            return True
        idx = min(self.printify_push_attempts or 0, len(self._PRINTIFY_BACKOFF_MINUTES) - 1)
        return (now or fields.Datetime.now()) - last >= timedelta(minutes=self._PRINTIFY_BACKOFF_MINUTES[idx])

    def _printify_order_payload(self):
        """The Printify create-order body for this sale order (spec §6)."""
        from ..controllers.main import _printify_address, _printify_line_items

        partner = self.partner_shipping_id or self.partner_id
        shipping = {"street": partner.street, "street2": partner.street2, "city": partner.city, "zip": partner.zip}
        contact = {"name": partner.name, "email": partner.email or self.partner_id.email, "phone": partner.phone}
        return {
            "external_id": self.name,
            "label": self.name,
            "line_items": _printify_line_items(self),
            "shipping_method": 1,
            "send_shipping_notification": False,
            "address_to": _printify_address(contact, shipping, partner.state_id.code or ""),
        }

    def _grove_printify_push(self):
        """Create (or find) the Printify order and send it to production (spec §6).

        Idempotent: external_id is the sale-order name, so a Stripe webhook retry
        that re-queues an already-pushed order finds the existing Printify order
        rather than creating a duplicate. Bounded retries: the cron calls this per
        due order; this method never loops."""
        from ..controllers.main import _notify_discord

        self.ensure_one()
        token = os.environ.get("PRINTIFY_API_TOKEN", "")
        shop_id = os.environ.get("PRINTIFY_SHOP_ID", "")
        dry_run = (os.environ.get("PRINTIFY_DRY_RUN") or "").strip().lower() in ("1", "true", "yes", "on")
        try:
            if not token or not shop_id:
                raise printify_client.PrintifyError("Printify is not configured on this server")
            existing = printify_client.find_order_by_external_id(token, shop_id, self.name)
            if existing:
                po_id, status = str(existing["id"]), existing.get("status") or "pending"
            else:
                po_id, status = printify_client.create_order(token, shop_id, self._printify_order_payload()), "pending"
            self.sudo().write({"printify_order_id": po_id, "printify_state": "created"})
            if status not in self._PRINTIFY_SENDABLE:
                self.sudo().write({"printify_state": "in_production"})
            elif not dry_run:
                printify_client.send_to_production(token, shop_id, po_id)
                self.sudo().write({"printify_state": "in_production"})
            self.message_post(
                body=f"Printify order {po_id} {'created (dry run)' if dry_run else 'sent to production'}."
            )
            return True
        except printify_client.PrintifyError as exc:
            attempts = (self.printify_push_attempts or 0) + 1
            vals = {"printify_push_attempts": attempts, "printify_push_last_attempt": fields.Datetime.now()}
            # Reset to "queued" (not left at whatever partial state the try wrote)
            # so the cron picks the order up again: a create that SUCCEEDED but
            # whose send_to_production then raised has already written
            # printify_state="created" above, and the cron only retries "queued".
            # Without this reset such an order would never print, never reach
            # push_failed and never alert (GOL-3314 review 2026-10-14).
            vals["printify_state"] = "push_failed" if attempts >= self._PRINTIFY_MAX_ATTEMPTS else "queued"
            self.sudo().write(vals)
            self.message_post(body=f"Printify push attempt {attempts} failed: {exc}")
            if attempts >= self._PRINTIFY_MAX_ATTEMPTS:
                _notify_discord(
                    f":rotating_light: Printify push FAILED on {self.name} after {attempts} tries: {exc}",
                    channel="shipping",
                    env=self.env,
                )
            return False

    def _printify_record_push_crash(self, exc):
        """Count an UNEXPECTED (non-PrintifyError) push crash against the retry
        budget and park/alert at the cap. Without this an order that trips a bug
        in the push path would sit at "queued" and the cron would retry it every
        5 minutes forever, silently (GOL-3314 review 2026-10-14)."""
        from ..controllers.main import _notify_discord

        self.ensure_one()
        attempts = (self.printify_push_attempts or 0) + 1
        vals = {
            "printify_push_attempts": attempts,
            "printify_push_last_attempt": fields.Datetime.now(),
            "printify_state": "push_failed" if attempts >= self._PRINTIFY_MAX_ATTEMPTS else "queued",
        }
        self.sudo().write(vals)
        if attempts >= self._PRINTIFY_MAX_ATTEMPTS:
            _notify_discord(
                f":rotating_light: Printify push CRASHED on {self.name} after {attempts} tries: {exc}",
                channel="shipping",
                env=self.env,
            )

    @api.model
    def _cron_printify_push(self):
        """Push every queued Printify order whose backoff window has elapsed."""
        now = fields.Datetime.now()
        for order in self.sudo().search([("printify_state", "=", "queued")]):
            if not order._printify_push_due(now=now):
                continue
            try:
                order._grove_printify_push()
            except Exception as exc:  # noqa: BLE001 — the cron must never raise
                _logger.exception("Printify push crashed for %s", order.name)
                # Roll back the half-written row from the crashed push, then count
                # the crash so a persistently broken order parks instead of
                # retrying forever (see _printify_record_push_crash).
                if not config["test_enable"]:
                    self.env.cr.rollback()
                order._printify_record_push_crash(exc)
            if not config["test_enable"]:
                self.env.cr.commit()

    @api.autovacuum
    def _gc_grove_abandoned_api_carts(self):
        """Delete headless-API session carts nobody took to checkout.

        ``POST /grove/api/v1/cart`` creates a website_sale cart: a draft on the
        website's public partner with no Stripe session. Nothing expires those,
        and the prod synthetic cart-flow journey makes one a minute (119 farm
        drafts on 2026-10-30). A cart that started checkout carries a session id
        and a named customer, so it never matches.
        """
        public_partners = self.env["website"].sudo().search([]).user_id.partner_id
        carts = self.sudo().search(
            [
                ("state", "=", "draft"),
                ("website_id", "!=", False),
                ("partner_id", "in", public_partners.ids),
                ("grove_stripe_session_id", "=", False),
                ("create_date", "<", fields.Datetime.now() - GROVE_API_CART_TTL),
            ]
        )
        if carts:
            _logger.info("Deleting %d abandoned headless-API cart(s)", len(carts))
            carts.unlink()

    def action_grove_retry_printify_push(self):
        """Re-queue a push_failed Printify order from the back office. Only a
        push_failed Printify order is eligible — never a non-Printify order and
        never one that already printed, shipped or delivered (GOL-3314 review
        2026-10-14). The server action is additionally sales-manager gated."""
        eligible = self.filtered(lambda o: o.grove_is_printify and o.printify_state == "push_failed")
        skipped = self - eligible
        if skipped:
            raise UserError(
                "Retry Printify push only applies to Printify orders whose push has failed. "
                "These are not eligible: %s" % ", ".join(skipped.mapped("name"))
            )
        for order in eligible:
            order.sudo().write(
                {"printify_state": "queued", "printify_push_attempts": 0, "printify_push_last_attempt": False}
            )
            order.message_post(body="Printify push re-queued.")

    # ── Destination USDA zone, as a groupable order field (GOL-3056) ────────
    # Ship windows and labels are batched by the DESTINATION USDA hardiness zone
    # (shipping_calendar.WAVE_SCHEDULE, zones 2-10), so "what preorders are
    # outstanding, by zone" is the natural ops cut. The zone already exists as
    # pure Python — shipping_calendar.usda_zone_for_zip() off the vendored PHZM
    # matrix, used by checkout and the weekly digest — but ONLY in Python, so
    # Odoo could not filter / group / pivot by it. This stores it on the order.
    #
    # Reuses usda_zone_for_zip() verbatim so the zone here can NEVER drift from
    # the zone checkout and the digest resolve. Keyed off the shipping ZIP for a
    # ship order, and off the FARM's ZIP for a pickup order (we lift on our own
    # schedule, not the buyer's — GOL-1669; same rule order_rollup already
    # applies via controllers.main._farm_pickup_zip). Unknown / missing ZIP ->
    # False, which groups under Odoo's "None" bucket. A Selection (not a raw int)
    # so groups read "Zone 5" and sort by the declared 2..10 order — "Zone 10"
    # after "Zone 9", never the lexical "10 < 2" a Char would give.
    grove_usda_zone = fields.Selection(
        selection=USDA_ZONE_SELECTION,
        string="USDA Zone",
        compute="_compute_grove_usda_zone",
        store=True,
        index=True,
        help="Destination USDA hardiness zone (2-10) that decides this order's "
        "ship wave: the shipping ZIP for a shipped order, the farm's ZIP for a "
        "pickup. Empty when the ZIP is unknown. Stored so it can be grouped, "
        "filtered and pivoted; recomputes on a shipping-address edit.",
    )

    # The 'balance still due' checkout states, defined ONCE (GOL-3056 item 4) so
    # every zone view and saved filter stays in sync. A deposit-only preorder
    # (deposit_paid) and a shipped order whose off-session balance has not landed
    # (settlement_failed = declined; settlement_error = unknown/errored, retrying
    # — added by GOL-3011) all still owe their balance; settled / paid do not.
    # Shipped as-is into the ir.filters domains in data/grove_zone_filters.xml;
    # test_usda_zone asserts those XML domains match this tuple so a new retry
    # state can never silently drop orders out of a filter.
    GROVE_BALANCE_DUE_STATES = ("deposit_paid", "settlement_failed", "settlement_error")

    @api.depends("grove_fulfillment", "partner_shipping_id.zip", "company_id")
    def _compute_grove_usda_zone(self):
        """Resolve the destination USDA zone from the order's governing ZIP.

        Pickup orders key off the FARM origin ZIP (controllers.main._farm_pickup_zip,
        the same precedence the digest uses); shipped orders off the customer's
        shipping ZIP. Deferred import of the controller helper mirrors
        _grove_settle_at_ship and avoids the controller→models load cycle.
        """
        from ..controllers.main import _farm_pickup_zip

        for order in self:
            if order.grove_fulfillment == "pickup":
                zip_code = _farm_pickup_zip(order.env, order.company_id)
            else:
                partner = order.partner_shipping_id
                zip_code = partner.zip if partner else None
            zone = usda_zone_for_zip((zip_code or "").strip() or None)
            order.grove_usda_zone = str(zone) if zone is not None else False

    # ── Terminal fulfilment state machine (GOL-1981) ────────────────────────
    # Odoo is the system of record for "what is outstanding". Payment
    # (grove_checkout_status) and raw label substatus (grove_delivery_status)
    # answer *how far along the money/label is*; neither reaches a terminal
    # answer for all three fulfilment modes (a pickup order never buys a label;
    # a preorder waits on a wave). This field is the single, mode-spanning
    # lifecycle each order walks to its own terminal event:
    #   ship     : awaiting_label -> label_purchased -> shipped -> delivered
    #   pickup   : reserved -> collected
    #   preorder : deposit_paid -> wave_assigned -> label_purchased -> shipped
    #              -> delivered   (once its wave opens it follows the ship path)
    # Terminal = {delivered, collected, cancelled}. `grove_fulfillment_stage`
    # is the queryable answer; this raw field is the operator/event WATERMARK,
    # written only by the transition methods below. While it is unset the stage
    # is DERIVED from payment + mode + label substatus, so the pre-fulfilment
    # stages need no webhook wiring — the first real event (label bought,
    # shipped, collected, wave-assigned) sets the watermark and drives it after.
    grove_fulfillment_state = fields.Selection(
        [
            ("awaiting_payment", "Awaiting payment"),
            ("deposit_paid", "Deposit paid (preorder)"),
            ("wave_assigned", "Assigned to ship wave"),
            ("awaiting_label", "Paid — awaiting label"),
            ("reserved", "Reserved for farm pickup"),
            ("label_purchased", "Label purchased"),
            ("shipped", "Shipped (in transit)"),
            ("delivered", "Delivered"),
            ("collected", "Collected at farm"),
            ("cancelled", "Cancelled / refunded"),
        ],
        readonly=True,
        copy=False,
        help="Operator/event watermark for the fulfilment lifecycle. Unset "
        "until the first real event; the queryable state is grove_fulfillment_stage.",
    )
    # The single queryable lifecycle state: the watermark if set, otherwise
    # derived from payment + mode + label substatus. Stored + indexed so
    # "what is outstanding" is a one-line domain query.
    grove_fulfillment_stage = fields.Selection(
        selection=lambda self: self._fields["grove_fulfillment_state"].selection,
        compute="_compute_grove_fulfillment_stage",
        store=True,
        index=True,
        readonly=True,
        copy=False,
    )
    grove_is_outstanding = fields.Boolean(
        compute="_compute_grove_fulfillment_stage",
        store=True,
        index=True,
        readonly=True,
        copy=False,
        help="True until the order reaches its terminal state "
        "(delivered / collected / cancelled). The order-ops outstanding query.",
    )

    # Terminal states — an order here is no longer outstanding and no further
    # transition is legal.
    _GROVE_TERMINAL_STATES = ("delivered", "collected", "cancelled")
    # The plants have left the farm, so a hold can no longer defer the balance.
    _GROVE_OUT_THE_DOOR_STAGES = ("shipped", "delivered", "collected")
    # Which prior states each transition may legally advance FROM. A transition
    # requested from any other state is rejected (logged, no write) so a stray
    # signal can never skip the machine (e.g. delivered before shipped).
    _GROVE_TRANSITIONS = {
        "wave_assigned": ("deposit_paid",),
        "label_purchased": ("awaiting_label", "wave_assigned"),
        "shipped": ("awaiting_label", "label_purchased"),
        "delivered": ("shipped",),
        # A pickup order collects from either a fully-paid reservation OR a
        # sold-out deposit (GOL-2233 applies the $10 deposit to ANY fulfilment,
        # so a pickup order can sit at deposit_paid). Only action_grove_mark_collected
        # requests this target and it is pickup-guarded, so admitting deposit_paid
        # here never lets a ship/preorder deposit skip the ship path (GOL-2893).
        "collected": ("reserved", "deposit_paid"),
    }

    @api.depends(
        "grove_fulfillment_state",
        "grove_checkout_status",
        "grove_fulfillment",
        "grove_delivery_status",
    )
    def _compute_grove_fulfillment_stage(self):
        for order in self:
            stage = order.grove_fulfillment_state or order._grove_derived_stage()
            order.grove_fulfillment_stage = stage
            order.grove_is_outstanding = stage not in order._GROVE_TERMINAL_STATES

    def _grove_derived_stage(self):
        """Pre-fulfilment stage implied by payment + mode + label substatus,
        used while the event watermark (grove_fulfillment_state) is unset."""
        self.ensure_one()
        checkout = self.grove_checkout_status
        if checkout in ("expired", "refunded_oversell"):
            return "cancelled"
        if checkout == "deposit_paid":
            return "deposit_paid"
        # settled / settlement_failed / settlement_error (GOL-2053/3011) are
        # post-payment ship-path statuses: settlement runs after every label is
        # bought, so the watermark is normally already set — but if it is unset
        # (legacy row, partial write) a shipped order must not derive back to
        # "awaiting_payment".
        if checkout in ("paid", "settled", "settlement_failed", "settlement_error"):
            if self.grove_fulfillment == "pickup":
                return "reserved"
            if self.grove_delivery_status == "label_purchased":
                return "label_purchased"
            return "awaiting_label"
        return "awaiting_payment"

    def _grove_advance_state(self, target, *, source="operator", operator=None, note=None, allow_backward=False):
        """Advance the fulfilment watermark to ``target`` if the transition is
        legal from the current stage. Returns True only when the state actually
        moved, so callers (Discord signal, Shippo webhook) are idempotent across
        a double-click or a duplicate transit event: a no-op returns False and
        emits no side effect (no duplicate customer email). An illegal jump is
        logged and dropped rather than written, so a stray signal cannot skip
        the machine. Records operator + source on the chatter for the audit
        trail Odoo owns as the system of record."""
        self.ensure_one()
        current = self.grove_fulfillment_stage
        if current == target:
            return False  # idempotent: already there
        allowed = self._GROVE_TRANSITIONS.get(target, ())
        if allow_backward:
            allowed = (*allowed, *_GROVE_BACKWARD_TRANSITIONS.get(target, ()))
        if current not in allowed:
            _logger.warning(
                "Rejected fulfilment transition %s -> %s on %s (source=%s): not a legal move from %s.",
                current,
                target,
                self.name,
                source,
                current,
            )
            return False
        self.grove_fulfillment_state = target
        # Stamp the label-purchase time once, at the single chokepoint every
        # label path advances through (Shippo buy today, Pirate Ship reconcile
        # under B). The carrier-tracking poll reads this to stop chasing an order
        # 30 days after its label was bought (GOL-2272).
        if target == "label_purchased" and not self.grove_label_purchased_at:
            self.grove_label_purchased_at = fields.Datetime.now()
        who = f" by {operator}" if operator else ""
        body = note or (f"Fulfilment: {current} → {target} (via {source}{who}).")
        self.message_post(body=body)
        return True

    def action_grove_mark_shipped(self, operator=None, source="operator"):
        """Mark a ship/preorder order shipped (in transit). The seam the Phase 2
        Discord 'Mark Shipped' button and the Phase 3 shipment email hang off:
        idempotent across the operator signal OR a Shippo transit event, and a
        pickup order is never a legal source here (it collects at the farm, buys
        no label, and must never send the shipment email — GOL-1981 acceptance).
        Returns True only on the real transition so the email fires exactly once."""
        self.ensure_one()
        # Consult-built backstop (GOL-3007): refuse to ship (and so to settle the
        # balance, which runs off this transition) a consult mix with no recorded
        # compliance check. Raised before the watermark move so the transition,
        # the settlement and the shipment email are all blocked as one unit.
        self._grove_assert_consult_compliance()
        if self.grove_fulfillment == "pickup":
            _logger.warning(
                "Refused to mark pickup order %s shipped — pickup collects at the farm and sends no shipment email.",
                self.name,
            )
            return False
        # Serialise concurrent shipped signals on this exact row (GOL-1980): the
        # operator Discord button and a racing Shippo transit scan can both call
        # in at once. The second caller blocks on this FOR UPDATE until the first
        # commits, then re-reads the committed watermark below and no-ops, so
        # "double-click ≠ double-send / double-settle" holds under real
        # concurrency, not just at human speed. Invalidate the stored compute so
        # the transition check reads the freshly-locked DB value, not ORM cache.
        self.env.cr.execute("SELECT id FROM sale_order WHERE id = %s FOR UPDATE", (self.id,))
        self.invalidate_recordset(["grove_fulfillment_state", "grove_fulfillment_stage"])
        return self._grove_advance_state("shipped", source=source, operator=operator)

    def action_grove_mark_delivered(self, source="shippo"):
        """Terminal transition for ship/preorder: Shippo reports delivery."""
        self.ensure_one()
        return self._grove_advance_state("delivered", source=source)

    # Checkout statuses where the customer has paid everything they owe, so a
    # delivered order can be locked. A settlement still in flight (deposit_paid,
    # settlement_failed / settlement_error) keeps the order unlocked: the retry
    # cron rewrites the shipping line, and Odoo refuses line edits on a locked
    # order.
    _GROVE_CLOSE_OUT_PAID_STATUSES = ("paid", "settled")

    def _grove_close_out_on_carrier_event(self, status):
        """Mirror a carrier scan onto Odoo's own records so the order closes out
        without a human touching the delivery transfer (Josh, 2026-11-08).

        * Any progress scan (shipped, out for delivery, delivered) validates the
          order's open outgoing pickings for the quantity that is RESERVED. A
          line with nothing reserved (a bareroot preorder with no stock in Odoo)
          is left on a backorder rather than forced through: forcing it would
          push stock negative and claim a tree left the farm that may still be
          waiting for its wave. The operator sees the open backorder.
        * A delivered scan then locks the order, but only once every outgoing
          picking is done and the checkout is fully paid.

        Best-effort and idempotent: it runs inside a savepoint, so a picking that
        refuses to validate (lot tracking, a missing location) rolls back on its
        own, leaves a chatter note and never undoes the delivery status or the
        customer email that already landed. Returns a short summary string for
        logs and tests."""
        self.ensure_one()
        order = self.sudo().with_company(self.company_id)
        done_names, skipped_names = [], []
        open_pickings = order.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing" and p.state not in ("done", "cancel")
        )
        for picking in open_pickings:
            moves = picking.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
            reserved = moves.filtered(lambda m: m.quantity > 0)
            if not reserved:
                skipped_names.append(picking.name)
                continue
            try:
                with self.env.cr.savepoint():
                    reserved.picked = True
                    # skip_backorder: no wizard; the unreserved remainder goes
                    # to a backorder (the default when the picking is not in
                    # picking_ids_not_to_backorder).
                    result = picking.with_context(skip_backorder=True, skip_sms=True).button_validate()
                    if result is not True and picking.state != "done":
                        raise UserError(f"validation returned {result!r}")
                done_names.append(picking.name)
            except Exception as exc:  # noqa: BLE001 - close-out must never fail the scan
                _logger.warning(
                    "Carrier close-out could not validate %s on %s", picking.name, order.name, exc_info=True
                )
                order.message_post(
                    body=(
                        f"Carrier reported “{status}”, but delivery {picking.name} could not be validated "
                        f"automatically ({exc}). Please validate it by hand."
                    )
                )
        if done_names:
            order.message_post(
                body=f"Carrier reported “{status}”: validated delivery {', '.join(done_names)} (reserved quantities)."
            )
        if skipped_names:
            order.message_post(
                body=(
                    f"Carrier reported “{status}”: {', '.join(skipped_names)} has nothing reserved "
                    f"(preorder stock not in Odoo), so it stays open for the operator."
                )
            )

        locked = False
        if status == "delivered" and not order.locked:
            still_open = order.picking_ids.filtered(
                lambda p: p.picking_type_code == "outgoing" and p.state not in ("done", "cancel")
            )
            if not still_open and order.grove_checkout_status in self._GROVE_CLOSE_OUT_PAID_STATUSES:
                order.action_lock()
                locked = True
                order.message_post(body="Delivered and fully paid: order locked (closed out).")
        return f"validated={done_names} skipped={skipped_names} locked={locked}"

    def action_grove_mark_collected(self, operator=None):
        """Terminal transition for pickup: operator confirms collection at the
        farm. Never buys a label and never emits the shipment email. Returns True
        only on the real transition so a double-click is a no-op.

        This is the raw state move only — it does NOT settle the deferred balance.
        Ops-facing collection (the bearer endpoint + the Odoo server action) goes
        through ``_grove_mark_collected_and_settle`` so collection is exactly when
        a deposit-only pickup order's balance is captured (GOL-2893)."""
        self.ensure_one()
        # Consult-built backstop (GOL-3007): collection is the pickup analogue of
        # a ship event and is where a pickup consult mix's balance settles, so the
        # same hard gate applies — no hand-off until the compliance check exists.
        self._grove_assert_consult_compliance()
        if self.grove_fulfillment != "pickup":
            _logger.warning("Refused to mark non-pickup order %s collected.", self.name)
            return False
        # Serialise concurrent collect signals on this exact row, mirroring
        # action_grove_mark_shipped (GOL-1980): the second caller blocks on this
        # FOR UPDATE until the first commits, then re-reads the committed watermark
        # and no-ops, so "double collect ≠ double settle" holds under real
        # concurrency, not just at human speed (GOL-2893).
        self.env.cr.execute("SELECT id FROM sale_order WHERE id = %s FOR UPDATE", (self.id,))
        self.invalidate_recordset(["grove_fulfillment_state", "grove_fulfillment_stage"])
        moved = self._grove_advance_state("collected", source="operator", operator=operator)
        if moved:
            # Mirror the terminal stage onto the raw delivery substatus so the weekly
            # rollup digest and any legacy reader of grove_delivery_status agree with
            # the fulfilment stage. Nothing in the collection path wrote it before, so
            # a collected pickup used to read forever as "awaiting collection" in the
            # digest (GOL-3559). Written on the real transition ONLY — a double-click
            # no-op returns False above and must not rewrite it — and inside this FOR
            # UPDATE so it is serialised with the watermark move.
            self.grove_delivery_status = "collected"
        return moved

    def _grove_mark_collected_and_settle(self, operator=None):
        """Mark a pickup order collected AND settle its deferred balance (GOL-2893).

        Collection is the pickup analogue of a ship event: a sold-out bareroot
        pickup order took only the flat $10 deposit (GOL-2233) and its balance is
        never charged, because ship-time settlement (GOL-2053) runs off ship
        signals and pickup has none. So the moment the trees actually change hands
        is when the remainder must be captured.

        Contract mirrors ``_operator_mark_shipped`` exactly:
          * settlement runs ONLY on the real collected transition (a double-click
            re-runs neither), and
          * it is best-effort — ``_grove_settle_at_ship`` never raises, so a
            decline flags ``settlement_failed`` + duns + alerts Discord but NEVER
            rolls back the collected state (the customer has the trees).

        ``settle_order_at_ship`` already handles pickup (no GROVE-SHIP line, WV
        tax kept, balance = amount_total − grove_amount_charged_today) and is
        ``not_applicable`` for a fully-paid order, so calling it on every
        collection is safe. Returns ``{"newly_collected": bool, "settlement":
        <status str> | None}`` for the endpoint's JSON body."""
        self.ensure_one()
        newly_collected = self.action_grove_mark_collected(operator=operator)
        settlement = self._grove_settle_at_ship() if newly_collected else None
        return {"newly_collected": newly_collected, "settlement": settlement}

    def action_grove_assign_wave(self, wave_ref=None):
        """Preorder: assign a deposit-paid order to a ship wave. From here the
        wave's balance charge + label purchase put it back on the ship path.

        Pickup-guarded (GOL-2895): a farm-pickup deposit order collects at the
        farm and must never be pulled onto the ship path by a wave assignment —
        it settles on the collect path (GOL-2893), not here. A pickup order is
        refused (logged, no write) so a mixed multi-select server action skips it
        rather than mis-routing it. Returns True only on the real transition, so
        the server action / bearer endpoint is idempotent across a re-run."""
        self.ensure_one()
        if self.grove_fulfillment == "pickup":
            _logger.warning(
                "Refused to assign pickup order %s to a ship wave — pickup collects at the farm.",
                self.name,
            )
            return False
        note = f"Preorder assigned to wave {wave_ref}." if wave_ref else None
        return self._grove_advance_state("wave_assigned", source="wave", note=note)

    # Pirate Ship ground-carrier prefixes we can recognise from a bare tracking
    # number (GOL-2895). UPS ground labels are "1Z...". USPS is harder to pin
    # from the number alone (several formats), so an operator-entered carrier is
    # trusted for everything that isn't an unambiguous 1Z.
    def _grove_infer_carrier(self, tracking_number, fallback=None):
        """Best-effort carrier KEY ("UPS"/"USPS") for a hand-entered tracking
        number. A ``1Z`` prefix is an unambiguous UPS label (GOL-2895); anything
        else defers to the operator-supplied ``fallback`` (normalised to the
        canonical key the shipment email + carrier poll fold with
        ``normalize_carrier``). Returns "" when neither resolves."""
        if (tracking_number or "").strip().upper().startswith("1Z"):
            return "UPS"
        return normalize_carrier(fallback or "")

    def action_grove_record_hand_label(self, tracking_number, carrier=None, actual_cost=0.0, service=None):
        """Record a label bought by hand, outside the Odoo/Shippo/Pirate-Ship
        flow, and advance the order to ``label_purchased`` (GOL-2895).

        The ship-wave hotfix path: Josh buys a sold-out deposit order's label in
        Pirate Ship directly (no Odoo batch, so there is no ``grove.label.batch``
        line to reconcile against). This writes the tracking / carrier / ACTUAL
        cost straight onto the order and advances the watermark exactly as the
        batch reconcile does, so the order then follows the normal ship path.

        Settlement is deliberately NOT run here — it runs at mark-shipped
        (``_operator_mark_shipped`` → ``_grove_settle_at_ship``), mirroring
        ``import_tracking`` so the single-box hand path and the batch path settle
        at the same moment (the ship event, not the label event). Raises
        ``UserError`` on a bad/duplicate tracking number, an unrecognised carrier,
        or an order not awaiting a label, so the wizard surfaces it visibly rather
        than failing silently (GOL-1975 no-silent-ack)."""
        self.ensure_one()
        # Consult-built backstop (GOL-3007): recording a hand-bought label puts
        # the order on the ship path (and mark-shipped then settles it), so gate
        # it here too — a consult mix with no recorded compliance check is refused.
        self._grove_assert_consult_compliance()
        if self.grove_fulfillment == "pickup":
            raise UserError(f"{self.name}: farm-pickup orders buy no shipping label.")
        if self.grove_tracking_numbers:
            raise UserError(f"{self.name} already has tracking; clear the label fields to re-record.")
        tracking = (tracking_number or "").strip()
        if not shippo_client.is_valid_tracking(tracking):
            raise UserError(f"{self.name}: {tracking!r} is not a valid tracking number.")
        carrier_key = self._grove_infer_carrier(tracking, fallback=carrier)
        if not carrier_key:
            raise UserError(f"{self.name}: could not determine the carrier for {tracking!r}; pick UPS or USPS.")
        try:
            cost = round(float(actual_cost or 0.0), 2)
        except (TypeError, ValueError):
            raise UserError(f"{self.name}: actual shipping cost {actual_cost!r} is not a number.")
        if cost < 0:
            raise UserError(f"{self.name}: actual shipping cost cannot be negative.")
        stage = self.grove_fulfillment_stage
        # label_purchased is legal only from awaiting_label (a paid ship order) or
        # wave_assigned (a deposit order whose wave opened). Reject anything else
        # VISIBLY — a deposit_paid order must be assigned to a wave FIRST.
        if stage not in ("awaiting_label", "wave_assigned"):
            raise UserError(f"{self.name}: not awaiting a label (stage {stage}); assign it to a ship wave first.")
        service_token = service or ("ups_ground" if carrier_key == "UPS" else "usps_ground_advantage")
        # Advance the watermark BEFORE writing grove_delivery_status: setting the
        # status to label_purchased first would make the derived stage already
        # label_purchased and _grove_advance_state would no-op (no watermark, no
        # chatter note) — the same ordering import_tracking relies on.
        self._grove_advance_state("label_purchased", source="hand_label")
        self.write(
            {
                "grove_tracking_numbers": tracking,
                "grove_shipping_carriers": carrier_key,
                "grove_shipping_services": service_token,
                "grove_label_urls": "",  # label prints from Pirate Ship, not stored here
                "grove_actual_shipping_cost": cost,
                "grove_delivery_status": "label_purchased",
            }
        )
        return True

    def _grove_other_order_with_tracking(self, tracking):
        """The first other live order in this company carrying exactly this tracking
        number, or an empty recordset. Matched per number, so a number that merely
        contains this one does not count. A cancelled order's label is dead, so it
        does not count either; Odoo's own cancel leaves the Grove stage as it was,
        which is why both are excluded."""
        self.ensure_one()
        return (
            self.sudo()
            .search(
                [
                    ("id", "!=", self.id),
                    ("company_id", "=", self.company_id.id),
                    ("state", "!=", "cancel"),
                    ("grove_fulfillment_stage", "!=", "cancelled"),
                    ("grove_tracking_numbers", "ilike", tracking),
                ]
            )
            .filtered(lambda o: tracking in (o.grove_tracking_numbers or "").split())[:1]
        )

    def action_grove_replace_label(
        self, tracking_number, carrier=None, actual_cost=None, service=None, source="hand_label"
    ):
        """Swap the order's label for a new one: a reprint, or a re-buy after the
        first label was refunded in Pirate Ship.

        Pirate Ship refunds and reprints never reach Odoo on their own, so without
        this the order kept the dead tracking number and the carrier poll watched a
        label that would never move. The fulfilment stage and delivery status are
        left alone (the parcel's progress is whatever it is); the poll restarts on
        the new label from today, and the chatter keeps the old number for the
        record. Returns False when the number is already the order's label (a
        re-import), True when it was replaced. Raises ``UserError`` on a pickup
        order, an order with no label yet (record it instead), an order past the
        point a label can change (anything but label purchased or shipped, so an
        old export row cannot overwrite a finished order), a bad tracking number,
        or a number already on a different order."""
        self.ensure_one()
        if self.grove_fulfillment == "pickup":
            raise UserError(f"{self.name}: farm-pickup orders buy no shipping label.")
        if not self.grove_tracking_numbers:
            raise UserError(f"{self.name} has no label yet; record it as a new label instead.")
        if self.grove_fulfillment_stage not in ("label_purchased", "shipped"):
            raise UserError(f"{self.name}: its label can't be replaced at stage {self.grove_fulfillment_stage}.")
        tracking = (tracking_number or "").strip()
        if not shippo_client.is_valid_tracking(tracking):
            raise UserError(f"{self.name}: {tracking!r} is not a valid tracking number.")
        current = (self.grove_tracking_numbers or "").split()
        if current == [tracking]:
            return False
        other = self._grove_other_order_with_tracking(tracking)
        if other:
            raise UserError(f"{self.name}: {tracking} is already the label on {other.name}.")
        carrier_key = self._grove_infer_carrier(tracking, fallback=carrier)
        if not carrier_key:
            raise UserError(f"{self.name}: could not determine the carrier for {tracking!r}; pick UPS or USPS.")
        vals = {
            "grove_tracking_numbers": tracking,
            "grove_shipping_carriers": carrier_key,
            "grove_shipping_services": service or ("ups_ground" if carrier_key == "UPS" else "usps_ground_advantage"),
            "grove_label_urls": "",
            "grove_label_purchased_at": fields.Datetime.now(),
            "grove_carrier_poll_stopped": False,
            "grove_carrier_exception_noted": False,
        }
        if actual_cost is not None:
            try:
                cost = round(float(actual_cost), 2)
            except (TypeError, ValueError):
                raise UserError(f"{self.name}: actual shipping cost {actual_cost!r} is not a number.")
            if cost < 0:
                raise UserError(f"{self.name}: actual shipping cost cannot be negative.")
            vals["grove_actual_shipping_cost"] = cost
        old = ", ".join(current)
        self.write(vals)
        self.message_post(
            body=f"Label replaced ({source}): {old} → {tracking} ({carrier_key}). The old label is no longer tracked."
        )
        return True

    def action_grove_record_historical_label(
        self, tracking_number, carrier=None, actual_cost=0.0, service=None, label_date=None, delivered=True
    ):
        """Record a label that was bought AND shipped (usually delivered) by hand
        WEEKS AGO, for the one-time legacy reconcile (GOL-3091, split from GOL-3083).

        This is deliberately NOT the vanilla hand-label flow. ``action_grove_record_hand_label``
        lands the order at ``label_purchased`` and the normal ship path then fires
        the branded shipment email + runs ship-time settlement — the exact harm
        GOL-3083 is about (four customers were re-emailed a tracking notice for an
        order delivered weeks earlier, and a card could be re-settled). A legacy
        order has already run its course offline, so recording its historical label
        must be silent: stamp the tracking/carrier/cost, walk the fulfilment
        watermark straight to ``delivered`` (or ``shipped``) through
        ``_grove_advance_state`` — which only writes internal chatter, never the
        customer email — and skip settlement entirely. The customer shipment email
        lives in ``_operator_mark_shipped`` (the controller orchestration), which we
        never call here, so "no customer email" holds by construction rather than by
        a notify flag threaded through the live ship path.

        ``label_date`` (a datetime / ``fields.Datetime``-parseable value) stamps
        ``grove_label_purchased_at`` to when the label was actually bought so the
        carrier poll's 30-day stop and any audit stay honest; when absent it falls
        back to now(). Validation mirrors ``action_grove_record_hand_label`` and
        raises ``UserError`` so the wizard surfaces it visibly. Returns True."""
        self.ensure_one()
        # No consult-compliance assert and no settlement here: the order already
        # delivered offline, so there is nothing fresh to ship or capture — this is
        # a records-only backfill. Re-asserting/settling weeks later is exactly the
        # money/notification harm this reconcile exists to avoid.
        if self.grove_fulfillment == "pickup":
            raise UserError(f"{self.name}: farm-pickup orders buy no shipping label.")
        if self.grove_tracking_numbers:
            raise UserError(f"{self.name} already has tracking; clear the label fields to re-record.")
        tracking = (tracking_number or "").strip()
        if not shippo_client.is_valid_tracking(tracking):
            raise UserError(f"{self.name}: {tracking!r} is not a valid tracking number.")
        carrier_key = self._grove_infer_carrier(tracking, fallback=carrier)
        if not carrier_key:
            raise UserError(f"{self.name}: could not determine the carrier for {tracking!r}; pick UPS or USPS.")
        try:
            cost = round(float(actual_cost or 0.0), 2)
        except (TypeError, ValueError):
            raise UserError(f"{self.name}: actual shipping cost {actual_cost!r} is not a number.")
        if cost < 0:
            raise UserError(f"{self.name}: actual shipping cost cannot be negative.")
        stage = self.grove_fulfillment_stage
        if stage not in ("awaiting_label", "wave_assigned"):
            raise UserError(f"{self.name}: not awaiting a label (stage {stage}); assign it to a ship wave first.")
        service_token = service or ("ups_ground" if carrier_key == "UPS" else "usps_ground_advantage")
        # Stamp the historical label date BEFORE advancing: _grove_advance_state
        # only now()-stamps grove_label_purchased_at when it is still unset, so
        # pre-setting it preserves the real purchase date from the export.
        if label_date:
            self.grove_label_purchased_at = label_date
        # Walk the legal machine: awaiting_label/wave_assigned -> label_purchased ->
        # shipped -> (delivered). Every hop is a _grove_advance_state call, which
        # posts internal chatter only — no customer email, no settlement — so a
        # legacy order lands silently out of the eligible pool.
        self._grove_advance_state("label_purchased", source="historical_reconcile")
        self.write(
            {
                "grove_tracking_numbers": tracking,
                "grove_shipping_carriers": carrier_key,
                "grove_shipping_services": service_token,
                "grove_label_urls": "",  # label printed from Pirate Ship, not stored here
                "grove_actual_shipping_cost": cost,
                "grove_delivery_status": "label_purchased",
            }
        )
        self._grove_advance_state("shipped", source="historical_reconcile")
        if delivered:
            self._grove_advance_state("delivered", source="historical_reconcile")
        self.message_post(
            body=(
                "Historical label reconciled from the Pirate Ship Shipments export (GOL-3091): "
                f"{carrier_key} {tracking}, ${cost:.2f}, landed at "
                f"{'delivered' if delivered else 'shipped'}. "
                "No customer email was sent and the balance was NOT auto-settled "
                "(records-only backfill of an order already shipped by hand)."
            )
        )
        return True

    def _grove_mark_shipped_and_settle(self, operator=None):
        """Model entry point for the Odoo "Mark shipped" server action (GOL-2895).

        Runs the SAME orchestration as the Discord-bridge endpoint so the ship
        flow never depends on Discord being wired: the canonical GOL-1981 shipped
        transition + ship-time settlement (GOL-2053) + exactly one branded
        shipment email. Deferred import breaks the controller→models load cycle,
        mirroring ``_grove_settle_at_ship``. Refuses (``UserError``) an order that
        would ship with no tracking number, the same rule the endpoint enforces;
        an order the shipped transition would not move still falls through to its
        no-op. Returns ``_operator_mark_shipped``'s
        ``{"newly_shipped": bool, "settlement": <status> | None}``."""
        self.ensure_one()
        from ..controllers.main import _operator_mark_shipped

        if self._grove_ship_needs_tracking():
            raise UserError(f"{self.name} has no tracking number. Record its label first, then mark it shipped.")
        return _operator_mark_shipped(self.env, self, actor=operator, source="operator")

    def _grove_ship_needs_tracking(self):
        """True when marking this order shipped would really move it to shipped
        but it has no tracking number. Pickup and every stage the transition
        ignores stay no-ops."""
        self.ensure_one()
        return (
            self.grove_fulfillment != "pickup"
            and self.grove_fulfillment_stage in self._GROVE_TRANSITIONS["shipped"]
            and not (self.grove_tracking_numbers or "").strip()
        )

    def _grove_mark_selection_shipped(self, operator=None):
        """Entry for the Odoo "Mark shipped" server action on a multi-selection.

        Checks every order before any ships. Each ship charges and emails, and a
        ``UserError`` part way through would roll the whole request back, losing
        the record of charges that really happened and re-sending the email on a
        re-run. So anything the loop would raise on refuses the selection up front
        in one ``UserError`` naming every order. Returns one
        ``_grove_mark_shipped_and_settle`` result per order."""
        problems = []
        for order in self:
            # An order the shipped transition would not move stays a no-op below.
            would_ship = order.grove_fulfillment_stage in self._GROVE_TRANSITIONS["shipped"]
            if order._grove_consult_compliance_missing():
                problems.append(f"{order.name}: its compliance check is not recorded")
            elif would_ship and order.state == "cancel":
                problems.append(f"{order.name}: it is cancelled")
            elif would_ship and order.grove_hold_until:
                until = order.grove_hold_until
                problems.append(f"{order.name}: on hold until {until:%b} {until.day}, {until.year}")
            elif order._grove_ship_needs_tracking():
                problems.append(f"{order.name}: no tracking number")
        if problems:
            raise UserError("Nothing was marked shipped. Fix these orders first:\n" + "\n".join(problems))
        return [order._grove_mark_shipped_and_settle(operator=operator) for order in self]

    def grove_should_send_shipment_email(self):
        """Predicate the Phase 3 shipment notification consumes: a shipment
        email is owed for ship + preorder orders, NEVER for farm pickup. Belt
        and suspenders — a pickup order also never reaches the 'shipped' state
        (action_grove_mark_shipped refuses it), so pickup is doubly guarded."""
        self.ensure_one()
        return self.grove_fulfillment != "pickup"

    def _preorder_variant_id_set(self):
        """Variant ids on this order charged as a preorder deposit (GOL-1982).

        A preorder consumes a per-variant ``preorder_cap`` (GOL-1671), never
        on-hand stock, and owes no shipping label at order time (GOL-1933 guard).
        Two paths consult this set: the oversell webhook (controllers/main.py),
        which excludes preorder lines from its on-hand check unconditionally, and
        ``action_buy_shipping_labels``, which excludes them only while the ship
        wave is still closed (once wave_assigned they pack — see there). Parsing
        lives here so both paths share one source of truth for "is this a preorder
        line" instead of re-deriving it from the comma-joined field independently.
        """
        self.ensure_one()
        ids = set()
        for raw in (self.grove_preorder_variant_ids or "").split(","):
            raw = raw.strip()
            if raw.isdigit():
                ids.add(int(raw))
        return ids

    def _persist_label_result(self, vals):
        """Write label results through an independent cursor so they survive
        the request-transaction rollback that follows a raised UserError.
        Money spent at Shippo must never be unrecorded in Odoo."""
        self.ensure_one()
        with self.env.registry.cursor() as cr:
            self.with_env(self.env(cr=cr)).write(vals)

    def _wave_hold_reason(self, today, ignore_ship_window=False):
        """Why a chosen-wave pre-order cannot get a label on ``today``, else None.

        Only orders with a stored ``grove_ship_wave`` and a known zone are held
        (an order without a wave keeps the legacy gate). The hold lasts until
        ``today`` is inside the chosen wave's ship window for the order's zone,
        using the same admin calendar override as checkout. When the hold cannot
        be computed (no zone, or the zone is missing from the calendar) this
        returns None and the dormancy check in the caller is the fallback.

        ``ignore_ship_window`` is the spring batch build's 5-day allowance: a
        spring order is not held while ``today`` is inside its zone's
        ``spring_build_window``. Only that build passes it."""
        self.ensure_one()
        if not self.grove_ship_wave or not self.grove_usda_zone:
            return None
        from ..controllers.main import _parse_calendar_override

        calendar = merge_calendar_override(_parse_calendar_override(self.env))
        try:
            waves = preorder_waves(int(self.grove_usda_zone), today, calendar)
        except (KeyError, ValueError):
            _logger.warning(
                "%s: zone %s missing from the shipping calendar; wave hold skipped, dormancy gate applies",
                self.name,
                self.grove_usda_zone,
            )
            return None
        wave = next((w for w in waves if w["wave"] == self.grove_ship_wave), None)
        if wave is None:
            return None
        if ignore_ship_window and self.grove_ship_wave == "spring":
            date_open, date_close = spring_build_window(int(self.grove_usda_zone), today, calendar)
            if date_open <= today <= date_close:
                return None
        (sm, sd), (em, ed) = wave["ship_window"]
        t = (today.month, today.day)
        inside = (sm, sd) <= t <= (em, ed) if (sm, sd) <= (em, ed) else t >= (sm, sd) or t <= (em, ed)
        if inside:
            return None
        return (
            f"this order is in the {self.grove_ship_wave} wave, which ships "
            f"{sm}/{sd} to {em}/{ed} for zone {self.grove_usda_zone}; no label until then."
        )

    def _grove_pack_for_label(self, ignore_ship_window=False):
        """Carrier-neutral shipment plan for ONE order: ``(address, plan, mode)``.

        The eligibility gate (preorder wave still closed → skip those lines;
        dormancy window; unpriceable destination; non-integer qty) plus the Box
        Engine v2 packing that used to live inline in ``action_buy_shipping_labels``
        (Shippo), factored out so the Pirate Ship label batch (GOL-2271) and the
        legacy Shippo buy plan the SAME boxes at the SAME weights — the boxes
        bought are always the boxes the order was charged for. Raises ``UserError``
        with a human reason when the order cannot ship a label yet; the batch
        builder catches that to SKIP the order, the Shippo action re-raises it to
        the operator. ``address`` is Shippo-shaped (``street1``/``street2``/``zip``)
        because ``build_shipment_payload`` consumes it verbatim; the batch CSV
        builder maps those keys to its own column names.

        ``ignore_ship_window`` is passed only by the spring batch build, once the
        build is inside the zone's ``spring_build_window``: the wave then counts
        as open up to 5 days before its ship start. Single-order paths never
        pass it."""
        self.ensure_one()
        # Preorder lines owe no label UNTIL their ship wave opens.
        # grove_preorder_variant_ids is the permanent order-time record of
        # which variants were charged as a deposit — it is never cleared, so
        # skipping on it unconditionally would strand a preorder forever (it
        # could never ship). action_grove_assign_wave (-> wave_assigned) is
        # the signal the wave has opened and those lines rejoin the ship path
        # (label_purchased is a legal move from wave_assigned). So exclude
        # preorder lines only while the wave is still closed; once it is open
        # they pack.
        skip_preorder_ids = (
            set()
            if ignore_ship_window or self.grove_fulfillment_stage == "wave_assigned"
            else self._preorder_variant_id_set()
        )
        today = fields.Date.context_today(self)
        wave_hold = (
            self._wave_hold_reason(today, ignore_ship_window=ignore_ship_window)
            if self.grove_fulfillment_stage != "wave_assigned"
            else None
        )
        if wave_hold:
            raise UserError(f"{self.name}: {wave_hold}")
        partner = self.partner_shipping_id
        address = {
            "name": partner.name,
            "street1": partner.street or "",
            "street2": partner.street2 or "",
            "city": partner.city or "",
            "state": partner.state_id.code or "",
            "zip": partner.zip or "",
            "country": "US",
            "email": partner.email or "",
            # USPS Ground Advantage wants a recipient contact too; pass the
            # partner's phone so a USPS label isn't left thin on delivery-contact
            # info (GOL-1906). NB: res.partner has no `mobile` field in Odoo 19
            # (removed in 18.0), so referencing it AttributeErrors on any
            # phone-less partner — `phone` only.
            "phone": partner.phone or "",
        }

        # Validate all lines and pack BEFORE the caller buys/exports anything, so
        # a bad quantity on line N never causes a partial batch on one order.
        items: list[tuple[str, int, float]] = []  # (tier, length_class, qty)
        for line in self.order_line:
            if line.display_type or not line.product_id:
                continue
            tmpl = line.product_id.product_tmpl_id
            if tmpl.type == "service":  # skip the shipping-charge line itself
                continue
            if line.product_id.id in skip_preorder_ids:
                # Pre-wave preorder line: consumes preorder_cap, not on-hand,
                # and owes no label yet (GOL-1982 / GOL-1933) — never pack it,
                # even on a bareroot (shippable-tier) variant. The label is
                # bought later, when the wave opens and the balance is charged
                # (at which point skip_preorder_ids is empty and it packs).
                continue
            tier = line.product_id.grove_effective_shipping_tier or "potted"
            qty = line.product_uom_qty
            if qty != int(qty):
                raise UserError(
                    f"{self.name}: line '{line.product_id.display_name}' has "
                    f"non-integer quantity {qty}; trees pack per whole unit."
                )
            items.append((tier, int(tmpl.grove_tree_length or "20"), qty))
        if not items:
            # Nothing shippable remains — the order is all-preorder with its
            # wave still closed (or has no real product lines). No on-hand pool
            # is decremented and no label is owed; refuse rather than silently
            # "succeed" with zero labels. Once the wave opens (wave_assigned) the
            # preorder lines pack and this branch is not reached.
            raise UserError(
                f"{self.name}: no shippable lines — all preorder (wave not open) or pickup, no label is owed."
            )
        reason = unshippable_reason(items)
        if reason:
            raise UserError(f"{self.name}: {reason}")
        # Dormancy window is Odoo-editable (GOL-1906, Josh 2026-09-07) — read it
        # from config here and inject, so the label gate tracks the same dates
        # the storefront quotes. A malformed param raises out of
        # `dormancy_window`, failing closed rather than shipping an
        # underpriced/heavier-than-quoted label off a bad window.
        window = dormancy_window(self.env)
        # Seasonal gate (GOL-1906; RELAXED by Josh ruling 2026-10-02 on GOL-2895).
        # A bareroot tree only gets a DORMANT-weight label inside the nursery
        # dormancy window. But Josh ruled that an order placed ON OR BEFORE the
        # season cutover (grove_headless.deposit_cutover_md, default Oct 15) may
        # ship NOW as peat-and-bagged — the leafed box catalog — even outside the
        # window: the store is shipping peat-and-bagged this fall and buying labels
        # by hand. Only orders placed AFTER the cutover are held for the November
        # dormant wave, so the window gate applies to those alone. Key the decision
        # to the ORDER date + the existing cutover parameter (never a new hardcoded
        # date), reusing the same `_after_deposit_cutover` the deposit rule uses at
        # checkout so the two can never drift. `unshippable_reason` above already
        # cleared any pickup-only line, so every line here is bareroot; packing in
        # `packing_mode(today)` gives a leafed (peat-and-bagged) parcel now and a
        # dormant parcel in-window.
        #
        # Future (GOL-2895 item 3, filed as its own issue): a per-order "hold for
        # dormant bareroot wave" flag will let a customer opt a pre-cutover order
        # into the November wave. When it lands, OR it into `held_for_wave` and the
        # rest of this gate holds unchanged.
        from ..controllers.main import _after_deposit_cutover

        order_dt = self.date_order or fields.Datetime.now()
        order_date = fields.Datetime.context_timestamp(self, order_dt).date()
        # An order that chose a wave is ALWAYS subject to the dormancy check (on
        # top of the wave-window hold above), never to the order-date cutover
        # heuristic.
        held_for_wave = True if self.grove_ship_wave else _after_deposit_cutover(self.env, order_date)
        if held_for_wave and not can_ship_bareroot(today, window):
            raise UserError(
                f"{self.name}: this order was placed after the season cutover, so its "
                "bareroot trees ship in the next dormant wave. Bareroot labels can only "
                "be bought inside the nursery dormancy window — assign it to that wave "
                "and buy the label then."
            )
        mode = packing_mode(today, window)
        plan = pack_for_state(address["state"], items, mode)
        if plan is None:
            raise UserError(
                f"{self.name}: cannot plan boxes for '{address['state']}' — "
                "destination or a line is outside the configured rate table."
            )
        return address, plan, mode

    def action_buy_shipping_labels(self):
        """Buy one least-cost ground label per PACKED BOX via Shippo (Box Engine
        v2: the same packer that priced the order plans the labels, so the boxes
        bought are the boxes charged). Each box races UPS Ground vs USPS Ground
        Advantage and buys the cheaper, transit-guarded (GOL-1906); the carrier
        that won is persisted per box. Idempotent-ish: refuses to run twice on
        an order that already has tracking numbers.

        NB (GOL-2271): the Pirate Ship batch flow supersedes this Shippo buy path
        as the label channel; this action + ``SHIPPO_API_KEY`` are removed when
        sub-project C retires Shippo entirely (spec §C). Kept meanwhile so the
        tested Shippo path stays live during the transition."""
        api_key = os.environ.get("SHIPPO_API_KEY", "")
        if not api_key:
            raise UserError("SHIPPO_API_KEY is not configured on this server.")
        for order in self:
            # Consult-built backstop (GOL-3007): this path buys the label AND
            # settles the balance right after, so refuse both for a consult mix
            # with no recorded compliance check before any money is spent.
            order._grove_assert_consult_compliance()
            if order.grove_tracking_numbers:
                raise UserError(f"{order.name} already has labels; clear fields to re-buy.")
            address, plan, mode = order._grove_pack_for_label()
            purchase_plan: list[tuple[dict, str]] = []  # (payload, box_id) per box
            for pb in plan:
                purchase_plan.append(
                    (
                        shippo_client.build_shipment_payload(address, pb.box_id, pb.count, mode, tier=pb.tier),
                        pb.box_id,
                    )
                )

            # ── Pass 2: buy labels, persisting after each success ──────────
            # Each label is committed through an independent cursor immediately
            # after purchase, so money spent at Shippo is recorded even if a
            # subsequent label fails and the request transaction rolls back.
            tracking, labels, carriers, services = [], [], [], []
            actual_cost = 0.0  # summed Shippo label `amount` — the REAL shipping cost
            try:
                for payload, _box_id in purchase_plan:
                    # mode-aware transit ceiling (Josh 2026-09-09): leafed trees
                    # tolerate <=3 transit days, dormant <=7 — see MAX_TRANSIT_DAYS.
                    result = shippo_client.buy_cheapest_ground_label(api_key, payload, mode=mode)
                    tracking.append(result["tracking_number"])
                    labels.append(result["label_url"])
                    carriers.append(result.get("carrier") or "")
                    services.append(result.get("servicelevel") or "")
                    # Shippo returns `amount` as a decimal string; treat a
                    # missing/garbage amount as 0 rather than crash a purchased
                    # label — settlement under-bills, never fails, on bad data.
                    try:
                        actual_cost += float(result.get("amount") or 0.0)
                    except (TypeError, ValueError):
                        _logger.warning(
                            "Shippo label on %s returned unparseable amount %r; treating as 0",
                            order.name,
                            result.get("amount"),
                        )
                    order._persist_label_result(
                        {
                            "grove_tracking_numbers": "\n".join(tracking),
                            "grove_label_urls": "\n".join(labels),
                            "grove_shipping_carriers": "\n".join(carriers),
                            "grove_shipping_services": "\n".join(services),
                            "grove_actual_shipping_cost": actual_cost,
                            "grove_delivery_status": "label_purchased",
                        }
                    )
            except shippo_client.ShippoError as exc:
                if tracking:
                    # Labels already bought (and individually persisted above);
                    # mark partial so the idempotency guard surfaces the problem.
                    _logger.error(
                        "Shippo partial purchase on %s: bought tracking numbers %s before failure: %s",
                        order.name,
                        tracking,
                        exc,
                    )
                    order._persist_label_result(
                        {
                            "grove_tracking_numbers": "\n".join(tracking),
                            "grove_label_urls": "\n".join(labels),
                            "grove_shipping_carriers": "\n".join(carriers),
                            "grove_shipping_services": "\n".join(services),
                            "grove_actual_shipping_cost": actual_cost,
                            "grove_delivery_status": "partial_purchase",
                        }
                    )
                raise UserError(
                    f"{order.name}: label purchase failed after {len(tracking)} "
                    f"label(s) bought (recorded on the order): {exc}"
                ) from exc

            # All labels bought: advance the fulfilment watermark (GOL-1981).
            # For a preorder the watermark is 'wave_assigned' and this is the
            # step back onto the ship path; for a plain ship order it makes the
            # label milestone authoritative rather than derived from the
            # separately-committed grove_delivery_status. Idempotent + legal
            # from either awaiting_label or wave_assigned.
            order._grove_advance_state("label_purchased", source="shippo")

            # Every box is bought and the ACTUAL shipping cost is known, so the
            # deferred balance (tree prices + real shipping + recomputed WV tax)
            # can settle off-session now (GOL-2053). Best-effort by contract: a
            # decline or gateway error must NEVER roll back the labels we just
            # paid Shippo for — settle_order_at_ship swallows its own failures
            # into grove_checkout_status + a dunning path.
            order._grove_settle_at_ship()

        return True

    # ── $0 advice-only planting consult (GOL-3381, spec D) ──────────────────
    CONSULT_PRODUCT_XMLID = "grove_headless.product_planting_consult"
    GROVE_CONSULT_THRESHOLD_PARAM = "grove_headless.consult_threshold"
    GROVE_CONSULT_THRESHOLD_DEFAULT = 500.0

    def _grove_consult_template(self):
        """The $0 planting-consult service template (spec D.1), or an empty
        recordset when the data record is absent (a minimal DB before the data
        file loads). env.ref caches the lookup."""
        return self.env.ref(self.CONSULT_PRODUCT_XMLID, raise_if_not_found=False) or self.env["product.template"]

    def _grove_consult_threshold(self):
        """Goods subtotal (after promotions, before shipping and tax) at or above
        which the free consult is offered — grove_headless.consult_threshold,
        default $500 (spec D.2). Set it to 0 to switch the subtotal offer off
        without a deploy (kill switch). A non-numeric value falls back to the
        default rather than crashing the quote/checkout path."""
        raw = (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param(self.GROVE_CONSULT_THRESHOLD_PARAM, self.GROVE_CONSULT_THRESHOLD_DEFAULT)
        )
        try:
            return float(raw)
        except (TypeError, ValueError):
            return self.GROVE_CONSULT_THRESHOLD_DEFAULT

    @api.depends("order_line.product_template_id")
    def _compute_grove_consult_requested(self):
        consult = self._grove_consult_template()
        for order in self:
            order.grove_consult_requested = bool(consult) and any(
                line.product_template_id == consult for line in order.order_line
            )

    @api.depends("grove_planner_plan")
    def _compute_grove_planner_plan_display(self):
        for order in self:
            plan = order.grove_planner_plan if isinstance(order.grove_planner_plan, dict) else {}
            order.grove_planner_plan_url = plan.get("url") or False
            order.grove_planner_plan_summary = order._grove_planner_plan_summary(plan) if plan else False

    def _grove_planner_plan_summary(self, plan):
        """One-line-per-fact readable rendering of a carried planner plan for the
        order form (spec C.4). Best-effort: resolves line template names when the
        ids still exist, falls back to the raw id otherwise, and never raises on a
        malformed payload."""
        self.ensure_one()
        facts = []
        for key in ("track", "subgoal", "zone", "state", "site", "timing"):
            value = plan.get(key)
            if value not in (None, "", []):
                facts.append(f"{key.capitalize()}: {value}")
        bits = []
        if facts:
            bits.append(" · ".join(facts))
        lines = plan.get("lines") or []
        if isinstance(lines, list) and lines:
            rendered = []
            for entry in lines:
                if not isinstance(entry, dict):
                    continue
                tmpl_id = entry.get("id")
                qty = entry.get("qty")
                name = None
                if isinstance(tmpl_id, int):
                    tmpl = self.env["product.template"].browse(tmpl_id).exists()
                    name = tmpl.name if tmpl else None
                rendered.append(f"{qty}x {name or ('#' + str(tmpl_id))}")
            if rendered:
                bits.append("Lines: " + ", ".join(rendered))
        return "\n".join(bits) if bits else False

    def _grove_consult_eligible(self):
        """True when this order qualifies for the $0 planting-consult line
        (spec D.2): a line already carries a grove_consult_built mix (how every
        agroforestry plan arrives), OR the goods subtotal after promotions and
        before shipping and tax is at or above grove_headless.consult_threshold.
        Threshold 0 disables the subtotal offer (kill switch); the consult-built
        path is independent of it. The $0 consult line itself contributes nothing
        to the subtotal, so its presence never changes eligibility."""
        self.ensure_one()
        if any(line.product_template_id.grove_consult_built for line in self.order_line if line.product_template_id):
            return True
        threshold = self._grove_consult_threshold()
        if threshold <= 0:
            return False
        net = round(promotions.goods_subtotal(self) - promotions.reward_magnitude(self), 2)
        return net >= threshold

    # ── Consult-built mix compliance backstop (GOL-3007) ────────────────────
    # The $10 deposit on a consult-built SKU (134/135) is taken at checkout long
    # before the species list exists, so the checkout taxon gate fail-safe-blocks
    # the regulated states for it (GOL-2971) — the box isn't built yet. The real
    # control is a HUMAN check at mix-build time, run by Wesley against the
    # carve-out table and written up as an SOP (GOL-2981). This is its system
    # backstop: an order carrying a consult-built line cannot settle its balance
    # or ship until that check is recorded on grove_substitution_note. Ordering:
    # check → record → charge the balance → ship. Money/ship is the forcing
    # function. Additive to checkout (GOL-3007 §5): this never touches the taxon
    # gate and a filled-in note never influences the checkout evaluation.
    GROVE_CONSULT_COMPLIANCE_MSG = (
        "Compliance check required before invoicing a consult-built mix. Record the "
        "species check in 'Compliance check / substitutions' on this order — "
        "destination state, species list checked against the carve-outs, any "
        "substitutions, and who cleared it. See the SOP in the product's Internal Notes."
    )

    def _grove_consult_compliance_missing(self):
        """True when this order owes a mix-build compliance check it has not got
        (GOL-3007): it carries at least one ``grove_consult_built`` line and
        ``grove_substitution_note`` is empty or whitespace. The single predicate
        the raising gate (operator ship-commit actions) and the non-raising hold
        (settlement / bulk reconcile / retry cron) both read, so "is this a
        consult mix with no recorded check" is decided in exactly one place."""
        self.ensure_one()
        if (self.grove_substitution_note or "").strip():
            return False
        return any(line.product_template_id.grove_consult_built for line in self.order_line if line.product_template_id)

    def _grove_assert_consult_compliance(self):
        """Hard gate for the operator-facing ship-commit actions (GOL-3007): raise
        ``UserError`` (the message read by Wesley mid-task, not an engineer) when
        the order is a consult-built mix with no recorded compliance check, so no
        label is bought and the balance is never charged until the check exists.
        A no-op for every non-consult order and for a consult order whose note is
        filled, so the common path is untouched."""
        self.ensure_one()
        if self._grove_consult_compliance_missing():
            raise UserError(self.GROVE_CONSULT_COMPLIANCE_MSG)

    # Config flag that arms the GOL-3019 deposit-time deferral. Default-absent =
    # off: deposit-time blocking stays until it is explicitly set True (the CEO
    # money-flow GO, done after 1.63.0 + grove_consult_built are live on prod).
    # Flipping it back to False restores deposit-time blocking with no data
    # migration (GOL-3019 AC5).
    GROVE_CONSULT_DEFERRAL_PARAM = "grove_headless.consult_deferral_enabled"

    def _grove_consult_deferral_armed(self):
        """GOL-3019 §3 self-guard. The deposit-time deferral for a consult-built
        mix is honest ONLY while the GOL-3007 ship-commit assert is live to
        catch the mix at ship time; without it the deferral would be a third
        silent hole in the gate. Returns True iff BOTH:

          (a) the reversibility flag ``grove_headless.consult_deferral_enabled``
              is set (one config param flips the whole feature back to
              deposit-time blocking — AC5), AND
          (b) the GOL-3007 assert is actually present on this record at runtime,

        so a code rollback that drops ``_grove_assert_consult_compliance`` makes
        this return False, re-arming the deposit-time fail-safe — a 3007 revert
        can never silently open a regulated state."""
        self.ensure_one()
        if not callable(getattr(self, "_grove_assert_consult_compliance", None)):
            return False
        enabled = self.env["ir.config_parameter"].sudo().get_param(self.GROVE_CONSULT_DEFERRAL_PARAM, "False")
        return str(enabled).strip().lower() in ("1", "true", "yes", "on")

    def _grove_record_consult_deferral(self, state_code, excluded_taxa):
        """Record — never imply — that a consult-built mix took its $10 deposit
        into ``state_code`` with the taxon-level compliance decision deferred to
        mix time (GOL-3019 AC2/AC4). Sets the audit fields and posts a chatter
        line naming the destination and the taxa constrained there, so Wesley
        reads the constraint at consult time without asking anyone.

        Deliberately does NOT write grove_substitution_note: that field is the
        key the GOL-3007 ship-commit gate reads, so writing it here would
        satisfy _grove_assert_consult_compliance and let the order settle / ship
        with no human check (AC2 forbids it). The deferral and the ship-commit
        gate stay on separate surfaces on purpose."""
        self.ensure_one()
        self.grove_consult_compliance_deferred = True
        self.grove_consult_deferred_state = state_code
        taxa = ", ".join(excluded_taxa) if excluded_taxa else "none for this state"
        self.message_post(
            body=(
                "⏸️ <b>Consult compliance deferred</b> (GOL-3019). Deposit taken for a "
                f"consult-built mix shipping to <b>{state_code or '?'}</b>. "
                f"Constrained taxa for this state: <b>{taxa}</b>. Agree a compliant species "
                "list with the customer, then record the check in 'Compliance check / "
                "substitutions' before the balance can be charged or the order shipped."
            )
        )

    def _grove_settle_at_ship(self):
        """Capture the deferred preorder balance off-session at ship time.

        Thin model entry point over the controller's settlement engine (which
        owns the Stripe/tenant/tax/notify helpers). Deferred import breaks the
        controller→models load cycle. Never raises: the caller has already
        shipped, so a settlement failure is recorded, not fatal."""
        self.ensure_one()
        from ..controllers.main import settle_order_at_ship

        try:
            return settle_order_at_ship(self.env, self)
        except Exception:  # noqa: BLE001 — settlement must never fail the ship
            _logger.exception("Ship-time settlement crashed for %s", self.name)
            # An unexpected crash may have straddled the Stripe charge, so the
            # outcome is UNKNOWN: park the order retryable and flag it to reconcile
            # before any retry can charge, instead of silently stranding it in
            # deposit_paid where the retry cron would never select it (GOL-3011).
            # Only move a not-yet-settled order (never clobber a settled one). Guard
            # the write: if the crash aborted the DB transaction this cannot run, and
            # settlement must never raise, so swallow a secondary failure.
            try:
                if self.grove_checkout_status in ("deposit_paid", "settlement_failed", "settlement_error"):
                    self.write({"grove_checkout_status": "settlement_error", "grove_settlement_reconcile": True})
            except Exception:  # noqa: BLE001 — best-effort; the ship must not fail on the bookkeeping write
                _logger.exception("Could not park %s as settlement_error after a settlement crash", self.name)
            return "settlement_error"

    # Exponential backoff (hours) between automatic settlement retries, indexed by
    # attempts already made (GOL-3011). The cron runs daily, so this only ever
    # DELAYS a retry past one day — it never retries faster than the cron fires.
    # Capped so a long-lived error still gets its daily poke.
    _SETTLEMENT_BACKOFF_HOURS = (0, 1, 6, 24)

    def _settlement_retry_due(self, now=None):
        """True when this order's backoff window since its last attempt has
        elapsed (GOL-3011). A never-attempted order (no timestamp) is always due."""
        self.ensure_one()
        last = self.grove_settlement_last_attempt
        if not last:
            return True
        attempts = self.grove_settlement_attempts or 0
        idx = min(attempts, len(self._SETTLEMENT_BACKOFF_HOURS) - 1)
        wait = self._SETTLEMENT_BACKOFF_HOURS[idx]
        now = now or fields.Datetime.now()
        return (now - last) >= timedelta(hours=wait)

    def _cron_retry_settlements(self):
        """Re-attempt every shipped-but-unsettled order that is still auto-retryable
        (GOL-2053 retry policy, extended by GOL-3011).

        Selects BOTH recoverable states: ``settlement_failed`` (a card decline — a
        later retry may clear a transient bank hold) and ``settlement_error`` (a
        known-not-charged rejection or an outcome-unknown gateway error — the
        reconcile-then-charge path in ``settle_order_at_ship`` makes the unknown
        case safe to re-run). Skips orders that need the customer
        (``authentication_required`` / SCA — an off-session retry can never
        succeed) and honours a per-order exponential backoff so a hard-stuck order
        is not re-hit every single day's run at full rate. Orders that have
        exhausted ``grove_headless.settlement_max_retries`` are left for manual
        re-trigger and stay in the ops queue via their Discord escalation.

        Settles one order per committed transaction so a crash on order N never
        rolls back the successful settlements of 1..N-1 — and the row lock inside
        ``settle_order_at_ship`` makes a cron retry safe to run concurrently with a
        manual ``Retry settlement`` on the same order (GOL-3011). A cancelled order is
        never retried. A held order is left out until it has shipped: a hold never
        charges anything by itself, but it must not strand the balance on plants the
        customer already has."""
        max_retries = int(self.env["ir.config_parameter"].sudo().get_param("grove_headless.settlement_max_retries", 3))
        stuck = self.sudo().search(
            [
                ("grove_checkout_status", "in", ("settlement_failed", "settlement_error")),
                ("grove_settlement_attempts", "<", max_retries),
                ("grove_settlement_needs_customer", "=", False),
                # Odoo's own cancel leaves the Grove stage alone, so check both.
                ("state", "!=", "cancel"),
                ("grove_fulfillment_stage", "!=", "cancelled"),
                # A hold never charges before the order ships; the retry picks it
                # up once released. Once the plants are gone an old hold is moot.
                "|",
                ("grove_hold_until", "=", False),
                ("grove_fulfillment_stage", "in", self._GROVE_OUT_THE_DOOR_STAGES),
            ]
        )
        now = fields.Datetime.now()
        # Odoo 19 dropped Registry.in_test_mode(); the test runner sets the
        # ``test_enable`` config flag for the whole process, which is exactly the
        # signal we want — skip the per-order commit below so a TestCursor stays
        # isolated and rolls back.
        in_test = bool(config["test_enable"])
        for order in stuck:
            if not order._settlement_retry_due(now=now):
                continue
            order._grove_settle_at_ship()
            # Commit per order so a later failure (or a crash on order N) cannot
            # unwind the successful settlements of 1..N-1 — each settled balance is a
            # real Stripe charge that must not be orphaned by a rollback. Skipped
            # under the test runner so a TransactionCase stays isolated/rolled back.
            if not in_test:
                self.env.cr.commit()

    def action_grove_retry_settlement(self):
        """Operator 'Retry settlement' server action (GOL-3011).

        The in-Odoo replacement for the odoo-shell ``_grove_settle_at_ship()``
        workaround: runs the SAME reconcile-then-charge path as the cron on every
        selected order and posts the outcome to the chatter, so Josh/Wesley can
        heal a failed or errored settlement from the order list/form. Callable on a
        shipped or collected order and on ``settlement_failed`` / ``settlement_error``
        orders; ``settle_order_at_ship`` is a no-op (``already_settled`` /
        ``not_applicable``) for anything with nothing to charge, so a stray
        multi-select selection is harmless. Idempotent and concurrency-safe against
        the cron via the row lock inside the settlement engine."""
        for order in self:
            # A retry an operator asked for must clear the SCA skip so it is tried
            # (the customer may have just completed authentication on the pay link).
            if order.grove_settlement_needs_customer:
                order.grove_settlement_needs_customer = False
            result = order._grove_settle_at_ship()
            order.message_post(body=f"Manual retry settlement → {result}.")
        return True

    # ── Carrier-tracking poll (GOL-2272, Pirate Ship C) ─────────────────────

    # How long to keep polling a shipped order before giving up and asking ops
    # to check it by hand. A ground package that has not delivered in 30 days is
    # lost or stuck, not in transit.
    _CARRIER_POLL_MAX_AGE = timedelta(days=30)

    # ir.config_parameter holding the UTC date (ISO) a carrier-health ops note
    # was last posted, so the "tracking OFF / failing" alert fires at most once
    # per day instead of every 2-hour poll (GOL-3681). Internal state, not an
    # operator knob — created on first write by set_param.
    _CARRIER_HEALTH_ALERT_PARAM = "grove_headless.carrier_health_alert_date"

    # Operator knob (GOL-3681, UPS-only launch): comma list of carrier keys to
    # mute, e.g. "USPS". A muted carrier never trips the daily missing-creds or
    # all-calls-failed ops note — the USPS keys can't be minted yet (COP sign-in
    # is wedged for Josh), so nagging daily would be noise. Its gap is still
    # reported, once a week, by the summary below so it never goes unseen.
    _CARRIER_POLL_MUTED_PARAM = "grove_headless.carrier_poll_muted"

    # ir.config_parameter holding the ISO year-week ("2026-W44") a muted-carrier
    # summary was last posted, so the weekly gap line fires at most once per ISO
    # week. Internal state, not an operator knob.
    _CARRIER_MUTED_SUMMARY_PARAM = "grove_headless.carrier_muted_summary_week"

    def _grove_tracking_pairs(self):
        """(carrier_key, tracking_number) pairs for this order's boxes, carrier
        folded to the canonical "UPS"/"USPS"/"" key. Index-aligned reads of
        grove_shipping_carriers / grove_tracking_numbers (GOL-1906), same pairing
        the shipment email uses — a box with no carrier yields "" and is skipped
        by the poll (no client to pick)."""
        self.ensure_one()
        trackings = (self.grove_tracking_numbers or "").splitlines()
        carriers = (self.grove_shipping_carriers or "").splitlines()
        pairs = []
        for i, number in enumerate(trackings):
            number = number.strip()
            if not number:
                continue
            raw = carriers[i] if i < len(carriers) else ""
            pairs.append((normalize_carrier(raw), number))
        return pairs

    def _cron_poll_carrier_tracking(self):
        """Cron entry point (grove_headless.poll_carrier_tracking, every 2 h).
        Never raises: any unexpected failure is logged and swallowed so a bad
        carrier response or a schema surprise can never wedge the scheduler."""
        try:
            self._poll_carrier_tracking()
        except Exception:  # noqa: BLE001 — the cron must never raise
            _logger.exception("Carrier-tracking poll crashed; swallowed so the cron survives")

    def _poll_carrier_tracking(self):
        """Poll UPS/USPS for every order still in flight and fold the carrier's
        status into the existing delivery-status email path (GOL-2272).

        Orders in `label_purchased`/`shipped` with tracking, not yet delivered,
        not past the poll cap. For each: pick the per-box client from the stored
        carrier, map the carrier status, and apply the LEAST-advanced box status
        through `_apply_delivery_status`, which emails each shipped/out-for-
        delivery/delivered notice once and advances the order to shipped then
        the terminal delivered (GOL-2429).
        An exception status posts a silent Discord ops note (once per order); the
        30-day cap posts one note and drops the order from the poll. Per-call
        errors are logged and skipped; three consecutive auth failures for a
        carrier post one ops alert and pause that carrier until the next run.

        Loud-when-broken (GOL-3681): at most once per UTC day, post an ops note
        when a carrier's credentials are absent while orders wait on it, or when
        every call for a carrier failed this run (non-auth). A carrier named in
        ``grove_headless.carrier_poll_muted`` is exempt from that daily note (the
        UPS-only launch mutes USPS until its keys can be minted); its untracked
        backlog is reported once a week instead. Stale-label email suppression
        lives in ``_apply_delivery_status`` (the carrier_poll source gate), so
        turning the creds on can never blast the backlog by email."""
        from ..controllers.main import _apply_delivery_status, _notify_discord

        clients = carrier_tracking.build_clients()

        orders = self.sudo().search(
            [
                ("grove_fulfillment_stage", "in", ("label_purchased", "shipped")),
                ("grove_tracking_numbers", "!=", False),
                ("grove_delivery_status", "!=", "delivered"),
                ("grove_carrier_poll_stopped", "=", False),
                # Printify tracking comes from Printify's own webhook, not the
                # UPS/USPS poll (spec Review Focus 2, GOL-3314).
                ("grove_is_printify", "=", False),
            ]
        )

        # Loud-when-broken health lines (GOL-3681), batched and posted to ops at
        # most once per UTC day at the end of the run. First signal: a carrier
        # whose credentials are absent while orders are waiting on it — so
        # switching the poll on (or forgetting to) is never silent. A muted
        # carrier (USPS at the UPS-only launch) is held out of the daily note and
        # folded into a once-a-week summary instead.
        muted = self._carrier_poll_muted()
        health_problems = []
        muted_untracked = {}
        for carrier_key, waiting in self._carrier_poll_inflight_counts(orders).items():
            if clients.get(carrier_key) is not None or not waiting:
                continue
            if carrier_key in muted:
                muted_untracked[carrier_key] = waiting
                continue
            health_problems.append(
                f"Carrier tracking OFF for {carrier_key}: {waiting} order(s) waiting. "
                f"Set {carrier_key}_CLIENT_ID/{carrier_key}_CLIENT_SECRET."
            )

        if not any(clients.values()):
            # No carrier configured — nothing to poll, but the missing-creds note
            # above still owes ops a daily ping while the switch stays off, and a
            # muted carrier still owes its weekly gap line.
            self._maybe_post_carrier_health(health_problems)
            self._maybe_post_carrier_muted_summary(muted_untracked)
            _logger.info("poll_carrier_tracking: no UPS/USPS credentials configured; nothing to poll")
            return

        now = fields.Datetime.now()
        auth_failures = {"UPS": 0, "USPS": 0}
        # Per-carrier call accounting for the second health signal: a carrier
        # whose EVERY call this run was a non-auth failure (auth failures have
        # their own alert at 3) is down or misconfigured.
        calls = {"UPS": 0, "USPS": 0}
        hard_failures = {"UPS": 0, "USPS": 0}
        paused = set()

        for order in orders:
            purchased_at = order.grove_label_purchased_at
            if purchased_at and (now - purchased_at) > self._CARRIER_POLL_MAX_AGE:
                order.grove_carrier_poll_stopped = True
                _notify_discord(
                    f"Tracking poll stopped for {order.name}: 30 days since the label was bought with no "
                    f"delivery scan. Please check the shipment manually.",
                    channel="shipping",
                    env=self.env,
                )
                continue

            statuses = []
            for carrier_key, tracking in order._grove_tracking_pairs():
                if carrier_key in paused:
                    continue
                client = clients.get(carrier_key)
                if client is None:
                    # Unknown carrier, or credentials for it not provisioned this
                    # stage — skip the box, not the whole order.
                    continue
                calls[carrier_key] = calls.get(carrier_key, 0) + 1
                try:
                    status = client.track(tracking)
                    auth_failures[carrier_key] = 0
                except carrier_tracking.CarrierAuthError:
                    auth_failures[carrier_key] += 1
                    _logger.warning(
                        "Carrier auth failure #%s for %s on %s (%s)",
                        auth_failures[carrier_key],
                        carrier_key,
                        order.name,
                        tracking,
                    )
                    if auth_failures[carrier_key] >= 3:
                        paused.add(carrier_key)
                        _notify_discord(
                            f"Carrier tracking paused: {carrier_key} auth failed 3 times this run. "
                            f"Check {carrier_key}_CLIENT_ID / {carrier_key}_CLIENT_SECRET.",
                            channel="shipping",
                            env=self.env,
                        )
                    continue
                except Exception:  # noqa: BLE001 — one bad call never stops the sweep
                    hard_failures[carrier_key] = hard_failures.get(carrier_key, 0) + 1
                    _logger.warning(
                        "Carrier track failed for %s on %s (%s)", order.name, carrier_key, tracking, exc_info=True
                    )
                    continue
                if status:
                    statuses.append(status)

            if carrier_tracking.STATUS_FAILURE in statuses and not order.grove_carrier_exception_noted:
                order.grove_carrier_exception_noted = True
                _notify_discord(
                    f"Shipment exception on {order.name}: a carrier reported a delivery problem "
                    f"(tracking {order.grove_tracking_numbers or ''}). Please review.",
                    channel="shipping",
                    env=self.env,
                )

            new_status = carrier_tracking.least_advanced_status(statuses)
            if new_status:
                _apply_delivery_status(
                    order.env, order, new_status, order.grove_tracking_numbers or "", source="carrier_poll"
                )

        # Second health signal (GOL-3681): a carrier whose every call this run was
        # a non-auth failure. Auth failures already trip the pause alert at 3, so
        # they are excluded here to avoid a duplicate ops ping. A muted carrier is
        # exempt — we have deliberately switched it off, so a failing call is
        # expected noise, not an alert.
        for carrier_key in ("UPS", "USPS"):
            if carrier_key in muted:
                continue
            made = calls.get(carrier_key, 0)
            if made and hard_failures.get(carrier_key, 0) == made:
                health_problems.append(
                    f"Carrier tracking failing for {carrier_key}: all {made} tracking call(s) failed "
                    f"this run. Check the {carrier_key} API and credentials."
                )

        self._maybe_post_carrier_health(health_problems)
        self._maybe_post_carrier_muted_summary(muted_untracked)

    def _carrier_poll_inflight_counts(self, orders):
        """``{carrier_key: number of in-flight orders carrying a box on that
        carrier}`` for UPS and USPS, over the already-filtered poll ``orders``.
        Drives the "tracking OFF" ops note (GOL-3681) so a carrier with no
        credentials but orders waiting on it is never a silent no-op."""
        counts = {"UPS": 0, "USPS": 0}
        for order in orders:
            seen = {carrier_key for carrier_key, _tracking in order._grove_tracking_pairs()}
            for carrier_key in counts:
                if carrier_key in seen:
                    counts[carrier_key] += 1
        return counts

    def _maybe_post_carrier_health(self, problems):
        """Post carrier-health ``problems`` (missing creds, all-calls-failed) to
        the ops Discord at most once per UTC day (GOL-3681). Empty means healthy
        and posts nothing. The last-sent UTC date lives in an ir.config_parameter
        so a wedged or switched-off carrier pings ops once a day, not every
        2-hour run."""
        if not problems:
            return
        from ..controllers.main import _notify_discord

        param = self.env["ir.config_parameter"].sudo()
        today = fields.Datetime.now().date().isoformat()
        if param.get_param(self._CARRIER_HEALTH_ALERT_PARAM) == today:
            return
        _notify_discord("\n".join(problems), channel="shipping", env=self.env)
        param.set_param(self._CARRIER_HEALTH_ALERT_PARAM, today)

    def _carrier_poll_muted(self):
        """Set of carrier keys the operator has muted via ir.config_parameter
        ``grove_headless.carrier_poll_muted`` (comma list, e.g. "USPS"). Values
        are folded through ``normalize_carrier`` so "usps"/"USPS" both match, and
        blanks are dropped. A muted carrier is held out of the daily ops note
        (GOL-3681, UPS-only launch)."""
        raw = self.env["ir.config_parameter"].sudo().get_param(self._CARRIER_POLL_MUTED_PARAM, "") or ""
        return {key for key in (normalize_carrier(part) for part in raw.split(",")) if key}

    def _maybe_post_carrier_muted_summary(self, muted_untracked):
        """Post a once-a-week ops summary of muted carriers that still have
        untracked in-flight orders (GOL-3681). ``muted_untracked`` is
        ``{carrier_key: waiting count}``; empty posts nothing. The last-sent ISO
        year-week lives in an ir.config_parameter so the USPS gap surfaces weekly
        — loud enough not to be forgotten, quiet enough not to nag daily like a
        live carrier would."""
        if not muted_untracked:
            return
        from ..controllers.main import _notify_discord

        param = self.env["ir.config_parameter"].sudo()
        iso = fields.Datetime.now().isocalendar()
        week = f"{iso[0]}-W{iso[1]:02d}"
        if param.get_param(self._CARRIER_MUTED_SUMMARY_PARAM) == week:
            return
        lines = [
            f"Carrier {carrier_key} is muted (no tracking): {waiting} in-flight order(s) untracked."
            for carrier_key, waiting in sorted(muted_untracked.items())
        ]
        _notify_discord(
            "\n".join(["Weekly muted-carrier summary (GOL-3681):", *lines]), channel="shipping", env=self.env
        )
        param.set_param(self._CARRIER_MUTED_SUMMARY_PARAM, week)


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    # Harvest year a seed pre-order line reserves from (GOL-3257). Stamped from
    # seed_season(..., adding_lb=line weight) when the line is added and
    # re-checked at checkout: a line that would push past the season cap moves
    # to next fall and the shopper is shown the change before paying. Feeds the
    # template's grove_seed_reserved_lb roll-up. 0/unset for non-seed lines.
    grove_seed_harvest_year = fields.Integer(
        string="Seed Harvest Year",
        readonly=True,
        copy=False,
        index=True,
    )
