"""Regression tests for the untaxed sellable-goods audit (GOL-4143).

Prod order S11535 shipped with the wrong tax because product template 87 "Black
Walnut (Bareroot)" was a sellable goods product with an empty ``taxes_id``, and
the promote money guard only checks each company's default tax plus the GROVE-SHIP
product — so a goods product created without a tax passes it. This audit is the
backstop: it is RED whenever a ``sale_ok`` non-service product carries no sales
tax, and clean for taxed goods, services, and non-sellable products.

post_install: the audit is cross-company and the fixture binds the per-company WV
default tax that product creates resolve against.
"""

from odoo.addons.grove_headless.hooks import WV_STATE_NAME
from odoo.addons.grove_headless.tests.common import GroveTaxFixtureMixin
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestUntaxedGoodsAudit(GroveTaxFixtureMixin, TransactionCase):
    def setUp(self):
        super().setUp()
        self.company = self.env.ref("base.main_company")
        self.Template = self.env["product.template"].with_company(self.company)
        self.state_tax = self.env["account.tax"].search(
            [("name", "=", WV_STATE_NAME), ("company_id", "=", self.company.id)],
            limit=1,
        )
        self.assertTrue(self.state_tax, "WV state tax fixture should exist")

    def _audit(self):
        # Call on a company-agnostic recordset: the audit iterates companies itself.
        return self.env["product.template"]._grove_audit_untaxed_goods()

    def test_untaxed_goods_product_is_red(self):
        """A sale_ok goods product with an empty taxes_id is flagged — the S11535 bug."""
        bad = self.Template.create(
            {"name": "Untaxed Walnut", "type": "consu", "sale_ok": True, "taxes_id": [(5, 0, 0)]}
        )
        self.assertFalse(bad.taxes_id, "seed must actually be untaxed")
        self.assertIn(bad, self._audit())

    def test_taxed_goods_product_is_clean(self):
        """A goods product carrying the WV tax is not flagged."""
        good = self.Template.create(
            {
                "name": "Taxed Walnut",
                "type": "consu",
                "sale_ok": True,
                "taxes_id": [(6, 0, self.state_tax.ids)],
            }
        )
        self.assertNotIn(good, self._audit())

    def test_service_product_without_tax_is_excluded(self):
        """Service products (e.g. consult sessions) legitimately carry no sales tax."""
        svc = self.Template.create(
            {"name": "Consult Session", "type": "service", "sale_ok": True, "taxes_id": [(5, 0, 0)]}
        )
        self.assertFalse(svc.taxes_id)
        self.assertNotIn(svc, self._audit())

    def test_non_sellable_goods_without_tax_is_excluded(self):
        """A product not offered for sale is out of scope — sale_ok guards it."""
        internal = self.Template.create(
            {"name": "Internal Supply", "type": "consu", "sale_ok": False, "taxes_id": [(5, 0, 0)]}
        )
        self.assertNotIn(internal, self._audit())
