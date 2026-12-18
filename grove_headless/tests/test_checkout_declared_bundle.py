"""Checkout gate: declared-composition bundles (GOL-2952 item 1, part 2).

A bundle that declares its components as data (``grove_bundle_component_ids``) is
evaluated and per-state substituted from THOSE components' own botanical names —
not from the bundle's own ``grove_botanical_name`` string (display-only for a
bundle now) and not from a kit BoM (prod has zero ``mrp.bom``). These tests pin
the four GOL-2952 acceptance criteria that need the data plumbing:

  * a declared ``Castanea`` component blocks the bundle into FL regardless of the
    bundle's own botanical-string word order, and a restricted component with no
    board-approved swap is a HARD 400 — the engine's refusal reaches the shopper
    (the load-bearing change: no silent default-ship of a blocked taxon);
  * a bundle of only unrestricted taxa ships to every green destination;
  * a declared bundle ships WITHOUT ``grove_compliance_exempt`` (that flag stays
    a true admin override, not the mechanism);
  * a restricted component with an APPROVED swap (white mulberry -> red mulberry)
    ships into its restricted state with a packing-substitution note.

Companion to ``test_checkout_compliance_gate.py`` (the exempt / pickup-only
hatches) and the pure-Python ``test_bundle_substitution.py`` (the engine). Kept
out of ``test_stripe_checkout.py`` — this gate is unrelated to Stripe and that
file sits behind the ``*stripe*`` protected path.
"""

from unittest import mock

from odoo.addons.grove_headless.controllers import main as grove_main
from odoo.addons.grove_headless.models.shipping_zones import GREEN_STATES
from odoo.addons.grove_headless.tests.common import GroveTaxFixtureMixin
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger


@tagged("post_install", "-at_install")
class TestCheckoutDeclaredBundle(GroveTaxFixtureMixin, TransactionCase):
    def setUp(self):
        super().setUp()
        self.company = self.env.ref("base.main_company")
        self.product = self.env["product.product"].create(
            {"name": "Mountain Mama Bundle", "type": "consu", "is_storable": True, "list_price": 47.0}
        )

    # ── helpers ──────────────────────────────────────────────────────────

    def _website(self):
        return self.env["website"].search([("company_id", "=", self.company.id)], limit=1) or self.env[
            "website"
        ].search([], limit=1)

    def _cart_payload(self, state, **extra):
        payload = {
            "contact": {"name": "Ship Test", "email": "ship@example.com", "phone": "3045551212"},
            "items": [{"variant_id": self.product.id, "quantity": 1}],
            "shipping": {"street": "1 Rd", "city": "Town", "state": state, "zip": "10001"},
        }
        payload.update(extra)
        return payload

    def _component(self, name, botanical):
        """A real plant that can also sell standalone — its OWN botanical is the
        compliance truth when it is a bundle component."""
        return self.env["product.product"].create(
            {
                "name": name,
                "type": "consu",
                "is_storable": True,
                "list_price": 12.0,
                "grove_botanical_name": botanical,
            }
        )

    def _declared_bundle(self, components, own_botanical="", exempt=False):
        """Turn ``self.product`` into a declared-composition bundle.

        ``components`` is a list of ``(name, botanical)`` pairs. ``own_botanical``
        is the bundle template's own (display-only) botanical string — set it to
        prove it never changes the compliance outcome. Bareroot so the line
        clears the potted gate and reaches the carve-out loop.
        """
        tmpl = self.product.product_tmpl_id
        tmpl.grove_shipping_tier = "bareroot"
        tmpl.grove_botanical_name = own_botanical
        tmpl.grove_compliance_exempt = exempt
        comp_tmpls = self.env["product.template"]
        for name, botanical in components:
            comp_tmpls |= self._component(name, botanical).product_tmpl_id
        tmpl.grove_bundle_component_ids = [(6, 0, comp_tmpls.ids)]
        return tmpl

    def _checkout(self, state, **extra):
        payload = self._cart_payload(state, fulfillment="ship", **extra)
        with mock.patch.object(grove_main, "_apply_shipping_line", return_value=16.0):
            return grove_main._create_draft_order(self._website(), self.env, payload)

    # ── AC: declared Castanea blocks FL regardless of word order ─────────

    @mute_logger("odoo.addons.grove_headless.controllers.main")
    def test_declared_chestnut_blocks_florida_hard_400(self):
        """A declared ``Castanea`` component (no board-approved swap) refuses the
        whole bundle into FL at 400 — the engine's UnsatisfiableSubstitution
        reaches the shopper instead of silently shipping a blocked taxon. The
        bundle's own botanical is empty, so the OLD string path would have
        fail-safe-blocked for the WRONG (generic) reason; here it blocks for the
        NAMED declared component."""
        self._declared_bundle(
            [("Chinese Chestnut", "Castanea mollissima"), ("Pawpaw", "Asimina triloba")],
            own_botanical="",
        )
        order, error = self._checkout("FL")
        self.assertIsNone(order)
        self.assertEqual(error.status_code, 400)
        body = error.data.decode().lower()
        self.assertIn("restricted", body)
        self.assertIn("approved substitute", body)
        self.assertFalse(self.env["sale.order"].search([("partner_id.email", "=", "ship@example.com")]))

    @mute_logger("odoo.addons.grove_headless.controllers.main")
    def test_mountain_mama_132_to_florida_refuses_with_no_chestnut_swap(self):
        """Board regression (Josh, 2026-12-18): declaring Mountain Mama's real
        contents must NOT be able to start a chestnut->hickory swap into a state
        that blocks chestnut. Template 132 is chestnut + pawpaw + redbud; into FL
        (which blocks ``Castanea``) the bundle stays REFUSED at 400 with the
        existing "Not cleared" notice, and the engine offers no substitute — the
        chestnut->hickory rule is ``approved=False``.

        Pins three things at once so declaring the composition can never silently
        flip to shipping hickory:
          * hard 400, no order row (no silent default-ship), and
          * the refusal names the restricted taxon and that no *approved*
            substitute exists, and
          * the notice never offers hickory / Carya as a replacement."""
        self._declared_bundle(
            [
                ("Chinese Chestnut", "Castanea mollissima"),
                ("Pawpaw", "Asimina triloba"),
                ("Eastern Redbud", "Cercis canadensis"),
            ],
            own_botanical="",
        )
        order, error = self._checkout("FL")
        self.assertIsNone(order, "Mountain Mama must not ship into FL")
        self.assertEqual(error.status_code, 400)
        body = error.data.decode().lower()
        self.assertIn("restricted", body)
        self.assertIn("approved substitute", body)
        # The swap engine must not have offered hickory in place of the chestnut.
        self.assertNotIn("hickory", body)
        self.assertNotIn("carya", body)
        # No order row at all — not even one stamped with a substitution note.
        self.assertFalse(
            self.env["sale.order"].search([("partner_id.email", "=", "ship@example.com")]),
            "a refused chestnut bundle must leave no order, swapped or otherwise",
        )

    @mute_logger("odoo.addons.grove_headless.controllers.main")
    def test_declared_chestnut_blocks_regardless_of_own_botanical_word_order(self):
        """The bundle's own ``grove_botanical_name`` is display-only: even when it
        LEADS with an unrestricted taxon (so the GOL-2951 word-order trick would
        have shipped it), the declared Castanea component still blocks FL. This is
        the template-22 acceptance criterion, proven in code."""
        self._declared_bundle(
            [("Chinese Chestnut", "Castanea mollissima"), ("Pawpaw", "Asimina triloba")],
            # Innocuous leading taxon — the old first-token gate would NOT block.
            own_botanical="Asimina triloba (+ Castanea mollissima, Cercis canadensis)",
        )
        order, error = self._checkout("FL")
        self.assertIsNone(order)
        self.assertEqual(error.status_code, 400)

    @mute_logger("odoo.addons.grove_headless.controllers.main")
    def test_declared_chestnut_still_ships_where_unrestricted(self):
        """The same chestnut bundle ships into a green state that does not
        restrict Castanea (OH) — the block is per-destination, not blanket."""
        self._declared_bundle(
            [("Chinese Chestnut", "Castanea mollissima"), ("Pawpaw", "Asimina triloba")],
        )
        order, error = self._checkout("OH")
        self.assertIsNone(error)
        self.assertTrue(order)

    # ── AC: unrestricted bundle ships to every green destination ─────────

    def test_unrestricted_bundle_ships_to_all_green_states(self):
        """A bundle whose declared components are all unrestricted ships to every
        one of the 32 green destinations with no substitution and no exemption."""
        self.assertEqual(len(GREEN_STATES), 32)
        self._declared_bundle(
            [("Redbud", "Cercis canadensis"), ("Serviceberry", "Amelanchier canadensis")],
        )
        for state in sorted(GREEN_STATES):
            order, error = self._checkout(state)
            self.assertIsNone(error, f"unrestricted bundle should ship to {state}")
            self.assertTrue(order, f"no order created for {state}")
            self.assertFalse(order.grove_substitution_note, f"no swap expected for {state}")

    # ── AC: ships without grove_compliance_exempt + approved swap ────────

    def test_declared_bundle_ships_without_exempt(self):
        """A published bundle does NOT need grove_compliance_exempt to ship: with
        exempt=False and declared unrestricted components it goes through."""
        tmpl = self._declared_bundle(
            [("Redbud", "Cercis canadensis"), ("Pawpaw", "Asimina triloba")],
            exempt=False,
        )
        self.assertFalse(tmpl.grove_compliance_exempt)
        order, error = self._checkout("FL")
        self.assertIsNone(error)
        self.assertTrue(order)

    def test_declared_white_mulberry_swaps_to_red_into_indiana(self):
        """A declared ``Morus alba`` component (blocked IN) carries a BOARD-APPROVED
        swap to red mulberry, so the bundle ships into IN and the order is stamped
        with a packing-substitution note naming the swap — no exemption, no
        block."""
        self._declared_bundle(
            [("White Mulberry", "Morus alba"), ("Redbud", "Cercis canadensis")],
            exempt=False,
        )
        order, error = self._checkout("IN")
        self.assertIsNone(error)
        self.assertTrue(order)
        note = order.grove_substitution_note or ""
        self.assertIn("Red Mulberry", note)
        self.assertIn("White Mulberry", note)
        self.assertIn("IN", note)

    def test_declared_components_override_a_scary_own_botanical(self):
        """Display-only proof the other direction: declared components are all
        unrestricted, but the bundle's own botanical NAMES chestnut. The declared
        path wins — the bundle ships into FL — because the own botanical is never
        read for a declared bundle."""
        self._declared_bundle(
            [("Redbud", "Cercis canadensis"), ("Serviceberry", "Amelanchier canadensis")],
            own_botanical="Castanea mollissima",
        )
        order, error = self._checkout("FL")
        self.assertIsNone(error)
        self.assertTrue(order)
