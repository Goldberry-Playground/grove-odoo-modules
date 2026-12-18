"""Pure tests for the live shipping-rate feed builder (GOL-952).

``rate_feed()`` is what the ``/grove/api/v1/shipping/rates`` controller serves.
Like the engine it reads from, it is pure Python (no Odoo, no DB), so these are
plain unittest cases loaded by file path — the same pattern as
``test_shipping_zones.py``. The contract: the feed exposes exactly the in-memory
table checkout prices with, plus the authoritative green-list zone map, in the
shape the frontend ``resolveRateTable`` drops in unchanged.
"""

import datetime
import importlib.util
import json
import os
import unittest

_MODULE_PATH = os.path.join(os.path.dirname(__file__), "..", "models", "shipping_zones.py")
_spec = importlib.util.spec_from_file_location("grove_shipping_zones_feed", _MODULE_PATH)
sz = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sz)


class RateFeedTests(unittest.TestCase):
    def setUp(self):
        self.feed = sz.rate_feed()

    def test_top_level_shape(self):
        self.assertEqual(
            set(self.feed),
            {
                "schema",
                "zones",
                "zone_by_state",
                "green_states",
                "packing",
                "calendar",
                "compliance",
                "bundle_substitution",
            },
        )
        self.assertEqual(self.feed["schema"], 2)

    def test_compliance_block_present(self):
        # Per-product carve-out map (GOL-2132) rides the same feed as the green
        # list so the storefront PDP notice reads one source of truth.
        compliance = self.feed["compliance"]
        self.assertEqual(compliance["schema"], 2)
        self.assertIn("castanea", compliance["carve_outs"])
        self.assertIn("regulated_states", compliance)

    def test_compliance_consult_deferral_absent_when_not_injected(self):
        # GOL-3055: rate_feed() stays DB-free — without the controller injecting
        # the armed state (pure tests, rate-check scripts), the key is omitted,
        # which the storefront reads as the safe cautious default.
        self.assertNotIn("consult_deferral_enabled", self.feed["compliance"])

    def test_compliance_consult_deferral_passed_through(self):
        # GOL-3055: the controller computes the armed state and injects it; the
        # feed surfaces it verbatim on the compliance block for the storefront.
        self.assertTrue(sz.rate_feed(consult_deferral_enabled=True)["compliance"]["consult_deferral_enabled"])
        self.assertFalse(sz.rate_feed(consult_deferral_enabled=False)["compliance"]["consult_deferral_enabled"])

    def test_bundle_substitution_block_present(self):
        # Per-state bundle substitute map (GOL-2237) rides the same feed so the
        # PDP computes the effective bundle composition from one source of truth.
        substitution = self.feed["bundle_substitution"]
        self.assertEqual(substitution["schema"], 1)
        # Only board-approved swaps ride the feed (GOL-2952): morus alba -> red
        # mulberry (declared-only, GOL-4330) as a schema-1 object, and cornus ->
        # an ordered native list. The unapproved chestnut/plum swaps are refusals,
        # so they are absent here (the PDP shows them blocked via carve_outs).
        self.assertEqual(substitution["substitutes"]["morus alba"]["botanical"], "Morus rubra")
        self.assertTrue(substitution["substitutes"]["morus alba"]["require_declared"])
        self.assertEqual(substitution["substitutes"]["cornus"][0]["label"], "Serviceberry")
        self.assertNotIn("castanea", substitution["substitutes"])
        self.assertNotIn("prunus", substitution["substitutes"])

    def test_zones_mirror_engine_table(self):
        # The feed must serve exactly what compute_shipping_rate prices with.
        self.assertEqual(self.feed["zones"], sz.ZONE_RATES)

    def test_zone_shape_matches_rates_json(self):
        # Same structure as data/shipping_rates.json: zone -> box -> {"base": <num>}.
        for zone, boxes in self.feed["zones"].items():
            self.assertIn(zone, sz.RATE_ZONE_IDS)
            for box_id, rule in boxes.items():
                # Zone rows span BOTH catalogs (bareroot + potted, GOL-2031).
                self.assertIn(box_id, sz.shipping_boxes.known_box_ids())
                self.assertIsInstance(rule.get("base"), (int, float))

    def test_packing_metadata_mirrors_box_catalog(self):
        # The frontend must be able to replay pack_order exactly: dims +
        # capacities per box, the length classes, modes, and dormancy window.
        packing = self.feed["packing"]
        self.assertEqual(set(packing["boxes"]), set(sz.shipping_boxes.BOXES))
        for box_id, box in packing["boxes"].items():
            src = sz.shipping_boxes.BOXES[box_id]
            self.assertEqual(box["length"], src["length"])
            self.assertEqual(box["capacity"], src["capacity"])
            # GOL-3201: the billable weight the quote is priced at + whether it
            # is calibrated (verified) or conservative (unverified).
            self.assertEqual(box["billable_weight_lb"], sz.shipping_boxes.representative_billable_lb(box_id))
            self.assertEqual(box["weight_basis"], sz.shipping_boxes.weight_basis(box_id))
            self.assertIn(box["weight_basis"], ("verified", "unverified"))
        self.assertEqual(packing["length_classes"], list(sz.shipping_boxes.LENGTH_CLASSES))
        self.assertEqual(packing["modes"], list(sz.shipping_boxes.MODES))
        # dormant_window was replaced by the top-level per-zone calendar (GOL-1172).
        self.assertNotIn("dormant_window", packing)

    def test_packing_potted_boxes_mirror_catalog(self):
        # GOL-3346: the PDP estimator reads peat & bagged trees-per-box from the
        # feed's packing.potted_boxes (never hard-codes 5 / 10), so the block
        # must mirror POTTED_BOXES exactly — dims + a single-number capacity (no
        # season mode, unlike bareroot boxes' {dormant, leafed} dict).
        potted = self.feed["packing"]["potted_boxes"]
        self.assertEqual(set(potted), set(sz.shipping_boxes.POTTED_BOXES))
        for box_id, box in potted.items():
            src = sz.shipping_boxes.POTTED_BOXES[box_id]
            self.assertEqual(box["length"], src["length"])
            self.assertEqual(box["width"], src["width"])
            self.assertEqual(box["height"], src["height"])
            self.assertEqual(box["capacity"], src["capacity"])
            self.assertIsInstance(box["capacity"], int)
        # The expected peat & bagged counts the storefront renders: 5 / 10.
        self.assertEqual(potted["p24x10x4"]["capacity"], 5)
        self.assertEqual(potted["p24x10x6"]["capacity"], 10)

    def test_calendar_block_is_per_usda_zone(self):
        # GOL-1172/1177: the feed carries the annual, per-USDA-zone shipping
        # calendar (real Arbor Day windows) the frontend resolves
        # (date, usdaZone) -> shippable mode against, plus the weather advisory.
        cal = self.feed["calendar"]
        self.assertEqual(
            set(cal),
            {
                "served_usda_range",  # GOL-2957: [min, max] zones the green list covers
                "preorder_open",
                "leafed_window",
                "fulfillment_days",
                "approximate",
                "weather_hold_note",
                "zones",
                "resolved",  # GOL-1386: per-zone server-resolved mode
                "pickup_waves",  # 2026-10-07: fixed farm-pickup fall schedule
            },
        )
        # GOL-2957: the green list spans USDA zones 3-10 (derived from the
        # green-filtered PHZM matrix), NOT the full 2-10 the calendar configures.
        self.assertEqual(cal["served_usda_range"], [3, 10])
        # Global preorder-open switch dates: fall Aug 15, spring Nov 1.
        self.assertEqual(cal["preorder_open"], {"fall": [8, 15], "spring": [11, 1]})
        self.assertEqual(cal["fulfillment_days"], [5, 10])
        # Advisory (GOL-1177): approximate by default, no active weather hold.
        self.assertTrue(cal["approximate"])
        self.assertIsNone(cal["weather_hold_note"])
        # Keyed to USDA hardiness zones 2-10 (strings), each with fall + spring
        # windows and their (nullable) order deadlines.
        self.assertEqual(set(cal["zones"]), {str(z) for z in range(2, 11)})
        for zw in cal["zones"].values():
            self.assertEqual(set(zw), {"fall", "spring", "fall_order_deadline", "spring_order_deadline"})
            self.assertEqual(len(zw["fall"]), 2)
        # Real chart values for a sampled cold + warm zone.
        self.assertEqual(cal["zones"]["2"]["fall"], [[11, 2], [11, 13]])
        self.assertEqual(cal["zones"]["8"]["spring"], [[3, 1], [4, 15]])
        self.assertEqual(cal["zones"]["8"]["spring_order_deadline"], [2, 22])

    def test_calendar_override_flows_through_feed(self):
        # An admin override (the system parameter) narrows a single zone's fall
        # window + adds a weather hold, without a code change; rest keep defaults.
        override = {"zones": {"6": {"fall": [[9, 20], [10, 5]]}}, "weather_hold_note": "Frost hold"}
        feed = sz.rate_feed(override)
        self.assertEqual(feed["calendar"]["zones"]["6"]["fall"], [[9, 20], [10, 5]])
        self.assertEqual(feed["calendar"]["zones"]["7"]["fall"], [[11, 9], [11, 26]])  # real default
        self.assertEqual(feed["calendar"]["weather_hold_note"], "Frost hold")

    def test_resolved_block_matches_resolver_verbatim(self):
        # GOL-1386: calendar.resolved carries, per USDA zone, the exact mode /
        # ship_timing / ship_window / order_deadline resolve_fulfillment computes
        # for the request-time `today`, so the frontend never re-derives the
        # backend state machine. Assert the block IS the resolver, key by key.
        sc = sz.shipping_calendar
        today = datetime.date(2026, 4, 1)  # inside several zones' spring window
        feed = sz.rate_feed(None, today)
        resolved = feed["calendar"]["resolved"]
        self.assertEqual(set(resolved), {str(z) for z in range(2, 11)})
        self.assertEqual(resolved["6"]["waves"][0]["wave"], "fall")
        cal = sc.default_calendar()
        for z in range(2, 11):
            expected = sc.resolve_fulfillment(z, today, cal)
            entry = resolved[str(z)]
            self.assertEqual(
                set(entry),
                {"mode", "season", "ship_timing", "ship_window", "order_deadline", "fulfillment_days", "waves"},
            )
            for key in entry:
                if key == "waves":
                    continue
                self.assertEqual(entry[key], expected[key], f"zone {z} key {key}")
            # Advisory fields are calendar-wide, never duplicated per zone.
            self.assertNotIn("approximate", entry)
            self.assertNotIn("weather_hold_note", entry)

    def test_pickup_waves_in_calendar_block(self):
        # Josh 2026-10-07: the storefront renders farm-pickup waves from the feed.
        feed = sz.rate_feed(None, datetime.date(2026, 10, 16))
        waves = {w["wave"]: w for w in feed["calendar"]["pickup_waves"]}
        self.assertEqual(waves["fall"]["ship_window"], [[10, 20], [10, 31]])
        self.assertEqual(waves["fall"]["order_by"], [10, 15])
        self.assertFalse(waves["fall"]["open"])
        self.assertEqual(waves["fall"]["reason"], "deadline_passed")
        self.assertTrue(waves["spring"]["open"])
        self.assertEqual(waves["spring"]["order_by"], [3, 29])
        json.dumps(feed)

    def test_resolved_is_json_serializable(self):
        # The whole feed (resolved block included) must round-trip through JSON —
        # ship_window is a list of ISO strings, order_deadline an ISO string,
        # never a date object.
        feed = sz.rate_feed(None, datetime.date(2026, 12, 20))
        json.dumps(feed)  # raises TypeError on any un-serializable value

    def test_resolved_reflects_calendar_override(self):
        # An admin override that shifts a zone's window must flow into resolved:
        # on a date inside the overridden fall window the zone resolves in-window
        # to the overridden dates, not the built-in ones.
        override = {"zones": {"6": {"fall": [[9, 20], [10, 5]]}}}
        today = datetime.date(2026, 9, 25)  # inside the overridden fall window
        entry = sz.rate_feed(override, today)["calendar"]["resolved"]["6"]
        self.assertEqual(entry["mode"], "bareroot-in-window")
        self.assertEqual(entry["season"], "fall")
        self.assertEqual(entry["ship_window"], ["2026-09-20", "2026-10-05"])

    def test_resolved_defaults_today_when_omitted(self):
        # Callers that only want the rate table need not pass `today`; the block
        # is still present and fully populated (resolved against date.today()).
        resolved = sz.rate_feed()["calendar"]["resolved"]
        self.assertEqual(set(resolved), {str(z) for z in range(2, 11)})
        for entry in resolved.values():
            self.assertIsNotNone(entry["mode"])

    def test_zone_by_state_is_authoritative_green_list(self):
        # The zone->state map IS the compliance gate; it must equal the engine's
        # map and cover the 32 green states exactly.
        self.assertEqual(self.feed["zone_by_state"], sz.ZONE_BY_STATE)
        self.assertEqual(set(self.feed["zone_by_state"]), set(sz.GREEN_STATES))
        self.assertEqual(self.feed["green_states"], sorted(sz.GREEN_STATES))

    def test_every_green_state_prices(self):
        # Eligibility parity: every state the feed lists as green must resolve to
        # a zone that has a priced rule, so the frontend never offers a state the
        # backend can't price.
        for state, zone in self.feed["zone_by_state"].items():
            self.assertIn(zone, self.feed["zones"])
            self.assertIsNotNone(sz.single_tree_rate(state, 20, "leafed"))

    def test_returned_dict_is_decoupled_copy(self):
        # Mutating the feed must never corrupt the engine's live tables.
        self.feed["zones"]["zone_1"]["p24x10x4"]["base"] = 9999
        self.feed["zone_by_state"]["WV"] = "zone_5"
        fresh = sz.rate_feed()
        self.assertNotEqual(fresh["zones"]["zone_1"]["p24x10x4"]["base"], 9999)
        self.assertEqual(fresh["zone_by_state"]["WV"], "zone_1")


if __name__ == "__main__":
    unittest.main()
