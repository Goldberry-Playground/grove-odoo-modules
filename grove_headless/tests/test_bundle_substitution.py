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

  * Morus alba (white mulberry) -> red mulberry — APPROVED, declared-only
    (GOL-4330: only stock declared ``Morus rubra`` satisfies it).
  * Cornus (dogwood) -> first of an ordered native list that clears — APPROVED.
  * Castanea (chestnut) and Prunus (plum/peach) -> swaps DESIGNED but NOT
    approved, so a bundle carrying them REFUSES into their restricted states
    (``UnsatisfiableSubstitution``), keeping the GOL-2951 interim safeguard.

plus the declared-only stock rule, the substitute-safety invariant, and the
destination-aware guard.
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

    def test_feed_publishes_only_approved_swaps_in_schema1_shape(self):
        # Schema 1 is preserved (GOL-4330): single approved swap -> object with
        # require_declared surfaced; multi-candidate swap -> ordered list. Only
        # board-approved swaps ride the feed (GOL-2952) — the unapproved
        # chestnut/plum swaps are refusals, absent here (the PDP shows them as
        # blocked via compliance.carve_outs).
        feed = bs.substitution_feed()
        self.assertEqual(feed["schema"], 1)
        subs = feed["substitutes"]
        self.assertEqual(set(subs), {"morus alba", "cornus"})
        self.assertNotIn("castanea", subs)
        self.assertNotIn("prunus", subs)
        # Single approved swap keeps the schema-1 OBJECT shape, declared-only.
        self.assertEqual(
            subs["morus alba"],
            {"botanical": "Morus rubra", "label": "Red Mulberry", "native": True, "require_declared": True},
        )
        # Multi-candidate swap is an ORDERED list, board order.
        self.assertEqual(
            [o["botanical"] for o in subs["cornus"]],
            ["Amelanchier canadensis", "Cephalanthus occidentalis", "Lindera benzoin", "Viburnum", "Cercis canadensis"],
        )
        self.assertEqual(subs["cornus"][0]["label"], "Serviceberry")
        # No stray require_declared leaks onto a genus-match candidate.
        self.assertNotIn("require_declared", subs["cornus"][0])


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
        for state in ("IN", "OH", "WI"):
            self.assertEqual(bs.swaps_for_state([("Morus rubra", "Red Mulberry")], state), [], state)

    def test_unparseable_component_is_left_alone(self):
        components = [("", "Mystery Filler"), ("Cornus florida", "Flowering Dogwood")]
        swaps = bs.swaps_for_state(components, "FL")
        self.assertEqual(len(swaps), 1)
        self.assertEqual(swaps[0].original_botanical, "Cornus florida")


class TestDeclaredOnlyMulberry(unittest.TestCase):
    """GOL-4330 AC#3 — a generic/undeclared mulberry never satisfies Morus rubra.

    ``satisfies`` is the canonical reader of ``require_declared`` for the resolver
    that maps an approved swap to concrete stock. The destination-clearing engine
    (``swaps_for_state``) does not consult it — this is a stock-resolution rule.
    """

    def _red_mulberry_candidate(self):
        # Sanity: the feed flags the swap declared-only, and the candidate carries it.
        self.assertTrue(bs.substitution_feed()["substitutes"]["morus alba"]["require_declared"])
        cand = bs.SUBSTITUTES["morus alba"].candidates[0]
        self.assertTrue(cand.require_declared)
        return cand

    def test_only_declared_rubra_satisfies(self):
        cand = self._red_mulberry_candidate()
        self.assertTrue(bs.satisfies(cand, "Morus rubra"))
        self.assertTrue(bs.satisfies(cand, "Morus rubra 'Illinois Everbearing'"))  # cultivar ignored

    def test_generic_or_undeclared_mulberry_never_satisfies(self):
        cand = self._red_mulberry_candidate()
        self.assertFalse(bs.satisfies(cand, "Morus"))  # bare genus — undeclared species
        self.assertFalse(bs.satisfies(cand, "Morus alba"))  # declared WHITE, not red
        self.assertFalse(bs.satisfies(cand, "mulberry"))  # common name, wrong genus
        self.assertFalse(bs.satisfies(cand, ""))  # empty
        self.assertFalse(bs.satisfies(cand, None))  # missing

    def test_non_declared_substitute_matches_at_genus_resolution(self):
        # A candidate without require_declared (the dogwood swaps) is satisfied by
        # any product of its genus — genus-granularity, the pre-GOL-4330 contract.
        serviceberry = bs.SUBSTITUTES["cornus"].candidates[0]
        self.assertFalse(serviceberry.require_declared)
        self.assertTrue(bs.satisfies(serviceberry, "Amelanchier"))
        self.assertTrue(bs.satisfies(serviceberry, "Amelanchier laevis"))
        self.assertFalse(bs.satisfies(serviceberry, "Viburnum dentatum"))  # wrong genus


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


class TestBlockedWithNoRule(unittest.TestCase):
    def test_blocked_component_without_any_rule_fails_loud(self):
        # Carya (hickory) is blocked into AZ/NM but has no substitute rule at all —
        # the "ships everywhere" promise can't be kept, so we fail loud. (Distinct
        # from the unapproved-swap refusal, which has a rule but approved=False.)
        with self.assertRaises(bs.UnsatisfiableSubstitution):
            bs.swaps_for_state([("Carya ovata", "Shagbark Hickory")], "AZ")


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


if __name__ == "__main__":
    unittest.main()
