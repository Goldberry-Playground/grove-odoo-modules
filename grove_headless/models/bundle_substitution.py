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

Board swap policy (GOL-2952, confirmed by Josh 2026-12-18)
----------------------------------------------------------
A restricted component is only ever swapped when the board has APPROVED a swap
for that taxon. Two taxa are approved to substitute; two are explicitly held as
refusals until the board signs off:

  * ``Morus alba`` (white mulberry, blocked IN/OH/WI) -> ``Morus rubra`` (red
    mulberry). APPROVED.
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
    # no carve-out. Board-approved 2026-12-18.
    "morus alba": SubstituteRule(
        (Substitute("Morus rubra", "Red Mulberry", native=True),),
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
    genus and return ``None`` here.
    """
    rule = SUBSTITUTES.get(genus)
    if rule is None or not rule.approved:
        return None
    return rule.candidates[0] if rule.candidates else None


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


# ── Checkout decision (GOL-2952 items 1 & 2) ─────────────────────────────────
# The checkout evaluates a bundle as the UNION of its DECLARED component taxa
# (grove_bundle_component_ids, GOL-4334) — never the bundle's own
# grove_botanical_name string, and never via a phantom mrp.bom (prod has none).
# This is the single entry point the controller calls per bundle line.
#
# Live policy is BLOCK (board silent on DISCLOSE as of 2026-12-18): a declared
# component that is restricted into the destination AND has no board-approved
# compliant swap REFUSES the whole bundle line into that destination — the same
# hard 400 the standalone carve-out gate returns — with a shopper-facing message
# naming the offending component. A component that is restricted but HAS an
# approved clearing swap does not refuse: it substitutes and ships, and the
# effective composition rides back for the packing slip (and, for item 3's PDP
# disclosure, the storefront renders the same composition from substitution_feed).
# The BLOCK/DISCLOSE split in the spec is a FRONTEND render difference over the
# same shippable composition, not a server ship/refuse difference, so there is no
# policy flag here — the server decision is identical either way.


class RefusedComponent(NamedTuple):
    """A declared component that cannot ship compliantly into the destination."""

    botanical: str
    label: str


class BundleDecision(NamedTuple):
    """Outcome of evaluating a declared-composition bundle into one destination.

    ``ships`` True  -> the bundle ships; ``composition`` is the effective (possibly
                       substituted) carton from ``effective_composition``.
    ``ships`` False -> at least one declared component is restricted with no
                       board-approved compliant swap; ``refused`` names them and
                       ``block_message`` is the shopper-facing 400 text. The
                       checkout turns this into the same 400 as the carve-out gate.
    """

    ships: bool
    composition: dict | None
    refused: tuple["RefusedComponent", ...]
    block_message: str | None


def refused_components(components, state_code: str) -> list[RefusedComponent]:
    """Declared components restricted into ``state_code`` with no approved swap.

    Non-raising classifier that mirrors the refusal conditions ``swaps_for_state``
    raises on, component-by-component: a component is refused iff its taxon is
    blocked into the destination AND (no substitute rule exists, OR the rule is not
    board-approved, OR no approved candidate itself clears the destination).
    Empty/unparseable botanicals (curated "we pick for your region" contents) are
    skipped exactly as the swap engine skips them — they declare no restricted
    taxon, so they cannot refuse.
    """
    refused: list[RefusedComponent] = []
    for botanical, label in components:
        parsed = plant_compliance.parse_taxon(botanical)
        if parsed is None:
            continue
        genus, species = parsed
        if not plant_compliance.is_taxon_blocked(genus, species, state_code):
            continue
        rule = _rule_for(genus, species)
        if rule is None or not rule.approved or _clearing_candidate(rule, state_code) is None:
            refused.append(RefusedComponent(botanical, label))
    return refused


def _refusal_message(refused, state_label: str) -> str:
    """Shopper-facing 400 text naming the component(s) that block the bundle."""
    names = sorted({(r.label or r.botanical) for r in refused})
    subject = names[0] if len(names) == 1 else (", ".join(names[:-1]) + f" and {names[-1]}")
    verb = "is" if len(names) == 1 else "are"
    return (
        f"This bundle can't ship to {state_label}: the {subject} in it {verb} restricted "
        f"there and we don't have a cleared substitute. Choose a different destination "
        f"or remove it from your cart."
    )


def evaluate_bundle_for_state(components, state_code: str, state_label: str) -> BundleDecision:
    """BLOCK-policy decision for one declared-composition bundle into a destination.

    ``components`` is an iterable of ``(botanical_name, display_label)`` for the
    bundle's DECLARED composition (GOL-4334); ``state_code`` is the canonical
    2-letter USPS code; ``state_label`` is the shopper-facing state name for the
    refusal message. Returns a :class:`BundleDecision`. Does not raise: a component
    with no compliant carton becomes ``ships=False`` rather than an exception, so
    the checkout always gets a decision it can turn into either a 400 or a shipped
    line with a packing-slip substitution.
    """
    refused = tuple(refused_components(components, state_code))
    if refused:
        return BundleDecision(False, None, refused, _refusal_message(refused, state_label))
    # No refusals -> every restricted component has an approved clearing swap, so
    # effective_composition cannot raise UnsatisfiableSubstitution here.
    return BundleDecision(True, effective_composition(components, state_code), (), None)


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
    components to swap, and this block for WHAT to swap them to — walking the
    ordered ``candidates`` and taking the first that clears the destination, the
    same rule ``swaps_for_state`` applies server-side.

    Only board-APPROVED swaps are published: an unapproved swap is a refusal, not
    a substitution, so it has nothing to render here (the component simply shows
    as blocked via ``carve_outs``). Shape (schema 2)::

        {
          "schema": 2,
          "substitutes": {
            "morus alba": {"candidates": [{"botanical","label","native"}, ...]},
            "cornus":     {"candidates": [ ... ordered ... ]},
          },
        }

    Schema bumped to 2 (candidates list + taxon keys): a frontend that only
    understands schema 1 ignores the block and keeps its baked copy rather than
    reading a half-understood contract.
    """
    return {
        "schema": 2,
        "substitutes": {
            key: {
                "candidates": [
                    {"botanical": c.botanical, "label": c.label, "native": c.native} for c in rule.candidates
                ]
            }
            for key, rule in SUBSTITUTES.items()
            if rule.approved
        },
    }
