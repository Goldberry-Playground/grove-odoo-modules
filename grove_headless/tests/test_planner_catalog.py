"""Planner catalog feed GET /grove/api/v1/planner/catalog (GOL-3379, §B).

Two layers, both DB tests (Odoo runner only):

* ``TestPlannerCatalogSerializer`` drives the row serializers directly, so the
  blank conventions, the carve-out ``blocked_states`` lookup (including the Morus
  alba vs rubra split), the ``grove_compliance_exempt`` empty case, the
  unparseable-botanical fail-safe and the substitute-id resolution are pinned on
  plain records without standing up a website.
* ``TestPlannerCatalogFeed`` drives the HTTP route end to end: ready/published
  filtering, the cache header, the green-list ``states``/``state_zones``, the
  in-catalog substitute resolution and the bundle shape.

The pure genus/``blocked_states`` helpers and the STATE_ZONE_BANDS coverage also
have fast, DB-free coverage in test_plant_compliance.py / test_shipping_zones.py.
"""

import json
from datetime import date

from odoo.addons.grove_headless.controllers.main import (
    FOOD_FOREST_PACKAGES_CATEGORY,
    _image_unique_map,
    _planner_potted_only_dropped,
    _planner_tier,
    _serialize_planner_plant,
)
from odoo.addons.grove_headless.models.plant_compliance import REGULATED_STATES
from odoo.addons.grove_headless.models.shipping_zones import GREEN_STATES, STATE_ZONE_BANDS
from odoo.tests import TransactionCase, tagged
from odoo.tests.common import HttpCase

from .common import GroveTaxFixtureMixin

# A fully listing-complete plant (mirrors test_planner_facts._COMPLETE_VALS). No
# planner facts set, so it is complete but not yet planner-ready.
_COMPLETE_VALS = {
    "grove_botanical_name": "Malus domestica",
    "grove_zone_min": 4,
    "grove_zone_max": 8,
    "grove_layer": "canopy",
    "grove_sun": "full",
    "grove_mature_size": "15–20 ft",
    "grove_mature_spread": "12–15 ft",
    "grove_spacing": "15 ft",
    "grove_soil": "well-drained loam",
    "grove_pollination": "Needs a second variety",
    "grove_years_to_fruit": "3–5 years",
    "grove_chill_hours": "800–1000",
    "description_ecommerce": "<p>A hardy heirloom apple for the food forest.</p>",
    "website_description": "<p>Plant in full sun; water weekly the first year.</p>",
    "grove_guide_ready": True,
    "grove_facts_reviewed": True,
}

# The scoreable facts that lift a complete plant to planner-ready.
_READY_VALS = {
    "grove_years_to_fruit_min": 4,
    "grove_pollination_min": 2,
    "grove_harvest_months": "9,10,11",
    # Role and succession now also gate readiness (GOL-3548 §A).
    "grove_planner_role": "anchor",
    "grove_succession": "long",
}


@tagged("grove_headless", "post_install", "-at_install")
class TestPlannerCatalogSerializer(GroveTaxFixtureMixin, TransactionCase):
    def setUp(self):
        super().setUp()
        self.trees = self.env.ref("grove_headless.categ_trees")
        self.Template = self.env["product.template"]

    def _plant(self, **overrides):
        vals = {"name": "Serializer Plant", "type": "consu", "categ_id": self.trees.id, "list_price": 12.0}
        vals.update(overrides)
        return self.Template.create(vals)

    def test_blocked_states_match_carve_outs_per_genus(self):
        cases = {
            "Diospyros virginiana": ["CA"],
            "Castanea mollissima": ["FL", "OR", "WA"],
            "Morus alba 'Maple Leaf'": ["IN", "OH", "WI"],  # species-level block
            "Morus rubra": [],  # red mulberry is clean — the alba/rubra split
            "Malus domestica": [],  # unrestricted genus
        }
        for botanical, expected in cases.items():
            plant = self._plant(grove_botanical_name=botanical)
            row = _serialize_planner_plant(plant, {}, has_stock_field=False)
            self.assertEqual(row["blocked_states"], expected, botanical)
            self.assertEqual(row["genus"], botanical.split()[0].lower(), botanical)

    def test_image_unique_passes_through_and_defaults_none(self):
        # The feed resolves the per-page image_unique map and hands each row its
        # token (GOL-3950); omitted, the row still carries the key as None.
        plant = self._plant(grove_botanical_name="Malus domestica")
        self.assertIsNone(_serialize_planner_plant(plant, {}, has_stock_field=False)["image_unique"])
        row = _serialize_planner_plant(plant, {}, has_stock_field=False, image_unique="tok-123")
        self.assertEqual(row["image_unique"], "tok-123")

    def test_image_unique_map_resolves_plant_photo(self):
        # 2x2 opaque PNG — any real image gives the row a non-empty token.
        png = b"iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGPgEpEDIgYIBQAGTgDxOGMygQAAAABJRU5ErkJggg=="
        plant = self._plant(grove_botanical_name="Malus domestica", image_1920=png)
        token = _image_unique_map("product.template", plant).get(plant.id)
        self.assertTrue(token)

    def test_compliance_exempt_empties_blocked_states(self):
        plant = self._plant(grove_botanical_name="Castanea mollissima", grove_compliance_exempt=True)
        row = _serialize_planner_plant(plant, {}, has_stock_field=False)
        self.assertEqual(row["blocked_states"], [])

    def test_unparseable_botanical_yields_regulated_set(self):
        for botanical in ("", "123 mystery"):
            plant = self._plant(grove_botanical_name=botanical)
            row = _serialize_planner_plant(plant, {}, has_stock_field=False)
            self.assertEqual(row["blocked_states"], sorted(REGULATED_STATES), repr(botanical))
            self.assertIsNone(row["genus"])

    def test_blank_conventions_no_false_where_none(self):
        # A plant with only a botanical name: every unset typed fact must be the
        # blank sentinel (None / [] / bool), never a stray JSON False.
        plant = self._plant(grove_botanical_name="Malus domestica")
        row = _serialize_planner_plant(plant, {}, has_stock_field=False)
        for key in (
            "zone_min",
            "zone_max",
            "wildlife_value",
            "layer",
            "years_to_fruit_min",
            "pollination_min",
            "substitute_id",
        ):
            self.assertIsNone(row[key], key)
        self.assertEqual(row["harvest_months"], [])
        for flag in ("wet", "poor_soil", "shade"):
            self.assertIsInstance(row["tolerates"][flag], bool)
        # No False anywhere a None is expected, and the row round-trips as JSON.
        for key in ("genus", "layer", "zone_min", "wildlife_value", "substitute_id"):
            self.assertIsNot(row[key], False, key)
        json.dumps(row)

    def test_harvest_months_parsed_to_int_list(self):
        plant = self._plant(grove_botanical_name="Malus domestica", grove_harvest_months="9, 10 ,11")
        row = _serialize_planner_plant(plant, {}, has_stock_field=False)
        self.assertEqual(row["harvest_months"], [9, 10, 11])

    def test_variant_id_and_price_default_to_sole_variant(self):
        # A single-variant template: the planner line adds its only variant, and
        # both price keys mirror the (equal) template list price.
        plant = self._plant(grove_botanical_name="Malus domestica", list_price=18.5)
        row = _serialize_planner_plant(plant, {}, has_stock_field=False)
        self.assertEqual(row["variant_id"], plant.product_variant_id.id)
        self.assertEqual(row["variant_price"], 18.5)
        self.assertEqual(row["price"], 18.5)

    def test_variant_id_prefers_the_tier_matching_variant_and_its_price(self):
        # A bareroot-tier tree sold in Bareroot + Potted formats, with a price
        # bump on the Bareroot option: the planner line adds the Bareroot variant
        # (effective tier == template tier), and both ``price`` and
        # ``variant_price`` quote THAT variant's lst_price — not the template list
        # price — so the cart line and planner subtotal agree with checkout.
        fmt = self.env["product.attribute"].create({"name": "Format", "create_variant": "always"})
        v_potted = self.env["product.attribute.value"].create({"name": "Potted", "attribute_id": fmt.id})
        v_bareroot = self.env["product.attribute.value"].create({"name": "Bareroot", "attribute_id": fmt.id})
        plant = self._plant(
            grove_botanical_name="Malus domestica",
            grove_shipping_tier="bareroot",
            list_price=30.0,
            attribute_line_ids=[(0, 0, {"attribute_id": fmt.id, "value_ids": [(6, 0, [v_potted.id, v_bareroot.id])]})],
        )
        # Bump the Bareroot option so its variant price diverges from the list price.
        plant.attribute_line_ids.product_template_value_ids.filtered(
            lambda ptav: ptav.name == "Bareroot"
        ).price_extra = 5.0
        bareroot_variant = plant.product_variant_ids.filtered(lambda v: v.grove_effective_shipping_tier == "bareroot")
        self.assertEqual(bareroot_variant.lst_price, 35.0)  # list 30 + 5 extra
        row = _serialize_planner_plant(plant, {}, has_stock_field=False)
        self.assertEqual(row["variant_id"], bareroot_variant.id)
        self.assertEqual(row["variant_price"], 35.0)
        self.assertEqual(row["price"], 35.0)

    def _potted_default_with_bareroot_variant(self, **overrides):
        # A plant whose TEMPLATE tier is the "untagged -> potted" default but
        # that carries a Bareroot Format variant — the prod shape of American
        # Hazelnut 84, Black Walnut 87, etc. (GOL-3800).
        fmt = self.env["product.attribute"].create({"name": "Format", "create_variant": "always"})
        v_potted = self.env["product.attribute.value"].create({"name": "Potted", "attribute_id": fmt.id})
        v_bareroot = self.env["product.attribute.value"].create({"name": "Bareroot", "attribute_id": fmt.id})
        vals = {
            "grove_botanical_name": "Corylus americana",
            "grove_shipping_tier": "potted",
            "list_price": 30.0,
            "attribute_line_ids": [
                (0, 0, {"attribute_id": fmt.id, "value_ids": [(6, 0, [v_potted.id, v_bareroot.id])]})
            ],
        }
        vals.update(overrides)
        return self._plant(**vals)

    def test_potted_default_with_bareroot_variant_advertises_bareroot(self):
        # GOL-3800: #1243's one-button cart adds the feed's variant with the
        # zone's open wave, and the gate refuses a potted line on a wave. A
        # potted-DEFAULT template that has a Bareroot variant is sold bareroot in
        # the planner: the feed advertises tier "bareroot" and carts the Bareroot
        # variant, so the wave cart passes. The template field is left untouched.
        plant = self._potted_default_with_bareroot_variant()
        self.assertEqual(plant.grove_shipping_tier, "potted")  # fail-safe untouched
        bareroot_variant = plant.product_variant_ids.filtered(lambda v: v.grove_effective_shipping_tier == "bareroot")
        self.assertEqual(len(bareroot_variant), 1)
        self.assertEqual(_planner_tier(plant), "bareroot")
        row = _serialize_planner_plant(plant, {}, has_stock_field=False)
        self.assertEqual(row["tier"], "bareroot")
        self.assertEqual(row["variant_id"], bareroot_variant.id)

    def test_potted_only_plant_keeps_potted_tier(self):
        # A plant with no Bareroot variant (prod: Allegheny Chinquapin 29) stays
        # potted-tier in the feed — the drop rule, not a tier flip, keeps it out
        # of the one-button cart.
        plant = self._plant(grove_botanical_name="Castanea pumila", grove_shipping_tier="potted")
        self.assertEqual(_planner_tier(plant), "potted")
        self.assertEqual(_serialize_planner_plant(plant, {}, has_stock_field=False)["tier"], "potted")

    def test_potted_only_dropped_outside_leafed_window_only(self):
        # A potted-only plant drops from the feed outside LEAFED_WINDOW (it can
        # never ride a wave then) and stays inside it; a plant with a Bareroot
        # variant is never dropped (GOL-3800, Josh 2026-11-12).
        potted_only = self._plant(grove_botanical_name="Castanea pumila", grove_shipping_tier="potted")
        has_bareroot = self._potted_default_with_bareroot_variant()
        nov = date(2026, 11, 22)  # outside May 1 – Oct 15
        jun = date(2026, 6, 1)  # inside
        self.assertTrue(_planner_potted_only_dropped(potted_only, nov))
        self.assertFalse(_planner_potted_only_dropped(potted_only, jun))
        self.assertFalse(_planner_potted_only_dropped(has_bareroot, nov))
        self.assertFalse(_planner_potted_only_dropped(has_bareroot, jun))

    def test_substitute_id_resolves_via_genus_map(self):
        # Dogwood's board-approved swap resolves to its first candidate's genus
        # (serviceberry -> amelanchier) mapped to an in-catalog template.
        dogwood = self._plant(grove_botanical_name="Cornus florida")
        row = _serialize_planner_plant(dogwood, {"amelanchier": 4242}, has_stock_field=False)
        self.assertEqual(row["substitute_id"], 4242)
        # A genus with no defined substitute stays null even when the map is non-empty.
        persimmon = self._plant(grove_botanical_name="Diospyros virginiana")
        self.assertIsNone(
            _serialize_planner_plant(persimmon, {"amelanchier": 4242}, has_stock_field=False)["substitute_id"]
        )
        # An UNAPPROVED swap (chestnut -> hickory, held per GOL-2952) is never
        # advertised by the planner: the engine refuses it, so there is no swap.
        chestnut = self._plant(grove_botanical_name="Castanea mollissima")
        self.assertIsNone(_serialize_planner_plant(chestnut, {"carya": 4242}, has_stock_field=False)["substitute_id"])


@tagged("grove_headless", "post_install", "-at_install")
class TestPlannerCatalogFeed(GroveTaxFixtureMixin, HttpCase):
    def setUp(self):
        super().setUp()
        self.company = self.env.ref("base.main_company")
        self.trees = self.env.ref("grove_headless.categ_trees")
        self.Template = self.env["product.template"]

    def _plant(self, published=True, ready=False, **overrides):
        vals = {
            "name": "Feed Plant",
            "type": "consu",
            "categ_id": self.trees.id,
            "company_id": self.company.id,
            # Planner-ready plants are bareroot pre-orders; a bareroot tier keeps
            # the browse fixtures out of GOL-3800's seasonal potted-only drop (an
            # untagged/potted-only plant leaves the retail feed outside the
            # leafed window). Tests that need a potted or untagged plant override.
            "grove_shipping_tier": "bareroot",
        }
        vals.update(_COMPLETE_VALS)
        if ready:
            vals.update(_READY_VALS)
        vals.update(overrides)
        tmpl = self.Template.create(vals)
        tmpl.website_published = published
        return tmpl

    def _fetch(self):
        resp = self.url_open("/grove/api/v1/planner/catalog")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp

    def test_feed_excludes_non_ready_and_unpublished(self):
        ready = self._plant(ready=True, name="Ready Persimmon", grove_botanical_name="Diospyros virginiana")
        incomplete = self._plant(ready=False, name="Incomplete Pawpaw", grove_botanical_name="Asimina triloba")
        hidden = self._plant(
            ready=True, published=False, name="Hidden Chestnut", grove_botanical_name="Castanea mollissima"
        )
        ids = [p["id"] for p in self._fetch().json()["plants"]]
        self.assertIn(ready.id, ids)
        self.assertNotIn(incomplete.id, ids)
        self.assertNotIn(hidden.id, ids)
        row = next(p for p in self._fetch().json()["plants"] if p["id"] == ready.id)
        self.assertEqual(row["genus"], "diospyros")
        self.assertEqual(row["blocked_states"], ["CA"])

    def test_cache_header_present(self):
        self.assertEqual(self._fetch().headers.get("Cache-Control"), "public, max-age=300")

    def test_states_and_state_zones_cover_the_green_list(self):
        body = self._fetch().json()
        self.assertEqual(body["states"], sorted(GREEN_STATES))
        self.assertEqual(set(body["state_zones"]), set(GREEN_STATES))
        for state, band in body["state_zones"].items():
            self.assertEqual(band, STATE_ZONE_BANDS[state], state)

    def test_substitute_id_points_at_the_in_catalog_substitute(self):
        # Dogwood's approved swap resolves to serviceberry (its first candidate).
        dogwood = self._plant(ready=True, name="Flowering Dogwood", grove_botanical_name="Cornus florida")
        serviceberry = self._plant(ready=True, name="Serviceberry", grove_botanical_name="Amelanchier canadensis")
        row = next(p for p in self._fetch().json()["plants"] if p["id"] == dogwood.id)
        self.assertEqual(row["substitute_id"], serviceberry.id)

    def test_bundles_expose_components_consult_flag_and_tree_count(self):
        ff = self.env["product.public.category"].create({"name": FOOD_FOREST_PACKAGES_CATEGORY})
        comp_a = self._plant(ready=True, name="Comp Apple", grove_botanical_name="Malus domestica")
        comp_b = self._plant(ready=True, name="Comp Plum", grove_botanical_name="Prunus americana")
        bom_bundle = self.Template.create(
            {
                "name": "Mountain Mama",
                "type": "consu",
                "list_price": 50.0,
                "company_id": self.company.id,
                "public_categ_ids": [(6, 0, [ff.id])],
                "website_published": True,
            }
        )
        self.env["mrp.bom"].create(
            {
                "product_tmpl_id": bom_bundle.id,
                "product_qty": 1.0,
                "type": "phantom",
                "bom_line_ids": [
                    (0, 0, {"product_id": comp_a.product_variant_id.id, "product_qty": 2}),
                    (0, 0, {"product_id": comp_b.product_variant_id.id, "product_qty": 1}),
                ],
            }
        )
        consult_bundle = self.Template.create(
            {
                "name": "Food Forest 50",
                "type": "consu",
                "list_price": 200.0,
                "company_id": self.company.id,
                "public_categ_ids": [(6, 0, [ff.id])],
                "grove_consult_built": True,
                "website_published": True,
            }
        )
        bundles = {b["id"]: b for b in self._fetch().json()["bundles"]}
        self.assertIn(bom_bundle.id, bundles)
        self.assertIn(consult_bundle.id, bundles)
        # Neither bundle leaks into the plant list.
        plant_ids = [p["id"] for p in self._fetch().json()["plants"]]
        self.assertNotIn(bom_bundle.id, plant_ids)
        self.assertNotIn(consult_bundle.id, plant_ids)

        mm = bundles[bom_bundle.id]
        self.assertFalse(mm["consult_built"])
        # Component template ids, repeated per unit qty (2× apple, 1× plum).
        self.assertEqual(sorted(mm["component_ids"]), sorted([comp_a.id, comp_a.id, comp_b.id]))
        self.assertIn("tree_count", mm)
        # A bundle adds its default variant; both price keys agree with it.
        self.assertEqual(mm["variant_id"], bom_bundle.product_variant_id.id)
        self.assertEqual(mm["variant_price"], 50.0)
        self.assertEqual(mm["price"], 50.0)

        ff50 = bundles[consult_bundle.id]
        self.assertTrue(ff50["consult_built"])
        self.assertEqual(ff50["component_ids"], [])
        self.assertIn("tree_count", ff50)
        self.assertEqual(ff50["variant_id"], consult_bundle.product_variant_id.id)
        self.assertEqual(ff50["variant_price"], 200.0)

    def test_feed_has_no_stray_false_where_none_expected(self):
        persimmon = self._plant(ready=True, name="Serialisable Persimmon", grove_botanical_name="Diospyros virginiana")
        body = self._fetch().json()
        for plant in body["plants"]:
            for key in (
                "zone_min",
                "zone_max",
                "wildlife_value",
                "layer",
                "years_to_fruit_min",
                "pollination_min",
                "substitute_id",
                "genus",
                "tier",
                "variant_id",
                "variant_price",
            ):
                self.assertIsNot(plant[key], False, f"{plant['id']}.{key}")
            self.assertIsInstance(plant["harvest_months"], list)
        # The planner line variant is carried so the storefront BFF skips the
        # per-plant /products/<id> detail fetch (GOL-3524).
        row = next(p for p in body["plants"] if p["id"] == persimmon.id)
        self.assertEqual(row["variant_id"], persimmon.product_variant_id.id)
        self.assertEqual(row["variant_price"], persimmon.product_variant_id.lst_price)
        # price carries the cart variant's price, so no storefront enrich fetch.
        self.assertEqual(row["price"], row["variant_price"])
