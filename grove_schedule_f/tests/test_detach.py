import importlib.util
from pathlib import Path
from unittest import mock

from odoo import Command
from odoo.addons.grove_schedule_f.models import res_company as rc
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger

MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "19.0.1.1.3" / "end-migrate.py"


@tagged("grove_schedule_f", "post_install", "-at_install")
class TestDetachedTechnicalAccounts(TransactionCase):
    """GOL-4239: a nursery detached from the farm (GOL-4185) has no chart loaded and keeps its company
    and partner account defaults pointing at the farm's accounts. ``setup_books`` must provision
    company-local technical accounts and repoint those defaults BEFORE any journal is created, or a
    bank-journal create copies a farm account and Odoo refuses the company crossover.

    The stock fixtures (a company with generic_coa loaded, or with no chart at all) miss this exact
    state, so this builds it: a standalone root with Schedule F accounts only, stale farm pointers, and
    a posted entry already on the books.
    """

    def _company(self, name, generic_coa=False):
        company = self.env["res.company"].create({"name": name, "country_id": self.env.ref("base.us").id})
        if generic_coa:
            self.env["account.chart.template"].try_loading("generic_coa", company, install_demo=False)
        return company

    def setUp(self):
        super().setUp()
        # A farm root with a real chart + Schedule F books — it owns the technical accounts.
        self.farm = self._company("Detach Test Farm", generic_coa=True)
        self.farm.grove_schedule_f_setup()
        # A detached nursery root: Schedule F accounts only, no chart/technical accounts. This mirrors
        # the post-detach state — the SF accounts are created after the SQL detach, never while a branch,
        # where they would collide with the shared farm chart's codes.
        self.nursery = self._company("Detach Test Nursery")
        self.nursery.grove_schedule_f_setup()
        # Reproduce the detach leftover: the company's technical pointers still resolve to the FARM's
        # accounts. They are planted with SQL exactly as the GOL-4185 migration leaves them — an ORM
        # write would be refused by check_company now that the farm is not an ancestor.
        sets, params = [], []
        for fname in rc.DETACHED_TECHNICAL_COMPANY_FIELDS:
            if fname in self.nursery._fields and self.farm[fname]:
                sets.append(f"{fname} = %s")
                params.append(self.farm[fname].id)
        self.assertTrue(sets, "farm should own the technical pointer accounts after a chart install")
        params.append(self.nursery.id)
        self.env.cr.execute("UPDATE res_company SET " + ", ".join(sets) + " WHERE id = %s", params)
        self.nursery.invalidate_recordset()
        # ... and the partner receivable/payable defaults still resolve to the farm's (Odoo 19 stores
        # these via ir.default).
        for fname in rc.DETACHED_PARTNER_DEFAULT_FIELDS:
            farm_default = self.env["res.partner"].with_company(self.farm).default_get([fname]).get(fname)
            if farm_default:
                self.env["ir.default"].set("res.partner", fname, farm_default, company_id=self.nursery.id)
        # A posted entry already on the nursery books (the case that blocks a post-hoc chart load, and
        # that the fix must leave untouched).
        misc = (
            self.env["account.journal"]
            .with_company(self.nursery)
            .create({"name": "Misc", "code": "MSC", "type": "general", "company_id": self.nursery.id})
        )
        self.posted_move = (
            self.env["account.move"]
            .with_company(self.nursery)
            .create(
                {
                    "move_type": "entry",
                    "journal_id": misc.id,
                    "company_id": self.nursery.id,
                    "line_ids": [
                        Command.create(
                            {"account_id": self.nursery._grove_account("4020").id, "debit": 10, "credit": 0}
                        ),
                        Command.create(
                            {"account_id": self.nursery._grove_account("6320").id, "debit": 0, "credit": 10}
                        ),
                    ],
                }
            )
        )
        self.posted_move.action_post()

    def test_stale_pointers_start_on_the_farm(self):
        # Guard the fixture: the nursery really starts with foreign (farm) pointers.
        suspense = self.nursery.account_journal_suspense_account_id
        self.assertTrue(suspense)
        self.assertNotIn(self.nursery.id, suspense.company_ids.ids)

    def test_provision_repoints_company_pointers_to_local_twins(self):
        codes_before = {
            fname: self.nursery[fname].with_company(self.farm).code
            for fname in rc.DETACHED_TECHNICAL_COMPANY_FIELDS
            if fname in self.nursery._fields and self.nursery[fname]
        }
        result = self.nursery.grove_provision_detached_technical_accounts()
        self.assertEqual(result["company_fields_repointed"], len(codes_before))
        for fname, code in codes_before.items():
            account = self.nursery[fname]
            self.assertIn(self.nursery.id, account.company_ids.ids, fname)
            self.assertEqual(account.with_company(self.nursery).code, code, fname)

    def test_provision_repoints_partner_receivable_payable(self):
        self.nursery.grove_provision_detached_technical_accounts()
        Partner = self.env["res.partner"].with_company(self.nursery)
        for fname in rc.DETACHED_PARTNER_DEFAULT_FIELDS:
            account = self.env["account.account"].browse(Partner.default_get([fname]).get(fname))
            self.assertTrue(account, fname)
            self.assertIn(self.nursery.id, account.company_ids.ids, fname)

    def test_bank_journal_creates_without_company_crossover(self):
        # The exact step that aborted before the fix (GOL-4239): a nursery STRP bank journal.
        self.nursery.grove_provision_detached_technical_accounts()
        journal = (
            self.env["account.journal"]
            .with_company(self.nursery)
            .create({"name": "Stripe", "code": "STRP", "type": "bank", "company_id": self.nursery.id})
        )
        self.assertIn(self.nursery.id, journal.suspense_account_id.company_ids.ids)

    def test_provision_is_idempotent(self):
        first = self.nursery.grove_provision_detached_technical_accounts()
        self.assertTrue(first["accounts_created"])
        second = self.nursery.grove_provision_detached_technical_accounts()
        self.assertEqual(second["accounts_created"], 0)
        self.assertEqual(second["company_fields_repointed"], 0)
        self.assertEqual(second["partner_defaults_repointed"], 0)

    def test_posted_entries_are_left_untouched(self):
        lines_before = {(line.account_id.id, line.balance) for line in self.posted_move.line_ids}
        self.nursery.grove_provision_detached_technical_accounts()
        self.posted_move.invalidate_recordset()
        self.assertEqual(self.posted_move.state, "posted")
        self.assertEqual({(line.account_id.id, line.balance) for line in self.posted_move.line_ids}, lines_before)

    def test_provision_runs_for_a_nursery_only_operator(self):
        # GOL-4239 rehearsal: setup_books drives this as a normal operator whose session allows
        # ONLY the detached company (allowed_company_ids=[nursery]), never as superuser. The method
        # must read the FARM's technical accounts to clone them, so it has to run privileged; before
        # the sudo fix this raised AccessError on the farm account.account read. The other tests run
        # as superuser (record rules bypassed) and so never exercised this path.
        operator = self.env["res.users"].create(
            {
                "name": "Books Operator",
                "login": "gol4239-operator",
                "company_id": self.nursery.id,
                "company_ids": [Command.set([self.nursery.id])],
                "group_ids": [
                    Command.link(self.env.ref("base.group_user").id),
                    Command.link(self.env.ref("account.group_account_user").id),
                ],
            }
        )
        self.assertNotEqual(operator.id, self.env.ref("base.user_root").id, "fixture must be rule-bound")
        nursery_as_operator = self.nursery.with_user(operator).with_context(allowed_company_ids=[self.nursery.id])
        self.assertFalse(nursery_as_operator.env.su, "operator env must enforce record rules")
        result = nursery_as_operator.grove_provision_detached_technical_accounts()
        self.assertTrue(result["accounts_created"], "operator run must clone the farm technical accounts")
        self.assertTrue(result["company_fields_repointed"])
        suspense = self.nursery.account_journal_suspense_account_id
        self.assertIn(self.nursery.id, suspense.company_ids.ids)

    def _name_the_nursery(self, company=None):
        """Give ``company`` the name the migration looks for, taking it from any company that has it.

        SQL, like the detach itself: an ORM rename also writes the company's partner, which the planted
        farm pointers make Odoo refuse.
        """
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE res_company SET name = name || ' ' || id::text || ' (other)' WHERE name = 'At The Grove Nursery'"
        )
        if company:
            self.env.cr.execute("UPDATE res_company SET name = 'At The Grove Nursery' WHERE id = %s", (company.id,))
        self.env.invalidate_all()

    def _migrate(self):
        spec = importlib.util.spec_from_file_location("grove_schedule_f_end_migrate", MIGRATION)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.env.flush_all()
        module.migrate(self.env.cr, "19.0.1.1.2")
        self.env.invalidate_all()

    def _new_customer(self):
        """What checkout does for a first-time buyer."""
        customer = (
            self.env["res.partner"]
            .with_company(self.nursery)
            .create({"name": "First-time Buyer", "company_id": self.nursery.id})
        )
        self.env.flush_all()
        return customer

    def test_upgrade_lets_the_detached_nursery_take_new_customers(self):
        self._name_the_nursery(self.nursery)
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self._new_customer()
        self._migrate()
        customer = self._new_customer().with_company(self.nursery)
        for fname in rc.DETACHED_PARTNER_DEFAULT_FIELDS:
            self.assertIn(self.nursery.id, customer[fname].company_ids.ids, fname)

    def test_upgrade_leaves_a_nursery_that_is_still_a_branch_alone(self):
        self._name_the_nursery()
        self.env["res.company"].create({"name": "At The Grove Nursery", "parent_id": self.farm.id})
        with mock.patch.object(type(self.farm), "grove_provision_detached_technical_accounts") as provision:
            self._migrate()
        provision.assert_not_called()

    def test_upgrade_survives_a_provisioning_failure(self):
        self._name_the_nursery(self.nursery)
        with (
            mock.patch.object(
                type(self.farm), "grove_provision_detached_technical_accounts", side_effect=UserError("x")
            ),
            mute_logger("grove_schedule_f_end_migrate"),
        ):
            self._migrate()
