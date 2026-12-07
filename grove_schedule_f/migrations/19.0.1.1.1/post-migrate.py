"""Re-attach woodworking to the farm — converge environments that ran the both-company detach (GOL-4185).

The ``19.0.1.1.0`` migration originally shipped (gom#456, merged to ``main`` 2026-12-03) detached
*both* the nursery and George George George Woodworking from the farm. The Board then ruled
nursery-only for Train #7 (Josh, 2026-12-07): woodworking stays a branch of the farm this train and
keeps the farm's WV tax, its detach deferred to Train #8 (GOL-4192). ``19.0.1.1.0`` has since been
corrected to nursery-only, but any environment that already upgraded through the old version (e.g.
QA, which rides ``AUTO_UPGRADE_MODULES``) has woodworking standalone with a stale ``parent_path``.

This step re-attaches woodworking under the farm, restoring ``parent_id`` and recomputing its
stored ``parent_path`` to ``'<farm_path><id>/'`` (``'1/2/'`` on prod). ``res.company`` is a
``_parent_store`` model, so ``parent_path`` must be rewritten alongside ``parent_id`` or
``child_of`` / ``parent_of`` domains — including ``grove_headless``'s WV-tax lookup — would still
treat woodworking as a detached root (see the ``19.0.1.1.0`` note). Woodworking is a leaf (no
children), so no descendant paths need rewriting.

Idempotent and safe on a fresh environment: if woodworking is already a child of the farm (the
corrected ``19.0.1.1.0`` never detached it) the ``parent_id IS DISTINCT FROM`` guard updates 0 rows.
Matched by ``name`` because company ids differ between QA and prod.
"""

import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    cr.execute(
        """
        UPDATE res_company AS branch
        SET parent_id = farm.id,
            parent_path = farm.parent_path || branch.id::text || '/'
        FROM res_company AS farm
        WHERE branch.name = 'George George George Woodworking'
          AND farm.name = 'Goldberry Grove Farm'
          AND branch.parent_id IS DISTINCT FROM farm.id
        """
    )
    _logger.info(
        "grove_schedule_f GOL-4185: re-attached %d woodworking company row(s) to the farm", cr.rowcount
    )
