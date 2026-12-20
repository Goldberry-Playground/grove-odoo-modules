"""Give the detached nursery its own customer and technical accounts in the same upgrade (GOL-4185).

``19.0.1.1.0`` detaches the nursery but leaves its default receivable and payable on the FARM's
accounts. From then on Odoo refuses to create any nursery customer ("no company crossover is
allowed"), so every checkout with a new buyer fails, and so does the consult form, until
``setup_books.py --company nursery`` provisions the accounts. Found by the Train #7 QA gate on
2026-12-16. Provisioning here means the upgrade never leaves the nursery in that state;
``setup_books.py`` still calls the same idempotent method and then finds nothing to do.

An ``end`` script, not ``post``: creating accounts through the ORM needs every module loaded, or a
column added by a module that loads later is missing from the insert.

A failure here must not stop Odoo from starting, so it is logged and rolled back to this point. The
nursery is then as it was before this version, and ``setup_books.py`` will retry.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    nursery = env["res.company"].search([("name", "=", "At The Grove Nursery"), ("parent_id", "=", False)])
    for company in nursery:
        try:
            with cr.savepoint():
                result = company.grove_provision_detached_technical_accounts()
        except Exception:
            _logger.exception(
                "grove_schedule_f GOL-4185: could not provision company %d; new nursery customers are refused "
                "until setup_books.py --company nursery succeeds",
                company.id,
            )
        else:
            _logger.info("grove_schedule_f GOL-4185: provisioned company %d: %s", company.id, result)
