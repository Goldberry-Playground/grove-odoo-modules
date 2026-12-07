from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged


@tagged("grove_ops", "post_install", "-at_install")
class TestWorkerScope(TransactionCase):
    """The worker scope (Task 6, s11.2). This is the Done criterion: a worker
    logs hours on their own task but cannot reach Accounting, a sale order, or
    another person's hours."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.ref("base.main_company")
        cls.worker = (
            cls.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Pat Worker",
                    "login": "pat.worker@grove.test",
                    "email": "pat.worker@grove.test",
                    "company_id": cls.company.id,
                    "company_ids": [(6, 0, cls.company.ids)],
                    "group_ids": [(6, 0, [cls.env.ref("grove_ops.group_worker").id])],
                }
            )
        )
        cls.worker_employee = cls.env["hr.employee"].create(
            {"name": "Pat Worker", "user_id": cls.worker.id, "company_id": cls.company.id}
        )
        cls.other = (
            cls.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Sam Other",
                    "login": "sam.other@grove.test",
                    "email": "sam.other@grove.test",
                    "group_ids": [(6, 0, [cls.env.ref("grove_ops.group_worker").id])],
                }
            )
        )
        cls.other_employee = cls.env["hr.employee"].create(
            {"name": "Sam Other", "user_id": cls.other.id, "company_id": cls.company.id}
        )
        cls.analytic = cls.env["account.analytic.account"].create(
            {"name": "Packing", "plan_id": cls._analytic_plan().id}
        )
        cls.project = cls.env["project.project"].create(
            {"name": "Order packing", "account_id": cls.analytic.id, "company_id": cls.company.id}
        )
        cls.my_task = cls.env["project.task"].create(
            {"name": "Pack the Tuesday wave", "project_id": cls.project.id, "user_ids": [(6, 0, cls.worker.ids)]}
        )
        cls.other_task = cls.env["project.task"].create(
            {"name": "Pack the Friday wave", "project_id": cls.project.id, "user_ids": [(6, 0, cls.other.ids)]}
        )

    @classmethod
    def _analytic_plan(cls):
        plan = cls.env["account.analytic.plan"].search([], limit=1)
        return plan or cls.env["account.analytic.plan"].create({"name": "Default"})

    def _line_vals(self, employee, task):
        return {
            "name": "Packing",
            "account_id": self.analytic.id,
            "project_id": self.project.id,
            "task_id": task.id,
            "employee_id": employee.id,
            "unit_amount": 3.0,
        }

    def test_worker_logs_own_hours(self):
        line = (
            self.env["account.analytic.line"]
            .with_user(self.worker)
            .create(self._line_vals(self.worker_employee, self.my_task))
        )
        self.assertEqual(line.unit_amount, 3.0)
        self.assertEqual(line.user_id, self.worker)

    def test_worker_cannot_open_accounting(self):
        with self.assertRaises(AccessError):
            self.env["account.move"].with_user(self.worker).search([], limit=1)

    def test_worker_cannot_open_a_sale_order(self):
        # sale is installed in the QA/prod image but not in grove_ops's own
        # dependency tree, so skip where the model is absent.
        if "sale.order" not in self.env:
            self.skipTest("sale not installed in this database")
        with self.assertRaises(AccessError):
            self.env["sale.order"].with_user(self.worker).search([], limit=1)

    def test_worker_cannot_see_another_persons_hours(self):
        other_line = self.env["account.analytic.line"].create(self._line_vals(self.other_employee, self.other_task))
        visible = self.env["account.analytic.line"].with_user(self.worker).search([])
        self.assertNotIn(other_line, visible)

    def test_worker_sees_only_own_tasks(self):
        visible = self.env["project.task"].with_user(self.worker).search([])
        self.assertIn(self.my_task, visible)
        self.assertNotIn(self.other_task, visible)

    def test_worker_cannot_read_another_task_directly(self):
        # GOL-4207: a search filters silently, but a direct read of a known id is
        # the real leak test — before the task_visibility_rule override, the
        # employees/portal project default let any internal user read it.
        with self.assertRaises(AccessError):
            self.env["project.task"].with_user(self.worker).browse(self.other_task.id).read(["name"])

    def test_worker_cannot_edit_an_analytic_account(self):
        # GOL-4212: a worker implies hr_timesheet.group_hr_timesheet_user, whose
        # core ACL grants WRITE on account.analytic.account. The rule
        # rule_worker_no_analytic_account_write removes that for a worker who is
        # not an Analytic Accounting user — a worker logs hours, they do not
        # maintain the chart of cost centers.
        with self.assertRaises(AccessError):
            self.analytic.with_user(self.worker).write({"name": "Renamed by worker"})

    def test_worker_can_still_read_an_analytic_account(self):
        # Read stays open (perm_read=False on the write rule) so the cost center
        # is still visible on the worker's own timesheet.
        rows = self.analytic.with_user(self.worker).read(["name"])
        self.assertEqual(rows[0]["name"], "Packing")

    def test_analytic_accounting_user_keeps_write(self):
        # The has_group gate: a grove user who also holds Analytic Accounting is
        # unaffected. This proves the worker rule does not clobber a legitimate
        # accountant/owner-operator who maintains the books.
        accountant = (
            self.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Owen Owner",
                    "login": "owen.owner@grove.test",
                    "email": "owen.owner@grove.test",
                    "company_id": self.company.id,
                    "company_ids": [(6, 0, self.company.ids)],
                    "group_ids": [
                        (
                            6,
                            0,
                            [
                                self.env.ref("grove_ops.group_worker").id,
                                self.env.ref("analytic.group_analytic_accounting").id,
                            ],
                        )
                    ],
                }
            )
        )
        self.analytic.with_user(accountant).write({"name": "Renamed by accountant"})
        self.assertEqual(self.analytic.name, "Renamed by accountant")


@tagged("grove_ops", "post_install", "-at_install")
class TestLeadAnalyticScope(TransactionCase):
    """GOL-4207: the lead's analytic-line rule covers timesheet lines only, not
    the whole of account.analytic.line (which includes accounting cost/revenue
    postings). A lead approves hours, not the books."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.ref("base.main_company")
        cls.lead = (
            cls.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Lee Lead",
                    "login": "lee.lead@grove.test",
                    "email": "lee.lead@grove.test",
                    "company_id": cls.company.id,
                    "company_ids": [(6, 0, cls.company.ids)],
                    "group_ids": [(6, 0, [cls.env.ref("grove_ops.group_lead").id])],
                }
            )
        )
        cls.lead_employee = cls.env["hr.employee"].create(
            {"name": "Lee Lead", "user_id": cls.lead.id, "company_id": cls.company.id}
        )
        plan = cls.env["account.analytic.plan"].search([], limit=1) or cls.env["account.analytic.plan"].create(
            {"name": "Default"}
        )
        cls.analytic = cls.env["account.analytic.account"].create({"name": "Packing", "plan_id": plan.id})
        cls.project = cls.env["project.project"].create(
            {"name": "Order packing", "account_id": cls.analytic.id, "company_id": cls.company.id}
        )
        cls.task = cls.env["project.task"].create({"name": "Pack Tuesday", "project_id": cls.project.id})
        # A pure accounting analytic line: no project, so not a timesheet. Created
        # as superuser so user_id does not default to the lead (which would let
        # the worker-level own-row rule reach it and mask the scope under test).
        cls.accounting_line = cls.env["account.analytic.line"].create(
            {"name": "Depreciation", "account_id": cls.analytic.id, "amount": -42.0}
        )

    def test_lead_can_edit_a_timesheet_line(self):
        line = (
            self.env["account.analytic.line"]
            .with_user(self.lead)
            .create(
                {
                    "name": "Packing",
                    "account_id": self.analytic.id,
                    "project_id": self.project.id,
                    "task_id": self.task.id,
                    "employee_id": self.lead_employee.id,
                    "unit_amount": 2.0,
                }
            )
        )
        line.unit_amount = 3.0
        self.assertEqual(line.unit_amount, 3.0)

    def test_lead_cannot_write_a_non_timesheet_line(self):
        with self.assertRaises(AccessError):
            self.env["account.analytic.line"].with_user(self.lead).browse(self.accounting_line.id).write(
                {"amount": -1.0}
            )

    def test_lead_cannot_unlink_a_non_timesheet_line(self):
        with self.assertRaises(AccessError):
            self.env["account.analytic.line"].with_user(self.lead).browse(self.accounting_line.id).unlink()

    def test_lead_cannot_even_read_a_non_timesheet_line(self):
        visible = self.env["account.analytic.line"].with_user(self.lead).search([])
        self.assertNotIn(self.accounting_line, visible)
