import importlib.util
from pathlib import Path
from unittest import mock

from odoo import Command
from odoo.tests import TransactionCase, tagged

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "setup_books.py"


@tagged("grove_headless", "post_install", "-at_install")
class TestSetupBooksOrderRebind(TransactionCase):
    """Drive scripts/setup_books.py's open-order tax rebind against real Odoo (GOL-4247 item 3).

    The script's own unit tests mock the RPC layer, so they cannot see a field Odoo renamed or a tax
    a record rule hides. Here its ``call`` runs on the ORM as a rule-bound operator, the way XML-RPC does.
    """

    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location("setup_books_under_test", SCRIPT)
        self.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.script)

        us = self.env.ref("base.us").id
        self.farm, self.nursery = self.env["res.company"].create(
            [{"name": "Rebind Test Farm", "country_id": us}, {"name": "Rebind Test Nursery", "country_id": us}]
        )
        self.farm_tax, self.nursery_tax = (self._tax(c) for c in (self.farm, self.nursery))
        self.operator = self.env["res.users"].create(
            {
                "name": "Books Operator",
                "login": "gol4247-operator",
                "company_id": self.farm.id,
                "company_ids": [Command.set([self.farm.id, self.nursery.id])],
                "group_ids": [
                    Command.link(self.env.ref(ref).id)
                    for ref in ("base.group_user", "account.group_account_manager", "sales_team.group_sale_manager")
                ],
            }
        )
        self.order = self._order()

    def _tax(self, company):
        group = self.env["account.tax.group"].create({"name": "WV", "company_id": company.id})
        return self.env["account.tax"].create(
            {
                "name": self.script.WV_STATE_NAME,
                "amount": 6.0,
                "amount_type": "percent",
                "type_tax_use": "sale",
                "company_id": company.id,
                "tax_group_id": group.id,
                "country_id": self.env.ref("base.us").id,
            }
        )

    def _order(self):
        product = self.env["product.product"].create(
            {
                "name": "Rebind Tree",
                "type": "service",
                "list_price": 100.0,
                "taxes_id": [Command.set(self.nursery_tax.ids)],
                "supplier_taxes_id": [Command.clear()],
            }
        )
        order = (
            self.env["sale.order"]
            .with_company(self.nursery)
            .create(
                {
                    "company_id": self.nursery.id,
                    "partner_id": self.env["res.partner"].create({"name": "Rebind Buyer"}).id,
                    "order_line": [
                        Command.create(
                            {
                                "product_id": product.id,
                                "price_unit": 100.0,
                                "tax_ids": [Command.set(self.nursery_tax.ids)],
                            }
                        )
                    ],
                }
            )
        )
        self.assertEqual(order.amount_tax, 6.0)
        # The detach leaves the line on the farm's tax. Planted with SQL: the ORM refuses it now that the
        # farm is not an ancestor of the nursery.
        field = order.order_line._fields["tax_ids"]
        self.env.flush_all()
        self.env.cr.execute(
            f"UPDATE {field.relation} SET {field.column2} = %s WHERE {field.column1} = %s",
            (self.farm_tax.id, order.order_line.id),
        )
        self.env.invalidate_all()
        self.assertEqual(order.order_line.tax_ids, self.farm_tax)
        return order

    def _run_step(self, step, *argv):
        def orm_call(_models, uid, model, method, args, kwargs=None):
            kwargs = dict(kwargs or {})
            records = self.env[model].with_user(uid).with_context(**kwargs.pop("context", {}))
            if method in ("read", "write"):
                records, args = records.browse(args[0]), args[1:]
            result = getattr(records, method)(*args, **kwargs)
            self.env.flush_all()
            self.env.invalidate_all()
            return result

        with mock.patch.object(self.script, "call", orm_call), mock.patch("builtins.print"):
            step(object(), self.operator.id, self.script.parse_args(list(argv)))

    def _rebind(self, *argv):
        self._run_step(
            lambda models, uid, args: self.script.rebind_open_order_lines(
                models, uid, args, self.nursery.id, self.nursery_tax.id
            ),
            *argv,
        )

    def _clear_fiscal_positions(self, *argv):
        self._run_step(
            lambda models, uid, args: self.script.clear_foreign_fiscal_positions(models, uid, args, self.nursery.id),
            *argv,
        )

    def _leave_order_on(self, company):
        """Put the order on ``company``'s fiscal position, as the detach leaves it."""
        position = self.env["account.fiscal.position"].create({"name": "Domestic", "company_id": company.id})
        self.env.flush_all()
        self.env.cr.execute("UPDATE sale_order SET fiscal_position_id = %s WHERE id = %s", (position.id, self.order.id))
        self.env.invalidate_all()
        return position

    def test_line_moves_to_the_nursery_tax_and_totals_hold(self):
        self._rebind()
        self.assertEqual(self.order.order_line.tax_ids, self.nursery_tax)
        self.assertEqual((self.order.amount_untaxed, self.order.amount_tax, self.order.amount_total), (100, 6, 106))

    def test_dry_run_leaves_the_line_alone(self):
        self._rebind("--dry-run")
        self.assertEqual(self.order.order_line.tax_ids, self.farm_tax)

    def test_a_twin_at_another_rate_is_refused_before_any_write(self):
        self.nursery_tax.amount = 7.0
        with self.assertRaises(SystemExit):
            self._rebind()
        self.assertEqual(self.order.order_line.tax_ids, self.farm_tax)
        self.assertEqual(self.order.amount_total, 106)

    def test_order_leaves_the_farms_fiscal_position_and_totals_hold(self):
        # With it, Odoo refuses to invoice the order once the nursery is detached, so its pay link dies.
        position = self._leave_order_on(self.farm)
        self.assertEqual(self.order._prepare_invoice()["fiscal_position_id"], position.id)
        self._clear_fiscal_positions()
        self.assertFalse(self.order.fiscal_position_id)
        self.assertFalse(self.order._prepare_invoice()["fiscal_position_id"])
        self.assertEqual((self.order.amount_untaxed, self.order.amount_tax, self.order.amount_total), (100, 6, 106))

    def test_clearing_fiscal_positions_dry_run_writes_nothing(self):
        position = self._leave_order_on(self.farm)
        self._clear_fiscal_positions("--dry-run")
        self.assertEqual(self.order.fiscal_position_id, position)

    def test_the_nurserys_own_fiscal_position_is_kept(self):
        position = self._leave_order_on(self.nursery)
        self._clear_fiscal_positions()
        self.assertEqual(self.order.fiscal_position_id, position)
