"""Integration tests for the Stripe checkout line-item builder and webhook
handlers (GOL-642). Runs under Odoo's --test-enable runner (needs a DB for
sale.order / stock), so it is excluded from pytest collection in conftest.py.

Network is never touched: create_refund is monkeypatched and no live secret
keys are read (the handlers take the env, not the HTTP request).
"""

import hashlib
import hmac
import json
import time
from datetime import date
from unittest import mock

from odoo.addons.grove_headless.controllers import main as grove_main
from odoo.addons.grove_headless.models import sale_order as grove_sale_order
from odoo.addons.grove_headless.models import stripe_gateway
from odoo.addons.grove_headless.models.shipping_boxes import dormancy_window
from odoo.addons.grove_headless.tests.common import GroveTaxFixtureMixin
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged
from odoo.tests.common import HttpCase, get_db_name
from odoo.tools import mute_logger
from psycopg2 import IntegrityError

# Potted lines only sell May 1 to Oct 15 (checkout season gate), so tests that
# post default-potted carts pin "today" in season rather than use the real clock.
_in_season = mock.patch.object(grove_main, "_today_utc", new=lambda: date(2026, 10, 7))


@tagged("post_install", "-at_install")
class TestStripeCheckout(GroveTaxFixtureMixin, TransactionCase):
    def setUp(self):
        super().setUp()
        self.company = self.env.ref("base.main_company")
        self.partner = self.env["res.partner"].create(
            {"name": "Cart Customer", "email": "cart@example.com", "company_id": self.company.id}
        )
        self.warehouse = self.env["stock.warehouse"].search([("company_id", "=", self.company.id)], limit=1)
        self.location = self.warehouse.lot_stock_id
        self.product = self.env["product.product"].create(
            {"name": "Pawpaw 'Shenandoah'", "type": "consu", "is_storable": True, "list_price": 25.0}
        )

    # ── helpers ──────────────────────────────────────────────────────────

    def _set_stock(self, product, qty):
        # A freshly-created product is already at 0 on hand; Odoo 19's
        # stock.quant._update_available_quantity rejects a 0 delta with
        # "Quantity or Reserved Quantity should be set" (GOL-2014), so a
        # _set_stock(product, 0) baseline is a no-op that must be skipped.
        if qty:
            self.env["stock.quant"]._update_available_quantity(product, self.location, qty)
        # free_qty as well as qty_available: the checkout line-item builder reads
        # free_qty (GOL-1036 defect 4), so a stale cache would misclassify stock.
        product.invalidate_recordset(["qty_available", "free_qty"])

    def _make_order(self, qty=1.0):
        order = (
            self.env["sale.order"]
            .with_company(self.company)
            .create(
                {
                    "partner_id": self.partner.id,
                    "company_id": self.company.id,
                    "order_line": [(0, 0, {"product_id": self.product.id, "product_uom_qty": qty})],
                }
            )
        )
        return order

    def _make_promo_program(self, code="TESTPROMO", min_qty=2, amount=10.0):
        """A `with_code` promotion granting a flat `amount` off the order when at
        least `min_qty` units are in the cart — the FLATWOODS shape (GOL-2088)."""
        return (
            self.env["loyalty.program"]
            .with_company(self.company)
            .create(
                {
                    "name": f"Promo {code}",
                    "program_type": "promotion",
                    "trigger": "with_code",
                    "applies_on": "current",
                    "company_id": self.company.id,
                    "rule_ids": [(0, 0, {"mode": "with_code", "code": code, "minimum_qty": min_qty})],
                    "reward_ids": [
                        (
                            0,
                            0,
                            {
                                "reward_type": "discount",
                                "discount": amount,
                                "discount_mode": "per_order",
                                "discount_applicability": "order",
                            },
                        )
                    ],
                }
            )
        )

    @staticmethod
    def _sign(secret, body, ts=None):
        """Build a valid Stripe-Signature header for `body` signed with `secret`
        (mirrors stripe_gateway.verify_webhook_signature's scheme)."""
        if ts is None:
            ts = int(time.time())
        signed = f"{ts}.".encode("utf-8") + body
        digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        return f"t={ts},v1={digest}"

    # ── multi-tenant webhook signature verification (GOL-1020) ────────────

    def test_webhook_secrets_collects_all_tenants_deduped(self):
        """All three tenant env vars plus the legacy single one are collected,
        in order, with duplicates removed."""
        env = {
            "stripe_webhook_secret_nursery": "whsec_nursery",
            "stripe_webhook_secret_ggg": "whsec_ggg",
            "stripe_webhook_secret_goldberry": "whsec_goldberry",
            # Legacy var duplicates nursery's value — must be tried only once.
            "stripe_test_webhook_secret": "whsec_nursery",
        }
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertEqual(
                grove_main._configured_webhook_secrets(),
                ["whsec_nursery", "whsec_ggg", "whsec_goldberry"],
            )

    def test_webhook_secrets_skips_empty(self):
        """Empty/absent env vars are ignored so an unprovisioned tenant does not
        introduce an empty secret."""
        env = {
            "stripe_webhook_secret_nursery": "whsec_nursery",
            "stripe_webhook_secret_ggg": "",
            "stripe_webhook_secret_goldberry": "whsec_goldberry",
        }
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertEqual(
                grove_main._configured_webhook_secrets(),
                ["whsec_nursery", "whsec_goldberry"],
            )

    def test_webhook_verifies_each_tenant_secret(self):
        """A validly-signed event from EACH of the three tenants verifies
        against the shared secret list — the core GOL-1020 acceptance case."""
        secrets = ["whsec_nursery", "whsec_ggg", "whsec_goldberry"]
        body = b'{"id":"evt_multitenant","type":"checkout.session.completed"}'
        for tenant_secret in secrets:
            sig = self._sign(tenant_secret, body)
            verified, err = grove_main._verify_stripe_webhook(body, sig, secrets)
            self.assertTrue(verified, f"secret {tenant_secret} failed: {err}")
            self.assertIsNone(err)

    def test_webhook_rejects_unknown_secret(self):
        """An event signed by a secret NOT in the configured set is rejected."""
        secrets = ["whsec_nursery", "whsec_ggg", "whsec_goldberry"]
        body = b'{"id":"evt_rogue","type":"checkout.session.completed"}'
        sig = self._sign("whsec_rogue_unconfigured", body)
        verified, err = grove_main._verify_stripe_webhook(body, sig, secrets)
        self.assertFalse(verified)
        self.assertIsInstance(err, stripe_gateway.StripeError)

    def test_webhook_rejects_tampered_body(self):
        """A signature valid for the original body does not verify a mutated
        body under any tenant secret."""
        secrets = ["whsec_nursery", "whsec_ggg"]
        body = b'{"id":"evt_ok","type":"checkout.session.completed"}'
        sig = self._sign("whsec_ggg", body)
        tampered = b'{"id":"evt_HACKED","type":"checkout.session.completed"}'
        verified, _ = grove_main._verify_stripe_webhook(tampered, sig, secrets)
        self.assertFalse(verified)

    # ── per-tenant secret-key selection (GOL-1766) ───────────────────────

    def test_tenant_secret_key_selects_per_tenant(self):
        """Each tenant's charge/refund uses THAT tenant's own account key so
        the three LLCs' revenue never commingles."""
        env = {
            "stripe_secret_key_nursery": "sk_nursery",
            "stripe_secret_key_ggg": "sk_ggg",
            "stripe_secret_key_goldberry": "sk_goldberry",
            # Present but must never win when a per-tenant key exists.
            "stripe_test_secret_key": "sk_legacy",
        }
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertEqual(grove_main._tenant_secret_key("nursery"), "sk_nursery")
            self.assertEqual(grove_main._tenant_secret_key("ggg"), "sk_ggg")
            self.assertEqual(grove_main._tenant_secret_key("goldberry"), "sk_goldberry")

    def test_tenant_secret_key_falls_back_to_legacy(self):
        """An env with only the single fallback key routes every tenant to it —
        the single-merchant-of-record (B1) config, zero code change. The
        deprecated ``stripe_test_secret_key`` name is still read (dual-read)."""
        env = {"stripe_test_secret_key": "sk_legacy"}
        with mock.patch.dict("os.environ", env, clear=True):
            for tenant in ("nursery", "ggg", "goldberry", None):
                self.assertEqual(grove_main._tenant_secret_key(tenant), "sk_legacy")

    def test_tenant_secret_key_fails_closed_in_mixed_mode(self):
        """GOL-1892 money-flow guard: once ANY per-tenant key is set, a known
        tenant WITHOUT its own key fails closed (returns "") instead of
        borrowing the fallback key — that fallback holds one LLC's live key, so
        charging another tenant with it misroutes revenue into the wrong
        entity's books. The caller turns "" into the existing 503."""
        env = {
            "stripe_secret_key_goldberry": "sk_goldberry",
            "stripe_test_secret_key": "sk_legacy",
        }
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertEqual(grove_main._tenant_secret_key("goldberry"), "sk_goldberry")
            # Unwired known tenants must NOT reach sk_legacy.
            self.assertEqual(grove_main._tenant_secret_key("ggg"), "")
            self.assertEqual(grove_main._tenant_secret_key("nursery"), "")
            self.assertEqual(grove_main._tenant_secret_key(None), "")

    def test_tenant_secret_key_warns_on_deprecated_legacy_name(self):
        """When only the deprecated ``stripe_test_secret_key`` alias is set the
        key still resolves (odoocker#613 arms prod under this name today), but a
        one-time deprecation warning is emitted so ops finishes the rename. The
        warning fires once per process (module-level guard), not per checkout."""
        env = {"stripe_test_secret_key": "sk_legacy"}
        with mock.patch.dict("os.environ", env, clear=True):
            with mock.patch.object(grove_main, "_LEGACY_SECRET_ENV_WARNED", False):
                with self.assertLogs(grove_main._logger, level="WARNING") as logs:
                    self.assertEqual(grove_main._tenant_secret_key("nursery"), "sk_legacy")
                self.assertTrue(
                    any("stripe_test_secret_key" in m for m in logs.output),
                    logs.output,
                )

    def test_tenant_secret_key_prefers_new_fallback_name(self):
        """The non-"test" ``stripe_secret_key`` name is preferred over the
        deprecated ``stripe_test_secret_key`` alias when both are set, so the
        rename can land before the old var is removed (GOL-1892 item d)."""
        env = {
            "stripe_secret_key": "sk_new",
            "stripe_test_secret_key": "sk_old",
        }
        with mock.patch.dict("os.environ", env, clear=True):
            for tenant in ("nursery", "ggg", "goldberry", None):
                self.assertEqual(grove_main._tenant_secret_key(tenant), "sk_new")

    def test_tenant_secret_key_legacy_owner_pins_fallback(self):
        """GOL-1892 option 2: with ``stripe_legacy_key_tenant`` set, only that
        LLC may use the single fallback key even in pure single-merchant mode;
        every other tenant (and an unresolved None) fails closed. Protects prod
        TODAY, before per-tenant vars land."""
        env = {
            "stripe_secret_key": "sk_nursery_live",
            "stripe_legacy_key_tenant": "nursery",
        }
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertEqual(grove_main._tenant_secret_key("nursery"), "sk_nursery_live")
            self.assertEqual(grove_main._tenant_secret_key("ggg"), "")
            self.assertEqual(grove_main._tenant_secret_key("goldberry"), "")
            self.assertEqual(grove_main._tenant_secret_key(None), "")

    def test_tenant_secret_key_empty_when_unconfigured(self):
        """No key at all → "" so the caller keeps returning the 503 'not
        configured yet' rather than calling Stripe with an empty key."""
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(grove_main._tenant_secret_key("nursery"), "")
            self.assertEqual(grove_main._tenant_secret_key(None), "")

    def test_tenant_secret_key_ignores_empty_per_tenant_var(self):
        """A per-tenant var present but blank is treated as absent (falls back),
        matching the webhook-secret 'skips empty' behaviour."""
        env = {
            "stripe_secret_key_ggg": "",
            "stripe_test_secret_key": "sk_legacy",
        }
        with mock.patch.dict("os.environ", env, clear=True):
            self.assertEqual(grove_main._tenant_secret_key("ggg"), "sk_legacy")

    # ── line-item builder / flat-per-order deposit rule (GOL-2233) ────────
    #
    # An order takes ONE flat $10 deposit for the WHOLE cart when EITHER
    # trigger fires: (a) sold-out bareroot — a bareroot line short on free
    # stock — or (b) the order is placed after the season cutover (default
    # Oct 15). Otherwise it ships now and charges in full today. `today` is
    # pinned on either side of the cutover so the date branch never depends on
    # the CI wall clock.

    BEFORE_CUTOVER = date(2026, 9, 8)  # pre-Oct-15: only the sold-out trigger fires
    AFTER_CUTOVER = date(2026, 11, 1)  # post-Oct-15: shipped-bareroot orders deposit

    def _make_bareroot(self):
        self.product.product_tmpl_id.grove_shipping_tier = "bareroot"

    def test_in_stock_bareroot_before_cutover_charges_full_price(self):
        """In-stock bareroot, before the cutover → normal full charge, no
        deposit. This is the case the old dormancy-window forcing wrongly
        deposited; GOL-2233 decouples the charge from the ship window."""
        self._make_bareroot()
        self._set_stock(self.product, 5)
        order = self._make_order(qty=2)
        line_items, preorder_ids, charged = grove_main._build_stripe_line_items(
            order, today=self.BEFORE_CUTOVER, tax_enabled=True
        )
        goods = next(li for li in line_items if li["name"] == self.product.display_name)
        self.assertEqual(goods["kind"], "goods")
        self.assertEqual(goods["amount_cents"], stripe_gateway.to_cents(25.0))
        self.assertEqual(goods["quantity"], 2)
        self.assertEqual(preorder_ids, [])
        # Stripe Tax now adds destination tax on the session (GOL-2568), so NO
        # "Sales tax" line is emitted and charged_cents is the pre-tax goods
        # amount; each goods line carries the general tangible-goods tax code.
        self.assertFalse([li for li in line_items if li["kind"] == "tax"])
        self.assertEqual(goods["tax_code"], stripe_gateway.TAX_CODE_GOODS)
        self.assertEqual(charged, stripe_gateway.to_cents(50.0))

    def test_sold_out_bareroot_is_one_flat_ten_dollar_deposit(self):
        """Sold-out (zero free) bareroot → ONE flat $10 deposit for the order,
        regardless of quantity (GOL-2233: 100 trees = $10 for the same order)."""
        self._make_bareroot()
        self._set_stock(self.product, 0)
        order = self._make_order(qty=4)
        line_items, preorder_ids, charged = grove_main._build_stripe_line_items(order, today=self.BEFORE_CUTOVER)
        self.assertEqual([li["kind"] for li in line_items], ["deposit"])
        deposit = line_items[0]
        self.assertEqual(deposit["quantity"], 1)  # flat per ORDER, not per unit
        self.assertEqual(deposit["amount_cents"], stripe_gateway.to_cents(stripe_gateway.PREORDER_DEPOSIT))
        self.assertEqual(charged, stripe_gateway.to_cents(stripe_gateway.PREORDER_DEPOSIT))
        self.assertEqual(preorder_ids, [self.product.id])

    def test_short_stock_bareroot_collapses_whole_order_to_flat_deposit(self):
        """A partially-filled bareroot line (2 free, 5 ordered) is 'sold out' for
        GOL-2233 — the WHOLE order collapses to the single $10 deposit; there is
        NO per-unit split and no in-stock goods line billed today (reverses the
        old GOL-1036 split)."""
        self._make_bareroot()
        self._set_stock(self.product, 2)
        order = self._make_order(qty=5)
        line_items, preorder_ids, charged = grove_main._build_stripe_line_items(order, today=self.BEFORE_CUTOVER)
        self.assertEqual([li["kind"] for li in line_items], ["deposit"])
        self.assertEqual(line_items[0]["quantity"], 1)
        self.assertEqual(charged, stripe_gateway.to_cents(stripe_gateway.PREORDER_DEPOSIT))
        self.assertEqual(preorder_ids, [self.product.id])

    def test_after_cutover_in_stock_order_is_flat_ten_dollar_deposit(self):
        """After the Oct-15 cutover, even a fully IN-STOCK shipped bareroot
        order takes the flat $10 deposit — the cutover trigger fires
        regardless of stock (GOL-2233)."""
        self._make_bareroot()
        self._set_stock(self.product, 50)
        order = self._make_order(qty=3)
        line_items, preorder_ids, charged = grove_main._build_stripe_line_items(order, today=self.AFTER_CUTOVER)
        self.assertEqual([li["kind"] for li in line_items], ["deposit"])
        self.assertEqual(line_items[0]["quantity"], 1)
        self.assertEqual(charged, stripe_gateway.to_cents(stripe_gateway.PREORDER_DEPOSIT))
        self.assertEqual(preorder_ids, [self.product.id])

    def test_after_cutover_potted_only_order_charges_full(self):
        """CEO scope ruling 2026-09-09: the cutover deposits only shipped
        BAREROOT orders — a potted-only cart after Oct 15 charges in full."""
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        self._set_stock(self.product, 50)
        order = self._make_order(qty=2)
        line_items, preorder_ids, _ = grove_main._build_stripe_line_items(order, today=self.AFTER_CUTOVER)
        self.assertEqual(preorder_ids, [])
        self.assertTrue([li for li in line_items if li["kind"] == "goods"])
        self.assertFalse([li for li in line_items if li["kind"] == "deposit"])

    def test_after_cutover_pickup_bareroot_order_charges_full(self):
        """CEO scope ruling 2026-09-09: a farm-pickup order never takes the
        cutover deposit, bareroot or not — pickup charges in full year-round.
        (Sold-out bareroot still deposits regardless of fulfillment.)"""
        self._make_bareroot()
        self._set_stock(self.product, 50)
        order = self._make_order(qty=2)
        order.sudo().write({"grove_fulfillment": "pickup"})
        line_items, preorder_ids, _ = grove_main._build_stripe_line_items(order, today=self.AFTER_CUTOVER)
        self.assertEqual(preorder_ids, [])
        self.assertTrue([li for li in line_items if li["kind"] == "goods"])
        self.assertFalse([li for li in line_items if li["kind"] == "deposit"])

    def test_potted_sold_out_before_cutover_is_full_charge(self):
        """Only bareroot triggers the sold-out deposit; a potted line at zero
        stock still charges in full before the cutover (the oversell webhook
        guard is the safety net if it truly cannot be fulfilled)."""
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        self._set_stock(self.product, 0)
        order = self._make_order(qty=2)
        line_items, preorder_ids, _ = grove_main._build_stripe_line_items(order, today=self.BEFORE_CUTOVER)
        self.assertEqual(preorder_ids, [])
        self.assertTrue([li for li in line_items if li["kind"] == "goods"])
        self.assertFalse([li for li in line_items if li["kind"] == "deposit"])

    def test_line_items_carry_kind_for_review_badges(self):
        """GOL-1057: every charged-today line is tagged with a `kind` so the
        review page badges goods vs deposit without parsing the display name.
        A full-charge order carries `goods`; a deposit order carries `deposit`."""
        self._make_bareroot()
        self._set_stock(self.product, 5)
        full = self._make_order(qty=2)
        full_items, _fids, _fc = grove_main._build_stripe_line_items(full, today=self.BEFORE_CUTOVER)
        self.assertEqual(next(li for li in full_items if li["name"] == self.product.display_name)["kind"], "goods")
        # Stock is still 5 (_set_stock(…, 0) is a no-op); ordering MORE than the
        # free pool makes the bareroot line sold-out → the GOL-2233 deposit path.
        dep = self._make_order(qty=6)
        dep_items, _dids, _dc = grove_main._build_stripe_line_items(dep, today=self.BEFORE_CUTOVER)
        self.assertEqual([li["kind"] for li in dep_items], ["deposit"])

    def test_deposit_cutover_param_is_configurable_and_fails_safe(self):
        """The season cutover is Odoo-editable (grove_headless.deposit_cutover_md,
        MM-DD): an absent value defaults to Oct 15, a configured value moves the
        boundary, and a malformed value fails SAFE to Oct 15 rather than raising
        on the money path."""
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("grove_headless.deposit_cutover_md", "")  # unset → Oct 15
        self.assertFalse(grove_main._after_deposit_cutover(self.env, date(2026, 10, 15)))
        self.assertTrue(grove_main._after_deposit_cutover(self.env, date(2026, 10, 16)))
        icp.set_param("grove_headless.deposit_cutover_md", "09-01")  # earlier cutover
        self.assertTrue(grove_main._after_deposit_cutover(self.env, date(2026, 9, 2)))
        icp.set_param("grove_headless.deposit_cutover_md", "not-a-date")  # malformed
        self.assertFalse(grove_main._after_deposit_cutover(self.env, date(2026, 10, 1)))
        self.assertTrue(grove_main._after_deposit_cutover(self.env, date(2026, 11, 1)))

    # ── GOL-2233 / GOL-2052: a deposit order defers shipping + tax to ship ──

    def _seed_wv_tax(self):
        """Put the WV state tax on the product so a today-charge would tax."""
        wv_state = self.env["account.tax"].search(
            [("name", "=", "WV State Sales Tax 6%"), ("amount_type", "=", "percent")], limit=1
        )
        self.assertTrue(wv_state, "WV state tax must exist (post_init_hook)")
        self.product.product_tmpl_id.taxes_id = [(6, 0, wv_state.ids)]
        return wv_state

    def test_deposit_order_charges_deposit_only_no_shipping_no_tax(self):
        """A deposit cart charges exactly $10 today — the quoted shipping line
        and WV tax are BOTH deferred to the off-session settlement at ship."""
        self._make_bareroot()
        self._seed_wv_tax()
        self._set_stock(self.product, 0)  # sold-out bareroot → deposit
        order = self._make_order(qty=2)
        self._add_shipping_line(order)  # a real ship order carries GROVE-SHIP
        line_items, preorder_ids, charged = grove_main._build_stripe_line_items(order, today=self.BEFORE_CUTOVER)
        self.assertEqual(preorder_ids, [self.product.id])
        self.assertEqual({li["kind"] for li in line_items}, {"deposit"})
        self.assertFalse([li for li in line_items if li["kind"] in ("shipping", "tax")])
        # Flat per ORDER, not per unit: $10 for the whole cart (was $10 × qty).
        self.assertEqual(charged, stripe_gateway.to_cents(stripe_gateway.PREORDER_DEPOSIT))

    def test_after_cutover_deposit_defers_shipping_and_tax_and_in_stock_goods(self):
        """After the cutover an IN-STOCK ship order still collapses to the flat
        $10 deposit — the in-stock goods, shipping and tax all defer to ship
        (GOL-2233 whole-order collapse, replacing the old mixed-cart split)."""
        self._make_bareroot()
        self._seed_wv_tax()
        self._set_stock(self.product, 10)
        order = self._make_order(qty=5)
        self._add_shipping_line(order)
        line_items, preorder_ids, charged = grove_main._build_stripe_line_items(order, today=self.AFTER_CUTOVER)
        self.assertEqual(preorder_ids, [self.product.id])
        self.assertEqual({li["kind"] for li in line_items}, {"deposit"})
        self.assertFalse([li for li in line_items if li["kind"] in ("goods", "shipping", "tax")])
        self.assertEqual(charged, stripe_gateway.to_cents(stripe_gateway.PREORDER_DEPOSIT))

    def test_in_stock_order_charges_shipping_today_tax_via_stripe(self):
        """A fully-in-stock (non-deposit) order before the cutover ships now and
        still bills shipping today, but sales tax is NO LONGER an explicit line
        (GOL-2568) — Stripe Tax adds it. The shipping line carries the Stripe
        Shipping tax code so Stripe applies each state's shipping rule."""
        self._make_bareroot()
        self._seed_wv_tax()
        self._set_stock(self.product, 5)
        order = self._make_order(qty=2)
        self._add_shipping_line(order)
        line_items, preorder_ids, _ = grove_main._build_stripe_line_items(
            order, today=self.BEFORE_CUTOVER, tax_enabled=True
        )
        self.assertEqual(preorder_ids, [])
        ship = next(li for li in line_items if li["kind"] == "shipping")
        self.assertEqual(ship["tax_code"], stripe_gateway.TAX_CODE_SHIPPING)
        self.assertFalse([li for li in line_items if li["kind"] == "tax"])

    # ── GOL-2568 per-tenant cutover flag (spec §A.1) ─────────────────────────

    def test_stripe_tax_flag_reads_per_tenant_env(self):
        """`_stripe_tax_enabled` reads GROVE_STRIPE_TAX_{TENANT} keyed by the
        order's storefront tenant slug, truthy on 1/true/yes/on. No website or an
        unset var is OFF — the safe default and the rollback."""
        from types import SimpleNamespace

        nursery = SimpleNamespace(website_id=SimpleNamespace(grove_tenant_slug=lambda: "nursery"))
        for truthy in ("1", "true", "YES", "on"):
            with mock.patch.dict("os.environ", {"GROVE_STRIPE_TAX_NURSERY": truthy}, clear=False):
                self.assertTrue(grove_main._stripe_tax_enabled(nursery), truthy)
        with mock.patch.dict("os.environ", {"GROVE_STRIPE_TAX_NURSERY": ""}, clear=False):
            self.assertFalse(grove_main._stripe_tax_enabled(nursery))
        # A different tenant's flag must not leak across storefronts.
        ggg = SimpleNamespace(website_id=SimpleNamespace(grove_tenant_slug=lambda: "ggg"))
        with mock.patch.dict("os.environ", {"GROVE_STRIPE_TAX_NURSERY": "1"}, clear=False):
            self.assertFalse(grove_main._stripe_tax_enabled(ggg))
        # No storefront resolvable → OFF.
        self.assertFalse(grove_main._stripe_tax_enabled(SimpleNamespace(website_id=None)))

    def test_flag_off_line_items_are_byte_identical_to_pre_stripe_tax(self):
        """Flag OFF (default / rollback): goods and shipping carry NO Stripe tax
        code and an explicit WV tax line rides on the discounted base — exactly the
        pre-GOL-2568 shape. charged_cents therefore INCLUDES that tax."""
        self._make_bareroot()
        self._seed_wv_tax()
        self._set_stock(self.product, 5)
        order = self._make_order(qty=2)
        self._add_shipping_line(order)
        line_items, _pre, charged = grove_main._build_stripe_line_items(
            order, today=self.BEFORE_CUTOVER, tax_enabled=False
        )
        tax_lines = [li for li in line_items if li["kind"] == "tax"]
        self.assertEqual(len(tax_lines), 1, "flag-off emits one explicit WV tax line")
        self.assertGreater(tax_lines[0]["amount_cents"], 0)
        self.assertIn("WV", tax_lines[0]["name"])
        self.assertNotIn("tax_code", next(li for li in line_items if li["kind"] == "goods"))
        self.assertNotIn("tax_code", next(li for li in line_items if li["kind"] == "shipping"))
        # charged is the whole taxed total (the tax line is part of the array).
        self.assertEqual(charged, sum(li["amount_cents"] * li["quantity"] for li in line_items))

    def test_flag_off_settlement_uses_odoo_tax(self):
        """Flag OFF: ship-time settlement never calls Stripe Tax; the balance is
        Odoo's amount_total minus the deposit and grove_stripe_tax_amount is left
        untouched (byte-identical to the pre-GOL-2568 settlement)."""
        order = self._settleable_order()  # deposit_paid, WV-taxed, $20 deposit
        captured = {}

        def fake_pi(secret_key, **kwargs):
            captured.update(kwargs)
            return {"id": "pi_odoo", "status": "succeeded"}

        with (
            mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=False),
            mock.patch.object(stripe_gateway, "create_tax_calculation") as calc,
            mock.patch.object(stripe_gateway, "create_payment_intent", side_effect=fake_pi),
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            self.assertEqual(grove_main.settle_order_at_ship(self.env, order), "settled")

        calc.assert_not_called()
        # Balance is Odoo's own total less the deposit — Stripe Tax never ran.
        self.assertEqual(captured["amount_cents"], stripe_gateway.to_cents((order.amount_total or 0.0) - 20.0))
        self.assertFalse(order.grove_stripe_tax_amount)

    def test_settlement_tax_calc_failure_falls_back_and_alerts(self):
        """GOL-2910: flag ON but the ship-time Stripe Tax calc raises. Settlement
        still runs on Odoo's own tax (safe — the customer is taxed), but the
        degraded tax source is made VISIBLE: one Discord alert naming the order
        and the fallback, plus a chatter note. grove_stripe_tax_amount stays
        unset so nobody reads the balance as Stripe-computed."""
        order = self._settleable_order()  # deposit_paid, WV-taxed, $20 deposit
        captured = {}
        pings = []

        def fake_pi(secret_key, **kwargs):
            captured.update(kwargs)
            return {"id": "pi_fallback", "status": "succeeded"}

        with (
            mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=True),
            mock.patch.object(
                stripe_gateway, "create_tax_calculation", side_effect=stripe_gateway.StripeError("tax calc 500")
            ),
            mock.patch.object(stripe_gateway, "create_tax_transaction") as txn,
            mock.patch.object(stripe_gateway, "create_payment_intent", side_effect=fake_pi),
            mock.patch.object(grove_main, "_notify_discord", side_effect=lambda m, channel=None: pings.append(m)),
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            self.assertEqual(grove_main.settle_order_at_ship(self.env, order), "settled")

        # Fallback balance: Odoo's amount_total less the deposit, no Stripe Tax record.
        self.assertEqual(captured["amount_cents"], stripe_gateway.to_cents((order.amount_total or 0.0) - 20.0))
        self.assertFalse(order.grove_stripe_tax_amount)
        txn.assert_not_called()
        fallback = [m for m in pings if "Stripe Tax FALLBACK" in m]
        self.assertEqual(len(fallback), 1, pings)
        self.assertIn(order.name, fallback[0])
        self.assertIn("tax calc 500", fallback[0])
        self.assertTrue(
            any("Stripe Tax calculation failed" in (m.body or "") for m in order.message_ids),
            "fallback must leave a chatter note on the order",
        )

    def test_settlement_flag_off_never_raises_fallback_alert(self):
        """Flag OFF is the designed Odoo-tax path, not a degradation — no alert."""
        order = self._settleable_order()
        pings = []
        with (
            mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=False),
            mock.patch.object(
                stripe_gateway, "create_payment_intent", return_value={"id": "pi_off", "status": "succeeded"}
            ),
            mock.patch.object(grove_main, "_notify_discord", side_effect=lambda m, channel=None: pings.append(m)),
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            self.assertEqual(grove_main.settle_order_at_ship(self.env, order), "settled")
        self.assertFalse([m for m in pings if "FALLBACK" in m], pings)

    def test_pickup_deposit_has_no_shipping_line_to_defer(self):
        """A farm-pickup deposit order never had a shipping line; the flat $10
        deposit stands alone."""
        self._make_bareroot()
        self._set_stock(self.product, 0)
        order = self._make_order(qty=1)  # no GROVE-SHIP line → pickup
        line_items, preorder_ids, charged = grove_main._build_stripe_line_items(order, today=self.BEFORE_CUTOVER)
        self.assertEqual(preorder_ids, [self.product.id])
        self.assertFalse([li for li in line_items if li["kind"] in ("shipping", "tax")])
        self.assertEqual(charged, stripe_gateway.to_cents(stripe_gateway.PREORDER_DEPOSIT))

    # ── promo / loyalty discount (GOL-2088) ──────────────────────────────

    def test_promo_code_applies_reward_line(self):
        """GOL-2450: a valid code adds exactly ONE reward line at pre-tax FACE
        value — a "$10 off" reward is -$10.00 off the untaxed subtotal, NOT
        sale_loyalty's tax-inclusive per-tax-group split. WV tax is then computed
        on the discounted base, so the grand total falls by more than $10 (the
        $10 face plus the tax saved on it), and the line reads `Discount (CODE)`."""
        self._make_promo_program("TESTPROMO", min_qty=2, amount=10.0)
        self._set_stock(self.product, 5)
        order = self._make_order(qty=2)  # 2 * $25 = $50 subtotal, meets min_qty
        before_untaxed = order.amount_untaxed
        err = grove_main._apply_promo_code(order, "TESTPROMO")
        self.assertIsNone(err)
        reward_lines = order.order_line.filtered(lambda line: line.reward_id)
        self.assertEqual(len(reward_lines), 1, "exactly one discount line")
        # Pre-tax face: the untaxed subtotal drops by exactly $10 (not $10/1.07).
        self.assertAlmostEqual(reward_lines.price_subtotal, -10.0, places=2)
        self.assertAlmostEqual(order.amount_untaxed, before_untaxed - 10.0, places=2)
        self.assertEqual(reward_lines.name, "Discount (TESTPROMO)")

    def test_promo_code_ineligible_cart_returns_error(self):
        """A real code whose rule the cart doesn't meet (min_qty) is a
        shopper-facing error, not a silent no-discount success."""
        self._make_promo_program("TESTPROMO", min_qty=2, amount=10.0)
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)  # below minimum_qty
        err = grove_main._apply_promo_code(order, "TESTPROMO")
        self.assertIsInstance(err, str)
        self.assertTrue(err)
        self.assertFalse(order.order_line.filtered(lambda line: line.reward_id))

    def test_promo_code_unknown_returns_error(self):
        """An unknown code returns a shopper-facing error and adds no reward."""
        self._set_stock(self.product, 5)
        order = self._make_order(qty=2)
        err = grove_main._apply_promo_code(order, "NO-SUCH-CODE")
        self.assertIsInstance(err, str)
        self.assertFalse(order.order_line.filtered(lambda line: line.reward_id))

    def test_discount_line_item_reduces_todays_charge(self):
        """GOL-2450: the reward surfaces as a SINGLE negative `discount` line at
        pre-tax face value ($10), which is exactly the amount that becomes the
        one-time Stripe coupon; the charged-today total equals the order's
        discounted PRE-TAX subtotal (GOL-2568: Stripe Tax adds tax on top, so the
        line-item sum is untaxed, not the grand total)."""
        self._make_promo_program("TESTPROMO", min_qty=2, amount=10.0)
        self._set_stock(self.product, 5)
        plain = self._make_order(qty=2)
        _, _, full_charged = grove_main._build_stripe_line_items(plain, today=self.BEFORE_CUTOVER, tax_enabled=True)

        order = self._make_order(qty=2)
        self.assertIsNone(grove_main._apply_promo_code(order, "TESTPROMO"))
        line_items, preorder_ids, charged = grove_main._build_stripe_line_items(
            order, today=self.BEFORE_CUTOVER, tax_enabled=True
        )

        discounts = [li for li in line_items if li["kind"] == "discount"]
        self.assertEqual(len(discounts), 1, "exactly one discount line item")
        # Pre-tax face: -$10 exactly — the amount stripe_gateway turns into the coupon.
        self.assertEqual(discounts[0]["amount_cents"], -stripe_gateway.to_cents(10.0))
        self.assertEqual(preorder_ids, [])
        # charged is the sum over the itemized lines (the review page renders the
        # same array) and matches Odoo's discounted PRE-TAX subtotal to the cent;
        # Stripe adds destination tax on top on its hosted page (GOL-2568).
        self.assertEqual(charged, sum(li["amount_cents"] * li["quantity"] for li in line_items))
        self.assertEqual(charged, stripe_gateway.to_cents(order.amount_untaxed))
        # And it is strictly below the undiscounted cart (goods, pre-tax).
        self.assertLess(charged, full_charged)

    def test_promo_code_rejected_on_preorder_cart(self):
        """CEO directive 2026-09-06 (GOL-2088): a promo code on a preorder
        (deposit) cart is REJECTED with a shopper-facing 400 — not deferred to
        ship. Even an otherwise-eligible code (min_qty met) is refused because the
        cart charges deposits today; no order and no reward line persist."""
        self._make_promo_program("TESTPROMO", min_qty=2, amount=10.0)
        self._make_bareroot()
        self._set_stock(self.product, 0)  # sold-out bareroot → deposit cart
        payload = self._cart_payload("WV", fulfillment="pickup", promo_code="TESTPROMO")
        payload["items"] = [{"variant_id": self.product.id, "quantity": 2}]  # meets min_qty
        order, error = grove_main._create_draft_order(self._website(), self.env, payload)
        self.assertIsNone(order)
        self.assertEqual(error.status_code, 400)
        self.assertIn("preorder", error.data.decode().lower())
        # No orphan draft (nor its reward line) persisted.
        self.assertFalse(self.env["sale.order"].search([("partner_id.email", "=", "ship@example.com")]))

    # ── GOL-2450: single-line Discount + WV-taxed Review & pay summary ────

    def _wv_state_tax(self):
        """The company's WV 6% state sales tax (created by GroveTaxFixtureMixin).
        Odoo enforces global tax-name uniqueness in the chartless CI DB, so we
        REUSE this record rather than create a colliding duplicate."""
        tax = self.env["account.tax"].search(
            [
                ("name", "=", "WV State Sales Tax 6%"),
                ("amount_type", "=", "percent"),
                ("company_id", "=", self.company.id),
            ],
            limit=1,
        )
        self.assertTrue(tax, "WV 6% state tax must exist (GroveTaxFixtureMixin)")
        return tax

    def _taxed_plant(self, name, price, tax, categ=None):
        vals = {
            "name": name,
            "type": "consu",
            "is_storable": True,
            "list_price": price,
            "taxes_id": [(6, 0, tax.ids)],
            "company_id": self.company.id,
        }
        if categ is not None:
            vals["categ_id"] = categ.id
        return self.env["product.product"].create(vals)

    def _order_with(self, product, qty):
        return (
            self.env["sale.order"]
            .with_company(self.company)
            .create(
                {
                    "partner_id": self.partner.id,
                    "company_id": self.company.id,
                    "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": qty})],
                }
            )
        )

    def _add_taxed_shipping(self, order, amount, tax):
        """A GROVE-SHIP line forced to `tax` so shipping is taxed at the same WV
        rate as goods (mirrors _apply_shipping_line's real behaviour)."""
        ship = grove_main._get_shipping_product(self.env, self.company)
        line = self.env["sale.order.line"].create(
            {
                "order_id": order.id,
                "product_id": ship.id,
                "name": "Shipping (WV)",
                "product_uom_qty": 1,
                "price_unit": amount,
            }
        )
        line.tax_ids = [(6, 0, tax.ids)]
        order.invalidate_recordset(["amount_untaxed", "amount_tax", "amount_total"])
        return line

    def _make_auto_percent_program(self, percent=10.0, min_qty=2, products=None):
        """An automatic percent volume tier: 1 point per unit, `percent`% off once
        `min_qty` units (points) are reached — the GOL-2431 QA shape, single tier."""
        prod_ids = products.ids if products is not None else []
        return (
            self.env["loyalty.program"]
            .with_company(self.company)
            .create(
                {
                    "name": f"Volume {percent:g}",
                    "program_type": "promotion",
                    "trigger": "auto",
                    "applies_on": "current",
                    "company_id": self.company.id,
                    "rule_ids": [
                        (
                            0,
                            0,
                            {
                                "mode": "auto",
                                "reward_point_mode": "unit",
                                "reward_point_amount": 1.0,
                                "minimum_qty": min_qty,
                                "product_ids": [(6, 0, prod_ids)],
                            },
                        )
                    ],
                    "reward_ids": [
                        (
                            0,
                            0,
                            {
                                "reward_type": "discount",
                                "discount": percent,
                                "discount_mode": "percent",
                                "discount_applicability": "order",
                                "required_points": float(min_qty),
                                "description": f"{percent:g}% off",
                            },
                        )
                    ],
                }
            )
        )

    def test_review_summary_exact_shape_and_order(self):
        """The Review & pay summary renders Josh's 2026-09-22 ruling order
        (GOL-2450) MINUS the tax line (GOL-2568): goods, then Discount, then
        Shipping — $70 / -$10 / $22 → $82 pre-tax. Stripe Tax adds destination
        tax on top of these tax-exclusive lines on the hosted page."""
        tax = self._wv_state_tax()
        pear = self._taxed_plant("Pear (Magness, Potted)", 35.0, tax)
        self._set_stock(pear, 5)
        order = self._order_with(pear, 2)  # 2 x $35 = $70 goods
        self._add_taxed_shipping(order, 22.0, tax)
        self._make_promo_program("FLATWOODS", min_qty=2, amount=10.0)
        self.assertIsNone(grove_main._apply_promo_code(order, "FLATWOODS"))

        line_items, preorder_ids, charged = grove_main._build_stripe_line_items(
            order, today=self.BEFORE_CUTOVER, tax_enabled=True
        )
        self.assertEqual(preorder_ids, [])
        # Order matters — the frontend renders this array verbatim. No tax line.
        self.assertEqual([li["kind"] for li in line_items], ["goods", "discount", "shipping"])
        goods, discount, shipping = line_items
        self.assertEqual(goods["amount_cents"], stripe_gateway.to_cents(35.0))
        self.assertEqual(goods["quantity"], 2)  # frontend shows "x 2  $70.00"
        self.assertEqual(goods["tax_code"], stripe_gateway.TAX_CODE_GOODS)
        self.assertEqual(discount["amount_cents"], -stripe_gateway.to_cents(10.0))
        self.assertEqual(discount["name"], "Discount (FLATWOODS)")
        self.assertEqual(shipping["amount_cents"], stripe_gateway.to_cents(22.0))
        self.assertEqual(shipping["tax_code"], stripe_gateway.TAX_CODE_SHIPPING)
        # PRE-TAX DUE TODAY = 70 - 10 + 22 = 82; Stripe adds tax on top.
        self.assertEqual(charged, stripe_gateway.to_cents(82.0))

    def test_checkout_session_sends_shipping_via_shipping_options(self):
        """GOL-3994: the full-charge ship Checkout Session must carry shipping
        through shipping_options, not as a taxed line item. The controller's
        display array (Review & pay summary) still lists Shipping with its tax
        code (unchanged), but what is POSTed to Stripe routes shipping into
        shipping_options[0][shipping_rate_data] and never onto a line item. The
        pre-tax total (goods + shipping) is unchanged, so charged_cents parity
        holds."""
        tax = self._wv_state_tax()
        pear = self._taxed_plant("Pear (Magness, Potted)", 35.0, tax)
        self._set_stock(pear, 5)
        order = self._order_with(pear, 2)  # 2 x $35 = $70 goods
        self._add_taxed_shipping(order, 22.0, tax)

        line_items, _, charged = grove_main._build_stripe_line_items(order, today=self.BEFORE_CUTOVER, tax_enabled=True)
        # Display array is unchanged: shipping is still a line with its tax code.
        shipping = next(li for li in line_items if li["kind"] == "shipping")
        self.assertEqual(shipping["tax_code"], stripe_gateway.TAX_CODE_SHIPPING)
        self.assertEqual(charged, stripe_gateway.to_cents(92.0))  # 70 goods + 22 shipping

        resp = mock.Mock(status_code=200, json=lambda: {"id": "cs_1", "url": "https://pay/x", "payment_intent": "pi_1"})
        post = mock.Mock(return_value=resp)
        stripe_gateway.create_checkout_session(
            "sk_test",
            line_items=line_items,
            success_url="a",
            cancel_url="b",
            customer="cus_1",
            automatic_tax=True,
            post=post,
        )
        data = post.call_args.kwargs["data"]
        # Shipping went to shipping_options, not a line item.
        self.assertEqual(data["shipping_options[0][shipping_rate_data][type]"], "fixed_amount")
        self.assertEqual(data["shipping_options[0][shipping_rate_data][fixed_amount][amount]"], 2200)
        self.assertEqual(data["shipping_options[0][shipping_rate_data][tax_behavior]"], "exclusive")
        self.assertEqual(data["shipping_options[0][shipping_rate_data][tax_code]"], stripe_gateway.TAX_CODE_SHIPPING)
        # No line item carries the shipping tax code — the bug (GOL-3992/3994).
        leaked = [k for k, v in data.items() if k.startswith("line_items[") and v == stripe_gateway.TAX_CODE_SHIPPING]
        self.assertEqual(leaked, [], f"shipping tax code leaked onto a line item: {leaked}")
        # automatic_tax still enabled for the session.
        self.assertEqual(data["automatic_tax[enabled]"], "true")

    def test_percent_tier_single_line_and_label(self):
        """An automatic percent volume tier also collapses to ONE pre-tax line,
        labelled `Volume discount 10%`, worth 10% of the goods subtotal
        (GOL-2450)."""
        tax = self._wv_state_tax()
        plants_root = self.env.ref("grove_headless.categ_plants")
        pear = self._taxed_plant("Pear tier", 35.0, tax, categ=plants_root)
        self._set_stock(pear, 10)
        order = self._order_with(pear, 2)  # $70 goods
        self._make_auto_percent_program(percent=10.0, min_qty=2, products=pear)
        result = grove_main.promotions.resolve_discounts(order)
        self.assertEqual(result["applied"], "tier")
        reward_lines = order.order_line.filtered("reward_id")
        self.assertEqual(len(reward_lines), 1)
        self.assertEqual(reward_lines.name, "Volume discount 10%")
        self.assertAlmostEqual(reward_lines.price_subtotal, -7.0, places=2)  # 10% of $70

    def test_out_of_state_cart_has_discount_but_no_tax_line(self):
        """Shipping out of state strips WV tax from every line (incl. the mirrored
        discount), so the summary shows goods + discount + shipping and NO tax
        line (GOL-2450)."""
        tax = self._wv_state_tax()
        pear = self._taxed_plant("Pear OOS", 35.0, tax)
        self._set_stock(pear, 5)
        order = self._order_with(pear, 2)
        self._add_taxed_shipping(order, 22.0, tax)
        self._make_promo_program("FLATWOODS", min_qty=2, amount=10.0)
        self.assertIsNone(grove_main._apply_promo_code(order, "FLATWOODS"))
        # Ship to Ohio: strip WV tax from all lines (goods, shipping, discount).
        grove_main._apply_destination_tax(self.env, order, {"state": "OH"})

        line_items, _pre, charged = grove_main._build_stripe_line_items(order, today=self.BEFORE_CUTOVER)
        self.assertEqual([li["kind"] for li in line_items], ["goods", "discount", "shipping"])
        self.assertFalse([li for li in line_items if li["kind"] == "tax"])
        # 70 - 10 + 22 = 82, untaxed.
        self.assertEqual(charged, stripe_gateway.to_cents(82.0))

    def test_reward_collapses_to_single_line_across_tax_groups(self):
        """Even when the cart mixes two tax groups, the headless discount is ONE
        line, not sale_loyalty's per-tax-group split (GOL-2450)."""
        tax6 = self._wv_state_tax()
        tax_other = self.env["account.tax"].create(
            {
                "name": "Other Sales Tax 3% (test)",
                "amount": 3.0,
                "amount_type": "percent",
                "type_tax_use": "sale",
                "company_id": self.company.id,
            }
        )
        a = self._taxed_plant("A", 40.0, tax6)
        b = self._taxed_plant("B", 30.0, tax_other)
        self._set_stock(a, 5)
        self._set_stock(b, 5)
        order = (
            self.env["sale.order"]
            .with_company(self.company)
            .create(
                {
                    "partner_id": self.partner.id,
                    "company_id": self.company.id,
                    "order_line": [
                        (0, 0, {"product_id": a.id, "product_uom_qty": 1}),
                        (0, 0, {"product_id": b.id, "product_uom_qty": 1}),
                    ],
                }
            )
        )
        self._make_promo_program("FLATWOODS", min_qty=2, amount=10.0)
        self.assertIsNone(grove_main._apply_promo_code(order, "FLATWOODS"))
        # sale_loyalty may split a fixed reward into one line per tax group, but the
        # whole discount lands on a single valued line (the rest are zeroed), so the
        # reward lines still sum to exactly the -$10 pre-tax face.
        reward_lines = order.order_line.filtered("reward_id")
        self.assertAlmostEqual(sum(reward_lines.mapped("price_subtotal")), -10.0, places=2)
        # The Review & pay summary renders exactly ONE Discount line regardless of
        # how many tax groups the cart spans — the real GOL-2450 requirement.
        line_items, _pre, _charged = grove_main._build_stripe_line_items(order, today=self.BEFORE_CUTOVER)
        discounts = [li for li in line_items if li["kind"] == "discount"]
        self.assertEqual(len(discounts), 1, "one Discount line even across two tax groups")
        self.assertEqual(discounts[0]["amount_cents"], -stripe_gateway.to_cents(10.0))
        self.assertEqual(discounts[0]["name"], "Discount (FLATWOODS)")

    def test_wave_order_in_stock_pickup_takes_flat_deposit_and_blocks_promo(self):
        """2026-10-07: an in-stock bareroot order carrying a chosen wave is a
        pre-order deposit even for pickup before the cutover. The line builder
        records every variant as a preorder (so grove_preorder_variant_ids and
        setup_future_usage=off_session follow, as for the other deposit reasons)
        and the promo gate rejects a code on it."""
        self._make_bareroot()
        self._set_stock(self.product, 5)
        order = self._make_order(qty=2)
        order.grove_fulfillment = "pickup"
        self.assertFalse(grove_main._order_takes_deposit(order, self.BEFORE_CUTOVER))
        order.grove_ship_wave = "fall"
        line_items, preorder_ids, charged = grove_main._build_stripe_line_items(order, today=self.BEFORE_CUTOVER)
        self.assertEqual([li["kind"] for li in line_items], ["deposit"])
        self.assertEqual(preorder_ids, [self.product.id])
        self.assertEqual(charged, stripe_gateway.to_cents(stripe_gateway.PREORDER_DEPOSIT))
        self.assertTrue(grove_main._cart_has_preorder(self.env, order, None, today=self.BEFORE_CUTOVER))

        self._make_promo_program("TESTPROMO", min_qty=2, amount=10.0)
        payload = self._cart_payload("WV", fulfillment="pickup", promo_code="TESTPROMO", ship_wave="fall")
        payload["items"] = [{"variant_id": self.product.id, "quantity": 2}]
        with (
            mock.patch.object(grove_main, "_today_utc", return_value=date(2026, 10, 7)),
            # Wave rules are nursery-only (M1); this class runs on the main company.
            mock.patch.object(grove_main, "_is_nursery_website", return_value=True),
        ):
            rejected, error = grove_main._create_draft_order(self._website(), self.env, payload)
        self.assertIsNone(rejected)
        self.assertEqual(error.status_code, 400)
        self.assertIn("preorder", error.data.decode().lower())

    def test_cart_has_preorder_agrees_with_line_builder(self):
        """The promo-gate predicate (_cart_has_preorder) must classify a cart the
        same way the charging path (_build_stripe_line_items) does — a deposit
        cart is a preorder for both; a fully-in-stock cart is a preorder for
        neither — so the reject can never diverge from what actually charges."""
        self._make_bareroot()
        pickup = self._cart_payload("WV", fulfillment="pickup")
        pickup["items"] = [{"variant_id": self.product.id, "quantity": 2}]
        # Deposit cart (sold-out bareroot) → preorder for both.
        self._set_stock(self.product, 0)
        order, error = grove_main._create_draft_order(self._website(), self.env, pickup)
        self.assertIsNone(error)
        _, preorder_ids, _ = grove_main._build_stripe_line_items(order, today=self.BEFORE_CUTOVER)
        self.assertTrue(preorder_ids)
        self.assertTrue(grove_main._cart_has_preorder(self.env, order, pickup, today=self.BEFORE_CUTOVER))
        # In-stock bareroot, before the cutover → preorder for neither.
        self._set_stock(self.product, 5)
        order2, error2 = grove_main._create_draft_order(self._website(), self.env, pickup)
        self.assertIsNone(error2)
        _, preorder_ids2, _ = grove_main._build_stripe_line_items(order2, today=self.BEFORE_CUTOVER)
        self.assertFalse(preorder_ids2)
        self.assertFalse(grove_main._cart_has_preorder(self.env, order2, pickup, today=self.BEFORE_CUTOVER))

    # ── shipping-calendar preorder gate (GOL-1309) ───────────────────────

    def _ship_payload(self, zip_code, **extra):
        """A ship-to cart payload for the calendar gate. Zip 10001 -> USDA zone
        7, 01001 -> zone 6, 99999 -> unknown (absent from the PHZM matrix)."""
        payload = {
            "contact": {"name": "Cal Endar", "email": "cal@example.com", "phone": "3045551212"},
            "items": [{"variant_id": self.product.id, "quantity": 1}],
            "shipping": {"street": "1 Rd", "city": "Town", "state": "NY", "zip": zip_code},
        }
        payload.update(extra)
        return payload

    def test_calendar_charge_forcing_is_decoupled_from_ship_window(self):
        """GOL-2233 decoupling: the ship-calendar mode no longer changes the
        checkout charge. An in-stock bareroot ordered in September (outside the
        Nov–Apr dormancy ship window, so it cannot leave the nursery yet) still
        charges in FULL today, not a deposit — the ship-window gate (GOL-1906)
        governs only WHEN it ships. The old GOL-1309 forcing that deposited such
        an order is reverted; the sold-out and cutover triggers are the only
        deposit paths now."""
        self._make_bareroot()
        self._set_stock(self.product, 5)
        order = self._make_order(qty=2)
        # The retained ship-window helper still reports the closed wave...
        forced = grove_main._calendar_preorder_variant_ids(
            self.env, order, self._ship_payload("10001"), today=date(2027, 1, 15)
        )
        self.assertEqual(forced, frozenset({self.product.id}))
        # ...but it no longer feeds the charge: an in-stock, pre-cutover order is
        # a full charge regardless of the ship calendar. Under Stripe Tax
        # (flag ON) the WV line is dropped — Stripe adds destination tax on top.
        line_items, preorder_ids, charged = grove_main._build_stripe_line_items(
            order, today=self.BEFORE_CUTOVER, tax_enabled=True
        )
        self.assertEqual(preorder_ids, [])
        goods = next(li for li in line_items if li["name"] == self.product.display_name)
        self.assertEqual(goods["amount_cents"], stripe_gateway.to_cents(25.0))
        self.assertEqual(goods["quantity"], 2)
        # Goods ride today's charge pre-tax; Stripe Tax adds destination tax on
        # top (GOL-2568) — no explicit tax line on a full-charge order.
        self.assertFalse([li for li in line_items if li["kind"] == "tax"])
        self.assertEqual(charged, stripe_gateway.to_cents(50.0))

    def test_calendar_gate_skips_pickup(self):
        """Farm pickup transfers at the WV farm, off the ship calendar — a
        pickup order is never calendar-repriced, even in preorder season."""
        self.product.product_tmpl_id.grove_shipping_tier = "bareroot"
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        forced = grove_main._calendar_preorder_variant_ids(
            self.env, order, self._ship_payload("10001", fulfillment="pickup"), today=date(2027, 1, 15)
        )
        self.assertEqual(forced, frozenset())

    def test_calendar_gate_ignores_unknown_zip(self):
        """An unresolvable destination zone (zip absent from the PHZM matrix)
        leaves stock-based charging untouched — we neither block nor reseason an
        order we cannot place on the calendar; the frontend already resolved the
        mode pre-checkout."""
        self.product.product_tmpl_id.grove_shipping_tier = "bareroot"
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        forced = grove_main._calendar_preorder_variant_ids(
            self.env, order, self._ship_payload("99999"), today=date(2027, 1, 15)
        )
        self.assertEqual(forced, frozenset())

    def test_calendar_gate_skips_non_bareroot_lines(self):
        """Only bareroot lines are governed by the ship calendar — a potted line
        is never forced (it is pickup-only and never reaches a ship order)."""
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        forced = grove_main._calendar_preorder_variant_ids(
            self.env, order, self._ship_payload("10001"), today=date(2027, 1, 15)
        )
        self.assertEqual(forced, frozenset())

    # ── farm-pickup bareroot window: farm zone, not customer's (GOL-1669) ──

    def _add_shipping_line(self, order):
        """Attach a GROVE-SHIP line so `_build_stripe_line_items` treats the
        order as shipped (is_ship_order), mirroring a real checkout."""
        ship_product = grove_main._get_shipping_product(self.env, self.company)
        order.write({"order_line": [(0, 0, {"product_id": ship_product.id, "product_uom_qty": 1, "price_unit": 12.5})]})

    def test_farm_pickup_zip_falls_back_to_seeded_param(self):
        """GOL-1669: with no warehouse/company partner ZIP set, the farm pickup
        origin falls back to the admin-editable `grove_headless.farm_pickup_zip`
        parameter, seeded to 26651 (Summersville WV) in module data."""
        self.warehouse.partner_id.zip = False
        self.company.partner_id.zip = False
        self.assertEqual(grove_main._farm_pickup_zip(self.env, self.company), "26651")

    def test_farm_pickup_zip_prefers_warehouse_address(self):
        """The pickup warehouse address wins over the fallback param, so a second
        farm binds its own origin without a code change."""
        self.warehouse.partner_id.zip = "24551"
        self.assertEqual(grove_main._farm_pickup_zip(self.env, self.company), "24551")

    def test_leafed_season_in_stock_bareroot_now_charges_full(self):
        """GOL-2233 headline reversal (of #190 / GOL-1906 / GOL-1309): the ship
        window no longer forces the CHARGE. An IN-STOCK bareroot ordered in leafed
        season (Sep 7, before the Oct-15 cutover) — the exact case the dormancy
        gate previously deposited — now charges in FULL today. The tree still only
        SHIPS in the next dormant wave (the ship-window/label gate is unchanged),
        but that timing is decoupled from whether we take a deposit."""
        self._make_bareroot()
        self._set_stock(self.product, 10)  # in stock
        self.partner.zip = "10001"
        order = self._make_order(qty=2)
        self._add_shipping_line(order)  # → is_ship_order
        line_items, preorder_ids, _ = grove_main._build_stripe_line_items(order, today=date(2026, 9, 7))
        self.assertEqual(preorder_ids, [], "leafed-season in-stock bareroot now charges full, not a deposit")
        goods = next(li for li in line_items if li["name"] == self.product.display_name)
        self.assertEqual(goods["kind"], "goods")
        self.assertEqual(goods["quantity"], 2)
        self.assertFalse([li for li in line_items if li["kind"] == "deposit"])

    def test_dormant_season_bareroot_in_window_ships_now(self):
        """Companion to the seasonal gate: inside the dormancy window an in-stock
        bareroot line to a shippable zone still ships now and bills in full — the
        gate must not over-block the season it is meant to protect."""
        self.product.product_tmpl_id.grove_shipping_tier = "bareroot"
        self._set_stock(self.product, 10)
        self.partner.zip = "10001"
        order = self._make_order(qty=2)
        self._add_shipping_line(order)

        def spy(zip_code, tier, today):
            return {"usda_zone": 6, "ships_now": True}  # in the zone's dormant ship window

        with (
            mock.patch.object(grove_main, "ship_options", side_effect=spy),
            mock.patch.object(grove_main, "_date") as md,
        ):
            md.today.return_value = date(2027, 1, 15)  # dormant window
            line_items, preorder_ids, _ = grove_main._build_stripe_line_items(order)
        self.assertEqual(preorder_ids, [], "in-window dormant bareroot must charge in full and ship now")
        goods = next(li for li in line_items if li["name"] == self.product.display_name)
        self.assertEqual(goods["kind"], "goods")
        self.assertEqual(goods["quantity"], 2)
        self.assertFalse([li for li in line_items if li["kind"] == "deposit"])

    def test_label_purchase_blocked_outside_dormancy(self):
        """GOL-1906 seasonal gate, label side (Josh 2026-09-07): buying a bareroot
        shipping label outside the nursery dormancy window is IMPOSSIBLE —
        action_buy_shipping_labels fails closed with a loud error before any
        Shippo call, so a mistimed label attempt can never buy a leafed
        (underpriced, ~2x heavier) parcel against the dormant-priced table. Such
        an order is a preorder that ships in the next dormant wave.

        GOL-2895 (Josh ruling 2026-10-02) relaxed this for orders placed ON OR
        BEFORE the season cutover (they ship now as peat-and-bagged); the label
        gate now only fails closed for an order placed AFTER the cutover, so pin
        the order date past it to keep exercising the still-valid block."""
        self.product.product_tmpl_id.grove_shipping_tier = "bareroot"
        order = self._make_order(qty=2)
        order.date_order = "2026-11-20 12:00:00"  # after the Oct 15 cutover → held for the dormant wave
        with (
            mock.patch.dict("os.environ", {"SHIPPO_API_KEY": "shippo_test"}, clear=False),
            mock.patch.object(grove_sale_order, "can_ship_bareroot", return_value=False),
        ):
            with self.assertRaisesRegex(UserError, "dormancy window"):
                order.action_buy_shipping_labels()

    # ── ship-to gate: state / potted / $0-shipping breaker (GOL-1036) ─────

    def _website(self):
        return self.env["website"].search([("company_id", "=", self.company.id)], limit=1) or self.env[
            "website"
        ].search([], limit=1)

    def _cart_payload(self, state, **extra):
        payload = {
            "contact": {"name": "Ship Test", "email": "ship@example.com", "phone": "3045551212"},
            "items": [{"variant_id": self.product.id, "quantity": 1}],
            "shipping": {"street": "1 Rd", "city": "Town", "state": state, "zip": "10001"},
        }
        payload.update(extra)
        return payload

    @_in_season
    def test_state_gate_rejects_non_green_destination(self):
        """Defect 1: an unsupported ship-to state is rejected server-side at
        session creation, before any payment. Fixture state = CA (permanently
        closed per the NPB persimmon ruling); was FL, which GOL-2235 green-lists."""
        order, error = grove_main._create_draft_order(self._website(), self.env, self._cart_payload("CA"))
        self.assertIsNone(order)
        self.assertEqual(error.status_code, 400)
        self.assertIn("can't ship", error.data.decode().lower())
        # No orphan draft persisted.
        self.assertFalse(self.env["sale.order"].search([("partner_id.email", "=", "ship@example.com")]))

    def test_zero_shipping_circuit_breaker(self):
        """Defect 2: a shippable green-state order that cannot resolve a shipping
        charge fails loudly (never reaches Stripe with silent $0 shipping)."""
        self.product.product_tmpl_id.grove_shipping_tier = "bareroot"
        with mock.patch.object(grove_main, "_apply_shipping_line", return_value=None):
            order, error = grove_main._create_draft_order(self._website(), self.env, self._cart_payload("WV"))
        self.assertIsNone(order)
        self.assertEqual(error.status_code, 409)
        self.assertFalse(self.env["sale.order"].search([("partner_id.email", "=", "ship@example.com")]))

    @_in_season
    def test_potted_ship_order_clears_gate_and_fails_safe_without_rates(self):
        """GOL-2199 potted go-live: a potted SHIP order is no longer 400-blocked
        at the unshippable gate. When no potted shipping charge can be resolved
        (rate-table gap for the destination zone / box), the order trips the
        $0-shipping breaker (409) instead — fail-safe, never under-billed. The
        live table now carries potted rows (morning rate-check), so the gap is
        modeled explicitly by patching the shipping line to None, not by
        relying on the data file."""
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        payload = self._cart_payload("WV", fulfillment="ship")
        with mock.patch.object(grove_main, "_apply_shipping_line", return_value=None):
            order, error = grove_main._create_draft_order(self._website(), self.env, payload)
        self.assertIsNone(order)
        self.assertEqual(error.status_code, 409, "expected the breaker, not the old potted 400 gate")
        self.assertIn("couldn't calculate shipping", error.data.decode().lower())
        self.assertFalse(self.env["sale.order"].search([("partner_id.email", "=", "ship@example.com")]))

    @_in_season
    def test_potted_ship_order_proceeds_once_shipping_prices(self):
        """GOL-2199: with a potted shipping charge resolvable (rate table carries
        the potted boxes), a potted ship-to order passes the whole ship gate —
        peat-and-bagged inventory is sellable shipped."""
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        payload = self._cart_payload("WV", fulfillment="ship")
        with mock.patch.object(grove_main, "_apply_shipping_line", return_value=16.0):
            order, error = grove_main._create_draft_order(self._website(), self.env, payload)
        self.assertIsNone(error)
        self.assertTrue(order)

    # ── explicit fulfillment: pickup vs ship (GOL-1057) ───────────────────

    @_in_season
    def test_pickup_skips_ship_gate_and_adds_no_shipping(self):
        """Farm pickup is the ONE legitimate $0-shipping path. An explicit
        fulfillment='pickup' order clears the ship-to gate even for potted trees
        (pickup-only stock) and never adds a shipping line — without tripping the
        no-$0-ship circuit breaker."""
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        payload = self._cart_payload("WV", fulfillment="pickup")
        order, error = grove_main._create_draft_order(self._website(), self.env, payload)
        self.assertIsNone(error)
        self.assertTrue(order)
        ship_lines = order.order_line.filtered(
            lambda ln: ln.product_id.default_code == grove_main.SHIPPING_PRODUCT_CODE
        )
        self.assertFalse(ship_lines, "pickup must not add a shipping line")

    def test_ship_intent_without_state_is_rejected(self):
        """fulfillment='ship' with no ship-to state is a hard error, not a silent
        fall-through to $0-shipping pickup (the collision the breaker guards)."""
        payload = self._cart_payload("", fulfillment="ship")
        order, error = grove_main._create_draft_order(self._website(), self.env, payload)
        self.assertIsNone(order)
        self.assertEqual(error.status_code, 400)
        self.assertIn("pickup", error.data.decode().lower())
        self.assertFalse(self.env["sale.order"].search([("partner_id.email", "=", "ship@example.com")]))

    @_in_season
    def test_pickup_keeps_wv_tax_despite_out_of_state_address(self):
        """GOL-1303: a pickup order carrying a leftover out-of-state address (buyer
        filled the address, then toggled to pickup) must KEEP the WV default tax —
        the transfer happens at the WV farm regardless of the payload address. The
        destination de-tax path must be skipped entirely for pickup."""
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        # Seed the WV default tax explicitly so the test doesn't hinge on
        # ir.default timing in the transaction — the real product default
        # (hooks.setup_wv_sales_tax) puts this same state tax on every line.
        wv_state = self.env["account.tax"].search(
            [
                ("name", "=", "WV State Sales Tax 6%"),
                ("company_id", "=", self.company.id),
                ("amount_type", "=", "percent"),
            ],
            limit=1,
        )
        self.assertTrue(wv_state, "WV state tax must exist (post_init_hook)")
        self.product.product_tmpl_id.taxes_id = [(6, 0, wv_state.ids)]
        payload = self._cart_payload("OH", fulfillment="pickup")
        order, error = grove_main._create_draft_order(self._website(), self.env, payload)
        self.assertIsNone(error)
        self.assertTrue(order)
        self.assertGreater(order.amount_tax, 0.0, "pickup must keep WV tax even with an OH address in the payload")

    def test_unrecognized_fulfillment_is_rejected(self):
        """GOL-1303: any explicit fulfillment other than ship/pickup is a hard 400,
        not a silent fall-through to legacy inference (which would bypass the
        green-list / potted / $0-shipping gates for a direct bearer-API caller)."""
        payload = self._cart_payload("WV", fulfillment="delivery")
        order, error = grove_main._create_draft_order(self._website(), self.env, payload)
        self.assertIsNone(order)
        self.assertEqual(error.status_code, 400)
        self.assertIn("fulfillment", error.data.decode().lower())
        self.assertFalse(self.env["sale.order"].search([("partner_id.email", "=", "ship@example.com")]))

    def test_absent_fulfillment_still_treats_state_as_ship_to(self):
        """Back-compat: a caller that doesn't send `fulfillment` yet keeps the
        pre-1057 inference — a green-list ship-to state routes through the ship
        path (shipping applied), it is NOT treated as a $0-shipping pickup."""
        self.product.product_tmpl_id.grove_shipping_tier = "bareroot"
        with mock.patch.object(grove_main, "_apply_shipping_line", return_value=12.5) as apply_ship:
            order, error = grove_main._create_draft_order(self._website(), self.env, self._cart_payload("WV"))
        self.assertIsNone(error)
        self.assertTrue(order)
        apply_ship.assert_called_once()

    # ── checkout tax-estimate endpoint (GOL-4144) ─────────────────────────

    def _tax_estimate_payload(self, state, **extra):
        """A cart payload with NO contact: the estimate synthesizes one, because
        the storefront calls this once the shopper has chosen an address/pickup
        but may not have filled contact/phone yet."""
        payload = {
            "items": [{"variant_id": self.product.id, "quantity": 1}],
            "shipping": {"street": "1 Rd", "city": "Town", "state": state, "zip": "10001"},
        }
        payload.update(extra)
        return payload

    @staticmethod
    def _fake_estimate_calc(tax_cents, captured=None, jurisdiction="West Virginia"):
        """Patch create_tax_calculation to a deterministic calc, capturing kwargs."""

        def fake_calc(secret_key, **kwargs):
            if captured is not None:
                captured.update(kwargs)
            return {
                "id": "taxcalc_est",
                "tax_amount_exclusive": tax_cents,
                "tax_breakdown": [{"jurisdiction": {"display_name": jurisdiction}, "amount": tax_cents}],
            }

        return fake_calc

    @_in_season
    def test_tax_estimate_wv_ship_returns_stripe_tax_due_today(self):
        """WV ship-to, ships-now (potted in stock): the endpoint returns Stripe's
        tax, due TODAY, taxed against the shopper's WV ship-to — and persists no
        draft order (the savepoint rolls back)."""
        grove_main._TAX_ESTIMATE_CACHE.clear()
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        self._set_stock(self.product, 5)
        captured = {}
        with (
            mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=True),
            mock.patch.object(grove_main, "_apply_shipping_line", return_value=16.0),
            mock.patch.object(
                stripe_gateway, "create_tax_calculation", side_effect=self._fake_estimate_calc(150, captured)
            ),
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            body, error = grove_main._compute_tax_estimate(self._website(), self.env, self._tax_estimate_payload("WV"))
        self.assertIsNone(error)
        self.assertTrue(body["enabled"])
        self.assertEqual(body["tax"], 1.50)
        self.assertFalse(body["is_deposit"])
        self.assertEqual(body["tax_due_today"], 1.50)
        self.assertEqual(body["tax_due_at_ship"], 0.0)
        self.assertEqual(captured["address"]["state"], "WV")
        self.assertFalse(
            self.env["sale.order"].search([("partner_id.email", "=", "tax-estimate@grove.invalid")]),
            "the estimate must not persist a draft order",
        )

    @_in_season
    def test_tax_estimate_wv_pickup_taxes_against_the_farm(self):
        """WV pickup: no ship-to is collected, so Stripe Tax must be asked against
        the WV farm (the transfer happens there), not the empty payload address."""
        grove_main._TAX_ESTIMATE_CACHE.clear()
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        self._set_stock(self.product, 5)
        captured = {}
        with (
            mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=True),
            mock.patch.object(
                stripe_gateway, "create_tax_calculation", side_effect=self._fake_estimate_calc(150, captured)
            ),
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            body, error = grove_main._compute_tax_estimate(
                self._website(), self.env, self._tax_estimate_payload("OH", fulfillment="pickup")
            )
        self.assertIsNone(error)
        self.assertEqual(body["tax"], 1.50)
        self.assertFalse(body["is_deposit"])
        self.assertEqual(body["tax_due_today"], 1.50)
        self.assertEqual(captured["address"]["state"], "WV", "pickup must tax to the WV farm, not the OH payload")

    @_in_season
    def test_tax_estimate_non_wv_ship_is_zero(self):
        """A non-WV ship-to: Stripe computes $0 (no nexus outside WV). The endpoint
        returns the authoritative $0, still flagged enabled.

        Ship to NY — a non-WV, *non-regulated* green-list state — so the estimate
        exercises the out-of-state tax path, not the GOL-2132 plant-compliance
        fail-safe that (correctly) blocks this bare-botanical product into a
        regulated state like OH before tax is ever computed."""
        grove_main._TAX_ESTIMATE_CACHE.clear()
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        self._set_stock(self.product, 5)
        with (
            mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=True),
            mock.patch.object(grove_main, "_apply_shipping_line", return_value=16.0),
            mock.patch.object(
                stripe_gateway, "create_tax_calculation", side_effect=self._fake_estimate_calc(0, jurisdiction="")
            ),
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            body, error = grove_main._compute_tax_estimate(self._website(), self.env, self._tax_estimate_payload("NY"))
        self.assertIsNone(error)
        self.assertTrue(body["enabled"])
        self.assertEqual(body["tax"], 0.0)
        self.assertEqual(body["tax_due_today"], 0.0)

    def test_tax_estimate_deposit_order_defers_tax_to_balance(self):
        """A deposit order (sold-out bareroot) charges a flat deposit today with NO
        tax; the whole tax is returned as due WITH THE BALANCE at ship, not today."""
        grove_main._TAX_ESTIMATE_CACHE.clear()
        self._make_bareroot()
        self._set_stock(self.product, 0)  # sold out → deposit trigger fires any date
        captured = {}
        with (
            mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=True),
            mock.patch.object(
                stripe_gateway, "create_tax_calculation", side_effect=self._fake_estimate_calc(390, captured)
            ),
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            body, error = grove_main._compute_tax_estimate(
                self._website(), self.env, self._tax_estimate_payload("WV", fulfillment="pickup")
            )
        self.assertIsNone(error)
        self.assertTrue(body["is_deposit"])
        self.assertEqual(body["tax"], 3.90)
        self.assertEqual(body["tax_due_today"], 0.0, "a deposit takes no tax today")
        self.assertEqual(body["tax_due_at_ship"], 3.90, "the tax rides the ship-time balance")

    @_in_season
    def test_tax_estimate_flag_off_calls_nothing(self):
        """Flag OFF is byte-identical to today: the endpoint returns
        {"enabled": false} and never calls Stripe (the checkout still emits its own
        WV tax line)."""
        grove_main._TAX_ESTIMATE_CACHE.clear()
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        self._set_stock(self.product, 5)
        with (
            mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=False),
            mock.patch.object(grove_main, "_apply_shipping_line", return_value=16.0),
            mock.patch.object(stripe_gateway, "create_tax_calculation") as calc,
        ):
            body, error = grove_main._compute_tax_estimate(self._website(), self.env, self._tax_estimate_payload("WV"))
        self.assertIsNone(error)
        self.assertEqual(body, {"enabled": False})
        calc.assert_not_called()

    @_in_season
    def test_tax_estimate_caches_per_cart_and_address(self):
        """Two identical (cart, address) estimates hit Stripe once; the second is
        served from cache (and flagged cached)."""
        grove_main._TAX_ESTIMATE_CACHE.clear()
        self.product.product_tmpl_id.grove_shipping_tier = "potted"
        self._set_stock(self.product, 5)
        calc = mock.Mock(side_effect=self._fake_estimate_calc(150))
        payload = self._tax_estimate_payload("WV")
        with (
            mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=True),
            mock.patch.object(grove_main, "_apply_shipping_line", return_value=16.0),
            mock.patch.object(stripe_gateway, "create_tax_calculation", calc),
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            first, _ = grove_main._compute_tax_estimate(self._website(), self.env, payload)
            second, _ = grove_main._compute_tax_estimate(self._website(), self.env, payload)
        self.assertEqual(calc.call_count, 1, "an identical cart+address must not re-bill Stripe")
        self.assertEqual(first["tax"], 1.50)
        self.assertEqual(second["tax"], 1.50)
        self.assertNotIn("cached", first)
        self.assertTrue(second.get("cached"))

    # ── order-summary tax display: Stripe figure vs. estimate (GOL-4144) ──

    def test_order_tax_display_labels_odoo_estimate_before_settlement(self):
        """Pre-settlement (nothing recorded) the summary shows Odoo's amount_tax
        and flags it an ESTIMATE."""
        self._seed_wv_tax()
        order = self._make_order(qty=1)
        self.assertFalse(order.grove_stripe_tax_recorded)
        display = grove_main._order_tax_display(order)
        self.assertTrue(display["tax_is_estimate"])
        self.assertEqual(display["tax_source"], "odoo")
        self.assertEqual(display["sales_tax"], round(order.amount_tax, 2))

    def test_order_tax_display_uses_stripe_figure_after_settlement(self):
        """Once Stripe Tax is recorded, the summary shows THAT figure as final."""
        order = self._make_order(qty=1)
        order.write({"grove_stripe_tax_amount": 3.54, "grove_stripe_tax_recorded": True})
        display = grove_main._order_tax_display(order)
        self.assertFalse(display["tax_is_estimate"])
        self.assertEqual(display["tax_source"], "stripe")
        self.assertEqual(display["sales_tax"], 3.54)

    def test_order_tax_display_zero_out_of_wv_is_final_not_estimate(self):
        """A recorded $0 (out-of-WV charge) is authoritative, NOT a missing
        estimate — the presence flag, not the amount, decides."""
        order = self._make_order(qty=1)
        order.write({"grove_stripe_tax_amount": 0.0, "grove_stripe_tax_recorded": True})
        display = grove_main._order_tax_display(order)
        self.assertFalse(display["tax_is_estimate"])
        self.assertEqual(display["sales_tax"], 0.0)

    def test_stripe_tax_writeback_sets_recorded_flag(self):
        """GOL-4144: the full-charge write-back flips grove_stripe_tax_recorded so
        the summary switches to Stripe's figure."""
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        order.grove_stripe_session_id = "cs_rec"
        session = {
            "id": "cs_rec",
            "payment_intent": "pi_rec",
            "total_details": {"amount_tax": 0, "breakdown": {"taxes": []}},
        }
        with mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=True):
            grove_main._handle_session_completed(self.env, session)
        self.assertTrue(order.grove_stripe_tax_recorded)
        self.assertEqual(order.grove_stripe_tax_amount, 0.0)

    # ── oversell detection ───────────────────────────────────────────────

    def test_oversold_excludes_recorded_preorder(self):
        self._set_stock(self.product, 0)
        order = self._make_order(qty=1)
        order.grove_preorder_variant_ids = str(self.product.id)
        self.assertEqual(grove_main._oversold_lines(order), [])

    def test_oversold_flags_depleted_in_stock_line(self):
        self._set_stock(self.product, 0)
        order = self._make_order(qty=1)
        order.grove_preorder_variant_ids = ""  # was charged in full, now short
        oversold = grove_main._oversold_lines(order)
        self.assertEqual(len(oversold), 1)

    def test_in_stock_not_oversold_despite_draft_backlog(self):
        """GOL-711: on-hand stock with a backlog of unconfirmed carts is NOT an
        oversell — draft/sent orders never reserve, so free_qty stays == on-hand.
        Guards against a regression to an on_hand−Σ(open demand) implementation."""
        self._set_stock(self.product, 3)
        drafts = [self._make_order(qty=1) for _ in range(6)]  # accumulated QA test carts
        subject = drafts[0]
        subject.grove_preorder_variant_ids = ""
        self.assertEqual(grove_main._oversold_lines(subject), [])

        subject.grove_stripe_session_id = "cs_backlog"
        calls = {}
        orig = stripe_gateway.create_refund

        def fake_refund(*_a, **_k):
            calls["refunded"] = True
            return {"id": "re_x", "status": "succeeded"}

        stripe_gateway.create_refund = fake_refund
        try:
            result = grove_main._handle_session_completed(
                self.env, {"id": "cs_backlog", "payment_intent": "pi_backlog"}
            )
        finally:
            stripe_gateway.create_refund = orig
        self.assertEqual(result, "paid")
        self.assertNotIn("refunded", calls)

    def test_oversold_reads_stock_in_order_company(self):
        """GOL-711 root cause: availability must be read in the ORDER's company,
        not the ambient one. Stock living in another company's warehouse was
        invisible in the public webhook's default company → a full-stock line was
        refunded as oversold. Pinning with_company(order.company_id) fixes it."""
        other = self.env["res.company"].create({"name": "Grove Nursery Co"})
        other_wh = self.env["stock.warehouse"].search([("company_id", "=", other.id)], limit=1)
        self.assertTrue(other_wh, "a fresh company should auto-provision a warehouse")
        partner = self.env["res.partner"].create({"name": "Branch Customer", "email": "b@example.com"})
        product = self.env["product.product"].create(
            {"name": "American Plum (Potted)", "type": "consu", "is_storable": True, "list_price": 40.0}
        )
        self.env["stock.quant"].with_company(other)._update_available_quantity(product, other_wh.lot_stock_id, 24)
        product.invalidate_recordset(["qty_available", "free_qty"])
        order = (
            self.env["sale.order"]
            .with_company(other)
            .create(
                {
                    "partner_id": partner.id,
                    "company_id": other.id,
                    "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
                }
            )
        )
        # Re-read the order the way the webhook does: ambient = the OTHER (main)
        # company, with only that company allowed. Old code read qty_available
        # here and saw 0; the fix reads free_qty in order.company_id and sees 24.
        webhook_view = order.with_company(self.company).with_context(allowed_company_ids=[self.company.id])
        self.assertEqual(grove_main._oversold_lines(webhook_view), [])

    # ── webhook handlers ─────────────────────────────────────────────────

    def test_session_completed_marks_paid_and_confirms(self):
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        order.grove_stripe_session_id = "cs_paid"
        session = {"id": "cs_paid", "payment_intent": "pi_paid"}
        result = grove_main._handle_session_completed(self.env, session)
        self.assertEqual(result, "paid")
        self.assertEqual(order.grove_checkout_status, "paid")
        self.assertEqual(order.grove_stripe_payment_intent, "pi_paid")
        self.assertEqual(order.state, "sale")

    def test_session_completed_writes_back_stripe_tax(self):
        """GOL-2568: a paid session records Stripe's total_details.amount_tax (and
        the per-jurisdiction breakdown) as the authoritative tax on the order."""
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        order.grove_stripe_session_id = "cs_tax"
        session = {
            "id": "cs_tax",
            "payment_intent": "pi_tax",
            "total_details": {
                "amount_tax": 354,
                "breakdown": {"taxes": [{"jurisdiction": {"display_name": "West Virginia"}, "amount": 354}]},
            },
        }
        # Write-back only runs under the Stripe Tax cutover flag (GOL-2568); with
        # the flag OFF Odoo's own WV tax stands and nothing is recorded here.
        with mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=True):
            result = grove_main._handle_session_completed(self.env, session)
        self.assertEqual(result, "paid")
        self.assertEqual(order.grove_stripe_tax_amount, 3.54)
        self.assertIn("West Virginia", order.grove_stripe_tax_jurisdictions or "")

    def test_session_completed_deposit_paid_for_preorder(self):
        self._set_stock(self.product, 0)
        order = self._make_order(qty=1)
        order.grove_stripe_session_id = "cs_dep"
        order.grove_preorder_variant_ids = str(self.product.id)
        result = grove_main._handle_session_completed(self.env, {"id": "cs_dep", "payment_intent": "pi_dep"})
        self.assertEqual(result, "deposit_paid")
        self.assertEqual(order.grove_checkout_status, "deposit_paid")

    def test_session_completed_oversell_refunds(self):
        self._set_stock(self.product, 0)
        order = self._make_order(qty=1)
        order.grove_stripe_session_id = "cs_over"
        order.grove_preorder_variant_ids = ""  # charged in full, now unfulfillable

        calls = {}
        orig = stripe_gateway.create_refund

        def fake_refund(secret_key, payment_intent, **kwargs):
            calls["payment_intent"] = payment_intent
            return {"id": "re_1", "status": "succeeded"}

        stripe_gateway.create_refund = fake_refund
        try:
            result = grove_main._handle_session_completed(self.env, {"id": "cs_over", "payment_intent": "pi_over"})
        finally:
            stripe_gateway.create_refund = orig

        self.assertEqual(result, "refunded_oversell")
        self.assertEqual(calls.get("payment_intent"), "pi_over")
        self.assertEqual(order.grove_checkout_status, "refunded_oversell")

    def test_session_expired_marks_expired(self):
        order = self._make_order(qty=1)
        order.grove_stripe_session_id = "cs_exp"
        result = grove_main._handle_session_expired(self.env, {"id": "cs_exp"})
        self.assertEqual(result, "expired")
        self.assertEqual(order.grove_checkout_status, "expired")

    def test_unknown_session_is_not_found(self):
        self.assertEqual(grove_main._handle_session_expired(self.env, {"id": "cs_missing"}), "order_not_found")

    # ── ship-time settlement (GOL-2053) ──────────────────────────────────

    def _settleable_order(self, qty=2, charged_today=20.0, actual_shipping=15.0, ship=True):
        """A deposit-paid order primed for ship-time settlement: short stock
        (preorder), the deposit already taken, and the actual label cost known."""
        self._seed_wv_tax()
        self._set_stock(self.product, 0)
        order = self._make_order(qty=qty)
        if ship:
            self._add_shipping_line(order)
        order.write(
            {
                "grove_checkout_status": "deposit_paid",
                "grove_fulfillment": "ship" if ship else "pickup",
                "grove_amount_charged_today": charged_today,
                "grove_actual_shipping_cost": actual_shipping,
                "grove_stripe_customer": "cus_test",
                "grove_stripe_payment_method": "pm_test",
                "grove_stripe_session_id": "cs_settle",
            }
        )
        return order

    def _fake_tax_calc(self, tax_cents):
        """Patch the Stripe Tax calc + transaction so settlement never touches the
        network and the returned tax is deterministic (GOL-2568). ``tax_cents`` is
        Stripe's authoritative tax on the actual goods+shipping base. Also forces
        the per-tenant cutover flag ON — these are the Stripe-Tax-enabled
        settlement tests; the flag-OFF settlement path (Odoo tax) is covered
        separately in ``test_flag_off_settlement_uses_odoo_tax``."""
        return (
            mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=True),
            mock.patch.object(
                stripe_gateway,
                "create_tax_calculation",
                return_value={
                    "id": "taxcalc_t",
                    "tax_amount_exclusive": tax_cents,
                    "tax_breakdown": [{"jurisdiction": {"display_name": "West Virginia"}, "amount": tax_cents}],
                },
            ),
            mock.patch.object(stripe_gateway, "create_tax_transaction", return_value={"id": "taxtxn_t"}),
        )

    def test_settlement_charges_balance_off_session(self):
        """Acceptance 2/3: the deferred balance = actual goods + actual shipping +
        Stripe Tax − deposit already paid, captured off-session against the saved
        card with an order-scoped Idempotency-Key (GOL-2568: tax is Stripe's)."""
        # 2×$25 goods + $15 actual shipping + $2.50 flat S&H fee (GOL-2923, Josh
        # 2026-10-13; was $5 GOL-2895) = $67.50 base. The fee rides on the GROVE-SHIP
        # line at settlement; grove_actual_shipping_cost stays the raw $15 carrier spend.
        order = self._settleable_order()
        captured = {}

        def fake_pi(secret_key, **kwargs):
            captured.update(kwargs)
            captured["secret_key"] = secret_key
            return {"id": "pi_settled", "status": "succeeded"}

        flag_p, tax_calc_p, tax_txn_p = self._fake_tax_calc(390)  # $3.90 Stripe tax (mocked)
        with (
            mock.patch.object(stripe_gateway, "create_payment_intent", side_effect=fake_pi),
            flag_p,
            tax_calc_p,
            tax_txn_p,
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            result = grove_main.settle_order_at_ship(self.env, order)

        self.assertEqual(result, "settled")
        self.assertEqual(order.grove_checkout_status, "settled")
        self.assertEqual(order.grove_settlement_payment_intent, "pi_settled")
        self.assertEqual(order.grove_settlement_attempts, 1)
        # The quoted shipping line was rewritten to the ACTUAL bought cost + the
        # flat $2.50 S&H fee (GOL-2923, Josh 2026-10-13; was $5): $15.00 + $2.50 = $17.50.
        self.assertEqual(grove_main._settlement_shipping_line(order).price_unit, 17.50)
        # Charged = $67.50 base ($50 goods + $17.50 shipping+fee) + $3.90 Stripe tax
        # − $20 deposit = $51.40.
        self.assertEqual(captured["amount_cents"], stripe_gateway.to_cents(51.40))
        self.assertEqual(order.grove_stripe_tax_amount, 3.90)
        self.assertEqual(captured["customer"], "cus_test")
        self.assertEqual(captured["payment_method"], "pm_test")
        self.assertTrue(captured["idempotency_key"].startswith("grove-settle-"))

    def test_settlement_tax_calc_sends_shipping_as_shipping_cost(self):
        """GOL-3992: the ship-time tax calc must pass the shipping line through
        ``shipping_cost``, not as a ``line_items`` entry carrying the shipping tax
        code — Stripe rejects that and every settlement silently fell back to Odoo
        tax. The base (goods + shipping) is unchanged, so the balance still nets
        out to the same amount."""
        order = self._settleable_order()

        # The fixture's GROVE-SHIP line still carries the $12.50 checkout estimate;
        # settlement rewrites it to actual + S&H before the tax calc, so do the
        # same here before reading the helpers directly.
        grove_main._recompute_ship_total(self.env, order)

        # Goods-only line items; shipping lifted into shipping_cost.
        line_items = grove_main._settlement_tax_line_items(order)
        shipping_cost = grove_main._settlement_shipping_cost(order)
        ship_codes_on_lines = [li for li in line_items if li["tax_code"] == stripe_gateway.TAX_CODE_SHIPPING]
        self.assertEqual(ship_codes_on_lines, [], "shipping tax code leaked onto a settlement line item")
        self.assertIsNotNone(shipping_cost)
        self.assertEqual(shipping_cost["tax_code"], stripe_gateway.TAX_CODE_SHIPPING)
        # $15 actual shipping + $2.50 S&H fee = $17.50 → 1750 cents.
        self.assertEqual(shipping_cost["amount"], stripe_gateway.to_cents(17.50))

        captured = {}

        def fake_calc(secret_key, **kwargs):
            captured.update(kwargs)
            return {
                "id": "taxcalc_t",
                "tax_amount_exclusive": 390,
                "tax_breakdown": [{"jurisdiction": {"display_name": "West Virginia"}, "amount": 390}],
            }

        with (
            mock.patch.object(grove_main, "_stripe_tax_enabled", return_value=True),
            mock.patch.object(stripe_gateway, "create_tax_calculation", side_effect=fake_calc),
            mock.patch.object(stripe_gateway, "create_tax_transaction", return_value={"id": "taxtxn_t"}),
            mock.patch.object(
                stripe_gateway, "create_payment_intent", return_value={"id": "pi_x", "status": "succeeded"}
            ),
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            result = grove_main.settle_order_at_ship(self.env, order)

        self.assertEqual(result, "settled")
        # The gateway saw shipping ONLY via shipping_cost, and no goods line carried
        # the shipping tax code.
        self.assertEqual(captured["shipping_cost"]["tax_code"], stripe_gateway.TAX_CODE_SHIPPING)
        self.assertEqual(captured["shipping_cost"]["amount"], stripe_gateway.to_cents(17.50))
        self.assertTrue(
            all(li["tax_code"] != stripe_gateway.TAX_CODE_SHIPPING for li in captured["line_items"]),
            "shipping tax code must never appear in the calc line_items (GOL-3992)",
        )
        # Base + Stripe tax still folds in shipping: Stripe recorded the $3.90 tax.
        self.assertEqual(order.grove_stripe_tax_amount, 3.90)
        self.assertIn("West Virginia", order.grove_stripe_tax_jurisdictions or "")

    def test_settlement_is_idempotent_once_settled(self):
        """A retried ship on an already-settled order never charges again."""
        order = self._settleable_order()
        order.grove_checkout_status = "settled"
        pi = mock.Mock()
        with mock.patch.object(stripe_gateway, "create_payment_intent", pi):
            result = grove_main.settle_order_at_ship(self.env, order)
        self.assertEqual(result, "already_settled")
        pi.assert_not_called()

    def test_settlement_skips_fully_paid_order(self):
        """A fully-in-stock 'paid' order collected shipping+tax at checkout and
        has nothing to settle."""
        order = self._settleable_order()
        order.grove_checkout_status = "paid"
        pi = mock.Mock()
        with mock.patch.object(stripe_gateway, "create_payment_intent", pi):
            self.assertEqual(grove_main.settle_order_at_ship(self.env, order), "not_applicable")
        pi.assert_not_called()

    def test_settlement_decline_marks_failed_and_duns(self):
        """Acceptance 4: a card decline keeps the order shipped, flags
        settlement_failed, and emails the customer a dunning link."""
        order = self._settleable_order()
        mails_before = self.env["mail.mail"].search_count([])

        def fake_decline(secret_key, **kwargs):
            raise stripe_gateway.StripeCardError(
                "declined", code="card_declined", decline_code="do_not_honor", payment_intent="pi_bad"
            )

        flag_p, tax_calc_p, tax_txn_p = self._fake_tax_calc(390)
        with (
            mock.patch.object(stripe_gateway, "create_payment_intent", side_effect=fake_decline),
            mock.patch.object(stripe_gateway, "create_checkout_session", return_value={"url": "https://pay.example/x"}),
            flag_p,
            tax_calc_p,
            tax_txn_p,
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
            mute_logger("odoo.addons.mail.models.mail_mail"),
        ):
            result = grove_main.settle_order_at_ship(self.env, order)

        self.assertEqual(result, "settlement_failed")
        self.assertEqual(order.grove_checkout_status, "settlement_failed")
        self.assertEqual(order.grove_settlement_attempts, 1)
        self.assertEqual(order.grove_settlement_payment_intent, "pi_bad")
        self.assertGreater(self.env["mail.mail"].search_count([]), mails_before)

    def test_settlement_resolves_card_from_deposit_intent(self):
        """When the card ids weren't cached on the order, settlement reads them
        back from the deposit intent and caches them for the retry."""
        order = self._settleable_order()
        order.write(
            {
                "grove_stripe_customer": False,
                "grove_stripe_payment_method": False,
                "grove_stripe_payment_intent": "pi_dep",
            }
        )
        captured = {}

        def fake_pi(secret_key, **kwargs):
            captured.update(kwargs)
            return {"id": "pi_s"}

        flag_p, tax_calc_p, tax_txn_p = self._fake_tax_calc(390)
        with (
            mock.patch.object(stripe_gateway, "create_payment_intent", side_effect=fake_pi),
            mock.patch.object(
                stripe_gateway, "retrieve_payment_intent", return_value={"customer": "cus_r", "payment_method": "pm_r"}
            ),
            flag_p,
            tax_calc_p,
            tax_txn_p,
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            self.assertEqual(grove_main.settle_order_at_ship(self.env, order), "settled")

        self.assertEqual(captured["customer"], "cus_r")
        self.assertEqual(captured["payment_method"], "pm_r")
        self.assertEqual(order.grove_stripe_customer, "cus_r")
        self.assertEqual(order.grove_stripe_payment_method, "pm_r")

    def test_settlement_pickup_has_no_shipping_line(self):
        """Acceptance verification: a farm-pickup preorder settles the tree
        balance + Stripe (WV) tax with no shipping line to rewrite."""
        order = self._settleable_order(qty=1, charged_today=10.0, actual_shipping=0.0, ship=False)
        captured = {}

        def fake_pi(secret_key, **kwargs):
            captured.update(kwargs)
            return {"id": "pi_pickup"}

        flag_p, tax_calc_p, tax_txn_p = self._fake_tax_calc(150)  # $1.50 on the $25 tree
        with (
            mock.patch.object(stripe_gateway, "create_payment_intent", side_effect=fake_pi),
            flag_p,
            tax_calc_p,
            tax_txn_p,
            mock.patch.dict("os.environ", {"stripe_test_secret_key": "sk_test"}, clear=False),
        ):
            self.assertEqual(grove_main.settle_order_at_ship(self.env, order), "settled")

        self.assertFalse(grove_main._settlement_shipping_line(order))
        # $25 tree + $1.50 Stripe tax − $10 deposit = $16.50.
        self.assertEqual(captured["amount_cents"], stripe_gateway.to_cents(16.50))

    def test_dunning_payment_settles_without_reconfirming(self):
        """A customer paying the dunning link (purpose=settlement) settles the
        order directly — no oversell/confirm/receipt replay."""
        order = self._settleable_order()
        order.grove_checkout_status = "settlement_failed"
        session = {
            "id": "cs_dun",
            "payment_intent": "pi_dun",
            "metadata": {"order_id": str(order.id), "purpose": "settlement"},
        }
        self.assertEqual(grove_main._handle_session_completed(self.env, session), "settled")
        self.assertEqual(order.grove_checkout_status, "settled")
        self.assertEqual(order.grove_settlement_payment_intent, "pi_dun")

    def test_retry_cron_reattempts_within_limit(self):
        """The retry cron re-settles a failed order while attempts remain, and
        stops once grove_headless.settlement_max_retries is reached."""
        order = self._settleable_order()
        order.write({"grove_checkout_status": "settlement_failed", "grove_settlement_attempts": 3})
        self.env["ir.config_parameter"].sudo().set_param("grove_headless.settlement_max_retries", "3")
        pi = mock.Mock()
        with mock.patch.object(stripe_gateway, "create_payment_intent", pi):
            self.env["sale.order"]._cron_retry_settlements()
        pi.assert_not_called()  # already at the cap → left for manual re-trigger

    # ── idempotency ledger ───────────────────────────────────────────────

    def test_event_id_is_unique(self):
        Event = self.env["grove.stripe.event"]
        Event.create({"event_id": "evt_dup", "event_type": "checkout.session.completed"})
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError):
            with self.cr.savepoint():
                Event.create({"event_id": "evt_dup", "event_type": "checkout.session.completed"})

    # ── transactional email (GOL-988) ────────────────────────────────────

    def test_order_confirmation_email_sent_on_paid(self):
        """A paid checkout sends the standard sale confirmation receipt for that
        order, so Odoo's outgoing mail server (Mailgun) delivers a branded email."""
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        order.grove_stripe_session_id = "cs_mail"
        sent = {}
        Template = type(self.env["mail.template"])
        orig = Template.send_mail

        def fake_send_mail(self_t, res_id, **kwargs):
            sent["res_id"] = res_id
            sent["xmlid"] = self_t.get_external_id().get(self_t.id)
            return 0

        Template.send_mail = fake_send_mail
        try:
            grove_main._handle_session_completed(self.env, {"id": "cs_mail", "payment_intent": "pi_mail"})
        finally:
            Template.send_mail = orig
        self.assertEqual(sent.get("res_id"), order.id)
        self.assertEqual(sent.get("xmlid"), "sale.mail_template_sale_confirmation")

    def test_order_confirmation_skipped_without_email(self):
        """No partner email → no receipt attempt, and the webhook still succeeds."""
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        order.grove_stripe_session_id = "cs_noemail"
        self.partner.email = False
        sent = {}
        Template = type(self.env["mail.template"])
        orig = Template.send_mail

        def fake_send_mail(self_t, res_id, **kwargs):
            sent["called"] = True

        Template.send_mail = fake_send_mail
        try:
            result = grove_main._handle_session_completed(self.env, {"id": "cs_noemail", "payment_intent": "pi_x"})
        finally:
            Template.send_mail = orig
        self.assertEqual(result, "paid")
        self.assertNotIn("called", sent)

    def test_shipping_status_transition_notifies_once(self):
        """A status change emails the customer; a repeat webhook for the same
        status is a no-op (idempotent). Non-notify statuses update silently."""
        order = self._make_order(qty=1)
        order.grove_delivery_status = "label_purchased"
        calls = []
        orig = grove_main._notify_shipping_status

        def fake_notify(env, notify_order, notify_status, notify_tracking):
            calls.append(notify_status)

        grove_main._notify_shipping_status = fake_notify
        try:
            first = grove_main._apply_delivery_status(self.env, order, "transit", "TRACK123")
            repeat = grove_main._apply_delivery_status(self.env, order, "transit", "TRACK123")
            delivered = grove_main._apply_delivery_status(self.env, order, "delivered", "TRACK123")
        finally:
            grove_main._notify_shipping_status = orig
        self.assertTrue(first)
        self.assertFalse(repeat)
        self.assertTrue(delivered)
        self.assertEqual(calls, ["transit", "delivered"])
        self.assertEqual(order.grove_delivery_status, "delivered")

    def test_shipping_notification_builds_customer_email(self):
        """The shipping notice is a real email to the customer carrying the
        tracking number; a non-notify status produces no email."""
        order = self._make_order(qty=1)
        with mute_logger("odoo.addons.mail.models.mail_mail"):
            grove_main._notify_shipping_status(self.env, order, "transit", "TRACK999")
            grove_main._notify_shipping_status(self.env, order, "pre_transit", "TRACK999")
        shipped = self.env["mail.mail"].search([("subject", "ilike", "has shipped")])
        self.assertEqual(len(shipped), 1)
        self.assertEqual(shipped.email_to, self.partner.email)
        self.assertIn("TRACK999", shipped.body_html or "")

    # ── preorder deposit email (GOL-1666) ────────────────────────────────

    def test_preorder_deposit_email_sent_alongside_receipt(self):
        """A deposit_paid checkout emails the ratified deposit explainer in
        addition to the standard receipt; a full-charge order does not."""
        self._set_stock(self.product, 0)
        order = self._make_order(qty=1)
        order.grove_stripe_session_id = "cs_dep_mail"
        order.grove_preorder_variant_ids = str(self.product.id)
        Template = type(self.env["mail.template"])
        orig = Template.send_mail
        Template.send_mail = lambda self_t, res_id, **kw: 0  # stub the branded receipt
        try:
            with mute_logger("odoo.addons.mail.models.mail_mail"):
                result = grove_main._handle_session_completed(
                    self.env, {"id": "cs_dep_mail", "payment_intent": "pi_dep_mail"}
                )
        finally:
            Template.send_mail = orig
        self.assertEqual(result, "deposit_paid")
        deposit_mail = self.env["mail.mail"].search([("subject", "ilike", f"preorder deposit for {order.name}")])
        self.assertEqual(len(deposit_mail), 1)
        body = deposit_mail.body_html or ""
        self.assertIn("$10 deposit per tree today", body)
        self.assertIn("balance", body)
        self.assertNotIn("—", body)

    def test_no_preorder_deposit_email_for_full_charge(self):
        """An in-stock (full-charge) order sends no deposit explainer."""
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        order.grove_stripe_session_id = "cs_full_mail"
        Template = type(self.env["mail.template"])
        orig = Template.send_mail
        Template.send_mail = lambda self_t, res_id, **kw: 0
        try:
            with mute_logger("odoo.addons.mail.models.mail_mail"):
                grove_main._handle_session_completed(self.env, {"id": "cs_full_mail", "payment_intent": "pi_full"})
        finally:
            Template.send_mail = orig
        self.assertFalse(self.env["mail.mail"].search([("subject", "ilike", "preorder deposit")]))

    def test_preship_email_carries_balance_line_for_preorder(self):
        """The shipped/transit email spells out the deposit/balance arrangement
        for a preorder, and omits it for a full-charge order."""
        preorder = self._make_order(qty=1)
        preorder.grove_preorder_variant_ids = str(self.product.id)
        full = self._make_order(qty=1)
        full.grove_preorder_variant_ids = ""
        with mute_logger("odoo.addons.mail.models.mail_mail"):
            grove_main._notify_shipping_status(self.env, preorder, "transit", "TRK_DEP")
            grove_main._notify_shipping_status(self.env, full, "transit", "TRK_FULL")
        pre_mail = self.env["mail.mail"].search([("body_html", "ilike", "TRK_DEP")])
        full_mail = self.env["mail.mail"].search([("body_html", "ilike", "TRK_FULL")])
        self.assertIn("deposit per tree", pre_mail.body_html or "")
        self.assertNotIn("deposit per tree", full_mail.body_html or "")

    # ── new-order ops chain: Discord ping + merchant email (GOL-1933/1936) ─
    #
    # These exercise the webhook WIRING added in PR #140: _handle_session_completed
    # → _notify_new_order / _notify_merchant_email. The pure formatters live in
    # models/order_alerts.py and are unit-tested under pytest; here we prove the
    # webhook actually calls them with the confirmed order's context, on the paid
    # AND deposit paths, both fulfilment types, and that both are best-effort
    # (a failure never rolls back a payment that was already recorded).

    def test_new_order_fires_discord_ping_with_order_context(self):
        """A paid in-stock checkout pings the ops channel exactly once, with the
        order ref, customer, item lines, total, and the Shipping label."""
        self._set_stock(self.product, 5)
        order = self._make_order(qty=2)
        order.grove_fulfillment = "ship"
        order.grove_stripe_session_id = "cs_disc"
        pings = []
        orig = grove_main._notify_discord
        grove_main._notify_discord = lambda message, channel=None, env=None: pings.append(message)
        try:
            with mute_logger("odoo.addons.mail.models.mail_mail"):
                result = grove_main._handle_session_completed(self.env, {"id": "cs_disc", "payment_intent": "pi_disc"})
        finally:
            grove_main._notify_discord = orig
        self.assertEqual(result, "paid")
        # exactly one ping: the new-order alert (no oversell fires on this path)
        self.assertEqual(len(pings), 1)
        msg = pings[0]
        self.assertIn("New order", msg)
        self.assertIn(order.name, msg)
        self.assertIn("Shipping", msg)
        self.assertIn("2× Pawpaw 'Shenandoah'", msg)
        self.assertIn("Total:", msg)
        self.assertIn("cart@example.com", msg)

    def test_new_order_deposit_labels_preorder_ping(self):
        """A deposit_paid preorder pings with the '(deposit)' wording so staff
        can tell a reservation apart from a full-charge sale."""
        self._set_stock(self.product, 0)
        order = self._make_order(qty=1)
        order.grove_fulfillment = "ship"
        order.grove_stripe_session_id = "cs_disc_dep"
        order.grove_preorder_variant_ids = str(self.product.id)
        pings = []
        orig = grove_main._notify_discord
        grove_main._notify_discord = lambda message, channel=None, env=None: pings.append(message)
        try:
            with mute_logger("odoo.addons.mail.models.mail_mail"):
                result = grove_main._handle_session_completed(
                    self.env, {"id": "cs_disc_dep", "payment_intent": "pi_disc_dep"}
                )
        finally:
            grove_main._notify_discord = orig
        self.assertEqual(result, "deposit_paid")
        self.assertEqual(len(pings), 1)
        self.assertIn("New preorder (deposit)", pings[0])

    def test_new_order_pickup_labels_farm_pickup(self):
        """A pickup order still pings (no label is owed, but staff must know),
        worded with the Farm pickup label."""
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        order.grove_fulfillment = "pickup"
        order.grove_stripe_session_id = "cs_pickup"
        pings = []
        orig = grove_main._notify_discord
        grove_main._notify_discord = lambda message, channel=None, env=None: pings.append(message)
        try:
            with mute_logger("odoo.addons.mail.models.mail_mail"):
                grove_main._handle_session_completed(self.env, {"id": "cs_pickup", "payment_intent": "pi_pickup"})
        finally:
            grove_main._notify_discord = orig
        self.assertEqual(len(pings), 1)
        self.assertIn("Farm pickup", pings[0])

    def test_new_order_sends_merchant_email_to_company(self):
        """The merchant notification is a real email to order.company_id.email,
        distinct from the customer receipt, carrying the order + ship-to."""
        self.company.email = "ops@goldberrygrove.farm"
        self.partner.write({"street": "1 Grove Ln", "city": "Elkview", "zip": "25071"})
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        order.grove_fulfillment = "ship"
        order.partner_shipping_id = self.partner.id
        order.grove_stripe_session_id = "cs_merch"
        Template = type(self.env["mail.template"])
        orig = Template.send_mail
        Template.send_mail = lambda self_t, res_id, **kw: 0  # stub the branded customer receipt
        try:
            with mute_logger("odoo.addons.mail.models.mail_mail"):
                grove_main._handle_session_completed(self.env, {"id": "cs_merch", "payment_intent": "pi_merch"})
        finally:
            Template.send_mail = orig
        merch = self.env["mail.mail"].search([("email_to", "=", "ops@goldberrygrove.farm")])
        self.assertEqual(len(merch), 1)
        self.assertIn("New order", merch.subject)
        self.assertIn("Shipping", merch.subject)
        body = merch.body_html or ""
        self.assertIn("Ship to:", body)
        self.assertIn("Elkview", body)
        self.assertIn(order.name, body)

    def test_merchant_email_skipped_when_company_email_missing(self):
        """No company email → no merchant alert, and the webhook still succeeds
        (best-effort; the gap is logged loudly, never fatal)."""
        self.company.email = False
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        order.grove_fulfillment = "pickup"
        order.grove_stripe_session_id = "cs_no_company_email"
        Template = type(self.env["mail.template"])
        orig = Template.send_mail
        Template.send_mail = lambda self_t, res_id, **kw: 0
        try:
            with mute_logger("odoo.addons.mail.models.mail_mail"):
                result = grove_main._handle_session_completed(
                    self.env, {"id": "cs_no_company_email", "payment_intent": "pi_nce"}
                )
        finally:
            Template.send_mail = orig
        self.assertEqual(result, "paid")
        self.assertFalse(self.env["mail.mail"].search([("subject", "ilike", "New order")]))

    def test_notify_failure_never_breaks_webhook(self):
        """A raising Discord notify is swallowed — the payment is already
        recorded, so the webhook must still report the order paid."""
        self.company.email = "ops@goldberrygrove.farm"
        self._set_stock(self.product, 5)
        order = self._make_order(qty=1)
        order.grove_fulfillment = "ship"
        order.grove_stripe_session_id = "cs_notify_raise"

        def boom(message, channel=None):
            raise RuntimeError("discord down")

        orig = grove_main._notify_discord
        grove_main._notify_discord = boom
        Template = type(self.env["mail.template"])
        orig_tmpl = Template.send_mail
        Template.send_mail = lambda self_t, res_id, **kw: 0
        try:
            with mute_logger("odoo.addons.mail.models.mail_mail"):
                result = grove_main._handle_session_completed(
                    self.env, {"id": "cs_notify_raise", "payment_intent": "pi_raise"}
                )
        finally:
            grove_main._notify_discord = orig
            Template.send_mail = orig_tmpl
        self.assertEqual(result, "paid")
        self.assertEqual(order.grove_checkout_status, "paid")


@tagged("post_install", "-at_install")
class TestStripeWebhookRedelivery(GroveTaxFixtureMixin, HttpCase):
    """End-to-end idempotency of the new-order ops chain through the real
    `/grove/api/v1/stripe/webhook` route (GOL-1941).

    The dedupe that guarantees "notify exactly once" lives in the route itself
    (the `grove.stripe.event` ledger short-circuits a redelivered event BEFORE
    `_handle_session_completed` runs), not in the notify helpers. The direct-call
    tests in TestStripeCheckout prove the ping + merchant email fire with the
    right content; this proves a Stripe retry of the SAME event id does not fire
    either of them a second time. HttpCase (not TransactionCase) so the request
    goes through signature verification and the ledger gate for real.
    """

    def setUp(self):
        super().setUp()
        self.company = self.env.ref("base.main_company")
        self.company.email = "ops@goldberrygrove.farm"
        self.partner = self.env["res.partner"].create(
            {"name": "Cart Customer", "email": "cart@example.com", "company_id": self.company.id}
        )
        self.warehouse = self.env["stock.warehouse"].search([("company_id", "=", self.company.id)], limit=1)
        self.location = self.warehouse.lot_stock_id
        self.product = self.env["product.product"].create(
            {"name": "Pawpaw 'Shenandoah'", "type": "consu", "is_storable": True, "list_price": 25.0}
        )
        self.env["stock.quant"]._update_available_quantity(self.product, self.location, 5)
        self.product.invalidate_recordset(["qty_available", "free_qty"])

    def _make_order(self, session_id, qty=2.0):
        order = (
            self.env["sale.order"]
            .with_company(self.company)
            .create(
                {
                    "partner_id": self.partner.id,
                    "company_id": self.company.id,
                    "order_line": [(0, 0, {"product_id": self.product.id, "product_uom_qty": qty})],
                }
            )
        )
        order.grove_fulfillment = "ship"
        order.grove_stripe_session_id = session_id
        return order

    def test_redelivered_event_notifies_exactly_once(self):
        """Posting the SAME checkout.session.completed event twice reconciles the
        order once and pings ops + emails the merchant exactly once; the second
        delivery is reported as a duplicate and never re-enters the notify path."""
        secret = "whsec_redeliver"
        order = self._make_order("cs_redeliver")
        body = json.dumps(
            {
                "id": "evt_redeliver",
                "type": "checkout.session.completed",
                "data": {"object": {"id": "cs_redeliver", "payment_intent": "pi_redeliver"}},
            }
        ).encode("utf-8")
        sig = TestStripeCheckout._sign(secret, body)
        headers = {
            "X-Odoo-Database": get_db_name(),
            "Stripe-Signature": sig,
            "Content-Type": "application/json",
        }

        new_order_calls = []
        merchant_calls = []
        orig_new_order = grove_main._notify_new_order
        orig_merchant = grove_main._notify_merchant_email
        grove_main._notify_new_order = lambda env, order, is_deposit: new_order_calls.append(order.name)
        grove_main._notify_merchant_email = lambda env, order, is_deposit: merchant_calls.append(order.name)
        try:
            with (
                mock.patch.dict("os.environ", {"stripe_webhook_secret_nursery": secret}, clear=False),
                mute_logger("odoo.addons.mail.models.mail_mail"),
            ):
                first = self.url_open("/grove/api/v1/stripe/webhook", data=body, headers=headers)
                second = self.url_open("/grove/api/v1/stripe/webhook", data=body, headers=headers)
        finally:
            grove_main._notify_new_order = orig_new_order
            grove_main._notify_merchant_email = orig_merchant

        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), {"ok": True, "result": "paid"})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json(), {"ok": True, "duplicate": True})

        # The whole notify chain ran once — the ledger gate stopped the retry
        # before _handle_session_completed, so neither helper was re-invoked.
        self.assertEqual(new_order_calls, [order.name])
        self.assertEqual(merchant_calls, [order.name])
        # And exactly one ledger row exists for the event id.
        self.assertEqual(
            self.env["grove.stripe.event"].search_count([("event_id", "=", "evt_redeliver")]),
            1,
        )
        # The order reconciled to paid (proves delivery 1 actually processed,
        # not just that both deliveries were treated as duplicates).
        self.assertEqual(order.grove_checkout_status, "paid")


@tagged("post_install", "-at_install")
class TestDormancyWindowConfig(TransactionCase):
    """The dormancy window is Odoo-editable via ir.config_parameter (GOL-1906,
    Josh 2026-09-07: "we should be able to toggle these dates in odoo"). The env
    boundary reads the two MM-DD params and FAILS CLOSED on a malformed value —
    never a silent fallback to the seed, which is how a wrong window would ship
    underpriced labels unnoticed."""

    def test_reads_configured_non_default_window(self):
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("grove_headless.dormancy_start", "12-15")
        icp.set_param("grove_headless.dormancy_end", "03-31")
        self.assertEqual(dormancy_window(self.env), ((12, 15), (3, 31)))

    def test_unset_params_use_seeded_default(self):
        # Clearing the rows leaves get_param to return the seeded default string,
        # so the resolved window is the ratified Nov 1 – Apr 15.
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("grove_headless.dormancy_start", False)
        icp.set_param("grove_headless.dormancy_end", False)
        self.assertEqual(dormancy_window(self.env), ((11, 1), (4, 15)))

    def test_malformed_value_fails_closed(self):
        icp = self.env["ir.config_parameter"].sudo()
        # A year-bearing value would break the year-wrap logic — must raise, not
        # revert to the seed.
        icp.set_param("grove_headless.dormancy_start", "2026-11-01")
        icp.set_param("grove_headless.dormancy_end", "04-15")
        with self.assertRaises(ValueError):
            dormancy_window(self.env)
