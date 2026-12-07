"""Re-run the WV tax binder with the keep-both shared-product fix (GOL-4185).

At The Grove Nursery (company 3) is detached from the farm into its own
accounting root this train (grove_schedule_f 19.0.1.1.x). Once it is a standalone
root the farm's WV tax is no longer usable on a nursery order and vice versa, so
a **company-less / shared** product (the orchard catalog, gift cards, POS system
products that ride BOTH a farm and a nursery order) must carry EVERY root's WV
state tax, not just one.

Before this fix ``_retrofit_products`` was strip-and-replace on the single shared
``taxes_id`` — it kept only the taxes usable by the company it ran for — so the
farm ``-u`` and the nursery rebind overwrote each other (order-dependent under
AUTO_UPGRADE) and, after the detach, a farm sale of a shared product landed at
**0%**. The binder now keeps both roots' WV state taxes on a company-less product;
Odoo's per-line company filter then charges 6% on a farm order and 6% on a
nursery order. Re-running it here applies the corrected, idempotent set to the
already-installed DB so a later ``-u grove_headless`` can never strip a root's tax
back off a shared product.

Idempotent — safe to re-run, and a no-op on a DB already converged.
"""

from odoo import SUPERUSER_ID, api
from odoo.addons.grove_headless.hooks import setup_wv_sales_tax


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    setup_wv_sales_tax(env)
