"""Pure tests for the books setup script (no Odoo, no network)."""

import importlib.util
import os
import unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "setup_books.py")
_spec = importlib.util.spec_from_file_location("setup_books", _PATH)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

READ_METHODS = {"search", "read", "search_read", "search_count", "fields_get"}


def company_read(args, shared_bank, chart="generic_coa", parent=False):
    """Fake res.company read: the preflight asks for chart_template, the shared-bank step for its flag."""
    ids, fields = args[0], args[1]
    if "chart_template" in fields:
        return [{"id": cid, "name": f"c{cid}", "chart_template": chart, "parent_id": parent} for cid in ids]
    return [{"grove_owns_shared_bank": shared_bank}]


# Farm WV taxes exist on prod (GOL-4262 Case A), so a real run's farm payable step must
# find them or fail loud. The nursery's own WV taxes likewise exist by the time its payable
# step runs (ensure_wv_tax created them just before). Harnesses that drive run() in real mode
# supply both via the helper below, gated to the payable step's own search so the
# tax-creation path (_ensure_sale_tax, a per-name "=" search) still sees an empty account.tax.
_FARM_WV_TAXES = [
    {
        "id": 10,
        "name": "WV State Sales Tax 6%",
        "invoice_repartition_line_ids": [1, 2],
        "refund_repartition_line_ids": [3, 4],
    },
    {
        "id": 11,
        "name": "WV Municipal Tax 1%",
        "invoice_repartition_line_ids": [5, 6],
        "refund_repartition_line_ids": [7, 8],
    },
]


def farm_wv_payable_fake(model, method, args, kwargs):
    """Minimal account.tax / payable fixtures for the WV payable step (GOL-4262).

    Returns a value only for the calls set_wv_tax_payable_account makes (its name-IN
    account.tax search, the tax read, the repartition read, and the 2200 account lookup);
    returns None for everything else so the caller falls through to its own generic
    handling and every other step's behaviour is unchanged. In particular the tax-creation
    path (_ensure_sale_tax) does a per-name ``("name", "=", ...)`` search, which is NOT
    matched here, so it still creates the nursery taxes.
    """
    ctx_cos = (kwargs or {}).get("context", {}).get("allowed_company_ids")
    if model == "account.tax" and method == "search":
        dom = args[0] if args else []
        name_clause = next((c for c in dom if c and c[0] == "name"), None)
        payable_search = name_clause is not None and name_clause[1] == "in"
        return [10, 11] if payable_search and ctx_cos in ([1], [3]) else None
    if model == "account.tax" and method == "read" and args[0] == [10, 11]:
        return _FARM_WV_TAXES
    if model == "account.tax.repartition.line" and method == "read":
        return [{"id": i, "repartition_type": "tax" if i % 2 == 0 else "base", "account_id": False} for i in args[0]]
    if model == "account.account" and method == "search" and args[0] and args[0][0][2] == mod.WV_PAYABLE_CODE:
        return [777]  # the company's 2200 sales-tax payable account
    return None


class TestJournalSpecs(unittest.TestCase):
    def test_farm_journals_include_shared_bank_flag_and_owner_paid(self):
        by_code = {j["code"]: j for j in mod.journal_specs("farm")}
        self.assertEqual(set(by_code), {"BNK1", "BILL", "STRP", "VENM", "OWNR"})
        self.assertEqual(by_code["BNK1"]["name"], "Shared bank (2026)")
        self.assertTrue(by_code["BNK1"]["grove_enterprise_required"])
        self.assertEqual(by_code["STRP"]["name"], "Stripe (farm)")
        self.assertEqual(by_code["STRP"]["type"], "bank")
        self.assertEqual(by_code["OWNR"]["type"], "bank")
        self.assertEqual(by_code["OWNR"]["default_account_code"], "2900")

    def test_venmo_is_farm_only(self):
        # Venmo is farm-only (Josh ruled 2026-12-04, GOL-4041 / GOL-4208): it lives
        # on the farm as a cash clearing journal and never under the nursery.
        farm = {j["code"]: j for j in mod.journal_specs("farm")}
        nursery = {j["code"] for j in mod.journal_specs("nursery")}
        self.assertIn("VENM", farm)
        self.assertEqual(farm["VENM"]["name"], "Venmo clearing")
        self.assertEqual(farm["VENM"]["type"], "cash")
        self.assertNotIn("VENM", nursery)

    def test_farm_bills_and_owner_paid_require_an_enterprise(self):
        by_code = {j["code"]: j for j in mod.journal_specs("farm")}
        for code in ("BNK1", "BILL", "OWNR"):
            self.assertTrue(by_code[code].get("grove_enterprise_required"), code)
        self.assertFalse(by_code["STRP"].get("grove_enterprise_required"))
        self.assertEqual(by_code["BILL"]["type"], "purchase")
        self.assertTrue(by_code["BILL"]["existing"])
        self.assertTrue(by_code["BILL"]["keep_name"])

    def test_nursery_journals_cover_every_channel(self):
        specs = {j["code"]: j for j in mod.journal_specs("nursery")}
        self.assertEqual(set(specs), {"INV", "BILL", "MISC", "STRP", "SQR", "CSH"})
        self.assertEqual(specs["INV"]["type"], "sale")
        self.assertEqual(specs["BILL"]["type"], "purchase")
        self.assertEqual(specs["MISC"]["type"], "general")
        self.assertEqual(specs["SQR"]["type"], "bank")
        self.assertEqual(specs["CSH"]["type"], "cash")
        self.assertEqual(specs["STRP"]["name"], "Stripe (nursery)")

    def test_unknown_company_key_raises(self):
        with self.assertRaises(KeyError):
            mod.journal_specs("woodworking")


class TestResetPatternTooBroad(unittest.TestCase):
    def test_anchor_and_wildcard_only_patterns_are_too_broad(self):
        for pattern in ("", "  ", ".*", ".+", "^", "$", "^$", "^.*$", "^.+$", ".?", "^*$"):
            self.assertTrue(mod.reset_pattern_too_broad(pattern), repr(pattern))
        self.assertTrue(mod.reset_pattern_too_broad(None))

    def test_patterns_with_a_literal_pass(self):
        for pattern in ("^TEST-", "zz-test", "^T$", "M"):
            self.assertFalse(mod.reset_pattern_too_broad(pattern), pattern)


class TestCategoryMapping(unittest.TestCase):
    def test_category_mapping(self):
        self.assertEqual(mod.category_income_account("Chestnut Trees"), "4020")
        self.assertEqual(mod.category_income_account("T-shirts"), "4010")
        self.assertEqual(mod.category_income_account("Seeds"), "4020")
        self.assertEqual(mod.category_income_account("STICKERS"), "4010")
        self.assertEqual(mod.category_income_account("Merch"), "4010")
        self.assertEqual(mod.category_income_account("Anything else"), "4020")

    def test_plant_words_win_over_pot(self):
        self.assertEqual(mod.category_income_account("Potted Trees"), "4020")


class TestProviderRepoint(unittest.TestCase):
    JOURNALS = {"STRP": 77, "SQR": 78}

    def _p(self, pid, company, state="enabled", code="stripe", journal=10):
        return {"id": pid, "company_id": [company, "x"], "state": state, "code": code, "journal_id": [journal, "j"]}

    def test_provider_repoint_touches_nursery_stripe_in_any_state(self):
        # GOL-4247 item 2: the books bootstrap runs while provider 24 is still off, so
        # the repoint must move a disabled/test nursery Stripe provider too. The company
        # filter — not the state — is what keeps the farm's own provider out.
        providers = [
            self._p(24, 3),  # enabled nursery stripe
            self._p(18, 1, state="disabled"),  # farm provider -> excluded by company
            self._p(30, 1),  # farm provider, enabled -> excluded by company
            self._p(31, 3, code="paypal"),  # excluded by code
            self._p(32, 3, state="test"),  # test nursery stripe -> NOW repointed
            self._p(33, 3, state="disabled"),  # disabled nursery stripe -> NOW repointed
        ]
        plan = mod.provider_repoint_plan(providers, self.JOURNALS, nursery_company_id=3)
        self.assertEqual(
            plan,
            [
                {"provider_id": 24, "journal_id": 77},
                {"provider_id": 32, "journal_id": 77},
                {"provider_id": 33, "journal_id": 77},
            ],
        )

    def test_farm_stripe_provider_excluded_even_when_enabled(self):
        self.assertEqual(
            mod.provider_repoint_plan([self._p(18, 1), self._p(30, 1, state="test")], self.JOURNALS, 3),
            [],
        )

    def test_already_pointed_is_noop(self):
        self.assertEqual(mod.provider_repoint_plan([self._p(24, 3, journal=77)], self.JOURNALS, 3), [])

    def test_missing_strp_journal_plans_nothing(self):
        self.assertEqual(mod.provider_repoint_plan([self._p(24, 3)], {}, 3), [])


class TestVerifyNurseryPaymentRouting(unittest.TestCase):
    JOURNALS = {"STRP": 77, "SQR": 78}

    def _run(self, providers, lines, accts, journals=None):
        """Drive nursery_payment_routing_problems with a faked mod.call."""

        def fake_call(models, uid, model, method, args, kwargs=None):
            if model == "payment.provider":
                return providers
            if model == "account.payment.method.line":
                return lines
            if model == "account.journal" and method == "search_read":
                return journals or []
            if model == "account.account":
                wanted = set(args[0])
                return [a for a in accts if a["id"] in wanted]
            if model == "res.company" and method == "search":
                return [1]  # farm id, for _farm_first_ctx
            return []

        orig = mod.call
        mod.call = fake_call
        try:
            return mod.nursery_payment_routing_problems(object(), 1, 3, self.JOURNALS)
        finally:
            mod.call = orig

    @staticmethod
    def _outstanding(acct_id, code, company_ids, name="Outstanding Receipts"):
        return {
            "id": acct_id,
            "name": name,
            "code": code,
            "company_ids": company_ids,
            "account_type": "asset_current",
            "reconcile": True,
        }

    def test_clean_routing_has_no_problems(self):
        problems = self._run(
            providers=[{"id": 24, "name": "Stripe (Nursery)", "state": "test", "journal_id": [77, "STRP"]}],
            lines=[{"id": 9, "name": "Stripe", "payment_account_id": [200, "Outstanding Receipts"]}],
            accts=[self._outstanding(200, "1014", [3])],
        )
        self.assertEqual(problems, [])

    def test_cleared_payment_account_is_clean(self):
        # A line that fell back to the journal/company default (no override) is fine.
        problems = self._run(
            providers=[{"id": 24, "name": "Stripe (Nursery)", "state": "enabled", "journal_id": [78, "SQR"]}],
            lines=[{"id": 9, "name": "Stripe", "payment_account_id": False}],
            accts=[],
        )
        self.assertEqual(problems, [])

    def test_provider_on_farm_journal_flagged(self):
        problems = self._run(
            providers=[{"id": 24, "name": "Stripe (Nursery)", "state": "disabled", "journal_id": [10, "Bank"]}],
            lines=[],
            accts=[],
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("provider 24", problems[0])
        self.assertIn("not a nursery journal", problems[0])

    def test_payment_line_on_farm_account_flagged(self):
        problems = self._run(
            providers=[{"id": 24, "name": "Stripe (Nursery)", "state": "enabled", "journal_id": [77, "STRP"]}],
            lines=[{"id": 9, "name": "Stripe", "payment_account_id": [53, "Farm Outstanding"]}],
            accts=[self._outstanding(53, "1014", [1])],
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("payment-method line 9", problems[0])
        self.assertIn("not a company-3 account", problems[0])

    def test_square_clearing_account_flagged_even_on_company_3(self):
        # GOL-4368: account 105 "Square clearing" is on company 3 (so the old company-only
        # check passed) but it is the SQR bank journal's default account -> NOT a valid
        # outstanding account. The kind-aware check must flag it.
        problems = self._run(
            providers=[{"id": 24, "name": "Stripe (Nursery)", "state": "enabled", "journal_id": [77, "STRP"]}],
            lines=[{"id": 9, "name": "Stripe", "payment_account_id": [105, "Square clearing"]}],
            accts=[self._outstanding(105, "101403", [3])],  # same code+kind, but a journal default
            journals=[{"id": 78, "default_account_id": [105, "Square clearing"], "suspense_account_id": False}],
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("payment-method line 9", problems[0])
        self.assertIn("not an outstanding-receipts-type account", problems[0])

    def test_non_current_asset_account_flagged(self):
        # A company-3 account that is not a reconcilable current asset is flagged too.
        problems = self._run(
            providers=[{"id": 24, "name": "Stripe (Nursery)", "state": "enabled", "journal_id": [77, "STRP"]}],
            lines=[{"id": 9, "name": "Stripe", "payment_account_id": [301, "Some income"]}],
            accts=[
                {
                    "id": 301,
                    "name": "Some income",
                    "code": "4000",
                    "company_ids": [3],
                    "account_type": "income",
                    "reconcile": False,
                }
            ],
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("not an outstanding-receipts-type account", problems[0])

    def test_non_outstanding_current_asset_flagged(self):
        # GOL-4368 (review finding 1): a company-3 reconcilable current asset that is NOT
        # an outstanding account by name (e.g. a prepaid) and is not a journal default
        # must still be flagged — the validator must agree with resolve_outstanding_account,
        # which only ever targets an "Outstanding ..." account.
        problems = self._run(
            providers=[{"id": 24, "name": "Stripe (Nursery)", "state": "enabled", "journal_id": [77, "STRP"]}],
            lines=[{"id": 9, "name": "Stripe", "payment_account_id": [410, "Prepaid expenses"]}],
            accts=[self._outstanding(410, "1200", [3], name="Prepaid expenses")],
            journals=[],
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("not an outstanding-receipts-type account", problems[0])

    def test_no_nursery_journals_is_a_problem(self):
        def fake_call(*a, **k):
            return []

        orig = mod.call
        mod.call = fake_call
        try:
            problems = mod.nursery_payment_routing_problems(object(), 1, 3, {})
        finally:
            mod.call = orig
        self.assertEqual(len(problems), 1)
        self.assertIn("no nursery journals", problems[0])


class TestDryRunWritesNothing(unittest.TestCase):
    def test_dry_run_issues_no_write_calls(self):
        seen = []

        def fake_call(models, uid, model, method, args, kwargs=None):
            seen.append((model, method))
            if model == "res.company" and method == "search":
                name = args[0][0][2]
                return [{"Goldberry Grove Farm": 1, "At The Grove Nursery": 3}[name]]
            if model == "account.move":
                return [{"id": 5, "name": "INV/2026/00001", "ref": "test", "company_id": [1, "f"]}]
            if model == "payment.provider":
                return [
                    {"id": 24, "company_id": [3, "n"], "state": "enabled", "code": "stripe", "journal_id": [10, "b"]}
                ]
            if model == "ir.model.data":
                return [{"res_id": 99}]
            if model == "res.company" and method == "read":
                return company_read(args, False)
            if method == "search":
                return []
            if method in ("search_read", "read"):
                return []
            return None

        orig = mod.call
        mod.call = fake_call
        try:
            args = mod.parse_args(["--dry-run", "--reset-test-entries", "--reset-ref-pattern", "test"])
            mod.run(object(), 1, args)
        finally:
            mod.call = orig
        writes = [(m, meth) for m, meth in seen if meth not in READ_METHODS]
        self.assertEqual(writes, [])
        self.assertTrue(seen)

    def _harness(self, moves, journals=None, chart="generic_coa", parent=False):
        seen = []

        def fake_call(models, uid, model, method, args, kwargs=None):
            seen.append((model, method, kwargs))
            fx = farm_wv_payable_fake(model, method, args, kwargs)
            if fx is not None:
                return fx
            if model == "res.company" and method == "search":
                return [{"Goldberry Grove Farm": 1, "At The Grove Nursery": 3}[args[0][0][2]]]
            if model == "account.move" and method == "search_read":
                return moves
            if model == "res.company" and method == "read":
                return company_read(args, True, chart, parent)
            if model == "account.journal" and method == "search":
                return journals if journals is not None else [1]
            if model == "ir.model.data":
                return [{"res_id": 99}]
            return [] if method in ("search", "search_read", "read") else None

        return seen, fake_call

    def _run(self, fake_call, argv):
        orig = mod.call
        mod.call = fake_call
        try:
            mod.run(object(), 1, mod.parse_args(argv))
        finally:
            mod.call = orig

    def test_reset_unlink_carries_force_delete(self):
        moves = [{"id": 5, "name": "INV/1", "ref": "zz-test", "company_id": [1, "f"]}]
        seen, fake = self._harness(moves)
        self._run(fake, ["--reset-test-entries", "--reset-ref-pattern", "zz-test"])
        unlinks = [k for m, meth, k in seen if meth == "unlink"]
        self.assertEqual(len(unlinks), 1)
        self.assertTrue(unlinks[0]["context"]["force_delete"])
        self.assertIn("button_draft", [meth for _, meth, _ in seen])

    def test_missing_bnk1_aborts_real_run_without_create(self):
        seen, fake = self._harness([], journals=[])
        with self.assertRaises(SystemExit):
            self._run(fake, [])
        self.assertNotIn("create", [meth for _, meth, _ in seen])

    def test_broad_reset_pattern_refused(self):
        moves = [{"id": i, "name": f"M{i}", "ref": "", "company_id": [1, "f"]} for i in range(11)]
        seen, fake = self._harness(moves)
        with self.assertRaises(SystemExit):
            self._run(fake, ["--reset-test-entries", "--reset-ref-pattern", "M"])
        with self.assertRaises(SystemExit):
            self._run(fake, ["--reset-test-entries", "--reset-ref-pattern", ".*"])
        self.assertNotIn("button_draft", [meth for _, meth, _ in seen])

    def test_anchor_or_wildcard_only_patterns_refused(self):
        moves = [{"id": 1, "name": "M1", "ref": "", "company_id": [1, "f"]}]
        for pattern in ("^", "$", "^$", "^.*$", ".?", "^.+$"):
            seen, fake = self._harness(moves)
            with self.assertRaises(SystemExit, msg=pattern):
                self._run(fake, ["--reset-test-entries", "--reset-ref-pattern", pattern])
            self.assertNotIn("button_draft", [meth for _, meth, _ in seen], pattern)

    def test_missing_nursery_chart_aborts_before_any_write(self):
        for chart, parent in ((False, False), ("", False), ("generic_coa", [1, "Goldberry Grove Farm"])):
            seen, fake = self._harness([], chart=chart, parent=parent)
            with self.assertRaises(SystemExit):
                self._run(fake, [])
            writes = [(m, meth) for m, meth, _ in seen if meth not in READ_METHODS]
            self.assertEqual(writes, [], (chart, parent))
            self.assertNotIn("account.move", [m for m, _, _ in seen])

    def test_real_run_calls_setup_twice_per_company(self):
        seen, fake = self._harness([])
        self._run(fake, [])
        setups = [k["context"]["allowed_company_ids"] for m, meth, k in seen if meth == "grove_schedule_f_setup"]
        self.assertEqual(setups, [[1], [3], [1], [3]])
        calls = [(m, meth) for m, meth, _ in seen]
        setup_at = [i for i, call in enumerate(calls) if call[1] == "grove_schedule_f_setup"]
        journal_at = [i for i, call in enumerate(calls) if call == ("account.journal", "search")]
        self.assertLess(setup_at[1], journal_at[0])  # first pass before the journals
        self.assertGreater(setup_at[2], journal_at[-1])  # second pass after every journal is ensured

    def test_reset_requires_pattern(self):
        args = mod.parse_args(["--dry-run", "--reset-test-entries"])
        with self.assertRaises(SystemExit):
            mod.run(object(), 1, args)


class TestCompanyFilter(unittest.TestCase):
    """--company farm bootstraps the farm alone, before the nursery is detached."""

    def _harness(self, chart=False, parent=[1, "Goldberry Grove Farm"]):
        """A harness where the nursery would FAIL preflight (branch, no chart)."""
        seen = []

        def fake_call(models, uid, model, method, args, kwargs=None):
            seen.append((model, method, kwargs))
            fx = farm_wv_payable_fake(model, method, args, kwargs)
            if fx is not None:
                return fx
            if model == "res.company" and method == "search":
                return [{"Goldberry Grove Farm": 1, "At The Grove Nursery": 3}[args[0][0][2]]]
            if model == "res.company" and method == "read":
                return company_read(args, True, chart, parent)
            if model == "account.journal" and method == "search":
                return [1]  # BNK1/BILL exist
            if model == "ir.model.data":
                return [{"res_id": 99}]
            return [] if method in ("search", "search_read", "read") else None

        return seen, fake_call

    def _run(self, fake_call, argv):
        orig = mod.call
        mod.call = fake_call
        try:
            mod.run(object(), 1, mod.parse_args(argv))
        finally:
            mod.call = orig

    def test_company_defaults_to_all(self):
        self.assertEqual(mod.parse_args([]).company, "all")

    def test_resolve_companies_farm_only(self):
        seen, fake = self._harness()
        orig = mod.call
        mod.call = fake
        try:
            companies = mod.resolve_companies(object(), 1, "farm")
        finally:
            mod.call = orig
        self.assertEqual(companies, {"farm": 1})

    def test_farm_only_skips_nursery_preflight_and_steps(self):
        # The nursery is still a branch with no chart; --company farm must not touch it.
        seen, fake = self._harness()
        self._run(fake, ["--company", "farm"])
        touched_nursery_id = [k for m, meth, k in seen if k and k.get("context", {}).get("allowed_company_ids") == [3]]
        self.assertEqual(touched_nursery_id, [])
        setups = [k["context"]["allowed_company_ids"] for m, meth, k in seen if meth == "grove_schedule_f_setup"]
        self.assertEqual(setups, [[1], [1]])  # farm only, twice
        self.assertNotIn("payment.provider", [m for m, _, _ in seen])
        # The nursery WV-tax *creation* (tax group + tax create) and product rebind
        # never run for --company farm. The farm's own WV payable step (GOL-4262) does
        # read account.tax to find the farm's existing WV taxes, so account.tax may be
        # read — but nothing about it is created or written on a farm-only pass.
        self.assertNotIn("account.tax.group", [m for m, _, _ in seen])
        tax_writes = [(m, meth) for m, meth, _ in seen if m == "account.tax" and meth not in READ_METHODS]
        self.assertEqual(tax_writes, [])

    def test_farm_only_dry_run_writes_nothing(self):
        seen, fake = self._harness()
        orig = mod.call
        mod.call = fake
        try:
            mod.run(object(), 1, mod.parse_args(["--dry-run", "--company", "farm"]))
        finally:
            mod.call = orig
        writes = [(m, meth) for m, meth, _ in seen if meth not in READ_METHODS]
        self.assertEqual(writes, [])


class TestWvTax(unittest.TestCase):
    def _run_ensure(self, existing_tax=None, existing_group=None, dry_run=False):
        seen = []
        counter = {"id": 1000}

        def fake_call(models, uid, model, method, args, kwargs=None):
            seen.append((model, method, args))
            if model == "account.tax" and method == "search":
                return [existing_tax] if existing_tax else []
            if model == "account.tax.group" and method == "search":
                return [existing_group] if existing_group else []
            if method == "create":
                counter["id"] += 1
                return counter["id"]
            return None

        orig = mod.call
        mod.call = fake_call
        try:
            args = mod.parse_args(["--dry-run"] if dry_run else [])
            state_id = mod.ensure_wv_tax(object(), 1, args, 3)
        finally:
            mod.call = orig
        return seen, state_id

    def test_state_name_matches_the_checkout_lookup(self):
        # The crux of GOL-4215 item 2: grove_headless/hooks.py `_find` looks up this
        # exact name, so the tax setup_books creates must carry it (not the GOL-4184
        # "WV Sales Tax 6%" orphan) or a request-time Tax.create fires at checkout.
        self.assertEqual(mod.WV_STATE_NAME, "WV State Sales Tax 6%")
        self.assertEqual(mod.WV_MUNI_NAME, "WV Municipal Tax 1%")

    def test_creates_group_state_and_municipal(self):
        seen, state_id = self._run_ensure()
        self.assertTrue(any(m == "account.tax.group" and meth == "create" for m, meth, _ in seen))
        tax_vals = [a[0] for m, meth, a in seen if m == "account.tax" and meth == "create"]
        self.assertEqual([v["name"] for v in tax_vals], ["WV State Sales Tax 6%", "WV Municipal Tax 1%"])
        state = tax_vals[0]
        self.assertEqual(state["type_tax_use"], "sale")
        self.assertEqual(state["amount_type"], "percent")
        self.assertEqual(state["amount"], 6.0)
        self.assertEqual(state["company_id"], 3)
        # The created company-3 group is wired onto the taxes (not an inherited one).
        self.assertIn("tax_group_id", state)
        # Fake create ids: 1001 group, 1002 state tax, 1003 municipal. ensure_wv_tax
        # returns the state tax id so the caller can bind products + the default.
        self.assertEqual(state_id, 1002)

    def test_skips_when_present(self):
        seen, state_id = self._run_ensure(existing_tax=55, existing_group=7)
        self.assertNotIn("create", [meth for m, meth, _ in seen if m in ("account.tax", "account.tax.group")])
        self.assertEqual(state_id, 55)

    def test_dry_run_plans_no_create(self):
        seen, _ = self._run_ensure(dry_run=True)
        self.assertEqual([meth for _, meth, _ in seen if meth == "create"], [])


class TestProductRebindPlan(unittest.TestCase):
    """product_tax_rebind_plan: nursery-owned products converge onto the nursery WV
    tax; company-less (shared) products carry BOTH roots' WV state taxes (GOL-4185
    keep-both), so a farm order and a nursery order on the same shared product are
    each taxed 6%."""

    STATE = 77  # the nursery's own WV state 6% tax
    MUNI = 78  # the nursery's own WV municipal 1% tax (kept, never bound)
    FARM_STATE = 10  # the farm root's WV state 6% tax (another detached root's tax)

    def plan(self, templates):
        return mod.product_tax_rebind_plan(
            templates, self.STATE, {self.MUNI}, shared_state_tax_ids={self.FARM_STATE, self.STATE}
        )

    # --- company-owned (nursery): converge onto the nursery's own WV records ---
    def test_owned_already_on_nursery_state_is_noop(self):
        self.assertEqual(self.plan([{"id": 1, "company_id": [3, "Nursery"], "taxes_id": [self.STATE]}]), [])

    def test_owned_farm_tax_replaced_with_nursery_state(self):
        # Farm WV tax id 10 is no longer usable on a nursery-owned product once the
        # nursery is a root — dropped, nursery state added.
        self.assertEqual(
            self.plan([{"id": 2, "company_id": [3, "Nursery"], "taxes_id": [self.FARM_STATE]}]),
            [{"template_id": 2, "taxes_id": [self.STATE]}],
        )

    def test_owned_kept_municipal_survives_and_state_is_added(self):
        self.assertEqual(
            self.plan([{"id": 3, "company_id": [3, "Nursery"], "taxes_id": [self.FARM_STATE, self.MUNI]}]),
            [{"template_id": 3, "taxes_id": sorted([self.MUNI, self.STATE])}],
        )

    def test_owned_demo_tax_is_stripped(self):
        self.assertEqual(
            self.plan([{"id": 4, "company_id": [3, "Nursery"], "taxes_id": [99]}]),
            [{"template_id": 4, "taxes_id": [self.STATE]}],
        )

    # --- company-less / shared: keep BOTH roots' WV state taxes ---
    def test_shared_on_farm_tax_gains_nursery_state(self):
        # The crux of GOL-4185: a shared product carrying only the farm tax must
        # gain the nursery state tax (not have the farm tax stripped), so a farm
        # order stays 6% and a nursery order is 6%.
        self.assertEqual(
            self.plan([{"id": 5, "company_id": False, "taxes_id": [self.FARM_STATE]}]),
            [{"template_id": 5, "taxes_id": sorted([self.FARM_STATE, self.STATE])}],
        )

    def test_shared_with_both_states_is_noop(self):
        self.assertEqual(
            self.plan([{"id": 6, "company_id": False, "taxes_id": [self.FARM_STATE, self.STATE]}]),
            [],
        )

    def test_shared_with_no_sale_tax_gets_both_states(self):
        self.assertEqual(
            self.plan([{"id": 7, "company_id": False, "taxes_id": []}]),
            [{"template_id": 7, "taxes_id": sorted([self.FARM_STATE, self.STATE])}],
        )

    def test_shared_demo_tax_stripped_but_both_states_kept(self):
        self.assertEqual(
            self.plan([{"id": 8, "company_id": False, "taxes_id": [99, self.FARM_STATE]}]),
            [{"template_id": 8, "taxes_id": sorted([self.FARM_STATE, self.STATE])}],
        )


class TestWvRepartitionUpdates(unittest.TestCase):
    """wv_repartition_updates: only empty/wrong tax-type lines are selected (GOL-4262)."""

    def _line(self, lid, rtype="tax", account=False):
        return {"id": lid, "repartition_type": rtype, "account_id": account}

    def test_empty_tax_lines_are_selected(self):
        lines = [self._line(1, "base"), self._line(2, "tax"), self._line(3, "base"), self._line(4, "tax")]
        self.assertEqual(mod.wv_repartition_updates(lines, 50), [2, 4])

    def test_base_lines_never_selected(self):
        lines = [self._line(1, "base", account=[9, "income"]), self._line(2, "base")]
        self.assertEqual(mod.wv_repartition_updates(lines, 50), [])

    def test_tax_line_on_wrong_account_is_selected(self):
        lines = [self._line(2, "tax", account=[9, "income"])]
        self.assertEqual(mod.wv_repartition_updates(lines, 50), [2])

    def test_already_pointed_is_noop(self):
        lines = [self._line(2, "tax", account=[50, "payable"]), self._line(1, "base")]
        self.assertEqual(mod.wv_repartition_updates(lines, 50), [])


class TestSetWvTaxPayableAccount(unittest.TestCase):
    """set_wv_tax_payable_account: find WV taxes by name, set the payable account on
    their tax repartition lines, idempotently and within one company (GOL-4262)."""

    COMPANY = 1
    PAYABLE = 50

    def _run(self, taxes, lines, payable=PAYABLE, dry_run=False, key="farm"):
        seen = []

        def fake_call(models, uid, model, method, args, kwargs=None):
            seen.append((model, method, args, kwargs))
            if model == "account.tax" and method == "search":
                return [t["id"] for t in taxes]
            if model == "account.tax" and method == "read":
                return taxes
            if model == "account.account" and method == "search":
                return [payable] if payable else []
            if model == "account.tax.repartition.line" and method == "read":
                return lines
            return None

        orig = mod.call
        mod.call = fake_call
        try:
            argv = ["--dry-run"] if dry_run else []
            mod.set_wv_tax_payable_account(object(), 1, mod.parse_args(argv), key, self.COMPANY, "2200")
        finally:
            mod.call = orig
        return seen

    def _tax(self, tid=10, name="WV State Sales Tax 6%"):
        return {"id": tid, "name": name, "invoice_repartition_line_ids": [1, 2], "refund_repartition_line_ids": [3, 4]}

    def _writes(self, seen):
        return [(a, kw) for m, meth, a, kw in seen if m == "account.tax.repartition.line" and meth == "write"]

    def test_sets_payable_on_empty_tax_lines(self):
        lines = [
            {"id": 1, "repartition_type": "base", "account_id": False},
            {"id": 2, "repartition_type": "tax", "account_id": False},
            {"id": 3, "repartition_type": "base", "account_id": False},
            {"id": 4, "repartition_type": "tax", "account_id": False},
        ]
        writes = self._writes(self._run([self._tax()], lines))
        self.assertEqual(len(writes), 1)
        args, kw = writes[0]
        self.assertEqual(args, [[2, 4], {"account_id": self.PAYABLE}])
        self.assertEqual(kw["context"]["allowed_company_ids"], [self.COMPANY])

    def test_idempotent_when_already_pointed(self):
        lines = [
            {"id": 2, "repartition_type": "tax", "account_id": [self.PAYABLE, "payable"]},
            {"id": 4, "repartition_type": "tax", "account_id": [self.PAYABLE, "payable"]},
        ]
        self.assertEqual(self._writes(self._run([self._tax()], lines)), [])

    def test_no_wv_taxes_fails_loud_on_real_run(self):
        # Finding GOL-4262: a name drift must not silently skip the fix on a real run.
        with self.assertRaises(SystemExit):
            self._run([], [])

    def test_no_wv_taxes_dry_run_is_a_note_without_touching_accounts(self):
        seen = self._run([], [], dry_run=True)
        self.assertNotIn("account.account", [m for m, _, _, _ in seen])
        self.assertEqual(self._writes(seen), [])

    def test_both_state_and_muni_taxes_are_written(self):
        state = self._tax(tid=10, name="WV State Sales Tax 6%")
        muni = self._tax(tid=11, name="WV Municipal Tax 1%")
        lines = [
            {"id": 1, "repartition_type": "base", "account_id": False},
            {"id": 2, "repartition_type": "tax", "account_id": False},
            {"id": 3, "repartition_type": "base", "account_id": False},
            {"id": 4, "repartition_type": "tax", "account_id": False},
        ]
        writes = self._writes(self._run([state, muni], lines))
        # one write per tax (same shared fake line set), each pointing the tax lines at payable
        self.assertEqual(len(writes), 2)
        for args, _kw in writes:
            self.assertEqual(args, [[2, 4], {"account_id": self.PAYABLE}])

    def test_missing_payable_account_fails_real_run(self):
        with self.assertRaises(SystemExit):
            self._run([self._tax()], [{"id": 2, "repartition_type": "tax", "account_id": False}], payable=None)

    def test_missing_payable_account_dry_run_is_a_note(self):
        seen = self._run(
            [self._tax()], [{"id": 2, "repartition_type": "tax", "account_id": False}], payable=None, dry_run=True
        )
        self.assertEqual(self._writes(seen), [])


class TestCompanyAccountPointers(unittest.TestCase):
    """ensure_company_account_pointers: rebind farm pointers onto the company-3 twin.

    The GOL-4219 blocker: the farm accounts the nursery pointers still hold must be
    read under a FARM-FIRST context, or Odoo 19's account.account rule AccessErrors
    the farm account and ``code`` (computed at env.company.root_id) reads empty.
    """

    FARM = 1
    NURSERY = 3

    def _run(self):
        seen = []

        def fake_call(models, uid, model, method, args, kwargs=None):
            seen.append((model, method, args, kwargs))
            if model == "res.company" and method == "search":
                # _farm_first_ctx resolves the farm company by name.
                return [self.FARM] if args[0][0][2] == mod.COMPANY_NAMES["farm"] else []
            if model == "res.company" and method == "read":
                # suspense -> a farm account (company 1); transfer -> an existing
                # company-3 account; the two cash-difference pointers unset.
                return [
                    {
                        "account_journal_suspense_account_id": [101, "Farm suspense"],
                        "transfer_account_id": [303, "Nursery transfer"],
                    }
                ]
            if model == "account.account" and method == "read":
                return [
                    {"id": 101, "code": "101700", "company_ids": [self.FARM]},
                    {"id": 303, "code": "104000", "company_ids": [self.NURSERY]},
                ]
            if model == "account.account" and method == "search":
                # the company-3 twin of the farm suspense account (code 101700)
                return [401]
            return None

        orig = mod.call
        mod.call = fake_call
        try:
            args = mod.parse_args([])
            mod.ensure_company_account_pointers(object(), 1, args, self.NURSERY)
        finally:
            mod.call = orig
        return seen

    def test_farm_account_read_uses_a_farm_first_context(self):
        seen = self._run()
        reads = [kw for m, meth, a, kw in seen if m == "account.account" and meth == "read"]
        self.assertEqual(len(reads), 1)
        allowed = reads[0]["context"]["allowed_company_ids"]
        # Farm first (so it is env.company and farm codes resolve), nursery kept.
        self.assertEqual(allowed, [self.FARM, self.NURSERY])

    def test_farm_pointer_rebinds_to_company3_twin(self):
        seen = self._run()
        writes = [a for m, meth, a, kw in seen if m == "res.company" and meth == "write"]
        self.assertEqual(writes, [[[self.NURSERY], {"account_journal_suspense_account_id": 401}]])

    def test_existing_company3_pointer_is_left_alone(self):
        seen = self._run()
        # transfer_account_id already resolves to a company-3 account -> no twin
        # search for its code, no write touching that field.
        searches = [a[0] for m, meth, a, kw in seen if m == "account.account" and meth == "search"]
        self.assertTrue(all("104000" not in str(dom) for dom in searches))
        writes = [a for m, meth, a, kw in seen if m == "res.company" and meth == "write"]
        self.assertTrue(all("transfer_account_id" not in a[1] for a in writes))


class TestPaymentMethodLineRepoint(unittest.TestCase):
    """repoint_payment_method_accounts: a nursery payment-method line whose
    payment_account_id is not already a VALID company-3 outstanding account is rebound to
    the company's Outstanding Receipts/Payments account, resolved by KIND + name, never by
    code (GOL-4185/4247 item 1; GOL-4368 for the code-collision fix).

    Scenario: the nursery owns a valid Outstanding Receipts account (607, code 101404).
    Its SQR bank journal's default account 105 "Square clearing" happens to carry the
    farm outstanding account's old code 101100. Line 9 (Stripe) is still on the farm
    outstanding account (53, code 101100); a code-only lookup would have matched 105.
    """

    FARM = 1
    NURSERY = 3
    JOURNALS = {"STRP": 77, "INV": 70}
    RECEIPTS_ID = 607

    def _run(self, lines=None, accounts=None, resolve_result=None, dry_run=False):
        seen = []
        lines = self.LINES if lines is None else lines
        accounts = self.ACCOUNTS if accounts is None else accounts
        resolve_result = (
            [{"id": self.RECEIPTS_ID, "name": "Nursery Outstanding Receipts", "code": "101404"}]
            if resolve_result is None
            else resolve_result
        )

        def fake_call(models, uid, model, method, args, kwargs=None):
            seen.append((model, method, args, kwargs))
            if model == "res.company" and method == "search":
                # _farm_first_ctx resolves the farm company by name.
                return [self.FARM] if args[0][0][2] == mod.COMPANY_NAMES["farm"] else []
            if model == "account.payment.method.line" and method == "search_read":
                return lines
            if model == "account.journal" and method == "search_read":
                # SQR journal's default account 105 ("Square clearing") + a suspense acct.
                return [
                    {"id": 78, "default_account_id": [105, "Square clearing"], "suspense_account_id": [89, "Suspense"]},
                ]
            if model == "account.account" and method == "read":
                wanted = set(args[0])
                return [a for a in accounts if a["id"] in wanted]
            if model == "account.account" and method == "search_read":
                # resolve_outstanding_account: the company's Outstanding Receipts account.
                return resolve_result
            if model == "account.payment.method" and method == "read":
                return [{"id": args[0][0], "payment_type": "inbound"}]
            return None

        orig = mod.call
        mod.call = fake_call
        try:
            args = mod.parse_args(["--dry-run"] if dry_run else [])
            mod.repoint_payment_method_accounts(object(), 1, args, self.NURSERY, self.JOURNALS)
        finally:
            mod.call = orig
        return seen

    # Payment-method lines on the nursery journals.
    LINES = [
        # Stripe (Nursery): still on the FARM Outstanding Receipts (acct 53, code 101100).
        {
            "id": 9,
            "name": "Stripe (Nursery)",
            "payment_account_id": [53, "Farm Outstanding Receipts"],
            "payment_method_id": [1, "Electronic"],
        },
        # Already on the valid company-3 Outstanding Receipts (607) -> left alone.
        {
            "id": 5,
            "name": "Manual",
            "payment_account_id": [607, "Nursery Outstanding Receipts"],
            "payment_method_id": [2, "Manual"],
        },
        # Mispointed at the SQR journal's "Square clearing" (105) — company-3 but NOT an
        # outstanding account -> must be repointed, NOT skipped.
        {
            "id": 8,
            "name": "Stripe clearing-stuck",
            "payment_account_id": [105, "Square clearing"],
            "payment_method_id": [1, "Electronic"],
        },
        # No override set -> skipped before any account read.
        {"id": 13, "name": "Bare", "payment_account_id": False},
    ]

    # account.account.read results for the accounts the lines point at.
    ACCOUNTS = [
        {
            "id": 53,
            "name": "Farm Outstanding Receipts",
            "code": "101100",
            "company_ids": [1],
            "account_type": "asset_current",
            "reconcile": True,
        },
        {
            "id": 607,
            "name": "Nursery Outstanding Receipts",
            "code": "101404",
            "company_ids": [3],
            "account_type": "asset_current",
            "reconcile": True,
        },
        # Square clearing: a reconcilable current asset on company 3, but it is a journal
        # default account (id 105 returned by account.journal above) -> not a valid target.
        {
            "id": 105,
            "name": "Square clearing",
            "code": "101100",
            "company_ids": [3],
            "account_type": "asset_current",
            "reconcile": True,
        },
    ]

    def _writes(self, seen):
        return [a for m, meth, a, kw in seen if m == "account.payment.method.line" and meth == "write"]

    def test_lines_are_scanned_on_the_nursery_journals(self):
        seen = self._run()
        reads = [a for m, meth, a, kw in seen if m == "account.payment.method.line" and meth == "search_read"]
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0][0], [("journal_id", "in", [77, 70])])

    def test_farm_account_read_uses_a_farm_first_context(self):
        seen = self._run()
        reads = [kw for m, meth, a, kw in seen if m == "account.account" and meth == "read"]
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0]["context"]["allowed_company_ids"], [self.FARM, self.NURSERY])

    def test_farm_line_rebinds_to_the_outstanding_account_by_kind(self):
        writes = self._writes(self._run())
        self.assertIn([[9], {"payment_account_id": self.RECEIPTS_ID}], writes)

    def test_code_collision_does_not_pick_square_clearing(self):
        # GOL-4368: the farm account's code 101100 also belongs to "Square clearing"
        # (105). The repoint must resolve 607 by kind+name and never write 105.
        writes = self._writes(self._run())
        self.assertTrue(all(w[1].get("payment_account_id") != 105 for w in writes))
        # line 9 (farm acct) AND line 8 (mispointed at Square clearing) both land on 607.
        self.assertIn([[9], {"payment_account_id": self.RECEIPTS_ID}], writes)
        self.assertIn([[8], {"payment_account_id": self.RECEIPTS_ID}], writes)

    def test_resolve_filters_out_journal_default_candidate(self):
        # GOL-4368 (review finding 2): exercise resolve_outstanding_account's own
        # anti-collision post-filter. The outstanding-account search returns BOTH the
        # SQR journal-default account (105) and the real one (607); resolve must drop 105
        # (it is a journal default) and pick 607 uniquely. If the post-filter regressed,
        # resolve would see two candidates and fail loudly instead of writing 607.
        writes = self._writes(
            self._run(
                resolve_result=[
                    {"id": 105, "name": "Square clearing", "code": "101100"},
                    {"id": 607, "name": "Nursery Outstanding Receipts", "code": "101404"},
                ]
            )
        )
        self.assertIn([[9], {"payment_account_id": self.RECEIPTS_ID}], writes)
        self.assertTrue(all(w[1].get("payment_account_id") != 105 for w in writes))

    def test_resolve_ambiguous_without_journal_default_fails_loud(self):
        # Two real outstanding candidates, neither a journal default -> cannot resolve.
        with self.assertRaises(SystemExit):
            self._run(
                resolve_result=[
                    {"id": 606, "name": "Outstanding Receipts A", "code": "101404"},
                    {"id": 607, "name": "Outstanding Receipts B", "code": "101405"},
                ]
            )

    def test_square_clearing_line_is_not_skipped(self):
        # A company-3 account that is a journal default/suspense account is NOT a valid
        # outstanding account, so the line must be repointed rather than left alone.
        writes = self._writes(self._run())
        self.assertTrue(any(w[0] == [8] for w in writes))

    def test_existing_valid_outstanding_line_left_alone(self):
        # Line 5 already sits on 607 (asset_current, reconcile, not a journal default) ->
        # a re-run on today's prod leaves it alone and creates nothing.
        writes = self._writes(self._run())
        self.assertTrue(all(w[0] != [5] for w in writes))

    def test_unresolvable_outstanding_fails_loud_on_real_run(self):
        # GOL-4368: never fall back to a code. If the company has no unique outstanding
        # account, the real run must fail loudly rather than guess.
        with self.assertRaises(SystemExit):
            self._run(resolve_result=[])

    def test_ambiguous_outstanding_fails_loud_on_real_run(self):
        with self.assertRaises(SystemExit):
            self._run(
                resolve_result=[
                    {"id": 607, "name": "Nursery Outstanding Receipts", "code": "101404"},
                    {"id": 608, "name": "Outstanding Receipts (dup)", "code": "101405"},
                ]
            )

    def test_dry_run_writes_nothing_even_when_unresolvable(self):
        # Dry-run surfaces the problem as a NOTE and does not exit or write.
        writes = self._writes(self._run(resolve_result=[], dry_run=True))
        self.assertEqual(writes, [])

    def test_write_is_scoped_to_the_nursery(self):
        # The operator's default session (ODOO_USER=josh@) runs under the farm company,
        # so an unscoped write to a company-3 payment-method line trips the account
        # multi-company rule -> AccessError (same class as gom#470). Every write must
        # carry allowed_company_ids=[nursery]; the farm-first context is read-only.
        seen = self._run()
        write_kwargs = [kw for m, meth, a, kw in seen if m == "account.payment.method.line" and meth == "write"]
        self.assertTrue(write_kwargs, "expected at least one payment-method-line write")
        for kw in write_kwargs:
            self.assertEqual((kw or {}).get("context", {}).get("allowed_company_ids"), [self.NURSERY])

    def test_line_without_override_is_not_written(self):
        writes = self._writes(self._run())
        self.assertTrue(all(w[0] != [13] for w in writes))

    def test_no_nursery_journals_is_a_noop(self):
        seen = []

        def fake_call(models, uid, model, method, args, kwargs=None):
            seen.append((model, method))
            return None

        orig = mod.call
        mod.call = fake_call
        try:
            mod.repoint_payment_method_accounts(object(), 1, mod.parse_args([]), self.NURSERY, {})
        finally:
            mod.call = orig
        self.assertEqual(seen, [])


class TestAgentUser(unittest.TestCase):
    """ensure_agent_user must survive a single-company run and never strip companies."""

    def _run_ensure(self, companies, existing_user=None, dry_run=False):
        seen = []

        def fake_call(models, uid, model, method, args, kwargs=None):
            seen.append((model, method, args))
            if model == "ir.model.data":
                return [{"res_id": 42}]  # agent group installed
            if model == "res.users" and method == "search_read":
                return [existing_user] if existing_user else []
            return None

        orig = mod.call
        mod.call = fake_call
        try:
            argv = ["--dry-run"] if dry_run else []
            mod.ensure_agent_user(object(), 1, mod.parse_args(argv), companies)
        finally:
            mod.call = orig
        return seen

    def _writes(self, seen):
        return [a for m, meth, a in seen if m == "res.users" and meth in ("create", "write")]

    def test_create_nursery_only_sets_default_company_without_keyerror(self):
        # Regression: companies["farm"] used to KeyError when farm was not selected.
        seen = self._run_ensure({"nursery": 3})
        creates = [a for m, meth, a in seen if m == "res.users" and meth == "create"]
        self.assertEqual(len(creates), 1)
        vals = creates[0][0]
        self.assertEqual(vals["company_id"], 3)
        self.assertEqual(vals["company_ids"], [(6, 0, [3])])

    def test_create_farm_prefers_farm_as_default_company(self):
        seen = self._run_ensure({"farm": 1, "nursery": 3})
        vals = [a for m, meth, a in seen if m == "res.users" and meth == "create"][0][0]
        self.assertEqual(vals["company_id"], 1)

    def test_farm_only_update_does_not_strip_nursery(self):
        # Regression: a --company farm run must not rewrite company_ids to [1] and
        # drop the nursery the agent user already had.
        existing = {"id": 7, "group_ids": [42], "company_ids": [1, 3], "company_id": 1}
        seen = self._run_ensure({"farm": 1}, existing_user=existing)
        writes = [a for m, meth, a in seen if m == "res.users" and meth == "write"]
        # company_ids already a superset of {1} → no narrowing write at all.
        for args in writes:
            vals = args[1]
            self.assertNotIn("company_ids", vals)

    def test_update_unions_missing_company(self):
        existing = {"id": 7, "group_ids": [42], "company_ids": [1], "company_id": 1}
        seen = self._run_ensure({"farm": 1, "nursery": 3}, existing_user=existing)
        vals = [a for m, meth, a in seen if m == "res.users" and meth == "write"][0][1]
        self.assertEqual(vals["company_ids"], [(6, 0, [1, 3])])


class TestOpenOrderRebindPlan(unittest.TestCase):
    """open_order_line_rebind_plan: swap the farm WV tax for the nursery twin, keep the rest."""

    MAP = {101: 201, 102: 202}  # farm state/muni -> nursery state/muni

    def test_swaps_mapped_tax_and_preserves_others(self):
        lines = [
            {"id": 1, "order_id": [1, "S1"], "tax_ids": [101]},
            {"id": 2, "order_id": [2, "S2"], "tax_ids": [101, 55]},  # keep the non-WV tax 55
            {"id": 3, "order_id": [2, "S2"], "tax_ids": [102]},
        ]
        plan = {p["line_id"]: p for p in mod.open_order_line_rebind_plan(lines, self.MAP)}
        self.assertEqual(plan[1]["tax_ids"], [201])
        self.assertEqual(plan[2]["tax_ids"], [55, 201])
        self.assertEqual(plan[3]["tax_ids"], [202])

    def test_no_op_when_already_nursery_or_unmapped(self):
        lines = [
            {"id": 4, "order_id": [3, "S3"], "tax_ids": [201]},  # already nursery
            {"id": 5, "order_id": [3, "S3"], "tax_ids": [999]},  # non-WV, nothing maps
            {"id": 6, "order_id": [3, "S3"], "tax_ids": []},  # no tax
        ]
        self.assertEqual(mod.open_order_line_rebind_plan(lines, self.MAP), [])

    def test_dedupes_when_twin_already_present(self):
        # A line carrying both the farm tax and the nursery twin collapses to one.
        lines = [{"id": 7, "order_id": [1, "S1"], "tax_ids": [101, 201]}]
        plan = mod.open_order_line_rebind_plan(lines, self.MAP)
        self.assertEqual(plan[0]["tax_ids"], [201])


class TestRebindOpenOrderLines(unittest.TestCase):
    """rebind_open_order_lines: same-rate check up front; abort on the first order whose totals move."""

    NURSERY = 3
    TAX_ROWS = [
        {"id": 201, "name": mod.WV_STATE_NAME, "company_id": [3, "n"]},
        {"id": 202, "name": mod.WV_MUNI_NAME, "company_id": [3, "n"]},
        {"id": 101, "name": mod.WV_STATE_NAME, "company_id": [1, "f"]},
        {"id": 102, "name": mod.WV_MUNI_NAME, "company_id": [1, "f"]},
    ]
    LINES = [
        {"id": 1, "order_id": [1, "S1"], "state": "draft", "tax_ids": [101]},
        {"id": 5, "order_id": [1, "S1"], "state": "draft", "tax_ids": [999]},  # non-WV, untouched
        {"id": 2, "order_id": [2, "S2"], "state": "sale", "tax_ids": [101, 55]},
        {"id": 3, "order_id": [2, "S2"], "state": "sale", "tax_ids": [102]},
        {"id": 4, "order_id": [3, "S3"], "state": "sale", "tax_ids": [201]},  # already nursery
    ]
    ORDERS = {
        1: {"name": "S1", "state": "draft", "amount_untaxed": 100.0, "amount_tax": 6.0, "amount_total": 106.0},
        2: {"name": "S2", "state": "sale", "amount_untaxed": 200.0, "amount_tax": 12.0, "amount_total": 212.0},
    }

    def _apply(self, argv=None, drift=(), tax_rows=None, state_id=201):
        state = {oid: dict(o) for oid, o in self.ORDERS.items()}
        line_order = {ln["id"]: mod._m2o_id(ln["order_id"]) for ln in self.LINES}
        rows = self.TAX_ROWS if tax_rows is None else tax_rows
        seen = []

        def fake_call(models, uid, model, method, args, kwargs=None):
            seen.append((model, method, args, kwargs))
            if model == "account.tax" and method == "search_read":
                return [dict(r) for r in rows]
            if model == "account.tax" and method == "read":
                return [dict(r) for r in rows if r["id"] in args[0]]
            if model == "sale.order.line" and method == "search_read":
                return [dict(ln) for ln in self.LINES]
            if model == "sale.order" and method == "read":
                ids, fields = args[0], args[1]
                return [{"id": oid, **{f: state[oid].get(f) for f in fields}} for oid in ids]
            if model == "sale.order.line" and method == "write":
                lid, vals = args[0][0], args[1]
                ids = set(vals["tax_ids"][0][2])
                oid = line_order[lid]
                if oid in drift and ids & {201, 202}:  # forward write to nursery -> simulate drift
                    state[oid]["amount_tax"] += 1.0
                    state[oid]["amount_total"] += 1.0
                return True
            return None

        orig = mod.call
        mod.call = fake_call
        exc = None
        try:
            try:
                mod.rebind_open_order_lines(object(), 1, mod.parse_args(argv or []), self.NURSERY, state_id)
            except SystemExit as e:
                exc = e
        finally:
            mod.call = orig
        return seen, exc

    @staticmethod
    def _writes(seen):
        return [
            (a[0][0], set(a[1]["tax_ids"][0][2]))
            for m, meth, a, kw in seen
            if m == "sale.order.line" and meth == "write"
        ]

    def test_happy_path_rebinds_every_order_no_abort(self):
        seen, exc = self._apply()
        self.assertIsNone(exc)
        writes = self._writes(seen)
        self.assertIn((1, {201}), writes)
        self.assertIn((2, {55, 201}), writes)
        self.assertIn((3, {202}), writes)
        # never a write back to a farm tax
        self.assertFalse([w for w in writes if w[1] & {101, 102}])

    def test_writes_are_scoped_to_the_nursery(self):
        seen, _ = self._apply()
        write_kw = [kw for m, meth, a, kw in seen if m == "sale.order.line" and meth == "write"]
        self.assertTrue(write_kw)
        for kw in write_kw:
            # The nursery is the working company; the farm is there only so its tax can be read.
            self.assertEqual((kw or {}).get("context", {}).get("allowed_company_ids"), [self.NURSERY, 1])

    def test_skip_confirmed_leaves_confirmed_orders_untouched(self):
        seen, exc = self._apply(argv=["--skip-confirmed-order-rebind"])
        self.assertIsNone(exc)
        written_lines = {lid for lid, _ in self._writes(seen)}
        self.assertEqual(written_lines, {1})  # only the draft order's line

    def test_totals_drift_aborts_without_touching_later_orders(self):
        seen, exc = self._apply(drift={1})
        self.assertIsInstance(exc, SystemExit)
        self.assertEqual(self._writes(seen), [(1, {201})])  # order 2 never written, no write-back attempted

    def test_different_rate_is_refused_before_any_write(self):
        for field, value in (("amount", 7.0), ("amount_type", "fixed"), ("price_include", True)):
            rows = [dict(r, **({field: value} if r["id"] == 201 else {})) for r in self.TAX_ROWS]
            seen, exc = self._apply(tax_rows=rows)
            self.assertIsInstance(exc, SystemExit, field)
            self.assertEqual(self._writes(seen), [], field)

    def test_dry_run_writes_nothing(self):
        seen, exc = self._apply(argv=["--dry-run"])
        self.assertIsNone(exc)
        self.assertEqual(self._writes(seen), [])

    def test_no_nursery_twin_is_a_noop(self):
        # Only farm WV taxes exist (no nursery twin) -> empty map -> no order-line scan.
        farm_only = [r for r in self.TAX_ROWS if mod._m2o_id(r["company_id"]) == 1]
        seen, exc = self._apply(tax_rows=farm_only)
        self.assertIsNone(exc)
        self.assertNotIn("sale.order.line", [m for m, _, _, _ in seen])

    def test_no_state_id_skips(self):
        seen, exc = self._apply(state_id=None)
        self.assertIsNone(exc)
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
