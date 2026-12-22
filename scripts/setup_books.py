#!/usr/bin/env python3
"""One-shot, idempotent farm books bootstrap (Schedule F, phase 1) via XML-RPC.

Companies are looked up by name (never by id):
  * Goldberry Grove Farm   - owns the shared bank (grove_owns_shared_bank)
  * At The Grove Nursery   - gets its own journals
  (George George George Woodworking is never touched.)

Order of operations:
  1. authenticate, resolve the two companies, preflight: the nursery must have a chart of accounts
     (chart_template set) and must not be a branch (parent_id empty)
  2. --reset-test-entries: list posted moves; with --reset-ref-pattern, draft + delete matches
  3. farm grove_owns_shared_bank = True
  4. grove_schedule_f_setup() on farm, then nursery (accounts, tags, MIRR journal)
  5. journals per company (idempotent by code + company)
  6. grove_schedule_f_setup() again on both, so journals created in step 5 get the 4020/6320 defaults
  7. product-category income/expense defaults (ir.default) and per-category income account
  8. set the WV sales-tax payable (liability) account on each company's WV tax repartition
     lines (farm + nursery; without it collected tax posts to the sale's income account —
     a Schedule F Line 11 revenue account — instead of a liability, GOL-4262)
  9. nursery WV sales tax, default sale tax, product tax rebind, then rebind any OPEN
     nursery order line (draft + confirmed) off the farm's WV tax onto the nursery's own
     of the same name/rate — refused up front if the two taxes differ in rate, and the run
     stops at the first order whose totals move (GOL-4247 item 3;
     --skip-confirmed-order-rebind drops the confirmed orders). Then clear the farm's fiscal
     position from open nursery orders, or Odoo refuses to invoice them
 10. repoint nursery Stripe payment providers to the nursery STRP journal, then repoint
     any nursery payment-method-line outstanding account off the farm's chart (onto the
     company-3 twin, else cleared to the journal default), then verify the routing
 11. "Grove Agents" user (no password; mint the API key in the UI)
 12. grove_schedule_f.review_threshold is left alone
 13. print the verification table

Every write goes through write_or_plan(); --dry-run prints the plan and only reads.

Pass --company farm|nursery to bootstrap a single company (default: all). The farm can
bootstrap on its own before the nursery is detached from its parent: --company farm skips
the nursery preflight (chart + branch checks) and every nursery-only step.

Usage:
    ODOO_URL=... ODOO_DB=... ODOO_USER=... ODOO_PASSWORD=... \\
        python3 setup_books.py [--dry-run] [--company {farm,nursery,all}] \\
        [--reset-test-entries --reset-ref-pattern REGEX]
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import xmlrpc.client

ODOO_URL = os.getenv("ODOO_URL", "http://localhost:8069")
ODOO_DB = os.getenv("ODOO_DB", "Goldberry")
ODOO_USER = os.getenv("ODOO_USER", "josh@goldberrygrove.farm")
ODOO_PASSWORD = os.getenv("ODOO_PASSWORD")

COMPANY_NAMES = {"farm": "Goldberry Grove Farm", "nursery": "At The Grove Nursery"}

AGENT_LOGIN = "agents@goldberrygrove.farm"
AGENT_NAME = "Grove Agents"
AGENT_GROUP_MODULE, AGENT_GROUP_NAME = "grove_schedule_f", "group_grove_agent"

DEFAULT_INCOME_CODE = "4020"
DEFAULT_EXPENSE_CODE = "6320"
MERCH_INCOME_CODE = "4010"
PLANT_WORDS = ("seed", "plant", "tree")
MERCH_WORDS = ("merch", "shirt", "sticker", "pot")

# WV sales tax. These names MUST match grove_headless.hooks (WV_STATE_NAME /
# WV_MUNI_NAME) and the checkout lookup (grove_headless/hooks.py `_find`). A tax
# created here under any other name is an orphan the checkout never matches, so
# the first WV order fires a request-time Tax.create instead (GOL-4215, item 2 —
# GOL-4184 shipped the wrong "WV Sales Tax 6%" string).
WV_STATE_NAME = "WV State Sales Tax 6%"
WV_MUNI_NAME = "WV Municipal Tax 1%"
WV_STATE_AMOUNT = 6.0
WV_MUNI_AMOUNT = 1.0
# The tax group the nursery's WV taxes live under. A per-company group is created
# so the group's company matches the tax's (Odoo's tax_group_id default would
# otherwise find no company-3 group once the nursery is a standalone root).
WV_TAX_GROUP_NAME = "WV Sales Tax"
# WV records left on a product during the nursery rebind (mirrors
# grove_headless.hooks.WV_KEEP_NAMES): the state + municipal names.
WV_KEEP_NAMES = (WV_STATE_NAME, WV_MUNI_NAME)
# What must match between a farm tax and its nursery twin for a swap to leave order totals alone.
TAX_RATE_FIELDS = ("amount", "amount_type", "price_include")
# Sales-tax payable (liability) account for the WV tax repartition lines (GOL-4262).
# Without an account_id on the "tax"-type repartition line, Odoo posts collected tax
# to the sale's own account (account_tax.py:2365) — under the Schedule F chart that is
# a Line 11 income account, so WV sales tax would be booked as revenue, not a liability.
# Josh (board, GOL-4262 2026-12-16) confirmed 2200 for both the farm and the nursery;
# --nursery-wv-payable-code can override the nursery's code if Penny reassigns it.
WV_PAYABLE_CODE = "2200"
# res.company account pointers that a chart install fills, but that still resolve
# to the farm (company 1) until the nursery owns its own chart. Rebound to the
# company-3 account of the same code (GOL-4215, item 3 — the "B3 pointers").
# Exactly the four the issue names: bank suspense, cash-difference gain/loss, and
# internal transfer. (Field names verified against prod Odoo 19 res.company — the
# outstanding receipts/payments accounts live on the journal there, not here.)
COMPANY_ACCOUNT_POINTER_FIELDS = (
    "account_journal_suspense_account_id",
    "default_cash_difference_income_account_id",
    "default_cash_difference_expense_account_id",
    "transfer_account_id",
)

# GOL-4368: a payment-method line's outstanding account (Outstanding Receipts/Payments)
# is a reconcilable CURRENT ASSET. It is NOT a journal's default or suspense account.
# A bank journal's default account (e.g. the nursery SQR journal's "Square clearing")
# can inherit the exact code a farm outstanding account used to hold, so the target is
# resolved by account KIND + name, never by code. See repoint_payment_method_accounts
# and nursery_payment_routing_problems.
OUTSTANDING_ACCOUNT_TYPE = "asset_current"
OUTSTANDING_NAME_BY_DIRECTION = {
    "inbound": "Outstanding Receipt",  # payments received -> Outstanding Receipts
    "outbound": "Outstanding Payment",  # payments sent     -> Outstanding Payments
}

_JOURNAL_SPECS = {
    "farm": [
        {
            "code": "BNK1",
            "name": "Shared bank (2026)",
            "type": "bank",
            "grove_enterprise_required": True,
            "existing": True,
        },
        {
            "code": "BILL",
            "name": "Vendor Bills",
            "type": "purchase",
            "grove_enterprise_required": True,
            "existing": True,
            "keep_name": True,
        },
        {"code": "STRP", "name": "Stripe (farm)", "type": "bank"},
        # Venmo is farm-only (Josh ruled 2026-12-04, GOL-4041); it must not appear
        # under the nursery.
        {"code": "VENM", "name": "Venmo clearing", "type": "cash"},
        {
            "code": "OWNR",
            "name": "Owner paid",
            "type": "bank",
            "default_account_code": "2900",
            "grove_enterprise_required": True,
        },
    ],
    "nursery": [
        {"code": "INV", "name": "Customer Invoices", "type": "sale"},
        {"code": "BILL", "name": "Vendor Bills", "type": "purchase"},
        {"code": "MISC", "name": "Miscellaneous Operations", "type": "general"},
        {"code": "STRP", "name": "Stripe (nursery)", "type": "bank"},
        {"code": "SQR", "name": "Square clearing", "type": "bank"},
        {"code": "CSH", "name": "Cash", "type": "cash"},
    ],
}

MAX_RESET_MATCHES = 10
READ_ONLY_HINT = "(dry-run: no writes)"


# ---------------------------------------------------------------- pure logic
def journal_specs(company_key: str) -> list[dict]:
    """Journals this script owns for a company ("farm" or "nursery"). MIRR comes from setup."""
    return [dict(j) for j in _JOURNAL_SPECS[company_key]]


def category_income_account(category_name: str) -> str:
    """Income account code for a product category (case-insensitive substring rules)."""
    name = (category_name or "").lower()
    if any(w in name for w in PLANT_WORDS):
        return DEFAULT_INCOME_CODE
    if any(w in name for w in MERCH_WORDS):
        return MERCH_INCOME_CODE
    return DEFAULT_INCOME_CODE


def reset_pattern_too_broad(pattern: str | None) -> bool:
    """True when a --reset-ref-pattern matches (nearly) everything or nothing specific.

    Rejects empty, `.*`, `.+`, and any pattern that is only anchors and wildcards: after stripping `^` and `$`
    the rest must hold at least one character other than `.`, `*`, `+` and `?`.
    """
    pat = (pattern or "").strip()
    if pat in ("", ".*", ".+"):
        return True
    remainder = pat.replace("^", "").replace("$", "")
    return not any(ch not in ".*+?" for ch in remainder)


def _m2o_id(value):
    if isinstance(value, (list, tuple)):
        return value[0] if value else False
    return value


def provider_repoint_plan(providers: list[dict], nursery_journals: dict, nursery_company_id=None) -> list[dict]:
    """Point the nursery's Stripe provider(s) at the nursery STRP journal, whatever their state.

    nursery_journals maps journal code -> id; the nursery company id comes from the
    nursery_company_id argument or a "company_id" key in nursery_journals.

    State is intentionally NOT filtered (GOL-4247 item 2, board 2026-12-12). The books
    bootstrap runs during the promote window with provider 24 still off (``disabled``
    on prod, often ``test`` on QA) — it is re-enabled only after the chart is clean. A
    provider's journal, and therefore its payment-method line, only moves when the
    provider's ``journal_id`` is written, so gating on ``state == "enabled"`` left a
    disabled/test nursery provider — and its ``payment_account_id`` — stranded on the
    farm chart, which ``repoint_payment_method_accounts`` then found nothing to fix. The
    ``company_id`` filter below already keeps the farm's own Stripe provider out, so
    rebinding every state is safe: a nursery provider belongs on a nursery journal
    regardless of whether it is currently live.
    """
    target = nursery_journals.get("STRP")
    company_id = nursery_company_id if nursery_company_id is not None else nursery_journals.get("company_id")
    if not target:
        return []
    plan = []
    for p in providers:
        if p.get("code") != "stripe":
            continue
        if company_id is not None and _m2o_id(p.get("company_id")) != company_id:
            continue
        if _m2o_id(p.get("journal_id")) == target:
            continue
        plan.append({"provider_id": p["id"], "journal_id": target})
    return plan


def product_tax_rebind_plan(
    templates: list[dict], state_tax_id: int, keep_tax_ids, shared_state_tax_ids=()
) -> list[dict]:
    """Rebind sale templates onto the right WV state tax(es) (GOL-4215 item 3, GOL-4185).

    Mirrors grove_headless.hooks._retrofit_products. The desired sale-tax set
    depends on who owns the template:

    * **Company-owned** (``company_id`` set — the nursery's own products): the WV
      records it already carries that are still usable by the nursery
      (``keep_tax_ids`` = the nursery-owned WV state + municipal tax ids), plus the
      nursery state tax. The farm's tax is no longer usable on a nursery order
      once the nursery is a standalone root, so it is dropped.

    * **Company-less / shared** (``company_id`` falsy — the orchard catalog, gift
      cards, POS system products that ride BOTH a farm and a nursery order): carry
      EVERY Grove root's WV state tax (``shared_state_tax_ids`` = the farm's and the
      nursery's, GOL-4185 keep-both). Odoo filters a line's taxes to the order
      company (``account.tax._filter_taxes_by_company`` walks the hierarchy and
      returns the closest-company match), so a shared product carrying both is
      charged 6% farm-WV on a farm order and 6% nursery-WV on a nursery order —
      never 0%. Stripping the other root's WV tax (the old single-tax rebind) is
      exactly the detach under-collection regression, and under AUTO_UPGRADE it is
      order-dependent (whichever company's ``-u grove_headless`` ran last won).

    Non-WV demo taxes (e.g. the stock 15%) are dropped from both. A template whose
    set already equals the desired set is left alone, so a re-run is a no-op.
    ``templates`` rows carry ``id``, ``company_id`` and the raw ``taxes_id`` id list
    (sale taxes only — product.template.taxes_id excludes purchase taxes, which
    live on supplier_taxes_id).
    """
    keep = set(keep_tax_ids) | {state_tax_id}
    shared = set(shared_state_tax_ids) | {state_tax_id}
    plan = []
    for tmpl in templates:
        current = [t for t in (tmpl.get("taxes_id") or [])]
        if tmpl.get("company_id"):
            desired = [t for t in current if t in keep]
            if state_tax_id not in desired:
                desired.append(state_tax_id)
        else:
            # Shared product: keep both roots' WV state taxes, never strip one off.
            desired = [t for t in current if t in keep or t in shared]
            for tax_id in shared:
                if tax_id not in desired:
                    desired.append(tax_id)
        if set(desired) != set(current):
            plan.append({"template_id": tmpl["id"], "taxes_id": sorted(desired)})
    return plan


def open_order_line_rebind_plan(lines: list[dict], tax_map: dict) -> list[dict]:
    """Swap a foreign (farm) WV tax for the nursery's own on each open order line.

    GOL-4247 item 3 (board ruling 2026-12-12). ``lines`` are sale.order.line rows
    carrying ``id``, ``order_id`` and the raw ``tax_ids`` id list; ``tax_map`` maps a
    foreign WV sale-tax id (the farm's WV state / municipal tax) to the nursery's own
    tax of the SAME name and rate. For every line that carries a mapped tax, that tax
    id is replaced in place with the nursery twin; every other tax on the line (non-WV
    taxes, a nursery tax already present) is preserved. A line whose set is unchanged
    after the swap is dropped, so a re-run is a no-op.

    This is a like-for-like rate swap (farm WV 6% -> nursery WV 6%, farm muni 1% ->
    nursery muni 1%), so no order total should move; the apply step proves that per
    order and refuses to commit any order whose totals shift (``rebind_open_order_lines``).
    """
    plan = []
    for ln in lines:
        current = [t for t in (ln.get("tax_ids") or [])]
        new = []
        changed = False
        for t in current:
            repl = tax_map.get(t, t)
            if repl != t:
                changed = True
            if repl not in new:
                new.append(repl)
        if changed and set(new) != set(current):
            plan.append(
                {
                    "line_id": ln["id"],
                    "order_id": _m2o_id(ln.get("order_id")),
                    "tax_ids": sorted(new),
                }
            )
    return plan


def wv_repartition_updates(lines: list[dict], payable_id: int) -> list[int]:
    """Repartition-line ids whose account must be set to the sales-tax payable account.

    Only "tax"-type lines carry the collected tax; "base" lines are left alone.
    A line already pointed at payable_id is skipped, so a re-run is a no-op. Each
    line dict carries ``id``, ``repartition_type`` and ``account_id`` (m2o pair,
    id, or False).
    """
    out = []
    for line in lines:
        if line.get("repartition_type") != "tax":
            continue
        if _m2o_id(line.get("account_id")) == payable_id:
            continue
        out.append(line["id"])
    return out


# ------------------------------------------------------------------ plumbing
def fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def authenticate() -> tuple[xmlrpc.client.ServerProxy, int]:
    if not ODOO_PASSWORD:
        fail("ODOO_PASSWORD env var is required")
    common = xmlrpc.client.ServerProxy(f"{ODOO_URL}/xmlrpc/2/common")
    uid = common.authenticate(ODOO_DB, ODOO_USER, ODOO_PASSWORD, {})
    if not uid:
        fail(f"Authentication failed for user {ODOO_USER} on db {ODOO_DB}")
    models = xmlrpc.client.ServerProxy(f"{ODOO_URL}/xmlrpc/2/object")
    print(f"Authenticated as uid={uid} on db={ODOO_DB}")
    return models, uid


def call(models, uid, model, method, args, kwargs=None):
    return models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, model, method, args, kwargs or {})


def find_one(models, uid, model, domain, context=None):
    kwargs = {"limit": 1}
    if context:
        kwargs["context"] = context
    ids = call(models, uid, model, "search", [domain], kwargs)
    return ids[0] if ids else None


def write_or_plan(models, uid, dry_run, model, method, args, kwargs=None, label=""):
    """The ONLY path for writes. In dry-run it prints the plan and returns None."""
    if dry_run:
        print(f"  PLAN {label or f'{model}.{method}'}")
        return None
    return call(models, uid, model, method, args, kwargs)


def ctx(company_id: int, **extra) -> dict:
    return {"allowed_company_ids": [company_id], **extra}


def account_by_code(models, uid, company_id, code):
    return find_one(
        models,
        uid,
        "account.account",
        [("code", "=", code), ("company_ids", "in", [company_id])],
        context=ctx(company_id),
    )


# --------------------------------------------------------------------- steps
def resolve_companies(models, uid, company_filter=None) -> dict:
    out = {}
    keys = [company_filter] if company_filter and company_filter != "all" else list(COMPANY_NAMES.keys())
    for key in keys:
        name = COMPANY_NAMES[key]
        cid = find_one(models, uid, "res.company", [("name", "=", name)])
        if not cid:
            fail(f"Company not found: {name}")
        out[key] = cid
        print(f"Company {key}: {name} (id={cid})")
    return out


def preflight_companies(models, uid, companies):
    """Fail before any write unless the nursery has a chart of accounts and is not a branch company."""
    print("\n== Preflight ==")
    rows = call(models, uid, "res.company", "read", [list(companies.values()), ["name", "chart_template", "parent_id"]])
    by_id = {row.get("id"): row for row in rows or []}
    for key, cid in companies.items():
        row = by_id.get(cid, {})
        print(f"  {key}: chart_template={row.get('chart_template')!r} parent_id={row.get('parent_id')!r}")
    if "nursery" not in companies:
        print("  SKIP nursery preflight (--company farm)")
        return
    nursery = by_id.get(companies["nursery"], {})
    if not nursery.get("chart_template"):
        fail(
            f"{COMPANY_NAMES['nursery']} has no chart of accounts (chart_template is empty); "
            "install one in Accounting settings first"
        )
    if nursery.get("parent_id"):
        fail(
            f"{COMPANY_NAMES['nursery']} is a branch of {nursery['parent_id']!r} (parent_id is set); "
            "it must be its own company"
        )


def reset_test_entries(models, uid, args, companies):
    print("\n== Posted moves in farm and nursery ==")
    moves = call(
        models,
        uid,
        "account.move",
        "search_read",
        [[("state", "=", "posted"), ("company_id", "in", list(companies.values()))]],
        {"fields": ["name", "ref", "company_id"], "context": {"allowed_company_ids": list(companies.values())}},
    )
    pattern = re.compile(args.reset_ref_pattern, re.I) if args.reset_ref_pattern else None

    def is_match(m):
        return bool(pattern and (pattern.search(m.get("name") or "") or pattern.search(m.get("ref") or "")))

    for m in moves:
        print(f"  posted move id={m['id']} name={m.get('name')!r} ref={m.get('ref')!r} company={m['company_id']}")
    if not args.reset_test_entries:
        return
    pat = (args.reset_ref_pattern or "").strip()
    count = sum(1 for m in moves if is_match(m))
    print(f"  {count} posted move(s) match --reset-ref-pattern {pat!r}")
    if reset_pattern_too_broad(pat) or count > MAX_RESET_MATCHES:
        fail(f"--reset-ref-pattern {pat!r} is too broad (matches {count}; max {MAX_RESET_MATCHES}); aborting")
    for m in moves:
        if not is_match(m):
            continue
        c = ctx(_m2o_id(m["company_id"]))
        print(f"  RESET move id={m['id']}: button_draft then unlink")
        try:
            write_or_plan(
                models,
                uid,
                args.dry_run,
                "account.move",
                "button_draft",
                [[m["id"]]],
                {"context": c},
                f"button_draft move {m['id']}",
            )
            write_or_plan(
                models,
                uid,
                args.dry_run,
                "account.move",
                "unlink",
                [[m["id"]]],
                {"context": {**c, "force_delete": True}},
                f"unlink move {m['id']}",
            )
        except xmlrpc.client.Fault as exc:
            print(f"  FAILED reset of move id={m['id']}: {exc.faultString[:200]!r}", file=sys.stderr)


def ensure_shared_bank_flag(models, uid, args, farm_id):
    rows = call(models, uid, "res.company", "read", [[farm_id], ["grove_owns_shared_bank"]])
    if rows and rows[0].get("grove_owns_shared_bank"):
        print("  SKIP grove_owns_shared_bank already True on farm")
        return
    print("  UPDATE farm grove_owns_shared_bank = True")
    write_or_plan(
        models,
        uid,
        args.dry_run,
        "res.company",
        "write",
        [[farm_id], {"grove_owns_shared_bank": True}],
        label="farm shared bank flag",
    )


def run_schedule_f_setup(models, uid, args, companies, when=""):
    for key in companies.keys():
        cid = companies[key]
        print(f"  grove_schedule_f_setup on {key} (id={cid}){when}")
        result = write_or_plan(
            models,
            uid,
            args.dry_run,
            "res.company",
            "grove_schedule_f_setup",
            [[cid]],
            {"context": ctx(cid)},
            f"grove_schedule_f_setup({key})",
        )
        if result is not None:
            print(f"    result: {result}")


def ensure_journals(models, uid, args, key, company_id):
    out = {}
    for spec in journal_specs(key):
        code = spec["code"]
        domain = [("code", "=", code), ("company_id", "=", company_id)]
        ids = call(models, uid, "account.journal", "search", [domain], {"limit": 1, "context": {"active_test": False}})
        flags = {k: v for k, v in spec.items() if k.startswith("grove_")}
        if ids:
            jid = ids[0]
            cur = call(models, uid, "account.journal", "read", [[jid], ["name", *flags]])
            cur = cur[0] if cur else {}
            vals = {}
            if spec.get("existing") and not spec.get("keep_name"):
                if cur.get("name") != spec["name"]:
                    vals["name"] = spec["name"]
            vals.update({k: v for k, v in flags.items() if cur.get(k) != v})
            if vals:
                print(f"  UPDATE journal {code} (id={jid}) {vals}")
                write_or_plan(
                    models, uid, args.dry_run, "account.journal", "write", [[jid], vals], label=f"journal {code} update"
                )
            else:
                print(f"  SKIP journal {code} - exists (id={jid})")
            out[code] = jid
            continue
        if spec.get("existing"):
            if not args.dry_run:
                fail(f"Expected existing journal {code} not found for company {company_id}; not creating a duplicate")
            print(f"  WARN expected existing journal {code} not found for company {company_id} (real run would abort)")
            continue
        vals = {"name": spec["name"], "code": code, "type": spec["type"], "company_id": company_id, **flags}
        acct_code = spec.get("default_account_code")
        if acct_code:
            acct = account_by_code(models, uid, company_id, acct_code)
            if acct:
                vals["default_account_id"] = acct
            elif args.dry_run:
                print(f"  NOTE account {acct_code} not present yet (created by setup); would be linked on a real run")
            else:
                fail(f"Account {acct_code} missing for company {company_id} after grove_schedule_f_setup")
        print(f"  CREATE journal {code} {vals}")
        new_id = write_or_plan(
            models,
            uid,
            args.dry_run,
            "account.journal",
            "create",
            [vals],
            {"context": ctx(company_id)},
            f"journal {code} create",
        )
        if new_id:
            out[code] = new_id
    return out


def set_category_defaults(models, uid, args, key, company_id):
    income = account_by_code(models, uid, company_id, DEFAULT_INCOME_CODE)
    expense = account_by_code(models, uid, company_id, DEFAULT_EXPENSE_CODE)
    for field, acct, code in (
        ("property_account_income_categ_id", income, DEFAULT_INCOME_CODE),
        ("property_account_expense_categ_id", expense, DEFAULT_EXPENSE_CODE),
    ):
        if not acct:
            print(f"  NOTE account {code} missing for {key}; skip ir.default {field}")
            continue
        existing = call(
            models,
            uid,
            "ir.default",
            "search_read",
            [
                [
                    ("field_id.model", "=", "product.category"),
                    ("field_id.name", "=", field),
                    ("company_id", "=", company_id),
                ]
            ],
            {"fields": ["json_value"], "limit": 1},
        )
        if existing and existing[0].get("json_value") == str(acct):
            print(f"  SKIP ir.default {field} -> {code} ({key})")
            continue
        print(f"  SET ir.default {field} -> {code} ({key})")
        write_or_plan(
            models,
            uid,
            args.dry_run,
            "ir.default",
            "set",
            ["product.category", field, acct],
            {"company_id": company_id},
            f"ir.default {field} {key}",
        )
    cats = call(models, uid, "product.category", "search_read", [[]], {"fields": ["complete_name"]})
    for cat in cats:
        code = category_income_account(cat.get("complete_name") or "")
        acct = account_by_code(models, uid, company_id, code)
        if not acct:
            print(f"  NOTE account {code} missing for {key}; skip category {cat['id']}")
            continue
        cur = call(
            models,
            uid,
            "product.category",
            "read",
            [[cat["id"]], ["property_account_income_categ_id"]],
            {"context": ctx(company_id)},
        )
        if cur and _m2o_id(cur[0].get("property_account_income_categ_id")) == acct:
            print(f"  SKIP category {cat['complete_name']!r} income {code} ({key})")
            continue
        print(f"  UPDATE category {cat['complete_name']!r} income -> {code} ({key})")
        write_or_plan(
            models,
            uid,
            args.dry_run,
            "product.category",
            "write",
            [[cat["id"]], {"property_account_income_categ_id": acct}],
            {"context": ctx(company_id)},
            f"category {cat['id']} income {code}",
        )


def repoint_providers(models, uid, args, nursery_id, nursery_journals):
    providers = call(
        models,
        uid,
        "payment.provider",
        "search_read",
        [[("code", "=", "stripe")]],
        {"fields": ["name", "code", "state", "company_id", "journal_id"], "context": {"active_test": False}},
    )
    if "STRP" not in nursery_journals and args.dry_run:
        print("  NOTE nursery STRP journal does not exist yet; provider repoint follows its creation")
        return
    for upd in provider_repoint_plan(providers, nursery_journals, nursery_company_id=nursery_id):
        print(f"  REPOINT provider {upd['provider_id']} -> journal {upd['journal_id']}")
        write_or_plan(
            models,
            uid,
            args.dry_run,
            "payment.provider",
            "write",
            [[upd["provider_id"]], {"journal_id": upd["journal_id"]}],
            label=f"provider {upd['provider_id']} journal",
        )


def is_outstanding_account(acct: dict, journal_default_ids) -> bool:
    """True when ``acct`` can serve as a payment-method line's outstanding account.

    An Outstanding Receipts/Payments account is a reconcilable current asset whose name
    carries "Outstanding". A journal's own default or suspense account (e.g. the SQR bank
    journal's "Square clearing") is not one, and must be rejected even when it shares a
    code — that is the GOL-4368 defect, where a code-only lookup picked "Square clearing"
    because Odoo had just handed it code 101403.

    The name check keeps this predicate in lockstep with ``resolve_outstanding_account``
    (which matches by name): without it the SKIP branch and the routing self-check would
    bless a line sitting on *any* other reconcilable current asset (a prepaid, a deposit)
    that ``resolve`` would never have chosen as the target. ``name`` is a plain stored
    field, so it reads reliably under ``_farm_first_ctx`` even for a company-3-only
    account, unlike ``code`` (which is computed at the root company and can read empty).
    """
    return (
        acct.get("account_type") == OUTSTANDING_ACCOUNT_TYPE
        and bool(acct.get("reconcile"))
        and "outstanding" in (acct.get("name") or "").lower()
        and acct.get("id") not in (journal_default_ids or set())
    )


def journal_default_account_ids(models, uid, company_id) -> set:
    """Account ids that back a journal on ``company_id`` as its default or suspense account.

    These are never valid outstanding targets for a payment-method line (GOL-4368): a bank
    journal's ``default_account_id`` ("Square clearing") or ``suspense_account_id`` can
    collide by code with a farm outstanding account.
    """
    journals = call(
        models,
        uid,
        "account.journal",
        "search_read",
        [[("company_id", "=", company_id)]],
        {"fields": ["default_account_id", "suspense_account_id"], "context": ctx(company_id)},
    )
    ids = set()
    for j in journals or []:
        for field in ("default_account_id", "suspense_account_id"):
            aid = _m2o_id(j.get(field))
            if aid:
                ids.add(aid)
    return ids


def payment_line_direction(models, uid, line) -> str:
    """ "inbound" (receipts) or "outbound" (payments) for a payment-method line.

    Reads the line's payment method's ``payment_type``; defaults to inbound (receipts),
    which is what the nursery Stripe line is.
    """
    mid = _m2o_id(line.get("payment_method_id"))
    if not mid:
        return "inbound"
    rows = call(models, uid, "account.payment.method", "read", [[mid], ["payment_type"]])
    payment_type = (rows[0].get("payment_type") if rows else None) or "inbound"
    return "outbound" if payment_type == "outbound" else "inbound"


def resolve_outstanding_account(models, uid, company_id, direction, journal_default_ids, dry_run):
    """The company's unique Outstanding Receipts/Payments account, matched by kind + name.

    GOL-4368: resolve the target by ``account_type`` (current asset) + ``reconcile`` + name,
    excluding any journal default/suspense account. NEVER falls back to a code another
    journal may have taken. Returns the account id, or None after a loud failure
    (``fail`` on a real run, a NOTE in dry-run) when the match is not unique.
    """
    name_frag = OUTSTANDING_NAME_BY_DIRECTION[direction]
    accts = call(
        models,
        uid,
        "account.account",
        "search_read",
        [
            [
                ("company_ids", "in", [company_id]),
                ("account_type", "=", OUTSTANDING_ACCOUNT_TYPE),
                ("reconcile", "=", True),
                ("name", "ilike", name_frag),
            ]
        ],
        {"fields": ["id", "name", "code"], "context": ctx(company_id)},
    )
    candidates = [a for a in (accts or []) if a["id"] not in (journal_default_ids or set())]
    if len(candidates) == 1:
        return candidates[0]["id"]
    detail = (
        f"no company-{company_id} {name_frag!r} account (current asset, reconcile) found"
        if not candidates
        else (
            f"{len(candidates)} company-{company_id} {name_frag!r} accounts match "
            f"(ids {[a['id'] for a in candidates]}); cannot resolve a unique outstanding target"
        )
    )
    if dry_run:
        print(f"  NOTE dry-run: {detail}; a real run would fail here (GOL-4368)")
        return None
    fail(f"{detail}; refusing to repoint payment-method lines by code (GOL-4368)")
    return None


def repoint_payment_method_accounts(models, uid, args, company_id, nursery_journals):
    """Repoint nursery payment-method-line outstanding accounts off the farm's chart.

    GOL-4185 / GOL-4247 item 1: ``account.payment.method.line.payment_account_id`` —
    the "Outstanding Receipts/Payments" account a payment debits/credits — is touched
    by neither ``repoint_providers`` (journal only) nor
    ``grove_provision_detached_technical_accounts`` (company/partner defaults only). A
    nursery Stripe line created while the nursery was still a farm branch keeps its
    ``payment_account_id`` on a farm (company-1) account, so a company-3 payment through
    that line Dr's a company-1 account -> ``_check_company`` -> the payment fails to post.

    GOL-4368: the target is resolved by account KIND (a reconcilable current-asset
    Outstanding Receipts/Payments account, matched by name+type, direction-aware), NEVER
    by code. A code-only lookup once matched the farm outstanding account's old code to
    the nursery SQR journal's "Square clearing" default account (code 101403), pointing a
    Stripe line at a bank clearing account that silently passed the company-only checks.
    A line already on a VALID company-3 outstanding account is left alone, which keeps a
    re-run on today's prod (line 9 on the hand-made account 107) a no-op. The current
    account is read under a FARM-FIRST context for the same reason as
    ``ensure_company_account_pointers`` (GOL-4219): otherwise Odoo 19's account.account
    rule AccessErrors a farm account the nursery can no longer reach.
    """
    journal_ids = [jid for jid in nursery_journals.values() if isinstance(jid, int)]
    if not journal_ids:
        print("  NOTE no nursery journals resolved yet; payment-method repoint follows their creation")
        return
    lines = call(
        models,
        uid,
        "account.payment.method.line",
        "search_read",
        [[("journal_id", "in", journal_ids)]],
        {"fields": ["name", "payment_account_id", "payment_method_id"], "context": ctx(company_id, active_test=False)},
    )
    acct_ids = [_m2o_id(line.get("payment_account_id")) for line in lines if line.get("payment_account_id")]
    if not acct_ids:
        print("  NOTE no payment-method-line outstanding accounts set on the nursery journals; nothing to repoint")
        return
    default_ids = journal_default_account_ids(models, uid, company_id)
    accts = call(
        models,
        uid,
        "account.account",
        "read",
        [acct_ids, ["name", "code", "company_ids", "account_type", "reconcile"]],
        {"context": _farm_first_ctx(models, uid, company_id)},
    )
    by_id = {a["id"]: a for a in accts or []}
    for line in lines:
        aid = _m2o_id(line.get("payment_account_id"))
        if not aid:
            continue
        acct = by_id.get(aid, {})
        name = line.get("name")
        on_company = company_id in (acct.get("company_ids") or [])
        if on_company and is_outstanding_account(acct, default_ids):
            print(
                f"  SKIP payment line {line['id']} ({name!r}) - already a "
                f"company-{company_id} outstanding account (id={aid})"
            )
            continue
        direction = payment_line_direction(models, uid, line)
        target = resolve_outstanding_account(models, uid, company_id, direction, default_ids, args.dry_run)
        if not target:
            # resolve_outstanding_account already failed (real run) or noted (dry-run).
            continue
        why = (
            f"on a non-company-{company_id} account"
            if not on_company
            else (
                f"on a company-{company_id} account that is not an outstanding account "
                f"(type={acct.get('account_type')!r}, reconcile={acct.get('reconcile')})"
            )
        )
        print(
            f"  REPOINT payment line {line['id']} ({name!r}) {why} -> "
            f"company-{company_id} {direction} outstanding account {target}"
        )
        write_or_plan(
            models,
            uid,
            args.dry_run,
            "account.payment.method.line",
            "write",
            [[line["id"]], {"payment_account_id": target}],
            # Scope the write to the nursery: both the line (on a company-3 journal) and
            # the value (a company-3 account) are company-3, but the operator's default
            # session (ODOO_USER defaults to josh@, whose env.company is the farm) runs
            # under allowed_company_ids=[farm]. Writing a company-3 payment-method line
            # under a farm-only session trips the account multi-company rule ->
            # AccessError, the same class gom#470 fixed on the keep-both rebind. The read
            # above is already farm-first; the write only needs the nursery.
            {"context": ctx(company_id)},
            label=f"payment line {line['id']} payment_account_id",
        )


def nursery_payment_routing_problems(models, uid, company_id, nursery_journals) -> list[str]:
    """Return a human-readable list of nursery Stripe routing problems (empty == clean).

    GOL-4247 item 2: after the provider + payment-method repoint, assert the end state
    actually holds, so a silent no-op (a missing STRP journal, a provider the repoint
    skipped, a payment_account_id still on the farm chart) is caught here instead of at
    the first company-3 payment, which fails ``_check_company`` at post time in prod. A
    nursery Stripe provider must sit on a nursery journal, and every payment-method line
    on a nursery journal must debit a company-3 outstanding account (or none at all, in
    which case Odoo falls back to the journal/company default, which is company-3).

    GOL-4368: a company check alone is not enough. A Stripe line once passed this check
    while debiting the nursery SQR journal's "Square clearing" account, because that
    account is on company 3. Every payment-method line's outstanding account must also be
    of the right KIND: a reconcilable current-asset outstanding account, and NOT a
    journal's default/suspense account.
    """
    nursery_journal_ids = {jid for jid in nursery_journals.values() if isinstance(jid, int)}
    if not nursery_journal_ids:
        return [f"no nursery journals resolved for company {company_id}; cannot verify payment routing"]
    problems = []
    providers = call(
        models,
        uid,
        "payment.provider",
        "search_read",
        [[("code", "=", "stripe"), ("company_id", "=", company_id)]],
        {"fields": ["name", "state", "journal_id"], "context": {"active_test": False}},
    )
    for p in providers:
        jid = _m2o_id(p.get("journal_id"))
        if jid not in nursery_journal_ids:
            problems.append(
                f"nursery Stripe provider {p['id']} ({p.get('name')!r}, state={p.get('state')}) is on "
                f"journal {jid or 'none'}, not a nursery journal {sorted(nursery_journal_ids)}"
            )
    lines = call(
        models,
        uid,
        "account.payment.method.line",
        "search_read",
        [[("journal_id", "in", list(nursery_journal_ids))]],
        {"fields": ["name", "payment_account_id"], "context": ctx(company_id, active_test=False)},
    )
    acct_ids = [_m2o_id(line.get("payment_account_id")) for line in lines if line.get("payment_account_id")]
    by_id = {}
    default_ids = journal_default_account_ids(models, uid, company_id)
    if acct_ids:
        accts = call(
            models,
            uid,
            "account.account",
            "read",
            [acct_ids, ["name", "code", "company_ids", "account_type", "reconcile"]],
            {"context": _farm_first_ctx(models, uid, company_id)},
        )
        by_id = {a["id"]: a for a in accts or []}
    for line in lines:
        aid = _m2o_id(line.get("payment_account_id"))
        if not aid:
            continue
        acct = by_id.get(aid, {})
        if company_id not in (acct.get("company_ids") or []):
            problems.append(
                f"payment-method line {line['id']} ({line.get('name')!r}) outstanding account "
                f"id={aid} (code {acct.get('code')!r}) is not a company-{company_id} account"
            )
        elif not is_outstanding_account(acct, default_ids):
            problems.append(
                f"payment-method line {line['id']} ({line.get('name')!r}) outstanding account "
                f"id={aid} (code {acct.get('code')!r}) is not an outstanding-receipts-type account "
                f"(account_type={acct.get('account_type')!r}, reconcile={acct.get('reconcile')}, "
                f"journal default/suspense={aid in default_ids})"
            )
    return problems


def verify_nursery_payment_routing(models, uid, args, company_id, nursery_journals):
    """Fail the run loudly if the nursery Stripe routing is not clean (GOL-4247 item 2)."""
    if args.dry_run:
        print("  NOTE dry-run: skipping post-repoint payment routing verification (no writes happened)")
        return
    problems = nursery_payment_routing_problems(models, uid, company_id, nursery_journals)
    if problems:
        print("  FAIL nursery payment routing is not clean after repoint:")
        for problem in problems:
            print(f"    - {problem}")
        fail(
            "nursery Stripe provider or payment-method line still on a non-nursery journal/account "
            "(GOL-4247 item 2). If provider 24 was off during the run, enable it with the checkout hold "
            "ON and re-run `setup_books.py --company nursery`, then lift the hold."
        )
    print(f"  OK nursery Stripe provider(s) and payment-method line(s) route to company-{company_id}")


def ensure_tax_group(models, uid, args, company_id):
    """Find-or-create the nursery's own WV tax group, return its id (or None in dry-run).

    account.tax.group is company-scoped in Odoo 19 and account.tax requires one. A
    newly-detached nursery root has no company-3 group, so Odoo's tax_group_id
    default (first group of the company) would find nothing; create one explicitly
    under the checkout-friendly name so the tax's group company matches the tax.
    """
    existing = find_one(
        models,
        uid,
        "account.tax.group",
        [("name", "=", WV_TAX_GROUP_NAME), ("company_id", "=", company_id)],
        context=ctx(company_id, active_test=False),
    )
    if existing:
        print(f"  SKIP tax group {WV_TAX_GROUP_NAME!r} - exists (id={existing})")
        return existing
    print(f"  CREATE tax group {WV_TAX_GROUP_NAME!r} for company {company_id}")
    return write_or_plan(
        models,
        uid,
        args.dry_run,
        "account.tax.group",
        "create",
        [{"name": WV_TAX_GROUP_NAME, "company_id": company_id}],
        {"context": ctx(company_id)},
        f"tax group {WV_TAX_GROUP_NAME}",
    )


def _ensure_sale_tax(models, uid, args, company_id, name, amount, group_id):
    """Find-or-create one WV sale tax (name/amount) owned by a company, return its id.

    Idempotent by (name, type_tax_use=sale, company). The tax is created with the
    company-3 tax group; invoice/refund repartition is left to Odoo's default,
    which resolves against the company's own chart (never the farm's — company 1 is
    no longer an ancestor once the nursery is a standalone root), so the tax
    accounts are company-3 accounts. amount_type/type_tax_use/name match
    grove_headless.hooks `_find` so the checkout reuses this record.
    """
    existing = find_one(
        models,
        uid,
        "account.tax",
        [
            ("name", "=", name),
            ("type_tax_use", "=", "sale"),
            ("amount_type", "=", "percent"),
            ("company_id", "=", company_id),
        ],
        context=ctx(company_id, active_test=False),
    )
    if existing:
        print(f"  SKIP tax {name!r} - exists (id={existing})")
        return existing
    vals = {
        "name": name,
        "type_tax_use": "sale",
        "amount_type": "percent",
        "amount": amount,
        "company_id": company_id,
    }
    if group_id:
        vals["tax_group_id"] = group_id
    print(f"  CREATE tax {name!r} ({amount}% sale) for company {company_id}")
    return write_or_plan(
        models,
        uid,
        args.dry_run,
        "account.tax",
        "create",
        [vals],
        {"context": ctx(company_id)},
        f"tax {name}",
    )


def ensure_wv_tax(models, uid, args, company_id):
    """Ensure the nursery owns its WV state (6%) and municipal (1%) sale taxes.

    The farm's WV taxes live on company 1; once the nursery is detached into its own
    root it needs its own, under the names grove_headless.hooks (and the checkout)
    look up — so a WV order matches an existing tax and never fires a request-time
    Tax.create. The state tax is bound as the default; the municipal is kept for the
    books but never bound (mirrors the hooks policy). Returns the state tax id (or
    None in dry-run / when it could not be resolved).
    """
    group_id = ensure_tax_group(models, uid, args, company_id)
    state_id = _ensure_sale_tax(models, uid, args, company_id, WV_STATE_NAME, WV_STATE_AMOUNT, group_id)
    # Municipal 1% is kept for the books (the farm carries it) but never bound.
    _ensure_sale_tax(models, uid, args, company_id, WV_MUNI_NAME, WV_MUNI_AMOUNT, group_id)
    return state_id


def _nursery_wv_tax_ids(models, uid, company_id):
    """The nursery-owned WV sale tax ids (state + municipal) — the rebind keep set."""
    return call(
        models,
        uid,
        "account.tax",
        "search",
        [[("name", "in", list(WV_KEEP_NAMES)), ("type_tax_use", "=", "sale"), ("company_id", "=", company_id)]],
        {"context": {"active_test": False}},
    )


def _grove_wv_state_tax_ids(models, uid):
    """Every Grove root's WV state 6% sale tax id (the farm's AND the nursery's).

    The keep-both set for company-less / shared products (GOL-4185). The farm's
    tax lives on company 1 and the detached nursery's on company 3, so this is
    searched company-wide (the script authenticates as an all-companies admin).
    """
    return call(
        models,
        uid,
        "account.tax",
        "search",
        [[("name", "=", WV_STATE_NAME), ("type_tax_use", "=", "sale"), ("amount_type", "=", "percent")]],
        {"context": {"active_test": False}},
    )


def rebind_nursery_product_taxes(models, uid, args, company_id, state_id):
    """Rebind nursery + company-less sale templates onto the right WV state tax(es).

    GOL-4215 item 3 + GOL-4185 keep-both. Once the nursery is a standalone root the
    farm's WV tax (and any other foreign/demo sale tax) is no longer usable on a
    nursery order, so every **nursery-owned** sale template is converged onto the
    nursery's own WV records — mirroring grove_headless.hooks._retrofit_products so
    the run-now path and the `-u grove_headless` upgrade agree.

    **Company-less** templates stay company-less (shared) — the orchard catalog,
    gift cards and POS system products that ride BOTH a farm and a nursery order.
    They carry EVERY Grove root's WV state tax (the farm's AND the nursery's), not
    just the nursery's: Odoo filters a line's taxes to the order company, so a
    shared product with both is charged 6% farm-WV on a farm order and 6%
    nursery-WV on a nursery order. Stripping the farm's tax (the old single-tax
    rebind) left a farm sale of a shared product at 0% and was order-dependent
    under AUTO_UPGRADE. See the issue for the full ruling.
    """
    if not state_id:
        print("  NOTE nursery WV state tax not resolved (dry-run); skipping product rebind")
        return
    keep_ids = _nursery_wv_tax_ids(models, uid, company_id)
    shared_ids = _grove_wv_state_tax_ids(models, uid)
    templates = call(
        models,
        uid,
        "product.template",
        "search_read",
        [[("sale_ok", "=", True), ("company_id", "in", [company_id, False])]],
        {"fields": ["id", "company_id", "taxes_id"], "context": ctx(company_id, active_test=False)},
    )
    plan = product_tax_rebind_plan(templates, state_id, keep_ids, shared_state_tax_ids=shared_ids)
    if not plan:
        print(f"  SKIP product rebind - {len(templates)} sale template(s) already on the right WV tax(es)")
        return
    print(
        f"  REBIND {len(plan)} of {len(templates)} sale template(s) "
        f"(nursery-owned -> nursery WV {state_id}; shared -> WV states {sorted(set(shared_ids) | {state_id})})"
    )
    # The keep-both write puts another Grove root's WV tax (the farm's) onto a shared
    # product, so the write session must be allowed to READ every company that owns a
    # tax in the written set. Under the nursery-only context the account.tax record
    # rule blocks the farm tax and the write raises AccessError (GOL-4239). Widen
    # allowed_company_ids to the companies that own the taxes we are about to write.
    tax_rows = call(
        models,
        uid,
        "account.tax",
        "read",
        [sorted(set(keep_ids) | set(shared_ids)), ["company_id"]],
        {"context": {"active_test": False}},
    )
    allowed = sorted({company_id} | {r["company_id"][0] for r in tax_rows if r.get("company_id")})
    for upd in plan:
        write_or_plan(
            models,
            uid,
            args.dry_run,
            "product.template",
            "write",
            [[upd["template_id"]], {"taxes_id": [(6, 0, upd["taxes_id"])]}],
            {"context": ctx(company_id, allowed_company_ids=allowed)},
            f"rebind template {upd['template_id']}",
        )


def _wv_order_rebind_tax_map(models, uid, company_id) -> dict:
    """Map each foreign (farm) WV sale tax id -> the nursery's own tax of the same name.

    Both roots carry a "WV State Sales Tax 6%" and a "WV Municipal Tax 1%". Once the
    nursery is detached, an order line still pointing at the farm's record must move to
    the nursery's twin of the SAME name/rate. Returns {farm_tax_id: nursery_tax_id}
    (empty when the nursery has no WV tax yet, e.g. a dry-run before ensure_wv_tax ran).
    """
    rows = call(
        models,
        uid,
        "account.tax",
        "search_read",
        [[("name", "in", list(WV_KEEP_NAMES)), ("type_tax_use", "=", "sale")]],
        {"fields": ["name", "company_id", *TAX_RATE_FIELDS], "context": {"active_test": False}},
    )
    nursery_by_name = {r["name"]: r for r in rows if _m2o_id(r.get("company_id")) == company_id}
    out = {}
    for r in rows:
        if _m2o_id(r.get("company_id")) == company_id:
            continue
        twin = nursery_by_name.get(r["name"])
        if not twin:
            continue
        differs = [f for f in TAX_RATE_FIELDS if r.get(f) != twin.get(f)]
        if differs:
            fail(
                f"tax {r['id']} and its nursery twin {twin['id']} ({r['name']!r}) differ in {', '.join(differs)}; "
                "swapping them would change order totals. Nothing was rebound."
            )
        out[r["id"]] = twin["id"]
    return out


def rebind_open_order_lines(models, uid, args, company_id, state_id):
    """Rebind open nursery order lines off the farm's WV tax onto the nursery's own.

    GOL-4247 item 3 (board ruling 2026-12-12). After the detach, open nursery orders
    (draft + confirmed-but-unsettled spring bareroot) still carry the FARM's WV tax on
    their lines. A company-3 invoice built from such a line recomputes to nursery WV at
    best, or trips ``_check_company`` / drops the tax at worst. farm-WV and nursery-WV
    are both 6% (and 1% municipal), so this is a like-for-like rate swap that must leave
    every order total identical.

    The board approved rewriting the confirmed orders ONLY on the condition that each
    order's untaxed/tax/total is unchanged before vs. after; any drift means no prod and
    back to the board. A moved total cannot be undone here: XML-RPC has no cross-call
    savepoint, and once the nursery is detached Odoo refuses to write the farm's tax back.
    So the swap is refused up front unless both taxes have the same rate
    (``_wv_order_rebind_tax_map``), and each order's totals are still re-read after its
    write: the first one that moves stops the run, with no later order touched. Draft
    orders are rebound the same way; ``--skip-confirmed-order-rebind`` leaves the confirmed
    orders alone.
    """
    if not state_id:
        print("  NOTE nursery WV state tax not resolved (dry-run); skipping open-order rebind")
        return
    tax_map = _wv_order_rebind_tax_map(models, uid, company_id)
    if not tax_map:
        print("  SKIP open-order rebind - no foreign WV sale tax maps to a nursery twin")
        return
    foreign_ids = sorted(tax_map)
    # Read and write as a session that may see the farm's taxes too. Under the nursery alone the
    # account.tax record rule hides them, so a line on the farm's tax reads back as untaxed and the
    # whole rebind is silently skipped. The nursery stays first: it is the company being worked on.
    owners = call(
        models, uid, "account.tax", "read", [foreign_ids, ["company_id"]], {"context": {"active_test": False}}
    )
    allowed = [company_id] + sorted({_m2o_id(t["company_id"]) for t in owners} - {company_id})
    lines = call(
        models,
        uid,
        "sale.order.line",
        "search_read",
        [
            [
                ("order_id.company_id", "=", company_id),
                ("tax_ids", "in", foreign_ids),
                ("state", "in", ["draft", "sent", "sale", "done"]),
            ]
        ],
        {
            "fields": ["order_id", "tax_ids", "state"],
            "context": ctx(company_id, allowed_company_ids=allowed, active_test=False),
        },
    )
    plan = open_order_line_rebind_plan(lines, tax_map)
    if not plan:
        print(f"  SKIP open-order rebind - {len(lines)} open nursery line(s) already on a nursery WV tax")
        return
    by_order = {}
    for upd in plan:
        by_order.setdefault(upd["order_id"], []).append(upd)
    order_ids = sorted(by_order)
    orders = call(
        models,
        uid,
        "sale.order",
        "read",
        [order_ids, ["name", "state", "amount_untaxed", "amount_tax", "amount_total"]],
        {"context": ctx(company_id, allowed_company_ids=allowed)},
    )
    by_id = {o["id"]: o for o in orders}
    drafts = [oid for oid in order_ids if by_id.get(oid, {}).get("state") in ("draft", "sent")]
    confirmed = [oid for oid in order_ids if by_id.get(oid, {}).get("state") in ("sale", "done")]
    print(
        f"  REBIND {len(plan)} line(s) across {len(order_ids)} open order(s): "
        f"{len(drafts)} draft, {len(confirmed)} confirmed"
    )
    print(f"         map farm WV {foreign_ids} -> nursery WV {[tax_map[f] for f in foreign_ids]} (like-for-like rate)")
    if confirmed and args.skip_confirmed_order_rebind:
        print(f"  NOTE --skip-confirmed-order-rebind: leaving {len(confirmed)} confirmed order(s) untouched")
        order_ids = drafts
    elif confirmed:
        print(
            f"  NOTE rebinding {len(confirmed)} confirmed order(s) per GOL-4247 board ruling 2026-12-12 "
            f"(totals-match guard enforced per order below)"
        )
    if args.dry_run:
        for oid in order_ids:
            o = by_id[oid]
            print(
                f"  PLAN order {o.get('name')} (id={oid}, state={o.get('state')}): "
                f"untaxed={o.get('amount_untaxed')} tax={o.get('amount_tax')} total={o.get('amount_total')}; "
                f"{len(by_order[oid])} line(s) -> nursery WV (no write)"
            )
        return
    rebound = 0
    for oid in order_ids:
        before = by_id[oid]
        for upd in by_order[oid]:
            call(
                models,
                uid,
                "sale.order.line",
                "write",
                [[upd["line_id"]], {"tax_ids": [(6, 0, upd["tax_ids"])]}],
                {"context": ctx(company_id, allowed_company_ids=allowed)},
            )
        after = call(
            models,
            uid,
            "sale.order",
            "read",
            [[oid], ["amount_untaxed", "amount_tax", "amount_total"]],
            {"context": ctx(company_id, allowed_company_ids=allowed)},
        )[0]
        deltas = {
            f: round((after.get(f) or 0.0) - (before.get(f) or 0.0), 2)
            for f in ("amount_untaxed", "amount_tax", "amount_total")
        }
        if any(abs(d) >= 0.01 for d in deltas.values()):
            print(f"  FAIL order {before.get('name')} (id={oid}) totals moved on rebind; it has NOT been put back:")
            print(
                f"    before untaxed={before.get('amount_untaxed')} tax={before.get('amount_tax')} "
                f"total={before.get('amount_total')}"
            )
            print(
                f"    after  untaxed={after.get('amount_untaxed')} tax={after.get('amount_tax')} "
                f"total={after.get('amount_total')}  deltas={deltas}"
            )
            fail(
                "open-order WV rebind changed an order total (GOL-4247 item 3). That order keeps the nursery tax: "
                "Odoo refuses to return a farm tax to a detached nursery's order. No further orders were touched. "
                "Back to the board per the 2026-12-12 ruling."
            )
        print(
            f"  OK order {before.get('name')} (id={oid}, state={before.get('state')}): "
            f"untaxed={before.get('amount_untaxed')} tax={before.get('amount_tax')} "
            f"total={before.get('amount_total')} unchanged ({len(by_order[oid])} line(s) rebound)"
        )
        rebound += 1
    print(f"  DONE {rebound} order(s) rebound onto nursery WV tax(es); every order total unchanged")


def clear_foreign_fiscal_positions(models, uid, args, company_id):
    """Take open nursery orders off another company's fiscal position (GOL-4185).

    While the nursery was a branch its orders picked up the farm's auto-applied "Domestic"
    position. Once it is detached Odoo refuses to invoice such an order ("no company crossover is
    allowed"), so its pay link and its ship-time invoice fail. Found by the books gate on a prod
    clone, 2026-12-16: 299 of 346 open orders.

    The nursery has no fiscal positions and needs none, so the field is cleared, which is what a
    new nursery order gets. It only chooses taxes when a line is added, so no total should move;
    that is checked for every order, and any that moved stops the run.
    """
    owners = call(models, uid, "account.fiscal.position", "search_read", [[]], {"fields": ["company_id"]})
    foreign = [p["id"] for p in owners if _m2o_id(p.get("company_id")) != company_id]
    allowed = [company_id] + sorted({_m2o_id(p.get("company_id")) for p in owners} - {company_id, None})
    context = ctx(company_id, allowed_company_ids=allowed)
    totals = ["amount_untaxed", "amount_tax", "amount_total"]
    before = call(
        models,
        uid,
        "sale.order",
        "search_read",
        [
            [
                ("company_id", "=", company_id),
                ("state", "in", ["draft", "sent", "sale"]),
                ("fiscal_position_id", "in", foreign),
            ]
        ],
        {"fields": ["name", *totals], "context": context},
    )
    if not before:
        print("  SKIP fiscal positions - no open nursery order is on another company's")
        return
    ids = [o["id"] for o in before]
    write_or_plan(
        models,
        uid,
        args.dry_run,
        "sale.order",
        "write",
        [ids, {"fiscal_position_id": False}],
        {"context": context},
        f"clear another company's fiscal position on {len(ids)} open order(s)",
    )
    if args.dry_run:
        return
    after = {o["id"]: o for o in call(models, uid, "sale.order", "read", [ids, totals], {"context": context})}
    moved = [o["name"] for o in before if any(abs(after[o["id"]][f] - o[f]) >= 0.005 for f in totals)]
    if moved:
        fail(f"clearing the fiscal position changed the total of {', '.join(moved)}. Back to the board.")
    print(f"  CLEARED another company's fiscal position on {len(ids)} open order(s); every total unchanged")


def set_wv_tax_payable_account(models, uid, args, key, company_id, payable_code):
    """Point a company's WV sale-tax repartition lines at the sales-tax payable account.

    GOL-4262. Resolves the WV state + municipal sale taxes by name + company (never by
    id) and, for each "tax"-type repartition line, sets ``account_id`` to the company's
    sales-tax payable account so collected WV tax posts to a liability instead of the
    sale's income account (account_tax.py:2365). Idempotent: only lines whose account
    differs are written. A missing payable account is fatal on a real run (the chart
    must be set up first) but only a note in dry-run so the plan still prints. All
    reads/writes are scoped to ``company_id`` so the write stays within one company's
    chart (the taxes and the account are both company-local — no crossover).
    """
    tax_ids = call(
        models,
        uid,
        "account.tax",
        "search",
        [
            [
                ("name", "in", list(WV_KEEP_NAMES)),
                ("type_tax_use", "=", "sale"),
                ("company_id", "=", company_id),
            ]
        ],
        {"context": ctx(company_id, active_test=False)},
    )
    if not tax_ids:
        if args.dry_run:
            print(
                f"  NOTE no WV sale taxes resolved on {key} yet (dry-run); would set the payable account on a real run"
            )
            return
        # On a real run the taxes must exist by now (farm: already on prod, GOL-4262 Case A;
        # nursery: just created by ensure_wv_tax). Finding none means a name drift off
        # WV_KEEP_NAMES, so the fix would silently no-op and collected tax keep posting to the
        # sale's income account — fail loud rather than report success on a skipped fix.
        fail(
            f"No WV sale taxes ({' / '.join(WV_KEEP_NAMES)}) found on {key}; expected them to exist "
            "by this step. Refusing to report success — collected WV tax would keep posting to the "
            "sale's income account. Check the tax names on this company."
        )
    payable = account_by_code(models, uid, company_id, payable_code)
    if not payable:
        if args.dry_run:
            print(f"  NOTE account {payable_code} not present yet on {key}; would be set on a real run")
            return
        fail(f"Sales-tax payable account {payable_code} not found on {key}; run chart setup first")
    taxes = call(
        models,
        uid,
        "account.tax",
        "read",
        [tax_ids, ["name", "invoice_repartition_line_ids", "refund_repartition_line_ids"]],
        {"context": ctx(company_id)},
    )
    for tax in taxes:
        line_ids = (tax.get("invoice_repartition_line_ids") or []) + (tax.get("refund_repartition_line_ids") or [])
        if not line_ids:
            continue
        lines = call(
            models,
            uid,
            "account.tax.repartition.line",
            "read",
            [line_ids, ["repartition_type", "account_id"]],
            {"context": ctx(company_id)},
        )
        to_set = wv_repartition_updates(lines, payable)
        if not to_set:
            print(f"  SKIP {tax['name']!r} repartition lines already -> {payable_code} ({key})")
            continue
        print(f"  SET {tax['name']!r} repartition lines {to_set} account -> {payable_code} ({key})")
        write_or_plan(
            models,
            uid,
            args.dry_run,
            "account.tax.repartition.line",
            "write",
            [to_set, {"account_id": payable}],
            {"context": ctx(company_id)},
            f"wv tax lines account {payable_code} ({key})",
        )


def set_nursery_default_sale_tax(models, uid, args, company_id, state_id):
    """Point the nursery company + new-product default at its own WV state tax.

    Sets res.company.account_sale_tax_id and the ir.default product.template.taxes_id
    (the authoritative default for new products via UI/website/API) — the same two
    bindings grove_headless.hooks.setup_wv_sales_tax makes.
    """
    if not state_id:
        print("  NOTE nursery WV state tax not resolved (dry-run); skipping default sale tax")
        return
    cur = call(models, uid, "res.company", "read", [[company_id], ["account_sale_tax_id"]])
    if cur and _m2o_id(cur[0].get("account_sale_tax_id")) == state_id:
        print(f"  SKIP account_sale_tax_id - already tax {state_id}")
    else:
        print(f"  SET company {company_id} account_sale_tax_id -> {state_id}")
        write_or_plan(
            models,
            uid,
            args.dry_run,
            "res.company",
            "write",
            [[company_id], {"account_sale_tax_id": state_id}],
            label="nursery account_sale_tax_id",
        )
    existing = call(
        models,
        uid,
        "ir.default",
        "search_read",
        [
            [
                ("field_id.model", "=", "product.template"),
                ("field_id.name", "=", "taxes_id"),
                ("company_id", "=", company_id),
            ]
        ],
        {"fields": ["json_value"], "limit": 1},
    )
    if existing and existing[0].get("json_value") == str([state_id]):
        print("  SKIP ir.default product.template.taxes_id - already set")
        return
    print(f"  SET ir.default product.template.taxes_id -> [{state_id}] (nursery)")
    write_or_plan(
        models,
        uid,
        args.dry_run,
        "ir.default",
        "set",
        ["product.template", "taxes_id", [state_id]],
        {"company_id": company_id},
        "ir.default taxes_id nursery",
    )


def _farm_first_ctx(models, uid, company_id):
    """A read context that can see the accounts the nursery's pointers still hold.

    Until this step rebinds them, the nursery's pointer fields reference farm
    (company 1) accounts. Reading those under ``allowed_company_ids=[nursery]`` is
    broken two ways in Odoo 19: the ``account.account`` company rule denies a farm
    account the nursery can no longer reach (an AccessError over RPC), and ``code``
    is computed from ``code_store`` at ``env.company.root_id`` — once the nursery is
    its own root that store has no farm entry, so ``code`` reads back empty. Putting
    the farm first makes it ``env.company`` (root = farm) so the rule passes and the
    farm account codes resolve, while the nursery stays in the set so an
    already-rebound company-3 pointer account still reads (its ``company_ids`` tells
    us to skip it before ``code`` is ever needed). Farm first, nursery kept, deduped.
    """
    farm_id = find_one(models, uid, "res.company", [("name", "=", COMPANY_NAMES["farm"])])
    allowed = []
    for cid in (farm_id, company_id):
        if cid and cid not in allowed:
            allowed.append(cid)
    return {"allowed_company_ids": allowed or [company_id]}


def ensure_company_account_pointers(models, uid, args, company_id):
    """Repoint the nursery's company-level account pointers off the farm's chart.

    GOL-4215 item 3 (the "B3 pointers"): suspense, outstanding receipts/payments,
    cash-difference gain/loss and internal transfer. A chart install fills these,
    but any that still resolve to a farm (non-company-3) account are rebound to the
    company-3 account of the same code. Idempotent: a pointer already on a
    company-3 account, or whose company-3 twin is absent, is left alone.
    """
    rows = call(models, uid, "res.company", "read", [[company_id], list(COMPANY_ACCOUNT_POINTER_FIELDS)])
    company = rows[0] if rows else {}
    acct_ids = [_m2o_id(company.get(f)) for f in COMPANY_ACCOUNT_POINTER_FIELDS if company.get(f)]
    if not acct_ids:
        print("  NOTE no account pointers set on the nursery yet; nothing to repoint")
        return
    accts = call(
        models,
        uid,
        "account.account",
        "read",
        [acct_ids, ["code", "company_ids"]],
        {"context": _farm_first_ctx(models, uid, company_id)},
    )
    by_id = {a["id"]: a for a in accts or []}
    for field in COMPANY_ACCOUNT_POINTER_FIELDS:
        aid = _m2o_id(company.get(field))
        if not aid:
            continue
        acct = by_id.get(aid, {})
        if company_id in (acct.get("company_ids") or []):
            print(f"  SKIP {field} - already a company-{company_id} account (id={aid})")
            continue
        code = acct.get("code")
        twin = account_by_code(models, uid, company_id, code) if code else None
        if not twin:
            print(f"  NOTE {field} -> non-nursery account {aid} (code {code!r}); no company-{company_id} twin, leaving")
            continue
        print(f"  REPOINT {field} -> company-{company_id} account {twin} (code {code})")
        write_or_plan(
            models,
            uid,
            args.dry_run,
            "res.company",
            "write",
            [[company_id], {field: twin}],
            label=f"company pointer {field}",
        )


def provision_detached_technical_accounts(models, uid, args, company_id):
    """Provision the nursery's own technical accounts and repoint its company/partner defaults.

    Calls res.company.grove_provision_detached_technical_accounts, which clones the farm's bank-suspense,
    liquidity-transfer, cash-difference and currency-exchange accounts plus the receivable/payable partner
    defaults into company-local twins BEFORE any journal is created — so a nursery bank journal no longer
    copies a farm account and trips a company crossover (GOL-4239). Idempotent; never touches posted moves.
    """
    print("  grove_provision_detached_technical_accounts on nursery")
    result = write_or_plan(
        models,
        uid,
        args.dry_run,
        "res.company",
        "grove_provision_detached_technical_accounts",
        [[company_id]],
        {"context": ctx(company_id)},
        "provision nursery technical accounts",
    )
    if result is not None:
        print(f"    result: {result}")


def ensure_agent_user(models, uid, args, companies):
    gids = call(
        models,
        uid,
        "ir.model.data",
        "search_read",
        [[("module", "=", AGENT_GROUP_MODULE), ("name", "=", AGENT_GROUP_NAME), ("model", "=", "res.groups")]],
        {"fields": ["res_id"], "limit": 1},
    )
    if not gids:
        if args.dry_run:
            print("  NOTE agent group not installed yet; cannot plan user precisely")
            return
        fail(f"Group {AGENT_GROUP_MODULE}.{AGENT_GROUP_NAME} not found (module installed?)")
    gid = gids[0]["res_id"]
    cids = [cid for cid in [companies.get("farm"), companies.get("nursery")] if cid]
    existing = call(
        models,
        uid,
        "res.users",
        "search_read",
        [[("login", "=", AGENT_LOGIN)]],
        {"fields": ["group_ids", "company_ids", "company_id"], "limit": 1, "context": {"active_test": False}},
    )
    if existing:
        cur = existing[0]
        vals = {}
        if sorted(cur.get("group_ids", [])) != [gid]:
            vals["group_ids"] = [(6, 0, [gid])]
        # Union, never replace: a single-company run (e.g. --company farm) must
        # ADD the selected companies to the agent user without stripping the one
        # it did not bootstrap this pass.
        cur_cids = cur.get("company_ids", [])
        desired_cids = sorted(set(cur_cids) | set(cids))
        if sorted(cur_cids) != desired_cids:
            vals["company_ids"] = [(6, 0, desired_cids)]
        if vals:
            print(f"  UPDATE user {AGENT_LOGIN} (id={cur['id']})")
            write_or_plan(
                models, uid, args.dry_run, "res.users", "write", [[cur["id"]], vals], label="agent user update"
            )
        else:
            print(f"  SKIP user {AGENT_LOGIN} - exists (id={cur['id']})")
        return
    vals = {
        "login": AGENT_LOGIN,
        "name": AGENT_NAME,
        "group_ids": [(6, 0, [gid])],
        "company_ids": [(6, 0, cids)],
        # Default company: the farm when present, else the only selected company
        # (a single-company run must not KeyError on an absent "farm").
        "company_id": companies.get("farm") or next(iter(companies.values())),
    }
    print(f"  CREATE user {AGENT_LOGIN} (no password; mint an API key in the UI)")
    write_or_plan(models, uid, args.dry_run, "res.users", "create", [vals], label="agent user create")


def print_verification(models, uid, companies):
    print("\n== Verification ==")
    print(f"{'company':<8} {'code':<6} {'name':<28} {'type':<9} {'acct':<8} flags")
    for key, cid in companies.items():
        rows = call(
            models,
            uid,
            "account.journal",
            "search_read",
            [[("company_id", "=", cid)]],
            {
                "fields": [
                    "code",
                    "name",
                    "type",
                    "default_account_id",
                    "grove_enterprise_required",
                    "grove_is_mirror",
                ],
                "order": "code",
                "context": ctx(cid),
            },
        )
        acct_ids = [_m2o_id(r["default_account_id"]) for r in rows if r.get("default_account_id")]
        codes = {}
        if acct_ids:
            for a in call(models, uid, "account.account", "read", [acct_ids, ["code"]], {"context": ctx(cid)}):
                codes[a["id"]] = a.get("code")
        for r in rows:
            acct = codes.get(_m2o_id(r.get("default_account_id")), "-")
            flags = [f for f in ("grove_enterprise_required", "grove_is_mirror") if r.get(f)]
            print(f"{key:<8} {r['code']:<6} {r['name']:<28} {r['type']:<9} {acct or '-':<8} {','.join(flags)}")


# ---------------------------------------------------------------------- main
def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--dry-run", action="store_true", help="print the plan; perform no writes")
    p.add_argument("--reset-test-entries", action="store_true", help="draft + delete posted moves matching the pattern")
    p.add_argument("--reset-ref-pattern", default=None, help="regex matched against move name or ref")
    p.add_argument(
        "--company",
        choices=["farm", "nursery", "all"],
        default="all",
        help="run bootstrap for a single company only (default: all)",
    )
    p.add_argument(
        "--skip-confirmed-order-rebind",
        action="store_true",
        help="rebind only draft nursery orders to the nursery WV tax; leave confirmed orders untouched "
        "(GOL-4247 item 3). Draft orders are always rebound; confirmed orders are rebound by default "
        "under the per-order totals-match guard (board ruling 2026-12-12).",
    )
    p.add_argument(
        "--nursery-wv-payable-code",
        default=WV_PAYABLE_CODE,
        help="account code for the nursery WV sales-tax payable account (farm always uses 2200)",
    )
    return p.parse_args(argv)


def run(models, uid, args):
    if args.reset_test_entries and not args.reset_ref_pattern:
        fail("--reset-test-entries requires --reset-ref-pattern")
    dry = args.dry_run
    if dry:
        print(f"*** DRY RUN {READ_ONLY_HINT} ***")
    companies = resolve_companies(models, uid, args.company if args.company != "all" else None)
    preflight_companies(models, uid, companies)
    reset_test_entries(models, uid, args, companies)
    if "farm" in companies:
        print("\n== Shared bank flag ==")
        ensure_shared_bank_flag(models, uid, args, companies["farm"])
    print("\n== grove_schedule_f_setup ==")
    run_schedule_f_setup(models, uid, args, companies)
    if "nursery" in companies:
        # Must run BEFORE any journal is created: the detached nursery's company + partner account
        # pointers still resolve to the farm's chart, so a bank-journal create would copy a farm
        # account and Odoo would refuse the company crossover (GOL-4239).
        print("\n== Detached technical accounts (nursery) ==")
        provision_detached_technical_accounts(models, uid, args, companies["nursery"])
    journals = {}
    for key in companies:
        print(f"\n== Journals ({key}) ==")
        journals[key] = ensure_journals(models, uid, args, key, companies[key])
    print("\n== grove_schedule_f_setup again (defaults for the new journals) ==")
    run_schedule_f_setup(models, uid, args, companies, when=" after journals")
    for key in companies:
        print(f"\n== Category defaults ({key}) ==")
        set_category_defaults(models, uid, args, key, companies[key])
    if "farm" in companies:
        # Farm WV taxes already exist on prod (GOL-4262 Case A); patch their
        # repartition lines onto the sales-tax payable account. The nursery's own WV
        # taxes are created below, so its payable step runs after ensure_wv_tax.
        print("\n== WV sales-tax payable account (farm) ==")
        set_wv_tax_payable_account(models, uid, args, "farm", companies["farm"], WV_PAYABLE_CODE)
    if "nursery" in companies:
        nursery_id = companies["nursery"]
        print("\n== Company account pointers (nursery) ==")
        ensure_company_account_pointers(models, uid, args, nursery_id)
        print("\n== WV sales tax (nursery) ==")
        state_id = ensure_wv_tax(models, uid, args, nursery_id)
        print("\n== Default sale tax (nursery) ==")
        set_nursery_default_sale_tax(models, uid, args, nursery_id, state_id)
        print("\n== WV sales-tax payable account (nursery) ==")
        set_wv_tax_payable_account(models, uid, args, "nursery", nursery_id, args.nursery_wv_payable_code)
        print("\n== Product tax rebind (nursery) ==")
        rebind_nursery_product_taxes(models, uid, args, nursery_id, state_id)
        print("\n== Open-order WV tax rebind (nursery) ==")
        rebind_open_order_lines(models, uid, args, nursery_id, state_id)
        print("\n== Open-order fiscal positions (nursery) ==")
        clear_foreign_fiscal_positions(models, uid, args, nursery_id)
        print("\n== Payment providers ==")
        repoint_providers(models, uid, args, nursery_id, journals["nursery"])
        print("\n== Payment method outstanding accounts (nursery) ==")
        repoint_payment_method_accounts(models, uid, args, nursery_id, journals["nursery"])
        print("\n== Verify nursery payment routing ==")
        verify_nursery_payment_routing(models, uid, args, nursery_id, journals["nursery"])
    print("\n== Grove Agents user ==")
    ensure_agent_user(models, uid, args, companies)
    print("\n(review_threshold left unchanged)")
    print_verification(models, uid, companies)


def main():
    args = parse_args()
    models, uid = authenticate()
    run(models, uid, args)


if __name__ == "__main__":
    main()
