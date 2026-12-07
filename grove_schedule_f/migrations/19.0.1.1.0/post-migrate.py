"""Detach the nursery from the farm parent so it can own its chart (GOL-4185).

`res.company` 3 (At The Grove Nursery) carries ``parent_id = 1`` (Goldberry Grove Farm),
which makes it a *branch* company. Odoo refuses ``res.company.write({'parent_id': ...})`` at
the ORM layer, so the only supported way to flip it to standalone is a direct SQL update
inside a migration context — exactly here.

Without detachment, ``setup_books.py`` preflights fail for the nursery and company 3 has no
chart, accounts, or taxes of its own, which is wrong for a separate legal entity filing its own
Schedule F.

**Nursery only (Board ruling, Josh 2026-12-07).** George George George Woodworking (company 2)
*stays* a branch of the farm this train and keeps the farm's WV tax; its detach and books move
to Train #8 (GOL-4192). This supersedes the 2026-12-04 "detach both" decision this file
originally shipped with. The sibling migration ``19.0.1.1.1`` re-attaches woodworking on any
environment (e.g. an already-upgraded QA) that ran the earlier both-company version of this file.

``res.company`` is a ``_parent_store`` model: besides ``parent_id`` it keeps a stored
``parent_path`` column (the nursery's is ``'1/3/'`` today), and ``root_id`` / ``parent_ids`` — plus
every ``child_of`` / ``parent_of`` domain (including ``grove_headless``'s WV-tax lookup) — are
derived from ``parent_path``, NOT from ``parent_id``. Updating ``parent_id`` alone would leave
``parent_path`` stale, so ``root_id`` would still resolve to the farm and the farm's ``child_of``
queries would still sweep in the nursery — accounting isolation stays broken even though
``parent_id`` reads NULL. We therefore rewrite ``parent_path`` to ``'<id>/'`` in the same
statement. The nursery is a leaf company (verified live: ``child_ids`` is empty), so no
descendant paths need rewriting — a detached root's path is simply its own id.

Matched by ``name`` (not id) because company ids differ between QA (9/8) and prod (3/2); the
names are the portable key. ``AND parent_id IS NOT NULL`` makes the migration idempotent: a
re-run once the nursery is already standalone updates 0 rows and raises nothing.
"""

import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    cr.execute(
        """
        UPDATE res_company
        SET parent_id = NULL,
            parent_path = id::text || '/'
        WHERE name = 'At The Grove Nursery'
          AND parent_id IS NOT NULL
        """
    )
    _logger.info("grove_schedule_f GOL-4185: detached %d nursery company row(s)", cr.rowcount)
