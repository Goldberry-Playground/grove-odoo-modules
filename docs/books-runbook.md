# Farm books runbook (Schedule F, phase 1)

How to bring the 2026 books up, run the month loop, and produce the year-end package. The module is `grove_schedule_f`; see its README for the account map. Penny's exact steps are in `docs/penny-month-close.md`.

All scripts read `ODOO_URL`, `ODOO_DB`, `ODOO_USER` and `ODOO_PASSWORD` from the environment. Export them in your shell first. Never type the password inline in a command. The script defaults are for local development (`http://localhost:8069`, database `Goldberry`). Production is one database named `odoo` at `https://odoo.gatheringatthegrove.com`, so set `ODOO_URL` and `ODOO_DB` to those for a prod run.

**State on prod as of 2026-12-12 (read this before section 2).** `grove_schedule_f` 19.0.1.0.0 is installed (Train #6); `main` carries 19.0.1.1.3. At The Grove Nursery is still a branch company of Goldberry Grove Farm (`parent_id` is set), so the nursery preflight fails and a run for both companies stops before it writes anything. The detach is the `grove_schedule_f` 19.0.1.1.0 migration (`grove_schedule_f/migrations/19.0.1.1.0/post-migrate.py`), which reaches prod with the Train #7 Leg B promote (planned Wed 2026-12-16). It detaches the nursery only (ruling 2026-12-07, GOL-4185): George George George Woodworking stays a branch of the farm until Train #8 (GOL-4192), and the 19.0.1.1.1 migration re-attaches it on any database that ran the earlier both-company version. Until then only the farm can be bootstrapped: pass `--company farm`. The nursery steps (`--company nursery`, the nursery Stripe feed, the provider repoint) come after the promote, inside the checkout hold in section 5. From 19.0.1.1.3 the same upgrade also gives the detached nursery its own receivable, payable and technical accounts. Without that step Odoo refuses every new nursery customer, so checkout and the consult form fail until `setup_books.py` runs. After Leg B, check the Odoo log for `GOL-4185: provisioned company`; `could not provision company` means keep the hold on.

## 1. One-time bootstrap (Josh, in the UI)

1. Stripe feed for the nursery. Open the nursery company's `STRP` journal, set its bank feed to the online statement provider `account_statement_import_online_stripe`, and paste a read-only Stripe key. Use a restricted key with read access only. This step needs two things that are not on prod before Train #7: the nursery `STRP` journal (created by `setup_books.py --company nursery`) and the OCA module `account_statement_import_online_stripe` (in the Odoo image, added to the prod auto-upgrade list by the Train #7 rider in odoocker `docs/RUNBOOK-release-train.md`).
2. API key for the Grove Agents user. `setup_books.py` creates `agents@goldberrygrove.farm` without a password. Open that user in Settings > Users, and create an API key for it from the Account Security tab. Store the key in the AgenticOS Infra item in 1Password. Do not paste it anywhere else.
3. Bind the key into Penny's MCP configuration in Paperclip as an env binding on the Penny agent. Read the agent's current env first, merge the new binding into it, and write the merged result back. Never replace the whole env, because a PATCH shallow-merges and drops what you leave out.

## 2. The 2026 backfill

Run in this order. Josh runs these from his own terminal.

1. Install the module first, then confirm in Apps that `grove_schedule_f` is installed (not just listed). On prod it has been installed since Train #6 (2026-12-02). Prod runs a pinned commit, so a merge to `main` does not reach it; a newer module version arrives with the next release train's Leg B. The setup script needs the module's accounts, journal flags and the Grove Agents group.

   **Operator prerequisite.** The user `setup_books.py` authenticates as must hold `account.group_account_user` ("Show Full Accounting Features") — Odoo 19 does not imply it from the "Administrator" (`account.group_account_manager`) group, and without it the script cannot create the `account.account.tag` records the Schedule F accounts carry. If you grant the group to a logged-in user, **restart the Odoo container** (`docker restart <odoo-container>`) before re-running: Odoo caches group membership per worker, so `has_group` keeps returning the old answer over RPC until the workers are recycled. This prerequisite and the restart are as reported by the engineer on the board during the GOL-4239 rehearsal; nothing in `setup_books.py` checks for the group or prints a hint, so a missing group shows up as an access error part-way through a real run, not at preflight. The repo's only trace of it is the rehearsal test (`grove_schedule_f/tests/test_detach.py`, `test_provision_runs_for_a_nursery_only_operator`), whose operator holds `base.group_user` plus `account.group_account_user`.
2. Dry-run the bootstrap (step below).
3. Run it for real only when the dry-run output looks right.

`setup_books.py` takes `--company {farm,nursery,all}` (default `all`). `--company farm` skips the nursery preflight and every nursery-only step (nursery journals, the Stripe provider repoint, the nursery WV sales tax), so the farm can be bootstrapped while the nursery is still a branch. `--company nursery` runs only the nursery side. `all` runs both and needs the nursery already detached.

The nursery side (GOL-4215, GOL-4239) does the full books-correctness bootstrap in one pass. First, **before any journal is created**, it provisions the nursery's own technical accounts: a detached nursery keeps `chart_template` set (inherited from the farm) but owns none of the accounts a chart install provides, so its company pointers (bank suspense, liquidity transfer, cash-difference gain/loss, currency-exchange gain/loss) and partner receivable/payable defaults still resolve to the farm's accounts. The script clones each into a company-3 twin of the same code and repoints onto it — otherwise creating the nursery `STRP` bank journal copies a farm account and Odoo refuses the company crossover (GOL-4239). This never touches posted entries: historical nursery moves that sit on farm accounts are left exactly as they are, and whether to reclassify them onto the nursery's own accounts is a bookkeeper/CPA decision, not something the script does. It then repoints the nursery's company account pointers (bank suspense, cash-difference gain/loss, internal transfer) onto company-3 accounts if a chart install left any on the farm's; creates the nursery's own `WV Sales Tax` tax group and its own `WV State Sales Tax 6%` (+ `WV Municipal Tax 1%`) taxes under the exact names the checkout looks up; binds the state tax as the company default sale tax and the new-product default; rebinds the sale templates (below); repoints every Stripe provider owned by the nursery company, whatever its state (on prod that is provider 24), to the company-3 `STRP` journal; and moves the payment method lines on the nursery journals onto the nursery's own Outstanding Receipts/Payments account (gom#473, gom#475, gom#496). Without that last step a nursery payment would debit a farm account and fail to post. The target account is resolved by **kind** — a reconcilable current asset (`asset_current`, `reconcile=True`) named "Outstanding Receipts"/"Outstanding Payments" for the nursery company, never by code (GOL-4368). A code-only lookup once matched a farm outstanding account's old code `101403` to the nursery `SQR` journal's "Square clearing" default account and silently pointed a Stripe line at a bank clearing account; the run now refuses to repoint rather than fall back to a code another journal may have taken, and fails loudly if the nursery's outstanding account is not uniquely resolvable. A line already on a valid company-3 outstanding account is left alone, so a re-run on prod as it is today (nursery line 9 on the hand-made account `107` "101404 Outstanding Receipts") is a no-op and creates no duplicate account.

**Run it from a commit that includes gom#477** (`84d6307`). From there the provider can be `enabled`, `disabled` or `test` during the run, and the last nursery step, "Verify nursery payment routing", stops the run with exit code 1 if a nursery Stripe provider is not on a nursery journal, or a payment method line on a nursery journal uses an account that is not the right company **and** kind — it must be a nursery (company-3) reconcilable current asset whose name carries "Outstanding", and not any journal's default or suspense account (GOL-4368). A company check alone is not enough: the `SQR` "Square clearing" account is on company 3, so the old company-only check passed while a Stripe line debited it. Do not lift the checkout hold unless the run exits 0. Earlier commits, including the Train #7 module pin `ba9d67c`, skip a provider that is not `enabled` without an error. The dry run skips the routing check, because nothing has been written yet.

**Open orders are not rebound by the script yet.** 132 confirmed nursery order lines on prod (read 2026-12-11) still carry the farm's WV 6% tax. Josh ruled on 2026-12-12 (GOL-4185) that they may be moved to the nursery's WV 6% only if untaxed, tax and total are identical for every affected order before and after, shown on QA first and checked again on prod. On `main` at `ba9d67c` there is no step for this in `setup_books.py`; it is tracked on GOL-4247.

The product rebind treats the two kinds of template differently (GOL-4185 keep-both, gom#466). A nursery-owned template ends up with the nursery's own WV taxes only. A template with no company (the orchard catalog, gift cards, POS system products) stays company-less and keeps **both** the farm's and the nursery's `WV State Sales Tax 6%`: Odoo filters an order line's taxes to the order's company, so the same product is charged the farm's 6% on a farm order and the nursery's 6% on a nursery order, never 0%. Do not strip the farm's tax off a shared product by hand. Other sale taxes (the stock 15% demo tax, for example) are dropped from both kinds. `-u grove_headless` (19.0.1.118.0) applies the same keep-both rule, so the upgrade and this script do not overwrite each other.

The real run prints its sections in this order: Preflight; Posted moves; Shared bank flag (farm); `grove_schedule_f_setup`; Detached technical accounts (nursery); Journals, per company; `grove_schedule_f_setup` again; Category defaults, per company; then for the nursery Company account pointers, WV sales tax, Default sale tax, Product tax rebind, Payment providers, Payment method outstanding accounts and Verify nursery payment routing; then the Grove Agents user and the verification table.

Check the plan for the bootstrap without writing anything. Farm only (the only form that works on prod before the Train #7 promote):

```bash
python3 scripts/setup_books.py --dry-run --company farm
```

Both companies (after the nursery is detached):

```bash
python3 scripts/setup_books.py --dry-run
```

Before continuing, the dry-run output must show:

- for `--company farm`: the line `SKIP nursery preflight (--company farm)`, and only farm rows in the verification table;
- for `all` or `--company nursery`: the preflight line for the nursery with a `chart_template` value and `parent_id=False` (the script stops otherwise). `parent_id=False` is only true once the `grove_schedule_f` 19.0.1.1.0 migration has run on that database (Train #7 Leg B on prod). If the script stops with "is a branch of ... (parent_id is set)", do not edit the company by hand; run `--company farm` and wait for the promote;
- the farm journals in the verification table, including `BNK1`. The table lists every journal the company has today, so a journal the real run will create (`STRP`, `VENM`, `OWNR` on a first farm run) appears as a `CREATE journal` line above it and not in the table;
- for a nursery run, a `CREATE journal` line for each nursery journal that does not exist yet (`INV`, `BILL`, `MISC`, `STRP`, `SQR`, `CSH`; no `VENM`);
- for a nursery run right after the detach, `PLAN clear another company's fiscal position on N open order(s)`; the real run prints `CLEARED ...; every total unchanged`. Without it Odoo refuses to invoice those orders (299 of 346 on the 2026-12-16 clone);
- for a nursery run, under "Payment providers", the line `NOTE nursery STRP journal does not exist yet; provider repoint follows its creation`. The dry-run does not print which journal provider 24 points at today; the real run prints `REPOINT provider 24 -> journal ...` once `STRP` exists;
- for a nursery run on a database where the nursery WV taxes do not exist yet, `CREATE tax group 'WV Sales Tax'`, `CREATE tax 'WV State Sales Tax 6%'` and `CREATE tax 'WV Municipal Tax 1%'`, followed by two `NOTE nursery WV state tax not resolved (dry-run)` lines. That is expected: the default-tax and product-rebind steps need the new tax's id, so a dry-run cannot plan them before the tax exists;
- the posted-moves list. On prod the two posted moves are real entries, not test data: leave them alone and do not use the reset flags. On a test database, verify each listed move is confirmed test data before you use them.

If any of these differ, stop and find out why before the real run. The real run calls `grove_schedule_f_setup` on each selected company twice: once before it creates the journals and again after, so the new nursery sale and purchase journals get the 4020 and 6320 defaults.

Venmo journal: Josh ruled on 2026-12-04 that the Venmo clearing journal belongs to the farm company only (GOL-4041). `setup_books.py` now matches the ruling: `VENM` ("Venmo clearing", cash) is in `_JOURNAL_SPECS["farm"]` and not in the nursery list, so the farm run creates it and the nursery run does not. Do not create a second Venmo journal by hand under the nursery.

**For the production bootstrap, run the setup without any reset flags.** Farm only, before the Train #7 promote:

```bash
python3 scripts/setup_books.py --company farm
```

Nursery, after the promote has detached it and while the checkout hold in section 5 is on:

```bash
python3 scripts/setup_books.py --company nursery
```

(`python3 scripts/setup_books.py` with no `--company` does both in one run and is only valid once the nursery is detached.)

The reset flags (`--reset-test-entries` and `--reset-ref-pattern`) delete posted moves permanently and cannot be undone. Only use them when the posted-moves list contains confirmed test data with no real transactions. If the list contains real customer transactions, do not use these flags.

<details>
<summary>Using reset flags (test environments only)</summary>

The reset flags draft and delete any posted moves whose name or ref matches the pattern. This deletes posted moves and cannot be undone. The pattern is a case-insensitive regular expression matched against the move name or ref across both companies, so anchor it with `^`, for example `^TEST-`. At most 10 matches are allowed. Fill in the pattern:

```bash
export RESET_PATTERN=""
```

Preview first. This prints the posted moves and the match count without changing anything:

```bash
python3 scripts/setup_books.py --dry-run --reset-test-entries --reset-ref-pattern "$RESET_PATTERN"
```

When the matches are exactly the test entries, run it for real:

```bash
python3 scripts/setup_books.py --reset-test-entries --reset-ref-pattern "$RESET_PATTERN"
```

</details>

Seed the reconcile models (suggestions only, nothing auto-posts):

```bash
python3 scripts/seed_reconcile_models.py
```

Seed the asset profiles (two per company, accounts 1500, 1590 and 6140, journal MISC):

```bash
python3 scripts/seed_asset_profiles.py
```

Import the shared bank CSV for January through October. Name your CSV's columns with the flags; use `--debit-col` and `--credit-col` instead of `--amount-col` if the bank splits them, and add `--id-col` if the bank gives a transaction id:

```bash
python3 scripts/import_bank_csv.py bank.csv --date-col "Date" --amount-col "Amount" --desc-col "Description" --from 2026-01 --to 2026-10
```

Book the Square-era monthly income (CSV columns month, gross, fees):

```bash
python3 scripts/import_square_summary.py square_months.csv
```

Book the annual rent. Josh decides the amount:

```bash
export RENT_AMOUNT=""
```

```bash
python3 scripts/book_rent.py --period 2026 --amount "$RENT_AMOUNT"
```

Each script also takes `--dry-run`. Every script is safe to run again; they skip what already exists.

Then run the month loop below, one month at a time, January through October.

## 3. The month loop

Penny's side, in short (details in `docs/penny-month-close.md`): for each unreconciled line on the shared bank, she applies the matching reconcile model or proposes an account and enterprise, flags anything uncertain, and never accepts anything. She writes the close summary as one close note per month (Accounting > Schedule F > Close notes), and reports the mirror as pending for Josh. She can create and read close notes but cannot change or delete them; Josh can correct one.

Josh's side:

1. Open Accounting > Schedule F > Bank lines to review.
2. For each line, click Accept or Reject. Accept validates the proposed account and enterprise and then reconciles.
3. Open Accounting > Schedule F > Month mirrors and run the mirror for the month. Josh runs the mirror; Penny's access is read-only on it.
4. If you retag an older month after its mirror ran, open that month's mirror and click Check. A stale mirror is flagged; reverse and re-run it.

## 4. Year-end package

Run these before January payments are entered.

1. Schedule F by line. Open Accounting > Schedule F > Schedule F by line in each company (farm, then nursery), set the tax year, and export the pivot to xlsx.
2. Unpaid at year end. Export it BEFORE any January payments are entered. It shows current residuals, not an as-of snapshot, so a January payment would make a December bill look paid. Set the invoice-date period to the tax year.
3. Uncategorized bank lines. Export it and clear it, or list what remains.
4. Asset register. Export the OCA asset register with the year's depreciation.
5. Intercompany balance. Read the 1350 Intercompany balance in each company. The two should offset; give the CPA the one net figure to classify (loan, contribution, or offset against rent).
6. CPA question list: how to classify the 1350 net; which Schedule F line the farm's rent income belongs on (the books use 4080, line 8); depreciation method and section 179 for each asset; the taxable portion of any line with an a/b split; whether the nursery's Square-era monthly summaries are acceptable support; how to treat owner-paid receipts (account 2900) and owner draws (3100); does rent settled through the intercompany account count as a cash-basis payment?

## 5. Nursery checkout maintenance hold (Train #7 window)

The nursery bootstrap in section 2 has a dangerous window. Once `-u grove_schedule_f` detaches At The Grove Nursery (company 3) from the farm but before `setup_books.py --company nursery` gives it a chart, journals and a company-3 Stripe journal, a nursery Stripe payment can succeed at Stripe while the Odoo `account.payment` post throws (`The journal ... must belong to the same company`) — money captured and not reconciled. A storefront flag pauses nursery checkout for that window.

**Status 2026-12-11: the hold is merged but not on prod.** odoocker#1077 (the `nursery_checkout_hold` variable and `docs/RUNBOOK-nursery-checkout-hold.md`) and grove-sites#1336 (the storefront gate) both merged on 2026-12-07. The storefront gate reaches prod with the Train #7 promote; until the prod nursery image carries it, setting the variable does nothing. Check the live image tag first, as the odoocker runbook says.

**The authority for this is odoocker `docs/RUNBOOK-nursery-checkout-hold.md` (odoocker#1077).** Follow that runbook for the exact apply, drain and rollback; this section only brackets the books steps so you do not forget to raise and drop the hold around them.

The flag is `var.nursery_checkout_hold` (bool, default `false`) in the odoocker Terraform. When `true` it emits `CHECKOUT_HOLD=1` (RUN_TIME) on the nursery App Platform app only — on both prod and QA — and nothing else. It lives on the storefront, not in Odoo, so the `-u` and restarts in this window cannot clear it (board ruling, Josh 12-04).

App-side behavior when the hold is on (grove-sites gate, GOL-4194 / grove-sites#1336): the nursery `/api/checkout` and `/api/checkout/session` return **503** `{"code":"checkout_paused"}` before Odoo is called, and `/checkout` shows a brief "checkout is paused" note with the Pay button disabled. Cart, PDP and the shipping quote are unaffected; farm and GGG checkout are unaffected.

**ON — before the Leg B detach, after the gate code is live.** The detach is the `grove_schedule_f` post-migrate and runs as part of the Train #7 Leg B promote (not a hand-run `-u`), so the gate code must already be on prod when it runs. The recommended Train #7 order is Leg A (storefronts) first so the gate is live, then flag ON and drain open Stripe sessions, then Leg B (the detach), then the books steps below. Raise the flag with a targeted `terraform apply` on the nursery app and a `doctl apps create-deployment`, then confirm with the verify curls before `-u grove_schedule_f`. The exact commands and the Cloudflare WAF click-op fallback are in the odoocker runbook; the go/no-go (12-10) records the chosen promote order on the Train #7 manifest (GOL-4097).

While the hold is ON, do the nursery bootstrap from section 2: `-u grove_schedule_f`, confirm nursery `parent_id` is NULL, `setup_books.py --company nursery` (its last nursery steps re-point the nursery Stripe provider to the company-3 `STRP` journal and its payment method line to the nursery's own Outstanding Receipts account; check for the `REPOINT provider` line, and either a `REPOINT payment line ... -> company-3 inbound outstanding account N` line or — if the line already sits on a valid company-3 outstanding account, as it does on prod today where line 9 is on account `107` — a `SKIP payment line ... already a company-3 outstanding account` line; both are correct. See the commit to run it from in section 2), and confirm a nursery test order posts clean (payment on a company-3 journal, tax not zero). Do not place a real-money test order while the hold is ON. **Do not run `promote-storefronts.yml` or any other apply targeting the nursery app during the window** — those use `main`, where the flag is `false`, and would quietly turn the hold off.

**OFF — after the bootstrap, once the Stripe provider is re-pointed.** Drop the flag with a targeted apply and `create-deployment`, following the odoocker runbook. If the books steps fail, leave the hold ON until they are fixed; the detach is idempotent and nursery stays safely paused.

Verify curl (same body both states — the hold answers before it validates):

```bash
curl -sS -o /dev/stderr -w '%{http_code}\n' -X POST https://atthegrovenursery.com/api/checkout/session \
  -H 'Origin: https://atthegrovenursery.com' -H 'Content-Type: application/json' -d '{}'
```

With the hold ON this returns **503** with `checkout_paused` in the body; with it OFF the same empty `{}` body returns **400** (a validation error for the empty body), confirming the gate is no longer short-circuiting. The `/api/checkout` route behaves the same way.

## Rules the module enforces

- Every counterpart on the shared bank journal carries exactly one enterprise (Farm, Nursery or Personal) at 100%.
- Bills and owner-paid receipts in the farm need an enterprise too: the farm's Vendor Bills (BILL) and Owner paid (OWNR) journals carry the same rule, so nursery spending on a farm bill is tagged Nursery and mirrored.
- Personal posts only to 3100 Owner draw.
- Agents can only propose. They cannot post, reconcile, auto-reconcile, edit auto-reconcile models, delete any reconcile model, or touch an entry armed for auto-post.
- Accept validates the proposed account and enterprise before it reconciles.
- Credit-note offsets are not cash events.
- The mirror moves only expenses, and only what the cash view shows for the month. Nursery-tagged income on the farm is not mirrored; the mirror shows its total as Skipped income so you can book it in the nursery.
