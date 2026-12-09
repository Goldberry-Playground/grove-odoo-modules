"""Regression tests for the WV sales tax binding.

Guards the fix for the long-standing bug where WV state tax was *defined* but
never *applied* — orders fell back to the demo 15% Chart of Accounts default
(GOL-1021, and again on prod as GOL-2449). Josh's 2026-09-22 ruling made the
web/POS tax **6% WV state only** (no municipal, no group), on goods AND shipping.
These tests assert the binding (default tax + a real sale order line charging
exactly 6%) plus the company-integrity guard so the regression cannot silently
return.

post_install: needs the post_init_hook + data files to have run during init.
"""

from unittest.mock import patch

from odoo.addons.grove_headless.controllers import main as gh_main
from odoo.addons.grove_headless.hooks import WV_MUNI_NAME, WV_STATE_NAME
from odoo.addons.grove_headless.tests.common import GroveTaxFixtureMixin
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestWvSalesTax(GroveTaxFixtureMixin, TransactionCase):
    def setUp(self):
        super().setUp()
        self.company = self.env.ref("base.main_company")

    def _state_tax(self):
        return self.env["account.tax"].search(
            [
                ("name", "=", WV_STATE_NAME),
                ("company_id", "=", self.company.id),
                ("amount_type", "=", "percent"),
            ],
            limit=1,
        )

    def test_company_has_wv_state_default_tax(self):
        """A 6% WV state tax exists for the company (single percent tax, no group)."""
        state = self._state_tax()
        self.assertTrue(state, "WV State Sales Tax 6% should exist")
        self.assertEqual(state.amount, 6.0)
        self.assertEqual(state.amount_type, "percent")

    def test_municipal_record_kept_but_not_bound(self):
        """The 1% municipal record is kept for the books but never made the default."""
        muni = self.env["account.tax"].search(
            [("name", "=", WV_MUNI_NAME), ("company_id", "=", self.company.id)],
            limit=1,
        )
        self.assertTrue(muni, "WV Municipal Tax 1% record should still exist")
        default_ids = self.env["ir.default"]._get("product.template", "taxes_id", company_id=self.company.id)
        self.assertNotIn(muni.id, default_ids or [], "municipal tax must not be a product default")

    def test_new_product_defaults_to_wv_state_tax(self):
        """A product created in the company context defaults to the WV state tax."""
        default_tax_ids = self.env["ir.default"]._get("product.template", "taxes_id", company_id=self.company.id)
        self.assertTrue(default_tax_ids, "ir.default for product taxes_id should be set")
        default_taxes = self.env["account.tax"].browse(default_tax_ids)
        self.assertEqual(default_taxes.mapped("name"), [WV_STATE_NAME])

    def test_sale_order_line_charges_6_percent(self):
        """The end-to-end check: a $100 line is taxed exactly $6.00 (not $15, not $7)."""
        state = self._state_tax()
        product = self.env["product.product"].create(
            {
                "name": "Test Fruit Tree",
                "type": "consu",
                "list_price": 100.0,
                "taxes_id": [(6, 0, state.ids)],
            }
        )
        partner = self.env["res.partner"].create({"name": "Market Customer"})
        order = (
            self.env["sale.order"]
            .with_company(self.company)
            .create(
                {
                    "partner_id": partner.id,
                    "company_id": self.company.id,
                    "order_line": [
                        (
                            0,
                            0,
                            {
                                "product_id": product.id,
                                "product_uom_qty": 1.0,
                                "price_unit": 100.0,
                            },
                        )
                    ],
                }
            )
        )
        line = order.order_line
        self.assertAlmostEqual(line.price_tax, 6.0, places=2, msg="line tax should be 6%, not 15% or 7%")
        self.assertAlmostEqual(order.amount_tax, 6.0, places=2)
        self.assertAlmostEqual(order.amount_total, 106.0, places=2)


@tagged("post_install", "-at_install")
class TestSharedProductKeepBothTax(GroveTaxFixtureMixin, TransactionCase):
    """GOL-4185 keep-both: a company-less (shared) product carries EVERY Grove
    root's WV 6% state tax, so a farm order and a nursery order on the SAME shared
    product are each taxed 6% — never 0%.

    Once At The Grove Nursery is detached into its own accounting root, the farm's
    WV tax is no longer usable on a nursery order and vice versa. If the shared
    orchard catalog (gift cards, POS system products, …) carried only one root's
    tax, a sale by the OTHER root would resolve no tax and under-collect. The fix
    keeps both taxes on the shared ``taxes_id``; Odoo's
    ``account.tax._filter_taxes_by_company`` returns the closest-company match per
    line, so each order is charged its own root's 6%.

    Modelled with a standalone nursery company (parent_id unset) so it mirrors the
    post-detach topology. The nursery tax uses a distinct name on purpose: the
    chartless CI DB enforces account.tax name-uniqueness globally (see
    tests/common.py), and the order-time filter keys off the owning COMPANY, not
    the name — which is the whole mechanism under test.
    """

    def setUp(self):
        super().setUp()
        self.farm = self.env.ref("base.main_company")
        self.farm_state = self.env["account.tax"].search(
            [
                ("name", "=", WV_STATE_NAME),
                ("company_id", "=", self.farm.id),
                ("amount_type", "=", "percent"),
            ],
            limit=1,
        )
        self.assertTrue(self.farm_state, "farm WV state tax must exist (fixture)")

        # A detached nursery root (no parent) with its own WV 6% state tax.
        self.nursery = self.env["res.company"].create(
            {"name": "KeepBoth Nursery (test)", "currency_id": self.farm.currency_id.id}
        )
        self.assertFalse(self.nursery.parent_id, "test nursery must be a standalone root")
        # account.tax.tax_group_id is NOT NULL in Odoo 19 and has no default group
        # for a freshly-created standalone company, so give the nursery root its
        # own group (check_company: a tax's group must belong to a parent_of the
        # tax's company — the farm's group is not usable on a detached root).
        nursery_tax_group = (
            self.env["account.tax.group"]
            .with_company(self.nursery)
            .create({"name": "KeepBoth Nursery Taxes (test)", "company_id": self.nursery.id})
        )
        # account.tax.country_id is also NOT NULL in Odoo 19 and defaults from the
        # company's account_fiscal_country_id, which is unset on a freshly-created
        # standalone company (no chart installed). Reuse the farm tax's country —
        # it satisfies the DB constraint and keeps both WV taxes in the same
        # fiscal country, which is what the real detached topology looks like.
        self.nursery_state = (
            self.env["account.tax"]
            .with_company(self.nursery)
            .create(
                {
                    "name": "Nursery WV State Sales Tax 6% (test)",
                    "amount": 6.0,
                    "amount_type": "percent",
                    "type_tax_use": "sale",
                    "company_id": self.nursery.id,
                    "tax_group_id": nursery_tax_group.id,
                    "country_id": self.farm_state.country_id.id,
                }
            )
        )

        # The shared product: company-less, carrying BOTH roots' WV state taxes.
        self.shared_product = self.env["product.product"].create(
            {
                "name": "Shared Fruit Tree (keep-both)",
                "type": "consu",
                "list_price": 100.0,
                "company_id": False,
                "taxes_id": [(6, 0, (self.farm_state | self.nursery_state).ids)],
            }
        )

    def _order_for(self, company):
        partner = self.env["res.partner"].create({"name": f"Customer {company.name}"})
        return (
            self.env["sale.order"]
            .with_company(company)
            .create(
                {
                    "partner_id": partner.id,
                    "company_id": company.id,
                    "order_line": [
                        (0, 0, {"product_id": self.shared_product.id, "product_uom_qty": 1.0, "price_unit": 100.0})
                    ],
                }
            )
        )

    def test_shared_taxes_filter_to_one_tax_per_order_company(self):
        # The mechanism keep-both relies on: account.tax._filter_taxes_by_company
        # returns the closest-company match, so each root sees exactly its own tax.
        shared = self.shared_product.taxes_id
        self.assertEqual(shared._filter_taxes_by_company(self.farm), self.farm_state)
        self.assertEqual(shared._filter_taxes_by_company(self.nursery), self.nursery_state)

    def test_farm_order_on_shared_product_is_taxed_farm_wv_6_percent(self):
        order = self._order_for(self.farm)
        line = order.order_line
        self.assertEqual(line.tax_ids, self.farm_state, "farm order must resolve the FARM WV tax only")
        self.assertAlmostEqual(line.price_tax, 6.0, places=2)
        self.assertAlmostEqual(order.amount_total, 106.0, places=2)

    def test_nursery_order_on_shared_product_is_taxed_nursery_wv_6_percent(self):
        order = self._order_for(self.nursery)
        line = order.order_line
        self.assertEqual(line.tax_ids, self.nursery_state, "nursery order must resolve the NURSERY WV tax only")
        self.assertAlmostEqual(line.price_tax, 6.0, places=2)
        self.assertAlmostEqual(order.amount_total, 106.0, places=2)
        # The farm's tax must never leak onto a nursery order (the 0%-or-wrong-rate risk).
        self.assertNotIn(self.farm_state.id, line.tax_ids.ids)


@tagged("post_install", "-at_install")
class TestTaxCompanyIntegrity(GroveTaxFixtureMixin, TransactionCase):
    """GOL-2449 guard: no sale-able product may carry a tax owned by a DIFFERENT
    company (the prod defect where 52 nursery products carried company-1's demo
    15% tax), and the GROVE-SHIP shipping SKU must carry exactly the company's WV
    6% state tax."""

    def setUp(self):
        super().setUp()
        self.company = self.env.company

    def _state_tax(self):
        return self.env["account.tax"].search(
            [
                ("name", "=", WV_STATE_NAME),
                ("company_id", "=", self.company.id),
                ("amount_type", "=", "percent"),
            ],
            limit=1,
        )

    def test_no_saleable_product_carries_a_foreign_company_tax(self):
        templates = self.env["product.template"].search(
            [("sale_ok", "=", True), ("company_id", "in", [self.company.id, False])]
        )
        for tmpl in templates:
            foreign = tmpl.taxes_id.filtered(lambda t: t.company_id and t.company_id != self.company)
            self.assertFalse(
                foreign,
                f"{tmpl.display_name!r} carries a cross-company tax {foreign.mapped('name')} "
                f"(owner(s) {foreign.mapped('company_id.name')}) — should be this company's WV tax",
            )

    def test_shipping_product_carries_exactly_the_wv_state_tax(self):
        state = self._state_tax()
        self.assertTrue(state, "WV state tax must exist for the company")
        # Force the lazy shipping SKU into existence, then assert its tax.
        ship = gh_main._get_shipping_product(self.env, self.company)
        self.assertEqual(
            set(ship.taxes_id.ids),
            set(state.ids),
            f"{gh_main.SHIPPING_PRODUCT_CODE} must carry exactly the WV 6% state tax, "
            f"got {ship.taxes_id.mapped('name')}",
        )


@tagged("post_install", "-at_install")
class TestBranchCompanyTaxBinding(GroveTaxFixtureMixin, TransactionCase):
    """GOL-2449 regression: the WV 6% default must bind for a NON-main (branch)
    company, not just the first company the hook iterates.

    The nursery and GGG companies are branches of the Farm hierarchy root
    (data/grove_companies.xml). Odoo 19 scopes account.tax name-uniqueness to
    that root, so the *old* per-company create raised "Tax names must be unique!"
    for the branches and its swallowed failure left them on the demo 15% default
    — the exact prod defect. This asserts the branch is bound (reusing the shared
    root tax), so the regression cannot silently return.
    """

    def setUp(self):
        super().setUp()
        # A branch company (parent_id = base.main_company). Falls back to GGG if
        # the nursery xmlid is unavailable in a given DB.
        self.branch = self.env.ref("grove_headless.company_nursery", raise_if_not_found=False) or self.env.ref(
            "grove_headless.company_ggg"
        )
        self.assertTrue(self.branch.parent_id, "test company must be a branch, not the root")

    def test_ensure_company_wv_taxes_reuses_root_tax_without_collision(self):
        """The helper returns a usable 6% state tax for the branch and never
        raises the root-scoped name-uniqueness error."""
        from odoo.addons.grove_headless.hooks import _accessible_companies, _ensure_company_wv_taxes

        # The hook runs under SUPERUSER at install/migration; mirror that so the
        # assertion exercises the binding, not test-only record-rule visibility.
        env = self.env(su=True)
        state = _ensure_company_wv_taxes(env, self.branch.with_env(env))
        self.assertTrue(state, "branch must resolve a WV state tax")
        self.assertEqual(state.amount, 6.0)
        self.assertEqual(state.amount_type, "percent")
        self.assertEqual(state.name, WV_STATE_NAME)
        # It is the shared record accessible to the branch (its own or an ancestor's).
        self.assertIn(state.company_id, _accessible_companies(self.branch.with_env(env)))

    def test_hook_binds_branch_product_default_to_wv_state_tax(self):
        """Running the full binder sets the branch's authoritative product-tax
        default (ir.default) to the WV 6% state tax — the bind the old hook skipped."""
        from odoo.addons.grove_headless.hooks import setup_wv_sales_tax

        env = self.env(su=True)
        setup_wv_sales_tax(env)

        default_ids = env["ir.default"]._get("product.template", "taxes_id", company_id=self.branch.id)
        self.assertTrue(default_ids, "branch company must get a product-tax default")
        default_taxes = env["account.tax"].browse(default_ids)
        self.assertEqual(
            default_taxes.mapped("name"),
            [WV_STATE_NAME],
            "branch default must be the WV 6% state tax, not the demo 15%",
        )
        # The single-valued company default also points at a WV 6% state tax.
        branch = self.branch.with_env(env)
        self.assertEqual(branch.account_sale_tax_id.name, WV_STATE_NAME)
        self.assertEqual(branch.account_sale_tax_id.amount, 6.0)


@tagged("post_install", "-at_install")
class TestDestinationTax(GroveTaxFixtureMixin, TransactionCase):
    """GOL-1021 defect 2 — WV sales tax is destination-based: it must apply only
    to WV-bound orders and be stripped for any other ship-to state (e.g. Ohio),
    since Grove's only sales-tax nexus is West Virginia."""

    def setUp(self):
        super().setUp()
        self.company = self.env.ref("base.main_company")
        self.state = self.env["account.tax"].search(
            [
                ("name", "=", WV_STATE_NAME),
                ("company_id", "=", self.company.id),
                ("amount_type", "=", "percent"),
            ],
            limit=1,
        )
        self.assertTrue(self.state, "WV state tax must exist (post_init_hook)")

    def _order_with_wv_line(self):
        product = self.env["product.product"].create(
            {
                "name": "Test Fruit Tree",
                "type": "consu",
                "list_price": 100.0,
                "taxes_id": [(6, 0, self.state.ids)],
            }
        )
        partner = self.env["res.partner"].create({"name": "Dest Tax Customer"})
        order = (
            self.env["sale.order"]
            .with_company(self.company)
            .create(
                {
                    "partner_id": partner.id,
                    "company_id": self.company.id,
                    "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1.0, "price_unit": 100.0})],
                }
            )
        )
        # Sanity: the line starts WV-taxed via the product default.
        self.assertAlmostEqual(order.amount_tax, 6.0, places=2)
        return order

    def test_ohio_order_strips_wv_tax(self):
        order = self._order_with_wv_line()
        gh_main._apply_destination_tax(self.env, order, {"state": "OH"})
        self.assertFalse(order.order_line.tax_ids, "WV tax must be removed for an OH destination")
        self.assertAlmostEqual(order.amount_tax, 0.0, places=2)
        self.assertAlmostEqual(order.amount_total, 100.0, places=2)

    def test_ohio_full_name_strips_wv_tax(self):
        order = self._order_with_wv_line()
        gh_main._apply_destination_tax(self.env, order, {"state": "Ohio"})
        self.assertAlmostEqual(order.amount_tax, 0.0, places=2)

    def test_wv_order_keeps_wv_tax(self):
        order = self._order_with_wv_line()
        gh_main._apply_destination_tax(self.env, order, {"state": "WV"})
        self.assertAlmostEqual(order.amount_tax, 6.0, places=2, msg="WV-bound order must keep WV tax")

    def test_unknown_state_conservatively_keeps_wv_tax(self):
        # An unresolvable ship-to state must not silently zero out the tax —
        # leave the default in place rather than guess a zero-tax order.
        order = self._order_with_wv_line()
        gh_main._apply_destination_tax(self.env, order, {"state": ""})
        self.assertAlmostEqual(order.amount_tax, 6.0, places=2)

    # --- GOL-3074: a stray NON-WV-named sales tax must also be stripped out of
    # state. Eight real orders carried the stock Odoo "15%" tax (account.tax id
    # 6) on goods/shipping lines; matching on WV names alone let it survive and
    # overcharged out-of-state customers at checkout and at settlement.
    def _stray_stock_tax(self):
        # Name must be distinctive: the chartless CI DB enforces account.tax
        # name-uniqueness globally (no country_id to disambiguate — see
        # tests/common.py), and a plain "15%" collides with the stock tax
        # already present. The destination strip keys off the ship-to rule, not
        # the tax NAME (that is the whole GOL-3074 fix), so the exact name does
        # not matter to what we assert — only the 15% amount and sale use do.
        return self.env["account.tax"].create(
            {
                "name": "Stray stock tax 15% (test)",
                "amount_type": "percent",
                "amount": 15.0,
                "type_tax_use": "sale",
                "company_id": self.company.id,
            }
        )

    def _order_with_stray_tax_on_goods_and_shipping(self):
        """A goods line carrying the stray 15% tax AND a shipping line carrying
        it — the exact shape of the GOL-3074 orders."""
        stray = self._stray_stock_tax()
        goods = self.env["product.product"].create(
            {
                "name": "Shagbark Hickory",
                "type": "consu",
                "list_price": 40.0,
                "taxes_id": [(6, 0, stray.ids)],
            }
        )
        ship = self.env["product.product"].create(
            {"name": "GROVE-SHIP", "type": "service", "list_price": 17.0, "taxes_id": [(6, 0, stray.ids)]}
        )
        partner = self.env["res.partner"].create({"name": "Stray Tax Customer"})
        order = (
            self.env["sale.order"]
            .with_company(self.company)
            .create(
                {
                    "partner_id": partner.id,
                    "company_id": self.company.id,
                    "order_line": [
                        (0, 0, {"product_id": goods.id, "product_uom_qty": 1.0, "price_unit": 40.0}),
                        (0, 0, {"product_id": ship.id, "product_uom_qty": 1.0, "price_unit": 17.0}),
                    ],
                }
            )
        )
        # Sanity: both lines start taxed at 15% (40 + 17) * 0.15 = 8.55.
        self.assertAlmostEqual(order.amount_tax, 8.55, places=2)
        return order

    def test_out_of_state_strips_stray_stock_tax_on_every_line(self):
        order = self._order_with_stray_tax_on_goods_and_shipping()
        gh_main._apply_destination_tax(self.env, order, {"state": "OH"})
        self.assertFalse(order.order_line.tax_ids, "every tax must be removed out of state, WV-named or not")
        self.assertAlmostEqual(order.amount_tax, 0.0, places=2)
        self.assertAlmostEqual(order.amount_total, 57.0, places=2)

    def _us_state(self, code):
        state = self.env["res.country.state"].search([("country_id.code", "=", "US"), ("code", "=", code)], limit=1)
        self.assertTrue(state, f"US state {code} must exist")
        return state

    def test_settlement_recompute_strips_stray_stock_tax(self):
        # Settlement routes through _recompute_ship_total → _apply_destination_tax
        # for a SHIP order, so the stray tax must be gone at settlement too.
        order = self._order_with_stray_tax_on_goods_and_shipping()
        order.partner_shipping_id.state_id = self._us_state("OH")
        order.grove_fulfillment = "ship"
        gh_main._recompute_ship_total(self.env, order)
        self.assertAlmostEqual(order.amount_tax, 0.0, places=2)

    def test_settlement_recompute_pickup_keeps_wv_tax(self):
        # A PICKUP order transacts at the WV farm, so the settlement recompute
        # must NOT de-tax it even when the buyer left an out-of-state address.
        order = self._order_with_wv_line()
        order.partner_shipping_id.state_id = self._us_state("OH")
        order.grove_fulfillment = "pickup"
        gh_main._recompute_ship_total(self.env, order)
        self.assertAlmostEqual(order.amount_tax, 6.0, places=2, msg="pickup keeps WV tax")

    def test_wv_order_keeps_wv_tax_with_stray_present(self):
        # A WV-bound order is untouched by the destination strip: WV tax stays.
        order = self._order_with_wv_line()
        gh_main._apply_destination_tax(self.env, order, {"state": "WV"})
        self.assertAlmostEqual(order.amount_tax, 6.0, places=2, msg="WV destination must keep WV 6%")


@tagged("post_install", "-at_install")
class TestPartnerStateResolution(TransactionCase):
    """GOL-1021 defect 1 (partner side) — a US state given as a full name must
    still bind partner.state_id, or downstream billing + label buying mis-fire."""

    def test_full_state_name_resolves_state_id(self):
        vals = gh_main._partner_vals_from_payload(
            self.env,
            {"name": "Full Name Customer", "email": "fn@example.com"},
            {"country": "US", "state": "Ohio"},
        )
        state = self.env["res.country.state"].browse(vals.get("state_id"))
        self.assertTrue(vals.get("state_id"), "full state name should resolve to a state_id")
        self.assertEqual(state.code, "OH")

    def test_lowercase_code_resolves_state_id(self):
        vals = gh_main._partner_vals_from_payload(
            self.env,
            {"name": "Lower Code Customer", "email": "lc@example.com"},
            {"country": "US", "state": "wv"},
        )
        state = self.env["res.country.state"].browse(vals.get("state_id"))
        self.assertEqual(state.code, "WV")


@tagged("post_install", "-at_install")
class TestBranchDuplicateTaxConvergence(GroveTaxFixtureMixin, TransactionCase):
    """GOL-2449 prod incident (2026-09-23): a pre-existing per-BRANCH tax with
    the same name as the root's makes the whole binder fail.

    This is the shape TestBranchCompanyTaxBinding does not cover. On prod the
    nursery owned its own "WV State Sales Tax 6%" (created 2026-08-08 by
    data/grove_taxes.xml) while the hook created a second one on the root.
    Odoo 19 scopes account.tax name-uniqueness to the hierarchy root AND
    validates @api.constrains at FLUSH, so both rows landed and every later
    flush raised "Tax names must be unique!" — swallowed per company, leaving
    prod at "bound for only 1 of 3" with two companies on the demo 15%.

    The binder must converge such a hierarchy to ONE root-owned record and bind
    every company.
    """

    def setUp(self):
        super().setUp()
        self.root = self.env.ref("base.main_company")
        self.branch = self.env.ref("grove_headless.company_nursery", raise_if_not_found=False) or self.env.ref(
            "grove_headless.company_ggg"
        )
        self.assertTrue(self.branch.parent_id, "test company must be a branch, not the root")

    def _subtree_state_taxes(self, env):
        return env["account.tax"].search(
            [
                ("name", "=", WV_STATE_NAME),
                ("company_id", "child_of", self.root.id),
                ("type_tax_use", "=", "sale"),
            ]
        )

    def test_binder_converges_a_branch_owned_duplicate_and_binds_every_company(self):
        from odoo.addons.grove_headless.hooks import setup_wv_sales_tax

        env = self.env(su=True)

        # Reproduce prod: make the BRANCH own the state tax, with the root
        # holding none. (Re-point an existing root record rather than creating a
        # second one, which the constraint would reject outright.)
        existing = self._subtree_state_taxes(env)
        self.assertTrue(existing, "fixture must provide a WV state tax to relocate")
        branch_tax = existing[0]
        branch_tax.company_id = self.branch.id
        env.flush_all()
        self.assertEqual(branch_tax.company_id, self.branch, "precondition: branch owns the tax")

        setup_wv_sales_tax(env)

        # Exactly one record survives in the hierarchy, owned by the ROOT so
        # every branch can use it (check_company is parent_of).
        taxes = self._subtree_state_taxes(env)
        self.assertEqual(len(taxes), 1, f"expected one shared WV state tax, got {taxes.mapped('company_id.name')}")
        self.assertEqual(taxes.company_id, self.root, "the surviving tax must be owned by the hierarchy root")

        # And every company is bound to it — the "1 of 3" regression.
        for company in env["res.company"].search([]):
            self.assertEqual(
                company.account_sale_tax_id.name,
                WV_STATE_NAME,
                f"{company.name} must be bound to the WV 6% state tax, not the demo default",
            )
            self.assertEqual(company.account_sale_tax_id.amount, 6.0)

    def test_convergence_preserves_the_oldest_record(self):
        """The keeper is the oldest row, because it carries the product and
        accounting history (on prod, 123 nursery templates referenced it)."""
        from odoo.addons.grove_headless.hooks import _converge_root_wv_taxes

        env = self.env(su=True)
        existing = self._subtree_state_taxes(env)
        self.assertTrue(existing)
        oldest = min(existing, key=lambda t: t.id)
        oldest_id = oldest.id
        oldest.company_id = self.branch.id
        env.flush_all()

        _converge_root_wv_taxes(env, self.root)

        taxes = self._subtree_state_taxes(env)
        self.assertEqual(len(taxes), 1)
        self.assertEqual(taxes.id, oldest_id, "convergence must keep the oldest record, not recreate a new one")


@tagged("post_install", "-at_install")
class TestDetachedRootUpgradeSurvives(GroveTaxFixtureMixin, TransactionCase):
    """GOL-4235 (Train #7 Leg B blocker): the WV tax binder must survive a freshly
    detached nursery root that has NO chart of accounts yet.

    Prod repro (Terra, 2026-12-09): ``grove_schedule_f`` detaches At The Grove
    Nursery into its own accounting root during the Leg B upgrade, BEFORE
    ``setup_books.py --company nursery`` creates its books. When ``grove_headless``
    then ran ``setup_wv_sales_tax``, ``_ensure_company_wv_taxes`` created an
    ``account.tax`` for that chartless root with no ``tax_group_id`` (and no
    ``country_id``) — both are required/NOT NULL in Odoo 19 and have no default
    for a company with zero tax groups and no fiscal country. The INSERT raised a
    ``NotNullViolation`` and, because the "never abort" except had no savepoint,
    the aborted transaction took down woodworking, the farm and the whole upgrade
    ("bound for only 0 of 3"), leaving Odoo in a restart loop.

    These tests assert (b) the create now succeeds for such a root and (a) a
    per-company DB failure is isolated by a savepoint so every other company still
    binds and the upgrade completes.
    """

    def setUp(self):
        super().setUp()
        self.farm = self.env.ref("base.main_company")
        # A freshly detached nursery root: standalone (no parent), chartless.
        self.nursery = self.env["res.company"].create(
            {"name": "GOL-4235 Nursery (test)", "currency_id": self.farm.currency_id.id}
        )
        self.assertFalse(self.nursery.parent_id, "detached nursery must be a standalone root")
        # Mirror the prod state the bug needed: the root owns NO tax group.
        self.assertFalse(
            self.env["account.tax.group"].search([("company_id", "=", self.nursery.id)]),
            "test precondition: detached nursery root must start with zero tax groups",
        )

    def _nursery_state_tax(self, env):
        return env["account.tax"].search(
            [
                ("name", "=", WV_STATE_NAME),
                ("company_id", "=", self.nursery.id),
                ("type_tax_use", "=", "sale"),
            ],
            limit=1,
        )

    def test_binder_creates_nursery_wv_tax_with_own_group_and_country(self):
        """(b) The chartless detached root gets its own WV 6% state tax, with a
        root-owned tax_group_id and a country_id — no NotNullViolation."""
        from odoo.addons.grove_headless.hooks import setup_wv_sales_tax

        env = self.env(su=True)
        setup_wv_sales_tax(env)  # must not raise

        state = self._nursery_state_tax(env)
        self.assertTrue(state, "detached nursery root must get its own WV 6% state tax")
        self.assertEqual(state.amount, 6.0)
        self.assertEqual(state.company_id, self.nursery, "the tax must be owned by the detached root")
        self.assertTrue(state.tax_group_id, "the tax must carry a (NOT NULL) tax group")
        self.assertEqual(
            state.tax_group_id.company_id,
            self.nursery,
            "a detached root cannot reuse the farm's group (check_company) — it must own its group",
        )
        self.assertTrue(state.country_id, "the tax must carry a (NOT NULL) country")
        # And the authoritative product default is bound for the nursery.
        default_ids = env["ir.default"]._get("product.template", "taxes_id", company_id=self.nursery.id)
        self.assertEqual(env["account.tax"].browse(default_ids).mapped("name"), [WV_STATE_NAME])

    def test_nursery_order_is_taxed_6_percent(self):
        """End-to-end: a sale order on the detached root charges exactly 6%."""
        from odoo.addons.grove_headless.hooks import setup_wv_sales_tax

        env = self.env(su=True)
        setup_wv_sales_tax(env)
        state = self._nursery_state_tax(env)

        product = env["product.product"].create(
            {
                "name": "Nursery Tree (GOL-4235)",
                "type": "consu",
                "list_price": 100.0,
                "company_id": self.nursery.id,
                "taxes_id": [(6, 0, state.ids)],
            }
        )
        partner = env["res.partner"].create({"name": "Nursery Customer"})
        order = (
            env["sale.order"]
            .with_company(self.nursery)
            .create(
                {
                    "partner_id": partner.id,
                    "company_id": self.nursery.id,
                    "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1.0, "price_unit": 100.0})],
                }
            )
        )
        line = order.order_line
        self.assertAlmostEqual(line.price_tax, 6.0, places=2)
        self.assertAlmostEqual(order.amount_total, 106.0, places=2)

    def test_savepoint_isolates_a_failing_company_so_others_still_bind(self):
        """(a) A DB-level failure in one company's binding must NOT poison the
        transaction for the companies iterated after it.

        A DB error aborts the whole Postgres transaction, not just the failing
        statement, so a bare try/except leaves the cursor in "current transaction
        is aborted" and every later company (and the post-loop reads) fails too —
        the prod cascade. The per-company savepoint rolls the failure back and
        keeps the transaction usable. We inject a guaranteed DB error (``1/0``)
        for one sentinel company and assert a good company iterated AFTER it, plus
        the farm, still bind — and that the binder does not raise."""
        from odoo.addons.grove_headless import hooks

        env = self.env(su=True)
        # res.company iterates by (sequence, name); pin sequences so the failing
        # company is visited BEFORE the good one, and both after the farm.
        boom = env["res.company"].create(
            {"name": "GOL-4235 Boom Co (test)", "currency_id": self.farm.currency_id.id, "sequence": 900}
        )
        good = env["res.company"].create(
            {"name": "GOL-4235 Good Co (test)", "currency_id": self.farm.currency_id.id, "sequence": 901}
        )

        real_retrofit = hooks._retrofit_shipping_product

        def sabotage(e, company, state):
            if company.id == boom.id:
                # A real DB error that aborts the transaction, exactly like the
                # NotNullViolation the detached nursery produced on prod.
                e.cr.execute("SELECT 1 / 0")
            return real_retrofit(e, company, state)

        with patch.object(hooks, "_retrofit_shipping_product", side_effect=sabotage):
            hooks.setup_wv_sales_tax(env)  # must not raise

        # The company AFTER the failing one still bound (savepoint contained the abort).
        good_default = env["ir.default"]._get("product.template", "taxes_id", company_id=good.id)
        self.assertTrue(good_default, "a company iterated after a DB failure must still bind")
        self.assertEqual(env["account.tax"].browse(good_default).mapped("name"), [WV_STATE_NAME])
        # The farm still bound, and the transaction is usable for post-loop reads.
        farm_default = env["ir.default"]._get("product.template", "taxes_id", company_id=self.farm.id)
        self.assertTrue(farm_default, "the farm must still bind despite another company's DB failure")
        # The sabotaged company was rolled back: no WV state tax bound for it.
        boom_state = env["account.tax"].search(
            [("name", "=", WV_STATE_NAME), ("company_id", "=", boom.id)], limit=1
        )
        self.assertFalse(boom_state, "the failing company's partial work must be rolled back")
