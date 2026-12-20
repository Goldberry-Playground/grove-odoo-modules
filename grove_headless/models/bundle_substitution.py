"""Per-state effective-component substitution for declared-composition bundles.

Bundles (curated multi-plant collections, e.g. Mountain Mama / Heirloom Fruit /
the Remembrance Grove five-native line) ship to EVERY green-list state — the
GOL-2132 carve-out gate does not block a bundle line outright. This module is
how they keep that promise compliantly: for a destination that restricts one of
the bundle's declared components, we either ship a BOARD-APPROVED compliant
substitute in its place, or — when no approved swap exists — refuse the bundle
into that destination loudly (never silently ship a restricted taxon).

Single source of truth for WHICH components are restricted: ``plant_compliance``
— the same carve-out map the checkout blocks standalone lines with — so a bundle
can never substitute for a taxon that isn't actually restricted, and can never
silently fail to substitute one that is. This module owns only the SUBSTITUTES:
what (if anything) the board has approved to ship in place of each restricted
taxon.

Board swap policy (GOL-2952 + GOL-4330, confirmed by Josh 2026-12-18)
---------------------------------------------------------------------
A restricted component is only ever swapped when the board has APPROVED a swap
for that taxon. Two taxa are approved to substitute; two are explicitly held as
refusals until the board signs off:

  * ``Morus alba`` (white mulberry, blocked IN/OH/WI) -> ``Morus rubra`` (red
    mulberry). APPROVED. Declared-only (``require_declared`` — see ``Substitute``):
    our mulberries in the ground are mixed species and treated as white until
    identified, so the swap may ONLY resolve to stock DECLARED ``Morus rubra``,
    never a generic "mulberry" (GOL-4330).
  * ``Cornus`` (dogwood, blocked FL) -> the first of an ORDERED native
    candidate list that clears the destination: serviceberry, buttonbush,
    spicebush, viburnum, redbud. APPROVED.
  * ``Castanea`` (chestnut, blocked WA/OR/FL) -> shagbark hickory. DESIGNED
    (GOL-2237) but NOT board-approved -> a chestnut bundle REFUSES into WA/OR/FL
    today, exactly as the hand-applied interim safeguard (GOL-2951) does.
  * ``Prunus`` (plum/peach, blocked WA/OR) -> jujube. DESIGNED but NOT approved
    -> refuses into WA/OR today.

The hickory and jujube swaps are kept in the map with ``approved=False`` rather
than deleted, so (a) the GOL-2237 design and its substitute-safety validation
are preserved, and (b) board approval is a one-line ``approved=True`` flip plus
a re-run of the test suite, not a re-derivation. Until then ``swaps_for_state``
raises ``UnsatisfiableSubstitution`` for them — the same "no compliant carton"
signal the checkout turns into a refusal.

Why this matters right now: this engine has never fired on prod because the only
thing feeding it components was ``kit_bom.explode()`` and prod has zero
``mrp.bom``. Once GOL-2952 declares bundle composition as data and the checkout
feeds it here, the engine starts firing — so the approved/unapproved split is
what stops a Florida order for a chestnut-led bundle from silently shipping
hickory the instant that data lands.

This file also carries the board-approved CONSULT-TIME swaps (GOL-4330: Morus
alba and Cornus) so the shipping feed's swap list and the consult compliance
card (GOL-2974, SOP v4) read from one source and can never drift.

Pure Python, no Odoo imports (mirrors plant_compliance / shipping_zones): it
unit-tests without a DB and mirrors byte-for-byte into the grove-sites PDP
notice via ``substitution_feed`` inside ``shipping_zones.rate_feed``.
"""

from typing import NamedTuple

try:
    from . import plant_compliance
except ImportError:  # loaded standalone (tests import by file path)
    import importlib.util as _ilu
    import os as _os

    def _load_sibling(name):
        path = _os.path.join(_os.path.dirname(__file__), f"{name}.py")
        spec = _ilu.spec_from_file_location(f"grove_{name}", path)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    plant_compliance = _load_sibling("plant_compliance")


class UnsatisfiableSubstitution(ValueError):
    """A restricted bundle component cannot be shipped compliantly into a state.

    Raised whenever no compliant carton can be produced for the destination
    (GOL-2975, extended by GOL-2952):

      * no substitute is defined for the blocked taxon, or
      * a substitute is defined but the board has NOT approved the swap
        (``approved=False``) — we keep today's refusal, or
      * every approved candidate substitute is itself blocked/unparseable at the
        destination.

    Subclasses ``ValueError`` so existing ``except ValueError`` callers (the
    checkout's best-effort wrapper) keep catching it unchanged, while a distinct
    type lets the GOL-2952 item-2 policy switch treat "no compliant carton is
    possible for this destination" as a hard, loud fail rather than a silent
    default-ship or a silent blocked swap.
    """


class Substitute(NamedTuple):
    """One candidate we could ship in place of a restricted component."""

    botanical: str  # botanical name of the substitute component
    label: str  # shopper-facing common name
    native: bool  # True if North-American native (drives the "natives" copy)
    # When True the substitute is only satisfied by stock whose botanical field is
    # DECLARED this exact taxon (genus AND species), never a generic genus match
    # (GOL-4330). The resolver must treat it as ``UnsatisfiableSubstitution`` when
    # no declared-exact product exists rather than falling back to a generic one.
    # This is a STOCK-resolution rule (see ``satisfies``), orthogonal to the
    # destination-clearing check ``swaps_for_state`` applies.
    require_declared: bool = False


class SubstituteRule(NamedTuple):
    """The swap policy for one restricted taxon.

    ``candidates`` is ORDERED: ``swaps_for_state`` ships the first candidate that
    itself clears the destination. ``approved`` is the board's sign-off — when
    False the swap is held and the component refuses into its restricted states
    (``UnsatisfiableSubstitution``) rather than substituting.
    """

    candidates: tuple[Substitute, ...]
    approved: bool


# ── Substitute map ───────────────────────────────────────────────────────────
# Keyed by TAXON, most-specific-first (a ``"genus species"`` key is tried before
# the bare ``"genus"`` key), mirroring ``plant_compliance._rule_for`` so a swap
# is keyed at the same resolution the carve-out is written at — ``Morus alba``
# substitutes while ``Morus rubra`` (the substitute itself) is untouched.
#
# A rule is only consulted for a component already known to be blocked at the
# destination. Every APPROVED rule MUST have at least one candidate that clears
# every state where the keyed taxon is blocked — ``validate_substitutes`` pins
# that and the test suite asserts it returns no problems.
SUBSTITUTES: dict[str, SubstituteRule] = {
    # Morus alba (white mulberry) blocked IN/OH/WI -> red mulberry, which carries
    # no carve-out. Board-approved 2026-12-18. ``require_declared`` because our
    # mulberries are mixed species and treated as white until identified: the
    # swap may ONLY resolve to stock declared ``Morus rubra`` (GOL-4330).
    "morus alba": SubstituteRule(
        (Substitute("Morus rubra", "Red Mulberry", native=True, require_declared=True),),
        approved=True,
    ),
    # Cornus (dogwood) blocked FL -> first native in Josh's ordered list that
    # clears the destination. None of these carry a carve-out, so serviceberry
    # (first) ships; the ordered list is future-proofing for new carve-outs.
    # Board-approved 2026-12-18.
    "cornus": SubstituteRule(
        (
            Substitute("Amelanchier canadensis", "Serviceberry", native=True),
            Substitute("Cephalanthus occidentalis", "Buttonbush", native=True),
            Substitute("Lindera benzoin", "Spicebush", native=True),
            Substitute("Viburnum", "Viburnum", native=True),
            Substitute("Cercis canadensis", "Redbud", native=True),
        ),
        approved=True,
    ),
    # Castanea (chestnut) blocked WA/OR/FL -> shagbark hickory. DESIGNED
    # (GOL-2237) and substitute-safe, but NOT board-approved (Josh 2026-12-18):
    # keep today's refusal (the GOL-2951 interim safeguard) until sign-off.
    # Flip approved=True and re-run the suite to turn the swap on.
    "castanea": SubstituteRule(
        (Substitute("Carya ovata", "Shagbark Hickory", native=True),),
        approved=False,
    ),
    # Prunus (plum/peach) blocked WA/OR -> jujube. DESIGNED but NOT approved
    # (jujube is also not NA-native) -> refuse into WA/OR today.
    "prunus": SubstituteRule(
        (Substitute("Ziziphus jujuba", "Jujube", native=False),),
        approved=False,
    ),
}


class ComponentSwap(NamedTuple):
    """One substitution the warehouse must make for a destination state."""

    original_botanical: str
    original_label: str
    substitute_botanical: str
    substitute_label: str
    substitute_native: bool


def _key_taxon(key: str) -> tuple[str, str | None]:
    """Parse a ``SUBSTITUTES`` key (``"genus"`` or ``"genus species"``)."""
    parts = key.split()
    return parts[0], (parts[1] if len(parts) > 1 else None)


def _rule_for(genus: str, species: str | None) -> SubstituteRule | None:
    """Most-specific substitute rule for a taxon, or None if none is defined.

    Mirrors ``plant_compliance._rule_for``: a ``"genus species"`` key wins over
    the bare ``"genus"`` key, so a species-level swap (``morus alba``) does not
    leak onto an unrestricted sibling species of the same genus.
    """
    if species is not None:
        rule = SUBSTITUTES.get(f"{genus} {species}")
        if rule is not None:
            return rule
    return SUBSTITUTES.get(genus)


def _clearing_candidate(rule: SubstituteRule, state_code: str) -> Substitute | None:
    """First candidate in ``rule`` that itself clears ``state_code``, or None.

    Destination-aware (GOL-2975 AC#3): a candidate can carry its own carve-out,
    and an unparseable candidate can't be verified against the gate — both are
    skipped, so we never swap one blocked/unverifiable taxon for another.
    """
    for cand in rule.candidates:
        parsed = plant_compliance.parse_taxon(cand.botanical)
        if parsed is None:
            continue
        if not plant_compliance.is_taxon_blocked(parsed[0], parsed[1], state_code):
            return cand
    return None


def substitute_for(genus: str) -> Substitute | None:
    """Public: the approved substitute we ship in place of a blocked ``genus``.

    Genus-granularity view of the substitute map for the planner catalog feed
    (GOL-3379): returns the first candidate of the bare-genus rule when (and only
    when) the board has approved that swap, so the planner copy ("in Florida we
    send serviceberry instead") never advertises a swap that doesn't actually
    happen. A genus with no rule, or whose swap is unapproved, returns ``None``.
    Species-keyed swaps (e.g. ``morus alba``) are not resolvable from a bare
    genus and return ``None`` here — the planner has no species, so it cannot
    safely pick the declared-only Red Mulberry swap.
    """
    rule = SUBSTITUTES.get(genus)
    if rule is None or not rule.approved:
        return None
    return rule.candidates[0] if rule.candidates else None


def satisfies(option: Substitute, product_botanical: str | None) -> bool:
    """True if a product with ``product_botanical`` may be shipped as ``option``.

    The canonical reading of ``Substitute.require_declared`` for any resolver that
    maps a substitute to concrete stock (GOL-4330). Genus-granularity by default:
    a product of the substitute's genus satisfies it (``Amelanchier`` stock for an
    ``Amelanchier`` serviceberry swap). When ``require_declared`` is set the
    product must be DECLARED the exact taxon — genus AND species both match — so a
    generic/undeclared "mulberry" (bare ``morus``, or ``morus alba``) never stands
    in for ``Morus rubra``; the resolver treats "no declared-exact product" as an
    ``UnsatisfiableSubstitution`` rather than falling back. An empty/unparseable
    botanical (on either side) never satisfies.
    """
    opt_parsed = plant_compliance.parse_taxon(option.botanical)
    prod_parsed = plant_compliance.parse_taxon(product_botanical)
    if opt_parsed is None or prod_parsed is None:
        return False
    opt_genus, opt_species = opt_parsed
    prod_genus, prod_species = prod_parsed
    if prod_genus != opt_genus:
        return False
    if option.require_declared:
        return opt_species is not None and prod_species == opt_species
    return True


def swaps_for_state(components, state_code: str) -> list[ComponentSwap]:
    """Ordered substitutions needed to ship a bundle into ``state_code``.

    ``components`` is an iterable of ``(botanical_name, display_label)`` for the
    bundle's DECLARED composition. ``state_code`` is the canonical 2-letter USPS
    code (already normalized by ``shipping_zones.canonical_state_code``).

    A component is swapped iff ``plant_compliance`` blocks its taxon into that
    state AND the board has approved a substitute for it; unblocked components
    (and components with an empty/unparseable botanical name — curated contents,
    left as-is) are untouched.

    Raises ``UnsatisfiableSubstitution`` (a ``ValueError`` subclass) when a
    blocked component cannot be shipped compliantly into ``state_code`` — no
    substitute defined, the swap not board-approved, or no approved candidate
    itself clears the destination. The caller (checkout) turns that into a
    refusal rather than silently shipping a blocked taxon.
    """
    swaps: list[ComponentSwap] = []
    for botanical, label in components:
        parsed = plant_compliance.parse_taxon(botanical)
        if parsed is None:
            continue
        genus, species = parsed
        if not plant_compliance.is_taxon_blocked(genus, species, state_code):
            continue
        rule = _rule_for(genus, species)
        if rule is None:
            raise UnsatisfiableSubstitution(
                f"Bundle component {botanical!r} is restricted into {state_code} "
                f"but no substitute is defined (taxon {genus!r})."
            )
        if not rule.approved:
            raise UnsatisfiableSubstitution(
                f"Bundle component {botanical!r} is restricted into {state_code} and its "
                f"substitute is not board-approved — keeping today's refusal (GOL-2952)."
            )
        cand = _clearing_candidate(rule, state_code)
        if cand is None:
            raise UnsatisfiableSubstitution(
                f"Bundle component {botanical!r} is restricted into {state_code} and no approved "
                f"substitute clears that destination (all candidates blocked or unparseable) "
                f"— refusing to ship a blocked substitute."
            )
        swaps.append(ComponentSwap(botanical, label, cand.botanical, cand.label, cand.native))
    return swaps


def effective_composition(components, state_code: str) -> dict:
    """The component list actually shipped to ``state_code``.

    Restricted components are replaced by their approved substitute; everything
    else is passed through. Raises ``UnsatisfiableSubstitution`` if any component
    is restricted with no approved compliant swap (same as ``swaps_for_state``).
    Shape (also what the PDP renders)::

        {
          "state": "OR",
          "components": [
            {"botanical","label","native","substituted": bool,
             "replaces_botanical","replaces_label"},   # last two only if swapped
            ...
          ],
          "swaps": [ComponentSwap, ...],   # only the substituted components
          "all_native": bool,              # False once any non-native is swapped in
        }
    """
    swaps = swaps_for_state(components, state_code)
    swap_by_original = {sw.original_botanical: sw for sw in swaps}
    out_components = []
    all_native = True
    for botanical, label in components:
        sw = swap_by_original.get(botanical)
        if sw is None:
            out_components.append({"botanical": botanical, "label": label, "native": True, "substituted": False})
            continue
        all_native = all_native and sw.substitute_native
        out_components.append(
            {
                "botanical": sw.substitute_botanical,
                "label": sw.substitute_label,
                "native": sw.substitute_native,
                "substituted": True,
                "replaces_botanical": sw.original_botanical,
                "replaces_label": sw.original_label,
            }
        )
    return {"state": state_code, "components": out_components, "swaps": swaps, "all_native": all_native}


def packing_slip_note(swaps, state_label: str) -> str:
    """Plain-text packing instruction for Josh, or ``""`` when nothing swaps.

    The checkout stamps this onto the order (chatter + a printed line note) so
    the person packing the bundle ships the substituted components, not the
    default ones. Plain text with newlines; the caller HTML-escapes / <br/>-joins
    for chatter.
    """
    if not swaps:
        return ""
    lines = [f"COMPLIANCE SUBSTITUTION ({state_label}) — pack these swaps for this bundle:"]
    for sw in swaps:
        lines.append(
            f"  • {sw.substitute_label} ({sw.substitute_botanical}) "
            f"IN PLACE OF {sw.original_label} ({sw.original_botanical})"
        )
    return "\n".join(lines)


def validate_substitutes() -> list[str]:
    """Return a list of data-integrity problems (empty == healthy).

    For every APPROVED rule, at least one candidate must itself clear every state
    where the keyed taxon is blocked — otherwise substituting would just move the
    block, not clear it. Every candidate (approved or not) must have a parseable
    botanical name, so a typo is caught before the swap is ever turned on. Kept as
    a function (not an import-time assert) so importing the module stays
    side-effect free like plant_compliance.
    """
    problems: list[str] = []
    for key, rule in SUBSTITUTES.items():
        for cand in rule.candidates:
            if plant_compliance.parse_taxon(cand.botanical) is None:
                problems.append(f"substitute {cand.botanical!r} for {key!r} has an unparseable botanical name")
        if not rule.approved:
            continue
        genus, species = _key_taxon(key)
        blocked_states = [
            s for s in plant_compliance.REGULATED_STATES if plant_compliance.is_taxon_blocked(genus, species, s)
        ]
        for state in blocked_states:
            if _clearing_candidate(rule, state) is None:
                problems.append(
                    f"approved swap for {key!r} has no candidate that clears {state} (a state where {key!r} is blocked)"
                )
    return problems


def substitution_feed() -> dict:
    """Read-only snapshot of the APPROVED substitute map for the storefront mirror.

    Shipped inside ``shipping_zones.rate_feed`` (beside ``compliance``) so the
    grove-sites PDP computes the effective bundle composition from the same map
    the checkout substitutes with, and the two can never drift. The frontend
    reuses the ``compliance.carve_outs`` already in the feed to decide WHICH
    components to swap, and this block for WHAT to swap them to.

    Only board-APPROVED swaps are published (GOL-2952): an unapproved swap is a
    refusal, not a substitution, so it has nothing to render here — the component
    simply shows as blocked via ``carve_outs``. This is what keeps the PDP from
    advertising the held chestnut/plum swaps.

    Schema 1 is preserved deliberately (GOL-4330): a single-candidate approved
    swap serialises as an OBJECT (``require_declared`` surfaced only when set), a
    multi-candidate swap as an ORDERED LIST, first-clearing wins — the exact
    shape the schema-1 PDP mirror already reads. Shape::

        {
          "schema": 1,
          "substitutes": {
            # declared-only single swap -> object carrying require_declared
            "morus alba": {"botanical": "Morus rubra", "label": "Red Mulberry",
                           "native": true, "require_declared": true},
            # ordered multi-candidate swap -> a LIST, first compliant wins
            "cornus": [{"botanical": "Amelanchier canadensis", ...}, ...],
          },
        }

    ``require_declared`` and the list form are only read by consumers that handle
    the consult-time swaps; a frontend that only looks up a component's own genus
    is unaffected.
    """

    def _entry(c: Substitute) -> dict:
        entry = {"botanical": c.botanical, "label": c.label, "native": c.native}
        if c.require_declared:
            entry["require_declared"] = True
        return entry

    substitutes: dict[str, object] = {}
    for key, rule in SUBSTITUTES.items():
        if not rule.approved:
            continue
        cands = rule.candidates
        substitutes[key] = _entry(cands[0]) if len(cands) == 1 else [_entry(c) for c in cands]
    return {"schema": 1, "substitutes": substitutes}
