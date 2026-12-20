# Stripe Tax cutover & rollback (GOL-2568)

Sales-tax compliance for headless web orders moves from Odoo's computed WV
tax line to **Stripe Tax** (`automatic_tax` on the Checkout Session). The
behaviour is governed per tenant by an environment flag so the cutover and its
rollback are a single, reversible switch.

**State, 2026-12-03:** `GROVE_STRIPE_TAX_NURSERY=1` on prod since the Train #6
promote (2026-12-03 00:41Z, read from the odoo process env). `GOLDBERRY` and
`GGG` are off. The flag is **not yet proven on a real prod charge**, see
"Proving it on prod" below.

## The flag

```
GROVE_STRIPE_TAX_{TENANT}   # e.g. GROVE_STRIPE_TAX_NURSERY=1
```

- Keyed by the order's storefront tenant slug (`goldberry` / `ggg` /
  `nursery`), exactly like `SHIPPO_API_KEY` and the `GROVE_PUBLISH_*` vars.
- Truthy values: `1`, `true`, `yes`, `on` (case-insensitive). Anything else —
  including unset, empty, or an unresolvable tenant — is **OFF**.
- Read by `grove_headless.controllers.main._stripe_tax_enabled(order)`.

**OFF is the default AND the rollback.** With the flag off, every Stripe Tax
branch is skipped and the order keeps today's Odoo-computed WV tax line, byte
for byte:

| Seam | Flag ON | Flag OFF (default / rollback) |
|------|---------|-------------------------------|
| Checkout Session | Stripe Customer + `automatic_tax[enabled]=true`; per-line `tax_code` | no Customer, no `automatic_tax` |
| `_build_stripe_line_items` | WV tax line dropped (Stripe adds it) | explicit "Sales tax (WV)" line emitted |
| `checkout.session.completed` webhook | write back `total_details.amount_tax` + jurisdictions | no write-back; Odoo tax stands |
| Ship-time settlement (GOL-2233) | Stripe Tax calculation + `tax/transactions` | Odoo tax on the settlement base |

## Cutover (promote — a separate named step)

1. Merge #284 to `main` (done: it rode Train #2 with the flag off, manifest
   GOL-2584).
2. Confirm Stripe **test-mode** WV registration is mirrored before the QA gate
   (issue step 7 / spec §F) — Stripe Tax has independent settings per mode.
3. Flip the flag with the odoocker promote script, which writes the droplet's
   `/etc/grove/.env`, checks the compose `environment:` passthrough (Odoo only
   reads `os.environ` from there) and verifies the value in the odoo process:
   `GROVE_STRIPE_TAX_NURSERY=1 TARGET_REF=<40-char sha> CONFIRM=PROMOTE scripts/prod-modules-promote.sh`
   (odoocker `docs/RUNBOOK-release-train.md`, "Flag flips are conditional").
4. The script recreates the odoo container. A plain `restart` keeps the old
   container env and does **not** activate the flag.

Nursery was cut over this way at the Train #6 promote (2026-12-03, GOL-3801).

## Rollback

Run the same odoocker script with `GROVE_STRIPE_TAX_{TENANT}=0`; it recreates
odoo and verifies the flag is off in the process env (a plain restart does not
change a container's env). Then drop the slug from `grove_stripe_tax_tenants`
in odoocker `production/variables.tf`, or the next droplet rebuild turns the
flag back on. The order
path reverts to Odoo's WV tax computation with no code change and no data
migration. In-flight sessions already handed to Stripe with `automatic_tax`
settle normally; new sessions use the Odoo line again.

## QA e2e verification (Gate 4)

Run against QA Odoo with `sk_test` keys and `GROVE_STRIPE_TAX_NURSERY=1`.
Both cases must **execute and assert amounts** — do not gate the assertion on
key presence (no self-skip):

1. **WV address** (e.g. Summersville 26651): Stripe returns 6% destination
   tax; the session `total_details.amount_tax` is non-zero and the webhook
   write-back records `grove_stripe_tax_amount` == Stripe's amount, with "West
   Virginia" in `grove_stripe_tax_jurisdictions`.
2. **Non-WV address** (e.g. an OH ship-to): Stripe returns **$0** tax (no
   nexus registered outside WV) — same outcome as today's
   `_apply_destination_tax`; write-back records `0.00`.

Assert the customer invoice total equals the Stripe charge in both cases.

## Rollback test (Gate 3, on QA)

With `GROVE_STRIPE_TAX_NURSERY` unset, repeat the WV checkout: the Odoo
"Sales tax (WV)" line is present on the charge and no Stripe write-back occurs
— proving the flag-off path falls back to the Odoo computation.

## Checkout tax-estimate endpoint (GOL-4144, item 1)

`POST /grove/api/v1/checkout/tax/estimate` (bearer) lets the storefront fill the
"Sales tax" row **before** the Stripe redirect, instead of only learning the
figure on the hosted Stripe page. It takes the `/orders` cart shape (`items` +
`shipping`/`fulfillment` + optional `promo_code`; contact is optional — the
endpoint synthesizes one, since the shopper may not have filled it yet) and
returns Stripe's destination tax.

- It builds a draft order inside a **rolled-back savepoint** (nothing persists),
  reuses the settlement building blocks `_settlement_tax_line_items` /
  `_settlement_shipping_cost` for the exact line/shipping shapes, and calls
  `stripe_gateway.create_tax_calculation` against `_stripe_ship_address` — the
  shopper's ship-to for a ship order, the **WV farm** for pickup.
- **Deposit orders** take a flat deposit today with **no** tax, so the estimate
  returns the whole tax as `tax_due_at_ship` (not `tax_due_today`) — it rides the
  ship-time balance, matching the GOL-2233/2568 settlement.
- **Caching:** the result is cached per `(tenant, cart, address, fulfillment,
  promo)` for 15 min (per-worker, bounded). The storefront should call it once
  per **completed** address/pickup choice (not per keystroke); the cache absorbs
  back/forward and tab races so an identical request never re-bills
  `/v1/tax/calculations`.
- **Flag OFF is byte-identical:** the endpoint returns `{"enabled": false}` and
  calls nothing — the checkout still emits its own WV tax line.

Response (flag ON): `{enabled, tax, is_deposit, tax_due_today, tax_due_at_ship,
currency, jurisdictions, cached?}`.

## What the order summary / confirmation / invoice show (GOL-4144, item 2)

After Stripe Tax runs, the authoritative tax it collected is stored on the sale
order as `grove_stripe_tax_amount`, written at two seams and now also flipping
`grove_stripe_tax_recorded = True`:

- **full charge** — `_writeback_stripe_tax` on `checkout.session.completed`
  (Stripe's `total_details.amount_tax`);
- **deposit** — the ship-time settlement's `/v1/tax/calculations`
  (`tax_amount_exclusive`).

`grove_stripe_tax_recorded` (not the amount being truthy) is the presence signal,
because a legitimate out-of-WV charge records an authoritative **$0.00** that must
read as final rather than as a missing estimate.

**Order summary (the headless confirmation JSON — `GET /orders/<id>` and the
`POST /orders` response).** These now emit, alongside the raw `amount_tax` kept
for backward compatibility, a labelled block from `_order_tax_display(order)`:

| State | `sales_tax` | `tax_is_estimate` | `tax_source` |
|-------|-------------|-------------------|--------------|
| draft / pending, or flag OFF (nothing recorded) | Odoo `amount_tax` | `true` | `odoo` |
| after write-back / settlement | `grove_stripe_tax_amount` | `false` | `stripe` |

So the confirmation page shows Stripe's figure once it exists and labels Odoo's
as an **estimate** until then. (Frontend wiring of `tax_is_estimate` is Iris's;
the fields are additive, so existing consumers of `amount_tax` are unaffected.)

**Confirmation email & PDF invoice.** Both render the Odoo document's own tax:
the confirmation email uses the stock `sale.mail_template_sale_confirmation` (sent
once at payment, reading the sale order's `amount_tax`), and grove_headless
generates **no** customer invoice itself — a back-office `account.move` inherits
the sale order's line taxes. In Grove's model (WV-registered, $0 out of state)
Odoo's `amount_tax` already **equals** Stripe's by construction, and
`_writeback_stripe_tax` surfaces any divergence beyond a cent for manual
reconciliation rather than silently rewriting line taxes in the webhook hot path.
So these documents already show the Stripe figure in every normal case.

Swapping the stored `grove_stripe_tax_amount` directly into the **rendered PDF
invoice tax line** (a legal/compliance document) would mean overriding
`account.move` taxes or the invoice report — a larger, money-path change that is
**deferred** pending the parent GOL-4143 open questions (WV-municipal display and
the consult no-tax confirmation, both `ask_user` to Josh). Until then the invoice
rides Odoo's reconciled `amount_tax`, which equals the Stripe charge.
## Proving it on prod

The QA gates run on Stripe **test** keys. Prod runs **live** keys, so Stripe
test cards are declined there and a QA-style test order is not possible.

A **deposit order proves nothing**: `checkout_session` computes
`automatic_tax = tax_enabled and not is_deposit`, so a deposit session carries
no `automatic_tax` and reports $0 tax whether the flag is on or off. From
Oct 16 to Apr 30 every shipped nursery order is a deposit.

The proof is the **first balance settlement** of a deposit order after the
flip (the off-session charge at mark-shipped; Josh ruled 2026-12-03 to wait
for the first spring settlement):

- Good: the order has `grove_stripe_tax_amount` and
  `grove_stripe_tax_jurisdictions` set, and no alert fired.
- Bad: a `Stripe Tax FALLBACK on <order>` message in Discord plus the matching
  chatter note. The ship-time calculation failed and the balance settled on
  Odoo's tax. The customer was still taxed; reconcile in Stripe Tax and treat
  the flag as unproven.

Until that settlement happens, the tax shown in the order summary is still
Odoo's estimate (GOL-4143).
