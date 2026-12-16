"""Tests for the per-state bundle component substitution engine (GOL-2237).

``models/bundle_substitution.py`` is pure Python (it only reaches into the
equally pure ``plant_compliance``), so these are plain ``unittest`` cases with
no DB — they run under both Odoo's ``--test-enable`` runner and standalone
pytest. Both modules are loaded by file path so importing never drags in the
Odoo addon package.

The substitution is compliance-critical in the other direction from the block
gate: a wrong entry either ships a restricted component into a prohibiting state
(under the "bundles ship everywhere" banner) or drops a legal component. These
tests pin the ratified Remembrance Grove behaviour — FL swaps chestnut only,
WA/OR swap chestnut + American plum — the substitute-safety invariant, and the
two easy regressions: the non-native jujube flipping ``all_native`` for WA/OR,
and the loud failure when a blocked component has no substitute.
"""

import importlib.util
import os
import unittest
from unittest import mock

_MODULE_PATH = os.path.join(os.path.dirname(__file__), "..", "models", "bundle_substitution.py")
_spec = importlib.util.spec_from_file_location("grove_bundle_substitution", _MODULE_PATH)
bs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bs)


# The ratified Remembrance Grove default composition: five natives, incl. the two
# taxa that carry carve-outs (Castanea, Prunus). The other three are unrestricted
# everywhere, so they must never be swapped in any test below.
REMEMBRANCE = [
    ("Castanea dentata", "American Chestnut"),
    ("Prunus americana", "American Plum"),
    ("Asimina triloba", "Pawpaw"),
    ("Amelanchier canadensis", "Serviceberry"),
    ("Cercis canadensis", "Eastern Redbud"),
]


class TestSubstituteData(unittest.TestCase):
    def test_every_substitute_clears_the_states_it_serves(self):
        # A substitute is only valid if it itself ships to every state where the
        # taxon it replaces is blocked — otherwise the swap just moves the block.
        self.assertEqual(bs.validate_substitutes(), [])

    def test_feed_shape(self):
        feed = bs.substitution_feed()
        self.assertEqual(feed["schema"], 1)
        self.assertEqual(feed["substitutes"]["castanea"]["botanical"], "Carya ovata")
        self.assertTrue(feed["substitutes"]["castanea"]["native"])
        self.assertFalse(feed["substitutes"]["prunus"]["native"])


class TestSwapsForState(unittest.TestCase):
    def test_default_state_needs_no_swaps(self):
        # TN is green and regulates none of the five taxa.
        self.assertEqual(bs.swaps_for_state(REMEMBRANCE, "TN"), [])

    def test_florida_swaps_chestnut_only(self):
        swaps = bs.swaps_for_state(REMEMBRANCE, "FL")
        self.assertEqual(len(swaps), 1)
        self.assertEqual(swaps[0].original_botanical, "Castanea dentata")
        self.assertEqual(swaps[0].substitute_botanical, "Carya ovata")
        self.assertEqual(swaps[0].substitute_label, "Shagbark Hickory")
        self.assertTrue(swaps[0].substitute_native)

    def test_washington_and_oregon_swap_chestnut_and_plum(self):
        for state in ("WA", "OR"):
            swaps = bs.swaps_for_state(REMEMBRANCE, state)
            by_original = {sw.original_botanical: sw for sw in swaps}
            self.assertEqual(set(by_original), {"Castanea dentata", "Prunus americana"}, state)
            self.assertEqual(by_original["Castanea dentata"].substitute_label, "Shagbark Hickory", state)
            self.assertEqual(by_original["Prunus americana"].substitute_botanical, "Ziziphus jujuba", state)

    def test_unparseable_component_is_left_alone(self):
        components = [("", "Mystery Filler"), ("Castanea dentata", "American Chestnut")]
        swaps = bs.swaps_for_state(components, "FL")
        self.assertEqual(len(swaps), 1)
        self.assertEqual(swaps[0].original_botanical, "Castanea dentata")

    def test_blocked_component_without_substitute_fails_loud(self):
        # Cornus (dogwood) is blocked into FL but no substitute is defined — the
        # "ships everywhere" promise can't be kept, so we fail loud, not silently.
        with self.assertRaises(bs.UnsatisfiableSubstitution):
            bs.swaps_for_state([("Cornus florida", "Flowering Dogwood")], "FL")


class TestDestinationAwareSubstitute(unittest.TestCase):
    """GOL-2975 AC#3 — substitute selection must be destination-aware.

    The substitute map is keyed by offending taxon alone, so a substitute can
    carry its own carve-out that overlaps the destination. The engine must never
    silently swap one blocked taxon for another that is itself blocked there; it
    fails loud so the GOL-2952 item-2 policy switch can decide block-vs-disclose.
    """

    def test_substitute_blocked_at_destination_is_not_silently_swapped(self):
        # Construct the structural bug: map Castanea's substitute to a taxon that
        # is ITSELF blocked at the destination. At FL both castanea and cornus are
        # blocked (plant_compliance.CARVE_OUTS), so a castanea->Cornus substitute
        # shipping to FL would move the block, not clear it.
        poisoned = {"castanea": bs.Substitute("Cornus florida", "Flowering Dogwood", native=True)}
        with mock.patch.dict(bs.SUBSTITUTES, poisoned, clear=False):
            with self.assertRaises(bs.UnsatisfiableSubstitution):
                bs.swaps_for_state([("Castanea dentata", "American Chestnut")], "FL")

    def test_no_swap_is_emitted_when_substitute_is_blocked(self):
        # Beyond raising: assert no partial ComponentSwap to the blocked substitute
        # leaks out — a silent swap is the exact failure mode this guards against.
        poisoned = {"castanea": bs.Substitute("Cornus florida", "Flowering Dogwood", native=True)}
        with mock.patch.dict(bs.SUBSTITUTES, poisoned, clear=False):
            try:
                bs.swaps_for_state([("Castanea dentata", "American Chestnut")], "FL")
            except bs.UnsatisfiableSubstitution:
                pass
            else:
                self.fail("expected UnsatisfiableSubstitution, got a silent swap")

    def test_compliant_substitute_still_swaps_at_the_same_destination(self):
        # Guard must not over-fire: the real Castanea->Carya ovata map clears FL
        # (Carya is only blocked AZ/NM), so the swap still happens as before.
        swaps = bs.swaps_for_state([("Castanea dentata", "American Chestnut")], "FL")
        self.assertEqual(len(swaps), 1)
        self.assertEqual(swaps[0].substitute_botanical, "Carya ovata")

    def test_unparseable_substitute_fails_loud(self):
        # A substitute whose botanical can't be parsed can't be verified against
        # the gate, so it must fail loud rather than ship unverified.
        poisoned = {"castanea": bs.Substitute("", "Mystery Filler", native=True)}
        with mock.patch.dict(bs.SUBSTITUTES, poisoned, clear=False):
            with self.assertRaises(bs.UnsatisfiableSubstitution):
                bs.swaps_for_state([("Castanea dentata", "American Chestnut")], "FL")


class TestEffectiveComposition(unittest.TestCase):
    def test_default_composition_is_untouched_and_all_native(self):
        comp = bs.effective_composition(REMEMBRANCE, "TN")
        self.assertEqual([c["botanical"] for c in comp["components"]], [b for b, _ in REMEMBRANCE])
        self.assertFalse(any(c["substituted"] for c in comp["components"]))
        self.assertTrue(comp["all_native"])

    def test_florida_swaps_chestnut_keeps_plum_stays_native(self):
        comp = bs.effective_composition(REMEMBRANCE, "FL")
        by_botanical = {c["botanical"]: c for c in comp["components"]}
        self.assertIn("Carya ovata", by_botanical)
        self.assertNotIn("Castanea dentata", by_botanical)
        self.assertIn("Prunus americana", by_botanical)  # plum kept — Prunus clears FL
        self.assertTrue(by_botanical["Carya ovata"]["substituted"])
        self.assertEqual(by_botanical["Carya ovata"]["replaces_label"], "American Chestnut")
        self.assertTrue(comp["all_native"])  # hickory is native, so the claim holds

    def test_oregon_swaps_both_and_drops_native_claim(self):
        comp = bs.effective_composition(REMEMBRANCE, "OR")
        botanicals = {c["botanical"] for c in comp["components"]}
        self.assertIn("Carya ovata", botanicals)
        self.assertIn("Ziziphus jujuba", botanicals)
        self.assertNotIn("Castanea dentata", botanicals)
        self.assertNotIn("Prunus americana", botanicals)
        self.assertFalse(comp["all_native"])  # jujube isn't NA-native -> soften copy


class TestPackingSlipNote(unittest.TestCase):
    def test_no_swaps_is_empty(self):
        self.assertEqual(bs.packing_slip_note([], "Tennessee"), "")

    def test_note_names_substitute_and_original(self):
        swaps = bs.swaps_for_state(REMEMBRANCE, "OR")
        note = bs.packing_slip_note(swaps, "Oregon")
        self.assertIn("Oregon", note)
        self.assertIn("Shagbark Hickory", note)
        self.assertIn("IN PLACE OF", note)
        self.assertIn("American Chestnut", note)
        self.assertIn("Jujube", note)


if __name__ == "__main__":
    unittest.main()
