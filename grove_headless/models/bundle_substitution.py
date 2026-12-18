"""Per-state effective-component substitution for phantom-BOM bundles (GOL-2237).

Bundles (Kit / phantom-BOM products, e.g. the Remembrance Grove five-native
collection) ship to EVERY green-list state — GOL-2132 exempts them from the
per-product compliance block gate. This module is how they keep that promise:
for a destination that restricts one of the bundle's default components, we ship
a compliant *substitute* component instead of blocking the sale.

Single source of truth: WHICH components must be swapped is derived from
``plant_compliance`` — the same carve-out map the checkout blocks standalone
lines with — so a bundle can never substitute for a taxon that isn't actually
restricted, and can never silently fail to substitute one that is. This module
only owns the SUBSTITUTES: what we ship in place of each restricted genus.

Worked example (Remembrance Grove default = five natives incl. Castanea
[chestnut] + Prunus americana [American plum]):

  * FL     — Castanea blocked -> Shagbark Hickory; Prunus clear -> plum kept.
  * WA/OR  — Castanea blocked -> Shagbark Hickory; Prunus blocked -> Jujube.
  * everywhere else — the default five natives, no substitution at all.

Jujube (Ziziphus jujuba) is NOT North-American native, so a state that receives
it can no longer be sold the "five natives" line — ``effective_composition``
reports ``all_native`` so the storefront can soften that copy (GOL-2237 d4).

The same map also carries the board-approved CONSULT-TIME swaps (GOL-4330:
Morus alba -> Morus rubra; Cornus -> an ordered native list) so the shipping
feed's swap list and the consult compliance card (GOL-2974, SOP v4) read from
one source and can never drift. Those entries are keyed/shaped exactly like the
bundle ones; the only extra is ``require_declared`` (see ``Substitute``).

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
    """A restricted bundle component cannot be swapped for a substitute that is
    itself compliant at the destination.

    Raised in two cases (GOL-2975): no substitute is defined for the blocked
    genus, or the mapped substitute is itself blocked/unparseable at the
    destination. Subclasses ``ValueError`` so existing ``except ValueError``
    callers (the checkout's best-effort wrapper) keep catching it unchanged,
    while a distinct type lets the GOL-2952 item-2 policy switch treat "no
    compliant carton is possible for this destination" as a hard, loud fail
    rather than a silent default-ship or a silent blocked swap.
    """


class Substitute(NamedTuple):
    """What we ship in place of a restricted taxon."""

    botanical: str  # botanical name of the substitute component
    label: str  # shopper-facing common name
    native: bool  # True if North-American native (drives the "five natives" copy)
    # When True the substitute is only satisfied by stock whose botanical field is
    # DECLARED this exact taxon (genus AND species), never a generic genus match
    # (GOL-4330). The resolver must treat it as ``UnsatisfiableSubstitution`` when
    # no declared-exact product exists rather than falling back to a generic one.
    require_declared: bool = False


# A substitute map value is either a single ``Substitute`` or an ORDERED tuple of
# candidates (first compliant one wins at pick time). ``_options_for`` normalises
# both to a tuple, so every consumer below iterates options uniformly.
SubstituteSpec = Substitute | tuple[Substitute, ...]


# ── Substitute map ───────────────────────────────────────────────────────────
# Keyed most-specific-first like ``plant_compliance.CARVE_OUTS``: a ``"genus
# species"`` key (e.g. ``"morus alba"``) is tried before the bare genus, so a
# carve-out that lives at species resolution substitutes at that resolution too.
# A component is substituted iff ``plant_compliance.is_taxon_blocked`` says its
# taxon can't ship to the destination; the entry here is only ever consulted for
# a component that is already known to be blocked, so the value is simply "what
# we ship instead". Every substitute MUST itself clear every state where the
# original is blocked — ``validate_substitutes`` pins that, and the test suite
# asserts it returns no problems.
SUBSTITUTES: dict[str, SubstituteSpec] = {
    # Castanea (chestnut) is blocked WA/OR/FL -> ship Shagbark Hickory, a native
    # nut tree that clears all three (Carya is only restricted in AZ/NM).
    "castanea": Substitute("Carya ovata", "Shagbark Hickory", native=True),
    # Prunus (American plum) is blocked WA/OR -> ship Jujube. NOT NA-native, so a
    # state that receives it loses the "five natives" claim.
    "prunus": Substitute("Ziziphus jujuba", "Jujube", native=False),
    # Morus alba (white mulberry) is blocked IN/OH/WI -> ship Red Mulberry
    # (board-approved consult swap, GOL-4330). Keyed at SPECIES resolution to
    # match the carve-out: bare ``morus`` / ``morus rubra`` are never blocked, so
    # only an alba line is ever swapped. ``require_declared`` because our
    # mulberries in the ground are mixed species and treated as white until
    # identified — the swap may ONLY resolve to stock DECLARED ``Morus rubra``,
    # never a generic "mulberry", else it is unsatisfiable.
    "morus alba": Substitute("Morus rubra", "Red Mulberry", native=True, require_declared=True),
    # Cornus (dogwood) is blocked FL -> ship the board-approved ordered list of
    # native alternatives (GOL-4330); the first that clears the destination and
    # is in stock wins. All five clear FL (none is a carve-out genus today).
    "cornus": (
        Substitute("Amelanchier", "Serviceberry", native=True),
        Substitute("Cephalanthus occidentalis", "Buttonbush", native=True),
        Substitute("Lindera benzoin", "Spicebush", native=True),
        Substitute("Viburnum", "Viburnum", native=True),
        Substitute("Cercis canadensis", "Redbud", native=True),
    ),
}


class ComponentSwap(NamedTuple):
    """One substitution the warehouse must make for a destination state."""

    original_botanical: str
    original_label: str
    substitute_botanical: str
    substitute_label: str
    substitute_native: bool


def _as_options(spec: SubstituteSpec | None) -> tuple[Substitute, ...] | None:
    """Normalise a map value to an ordered tuple of options (or ``None``)."""
    if spec is None:
        return None
    if isinstance(spec, Substitute):
        return (spec,)
    return tuple(spec)


def _options_for(genus: str, species: str | None) -> tuple[Substitute, ...] | None:
    """Ordered substitute options for a taxon, most-specific-first, or ``None``.

    Mirrors ``plant_compliance._rule_for``: a ``"genus species"`` key wins over
    the bare genus, so a species-level carve-out (``morus alba``) substitutes at
    species resolution while the bare genus still matches a genus-level block."""
    if species is not None:
        spec = SUBSTITUTES.get(f"{genus} {species}")
        if spec is not None:
            return _as_options(spec)
    return _as_options(SUBSTITUTES.get(genus))


def substitute_for(genus: str) -> Substitute | None:
    """Public: the primary substitute we ship in place of a blocked ``genus``.

    Genus-granularity view of the substitute map for the planner catalog feed
    (GOL-3379): the feed resolves each plant's genus to the substitute the engine
    would swap in (Castanea -> Shagbark Hickory, Prunus -> Jujube) so the planner
    can say "in Florida we send shagbark hickory instead", the same copy the PDP
    notice renders. Returns the FIRST option for a multi-candidate entry
    (Cornus -> Serviceberry). A genus with only a species-level entry (``morus``,
    keyed ``morus alba``) resolves to ``None`` here — the planner has no species,
    so it cannot safely pick the declared-only Red Mulberry swap. ``None`` when
    the genus has no defined substitute.
    """
    options = _options_for(genus, None)
    return options[0] if options else None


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
    bundle's DEFAULT composition. ``state_code`` is the canonical 2-letter USPS
    code (already normalized by ``shipping_zones.canonical_state_code``).

    A component is swapped iff ``plant_compliance`` blocks its taxon into that
    state; unblocked components (and components with an empty/unparseable
    botanical name — curated bundle contents, left as-is) are untouched.

    Raises ``UnsatisfiableSubstitution`` (a ``ValueError`` subclass) if a blocked
    component cannot be shipped compliantly into ``state_code`` — either no
    substitute is defined for it, or the mapped substitute is itself
    blocked/unparseable at that destination. Both are cases where no compliant
    carton can be produced, so we fail loud rather than silently shipping a
    blocked taxon (the checkout catches it and logs/fails rather than 500s).
    """
    swaps: list[ComponentSwap] = []
    for botanical, label in components:
        parsed = plant_compliance.parse_taxon(botanical)
        if parsed is None:
            continue
        genus, species = parsed
        if not plant_compliance.is_taxon_blocked(genus, species, state_code):
            continue
        options = _options_for(genus, species)
        if not options:
            raise UnsatisfiableSubstitution(
                f"Bundle component {botanical!r} is restricted into {state_code} "
                f"but no substitute is defined (genus {genus!r})."
            )
        # Destination-aware guard (GOL-2975 AC#3). The substitute map is static,
        # so a substitute can carry its OWN carve-out that overlaps this
        # destination (e.g. Carya is blocked AZ/NM). ``validate_substitutes``
        # pins the current map offline, but the map changes after deploy and the
        # swap is chosen by offending taxon alone — so re-check each substitute
        # against the SAME carve-out gate at pick time. Walk the ordered options
        # (GOL-4330 multi-candidate entries like Cornus) and take the FIRST that
        # clears the destination; never emit a swap to a taxon that is itself
        # blocked (or unparseable, hence unverifiable) — that would just move the
        # block, not clear it. If none clears, fail loud.
        chosen = next(
            (
                sub
                for sub in options
                if (p := plant_compliance.parse_taxon(sub.botanical)) is not None
                and not plant_compliance.is_taxon_blocked(p[0], p[1], state_code)
            ),
            None,
        )
        if chosen is None:
            tried = ", ".join(repr(sub.botanical) for sub in options)
            raise UnsatisfiableSubstitution(
                f"Bundle component {botanical!r} is restricted into {state_code} and none of its "
                f"mapped substitutes ({tried}) is available there (blocked or unparseable) "
                f"— refusing to ship a blocked substitute."
            )
        swaps.append(ComponentSwap(botanical, label, chosen.botanical, chosen.label, chosen.native))
    return swaps


def effective_composition(components, state_code: str) -> dict:
    """The component list actually shipped to ``state_code``.

    Restricted components are replaced by their substitute; everything else is
    passed through. Shape (also what the PDP renders)::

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

    A substitute is only valid if it itself clears every state where the taxon
    it replaces is blocked — otherwise substituting would just move the block,
    not clear it. Pinned by the test suite; kept as a function (not an import-time
    assert) so importing the module stays side-effect free like plant_compliance.
    """
    problems: list[str] = []
    for key, spec in SUBSTITUTES.items():
        key_parsed = plant_compliance.parse_taxon(key)
        if key_parsed is None:
            problems.append(f"substitute key {key!r} is an unparseable taxon")
            continue
        key_genus, key_species = key_parsed
        blocked_states = [
            s for s in plant_compliance.REGULATED_STATES if plant_compliance.is_taxon_blocked(key_genus, key_species, s)
        ]
        for sub in _as_options(spec):
            sub_parsed = plant_compliance.parse_taxon(sub.botanical)
            if sub_parsed is None:
                problems.append(f"substitute for {key!r} has an unparseable botanical name {sub.botanical!r}")
                continue
            sub_genus, sub_species = sub_parsed
            for state in blocked_states:
                if plant_compliance.is_taxon_blocked(sub_genus, sub_species, state):
                    problems.append(
                        f"substitute {sub.botanical!r} for {key!r} is itself blocked into {state} "
                        f"(a state where {key!r} is blocked)"
                    )
    return problems


def substitution_feed() -> dict:
    """Read-only snapshot of the substitute map for the storefront mirror.

    Shipped inside ``shipping_zones.rate_feed`` (beside ``compliance``) so the
    grove-sites PDP computes the effective bundle composition from the same map
    the checkout substitutes with, and the two can never drift. The frontend
    reuses the ``compliance.carve_outs`` already in the feed to decide WHICH
    components to swap, and this block for WHAT to swap them to. Shape::

        {
          "schema": 1,
          "substitutes": {
            # single substitute -> an object (shape unchanged since schema 1)
            "castanea": {"botanical": "Carya ovata",
                         "label": "Shagbark Hickory", "native": true},
            # declared-only swap carries require_declared (GOL-4330)
            "morus alba": {"botanical": "Morus rubra", "label": "Red Mulberry",
                           "native": true, "require_declared": true},
            # ordered multi-candidate swap -> a LIST, first compliant wins
            "cornus": [{"botanical": "Amelanchier", ...}, ...],
          },
        }

    Keys are additive (``morus alba``/``cornus`` joined the two originals), and
    the single-substitute objects keep their exact schema-1 shape, so a frontend
    that only looks up a component's own genus (Castanea/Prunus for the
    Remembrance bundle) is unaffected; ``require_declared`` and the list form are
    only read by consumers that handle the new consult-time swaps.
    """

    def _entry(s: Substitute) -> dict:
        entry = {"botanical": s.botanical, "label": s.label, "native": s.native}
        if s.require_declared:
            entry["require_declared"] = True
        return entry

    substitutes: dict[str, object] = {}
    for key, spec in SUBSTITUTES.items():
        options = _as_options(spec)
        substitutes[key] = _entry(options[0]) if isinstance(spec, Substitute) else [_entry(o) for o in options]
    return {"schema": 1, "substitutes": substitutes}
