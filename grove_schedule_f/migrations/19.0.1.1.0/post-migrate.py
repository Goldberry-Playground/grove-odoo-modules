"""Detach the branch companies from the farm parent so each can own its chart (GOL-4185).

`res.company` 3 (At The Grove Nursery) and 2 (George George George Woodworking) carry
``parent_id = 1`` (Goldberry Grove Farm), which makes them *branch* companies. Odoo refuses
``res.company.write({'parent_id': ...})`` at the ORM layer, so the only supported way to flip
them to standalone is a direct SQL update inside a migration context — exactly here.

Without detachment, ``setup_books.py`` preflights fail for the nursery and company 3 has no
chart, accounts, or taxes of its own, which is wrong for a separate legal entity filing its own
Schedule F. Company 2 has zero 2026 accounting activity (no return dependency) but is detached in
the same statement for correctness, since the SQL is identical and it removes a dangling
structural problem.

``res.company`` is a ``_parent_store`` model: besides ``parent_id`` it keeps a stored
``parent_path`` column (the nursery's is ``'1/3/'`` today), and ``root_id`` / ``parent_ids`` — plus
every ``child_of`` / ``parent_of`` domain — are derived from ``parent_path``, NOT from
``parent_id``. Updating ``parent_id`` alone would leave ``parent_path`` stale, so ``root_id`` would
still resolve to the farm and the farm's ``child_of`` queries would still sweep in the nursery —
accounting isolation stays broken even though ``parent_id`` reads NULL. We therefore rewrite
``parent_path`` to ``'<id>/'`` in the same statement. Both targets are leaf companies (verified
live: nursery ``child_ids`` is empty; woodworking is a sibling leaf of the farm), so no descendant
paths need rewriting — a detached root's path is simply its own id.

Matched by ``name`` (not id) because company ids differ between QA (9/8) and prod (3/2); the
names are the portable key. ``AND parent_id IS NOT NULL`` makes the migration idempotent: a
re-run once the companies are already standalone updates 0 rows and raises nothing.
"""

import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    cr.execute(
        """
        UPDATE res_company
        SET parent_id = NULL,
            parent_path = id::text || '/'
        WHERE name IN ('At The Grove Nursery', 'George George George Woodworking')
          AND parent_id IS NOT NULL
        """
    )
    _logger.info("grove_schedule_f GOL-4185: detached %d branch company row(s)", cr.rowcount)
