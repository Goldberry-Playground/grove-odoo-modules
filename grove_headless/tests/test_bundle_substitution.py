"""Tests for the per-state bundle component substitution engine (GOL-2237/2952).

``models/bundle_substitution.py`` is pure Python (it only reaches into the
equally pure ``plant_compliance``), so these are plain ``unittest`` cases with
no DB — they run under both Odoo's ``--test-enable`` runner and standalone
pytest. Both modules are loaded by file path so importing never drags in the
Odoo addon package.

The substitution is compliance-critical in the other direction from the block
gate: a wrong entry either ships a restricted component into a prohibiting state
(under the "bundles ship everywhere" banner) or drops a legal component. These
tests pin the BOARD-APPROVED swap policy (Josh 2026-12-18):

  * Morus alba (white mulberry) -> red mulberry — APPROVED.
  * Cornus (dogwood) -> first of an ordered native list that clears — APPROVED.
  * Castanea (chestnut) and Prunus (plum/peach) -> swaps DESIGNED but NOT
    approved, so a bundle carrying them REFUSES into their restricted states
    (``UnsatisfiableSubstitution``), keeping the GOL-2951 interim safeguard.

plus the substitute-safety invariant and the destination-aware guard.
"""

import importlib.util
import os
import unittest
from unittest import mock

_MODULE_PATH = os.path.join(os.path.dirname(__file__), "..", "models", "bundle_substitution.py")
_spec = importlib.util.spec_from_file_location("grove_bundle_substitution", _MODULE_PATH)
bs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bs)


# A bundle carrying the two APPROVED-swap taxa and three unrestricted natives.
# Mountain Mama-ish: white mulberry (IN/OH/WI) + dogwood (FL) + three clears.
# Deliberately avoids carrying any of dogwood's substitute candidates so a swap
# can't collide with an existing component.
APPROVED_MIX = [
    ("Morus alba 'Maple Leaf'", "White Mulberry"),
    ("Cornus florida", "Flowering Dogwood"),
    ("Asimina triloba", "Pawpaw"),
    ("Quercus alba", "White Oak"),
    ("Juglans nigra", "Black Walnut"),
]

# The chestnut/plum line — both carry carve-outs whose swaps are NOT approved.
CHESTNUT_LINE = [
    ("Castanea dentata", "American Chestnut"),
    ("Prunus americana", "American Plum"),
    ("Asimina triloba", "Pawpaw"),
]


class TestSubstituteData(unittest.TestCase):
    def test_every_approved_swap_clears_the_states_it_serves(self):
        # Every APPROVED swap must have a candidate that itself ships to every
        # state where the taxon it replaces is blocked — otherwise the swap just
        # moves the block. Also pins that no candidate botanical is unparseable.
        self.assertEqual(bs.validate_substitutes(), [])

    def test_feed_publishes_only_approved_swaps(self):
        feed = bs.substitution_feed()
        self.assertEqual(feed["schema"], 2)
        subs = feed["substitutes"]
        # Approved swaps are published with their ordered candidate list.
        self.assertEqual(subs["morus alba"]["candidates"][0]["botanical"], "Morus rubra")
        self.assertEqual(subs["cornus"]["candidates"][0]["label"], "Serviceberry")
        self.assertEqual(len(subs["cornus"]["candidates"]), 5)
        # Unapproved swaps are refusals, not substitutions — nothing to render.
        self.assertNotIn("castanea", subs)
        self.assertNotIn("prunus", subs)


class TestApprovedSwaps(unittest.TestCase):
    def test_default_state_needs_no_swaps(self):
        # TN is green and regulates none of the mix's taxa.
        self.assertEqual(bs.swaps_for_state(APPROVED_MIX, "TN"), [])

    def test_florida_swaps_dogwood_to_first_clearing_native(self):
        swaps = bs.swaps_for_state(APPROVED_MIX, "FL")
        self.assertEqual(len(swaps), 1)  # only dogwood is blocked FL in this mix
        self.assertEqual(swaps[0].original_botanical, "Cornus florida")
        self.assertEqual(swaps[0].substitute_botanical, "Amelanchier canadensis")
        self.assertEqual(swaps[0].substitute_label, "Serviceberry")
        self.assertTrue(swaps[0].substitute_native)

    def test_white_mulberry_swaps_to_red_in_its_blocked_states(self):
        for state in ("IN", "OH", "WI"):
            swaps = bs.swaps_for_state(APPROVED_MIX, state)
            by_original = {sw.original_botanical: sw for sw in swaps}
            self.assertIn("Morus alba 'Maple Leaf'", by_original, state)
            self.assertEqual(by_original["Morus alba 'Maple Leaf'"].substitute_botanical, "Morus rubra", state)
            # Dogwood is only blocked FL, so it is NOT swapped into IN/OH/WI.
            self.assertNotIn("Cornus florida", by_original, state)

    def test_red_mulberry_sibling_species_is_never_itself_swapped(self):
        # The species-keyed swap must not leak onto Morus rubra (red mulberry),
        # which carries no carve-out.
        self.assertEqual(bs.swaps_for_state([("Morus rubra", "Red Mulberry")], "IN"), [])

    def test_unparseable_component_is_left_alone(self):
        components = [("", "Mystery Filler"), ("Cornus florida", "Flowering Dogwood")]
        swaps = bs.swaps_for_state(components, "FL")
        self.assertEqual(len(swaps), 1)
        self.assertEqual(swaps[0].original_botanical, "Cornus florida")


class TestUnapprovedSwapsRefuse(unittest.TestCase):
    """Josh 2026-12-18: chestnut and plum/peach keep today's refusal until the
    board approves their swaps, even though the hickory/jujube swaps are defined
    in the map (``approved=False``)."""

    def test_chestnut_refuses_into_florida(self):
        with self.assertRaises(bs.UnsatisfiableSubstitution):
            bs.swaps_for_state([("Castanea dentata", "American Chestnut")], "FL")

    def test_chestnut_and_plum_refuse_into_oregon(self):
        with self.assertRaises(bs.UnsatisfiableSubstitution):
            bs.swaps_for_state(CHESTNUT_LINE, "OR")

    def test_unapproved_message_names_the_refusal_not_the_absence(self):
        try:
            bs.swaps_for_state([("Castanea dentata", "American Chestnut")], "WA")
        except bs.UnsatisfiableSubstitution as exc:
            self.assertIn("not board-approved", str(exc))
        else:
            self.fail("expected UnsatisfiableSubstitution for an unapproved swap")

    def test_chestnut_still_ships_where_unrestricted(self):
        # GA regulates none of these, so no swap is needed and nothing refuses.
        self.assertEqual(bs.swaps_for_state(CHESTNUT_LINE, "GA"), [])

    def test_flipping_approved_true_turns_the_swap_on(self):
        # Board approval is a one-line flip: with castanea approved, FL swaps to
        # the defined hickory candidate (which clears FL) instead of refusing.
        approved = bs.SubstituteRule(bs.SUBSTITUTES["castanea"].candidates, approved=True)
        with mock.patch.dict(bs.SUBSTITUTES, {"castanea": approved}, clear=False):
            swaps = bs.swaps_for_state([("Castanea dentata", "American Chestnut")], "FL")
            self.assertEqual(swaps[0].substitute_botanical, "Carya ovata")


class TestDestinationAwareSubstitute(unittest.TestCase):
    """GOL-2975 AC#3 — substitute selection must be destination-aware, now across
    an ordered candidate list: skip a candidate blocked (or unparseable) at the
    destination and take the next; fail loud only when none clears."""

    def test_candidate_blocked_at_destination_is_skipped_for_the_next(self):
        # Poison cornus' first candidate with a taxon blocked at FL (castanea is
        # blocked FL). The engine must skip it and ship the next clearing native.
        poisoned = bs.SubstituteRule(
            (bs.Substitute("Castanea dentata", "Chestnut", native=True),) + bs.SUBSTITUTES["cornus"].candidates,
            approved=True,
        )
        with mock.patch.dict(bs.SUBSTITUTES, {"cornus": poisoned}, clear=False):
            swaps = bs.swaps_for_state([("Cornus florida", "Flowering Dogwood")], "FL")
            self.assertEqual(swaps[0].substitute_botanical, "Amelanchier canadensis")

    def test_all_candidates_blocked_fails_loud(self):
        poisoned = bs.SubstituteRule((bs.Substitute("Castanea dentata", "Chestnut", native=True),), approved=True)
        with mock.patch.dict(bs.SUBSTITUTES, {"cornus": poisoned}, clear=False):
            with self.assertRaises(bs.UnsatisfiableSubstitution):
                bs.swaps_for_state([("Cornus florida", "Flowering Dogwood")], "FL")

    def test_no_swap_is_emitted_when_no_candidate_clears(self):
        poisoned = bs.SubstituteRule((bs.Substitute("Castanea dentata", "Chestnut", native=True),), approved=True)
        with mock.patch.dict(bs.SUBSTITUTES, {"cornus": poisoned}, clear=False):
            try:
                bs.swaps_for_state([("Cornus florida", "Flowering Dogwood")], "FL")
            except bs.UnsatisfiableSubstitution:
                pass
            else:
                self.fail("expected UnsatisfiableSubstitution, got a silent swap")

    def test_unparseable_candidate_is_skipped(self):
        poisoned = bs.SubstituteRule(
            (bs.Substitute("", "Mystery", native=True),) + bs.SUBSTITUTES["cornus"].candidates,
            approved=True,
        )
        with mock.patch.dict(bs.SUBSTITUTES, {"cornus": poisoned}, clear=False):
            swaps = bs.swaps_for_state([("Cornus florida", "Flowering Dogwood")], "FL")
            self.assertEqual(swaps[0].substitute_botanical, "Amelanchier canadensis")


class TestSubstituteForPlannerFeed(unittest.TestCase):
    def test_returns_first_candidate_only_for_approved_genus_swaps(self):
        # Approved genus-level swap (cornus) resolves to its first candidate.
        self.assertEqual(bs.substitute_for("cornus").botanical, "Amelanchier canadensis")
        # Unapproved swaps are never advertised by the planner.
        self.assertIsNone(bs.substitute_for("castanea"))
        self.assertIsNone(bs.substitute_for("prunus"))
        # Species-keyed swaps aren't resolvable from a bare genus.
        self.assertIsNone(bs.substitute_for("morus"))
        # A genus with no rule.
        self.assertIsNone(bs.substitute_for("quercus"))


class TestEffectiveComposition(unittest.TestCase):
    def test_default_composition_is_untouched_and_all_native(self):
        comp = bs.effective_composition(APPROVED_MIX, "TN")
        self.assertEqual([c["botanical"] for c in comp["components"]], [b for b, _ in APPROVED_MIX])
        self.assertFalse(any(c["substituted"] for c in comp["components"]))
        self.assertTrue(comp["all_native"])

    def test_florida_swaps_dogwood_stays_native(self):
        comp = bs.effective_composition(APPROVED_MIX, "FL")
        by_botanical = {c["botanical"]: c for c in comp["components"]}
        self.assertIn("Amelanchier canadensis", by_botanical)
        self.assertNotIn("Cornus florida", by_botanical)
        self.assertTrue(by_botanical["Amelanchier canadensis"]["substituted"])
        self.assertEqual(by_botanical["Amelanchier canadensis"]["replaces_label"], "Flowering Dogwood")
        self.assertTrue(comp["all_native"])  # serviceberry is native

    def test_indiana_swaps_white_mulberry_to_red(self):
        comp = bs.effective_composition(APPROVED_MIX, "IN")
        botanicals = {c["botanical"] for c in comp["components"]}
        self.assertIn("Morus rubra", botanicals)
        self.assertNotIn("Morus alba 'Maple Leaf'", botanicals)
        self.assertTrue(comp["all_native"])

    def test_restricted_component_without_approval_raises(self):
        with self.assertRaises(bs.UnsatisfiableSubstitution):
            bs.effective_composition(CHESTNUT_LINE, "FL")


class TestPackingSlipNote(unittest.TestCase):
    def test_no_swaps_is_empty(self):
        self.assertEqual(bs.packing_slip_note([], "Tennessee"), "")

    def test_note_names_substitute_and_original(self):
        swaps = bs.swaps_for_state(APPROVED_MIX, "FL")
        note = bs.packing_slip_note(swaps, "Florida")
        self.assertIn("Florida", note)
        self.assertIn("Serviceberry", note)
        self.assertIn("IN PLACE OF", note)
        self.assertIn("Flowering Dogwood", note)


class TestEvaluateBundleForState(unittest.TestCase):
    """GOL-2952 item 1 checkout decision: a bundle is judged by the UNION of its
    DECLARED component taxa, never its own botanical string, never a phantom BoM."""

    # Mountain Mama's published composition (Josh 2026-12-18): 2 chestnut, 2
    # pawpaw, 1 redbud. Quantities are irrelevant to the compliance union, so the
    # declared list the engine sees is one (botanical, label) per unit.
    MOUNTAIN_MAMA = [
        ("Castanea dentata", "American Chestnut"),
        ("Castanea dentata", "American Chestnut"),
        ("Asimina triloba", "Pawpaw"),
        ("Asimina triloba", "Pawpaw"),
        ("Cercis canadensis", "Redbud"),
    ]
    # Heirloom Fruit: 2 pear, 2 persimmon, 1 redbud. Persimmon (Diospyros) carries
    # a carve-out into CA ONLY, and CA is not a green destination — so this bundle
    # ships to every green state yet correctly refuses into CA (a latent, non-green
    # restriction). Pear/redbud carry no carve-out anywhere.
    HEIRLOOM_FRUIT = [
        ("Pyrus communis", "Pear"),
        ("Pyrus communis", "Pear"),
        ("Diospyros virginiana", "American Persimmon"),
        ("Diospyros virginiana", "American Persimmon"),
        ("Cercis canadensis", "Redbud"),
    ]
    # Only taxa that carry NO carve-out in ANY state: pawpaw, redbud, pear, white
    # oak, black walnut. This is the AC's "bundle of only unrestricted taxa".
    ALL_CLEAR = [
        ("Asimina triloba", "Pawpaw"),
        ("Cercis canadensis", "Redbud"),
        ("Pyrus communis", "Pear"),
        ("Quercus alba", "White Oak"),
        ("Juglans nigra", "Black Walnut"),
    ]

    def test_chestnut_bundle_refused_into_florida(self):
        # Castanea is blocked into FL with no board-approved swap -> hard refusal,
        # and the message names the chestnut (the offending component), not a
        # vague "we can't confirm this item" string.
        decision = bs.evaluate_bundle_for_state(self.MOUNTAIN_MAMA, "FL", "Florida")
        self.assertFalse(decision.ships)
        self.assertIsNone(decision.composition)
        self.assertIn("Castanea dentata", {r.botanical for r in decision.refused})
        self.assertIn("Florida", decision.block_message)
        self.assertIn("American Chestnut", decision.block_message)

    def test_outcome_ignores_the_bundle_botanical_string(self):
        # The defect GOL-2952 fixes: a copy edit to the bundle's grove_botanical_name
        # could silently flip compliance. evaluate_bundle_for_state takes ONLY the
        # declared components and never a bundle-level botanical string, so the
        # refusal is driven by the declared Castanea regardless of what any string
        # elsewhere says. Same components, same outcome, every time.
        first = bs.evaluate_bundle_for_state(self.MOUNTAIN_MAMA, "FL", "Florida")
        again = bs.evaluate_bundle_for_state(list(self.MOUNTAIN_MAMA), "FL", "Florida")
        self.assertEqual(first.ships, again.ships)
        self.assertFalse(first.ships)

    def test_unrestricted_bundle_ships_to_every_destination(self):
        # A bundle of only unrestricted taxa ships everywhere. A refusal can ONLY
        # occur in REGULATED_STATES (every other state has no carve-out at all), so
        # iterating all of those plus non-regulated reps proves it ships to all 32
        # green destinations — none of these taxa carry any carve-out.
        for state in sorted(bs.plant_compliance.REGULATED_STATES) + ["TN", "NC"]:
            decision = bs.evaluate_bundle_for_state(self.ALL_CLEAR, state, state)
            self.assertTrue(decision.ships, f"all-clear bundle should ship to {state}")
            self.assertEqual(decision.refused, ())
            self.assertIsNotNone(decision.composition)

    def test_heirloom_fruit_ships_green_but_refuses_latent_non_green_ca(self):
        # Persimmon's only carve-out is into CA, which is NOT a green destination.
        # The bundle ships to the green regulated states (FL/IN/OH/WI) and refuses
        # into CA — proving the gate reads the DECLARED component's own carve-out
        # map, not a bundle string, and doesn't over-block green states.
        for green in ("FL", "IN", "OH", "WI", "TN"):
            self.assertTrue(
                bs.evaluate_bundle_for_state(self.HEIRLOOM_FRUIT, green, green).ships,
                f"Heirloom Fruit should ship to green state {green}",
            )
        ca = bs.evaluate_bundle_for_state(self.HEIRLOOM_FRUIT, "CA", "California")
        self.assertFalse(ca.ships)
        self.assertIn("American Persimmon", {r.label for r in ca.refused})

    def test_dogwood_bundle_ships_with_approved_substitute_not_refused(self):
        # A restricted component WITH a board-approved clearing swap ships (it is not
        # refused): the dogwood in a FL bundle substitutes to serviceberry and the
        # effective composition rides back for the packing slip / PDP disclosure.
        decision = bs.evaluate_bundle_for_state(APPROVED_MIX, "FL", "Florida")
        self.assertTrue(decision.ships)
        self.assertEqual(decision.refused, ())
        botanicals = {c["botanical"] for c in decision.composition["components"]}
        self.assertIn("Amelanchier canadensis", botanicals)
        self.assertNotIn("Cornus florida", botanicals)

    def test_refusal_message_names_multiple_components(self):
        decision = bs.evaluate_bundle_for_state(CHESTNUT_LINE, "OR", "Oregon")
        self.assertFalse(decision.ships)
        labels = {r.label for r in decision.refused}
        self.assertEqual(labels, {"American Chestnut", "American Plum"})
        self.assertIn("American Chestnut", decision.block_message)
        self.assertIn("American Plum", decision.block_message)


if __name__ == "__main__":
    unittest.main()
