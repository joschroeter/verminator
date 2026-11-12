"""
verminator.runners.randomSelect
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Generates random fault targets and combinations from the golden netlist.

Backs the ``--random-*`` and ``--fill-*`` CLI flags. The selection is driven
by a seeded RNG (``simulation.seed``) so the same config + seed always yields
the same campaign.

The generator produces real ``FaultTarget`` / ``FaultCombination`` objects —
identical to what the TOML would have produced — so ``build_campaign`` treats
them no differently from hand-written entries.

Each random single-signal target gets:
    * a signal drawn (without replacement) from the injectable pool,
    * one fault type drawn from ``random.fault_types``,
    * one random time window (length in ``[min_window, max_window]``).

Each random combination gets:
    * 2..max_combo_size distinct signals,
    * an independent random fault type per signal (repeats allowed),
    * one shared combination-level time window.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

from verminator.config.models import (
    CombinationSignal,
    FaultCombination,
    FaultTarget,
    RandomConfig,
    SVType,
    TimeWindow,
)
from verminator.runners.golden import SignalInfo


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------
@dataclass
class RandomSelection:
    """Generated random items plus any non-fatal warnings."""
    targets: list[FaultTarget]
    combinations: list[FaultCombination]
    warnings: list[str]


# ---------------------------------------------------------------------------
# Signal pool
# ---------------------------------------------------------------------------
_SVTYPE_BY_DTYPE = {"bit": SVType.BIT, "byte": SVType.BYTE, "shortint": SVType.SHORTINT,
                    "int": SVType.INT, "longint": SVType.LONGINT}


def _sv_type(sig: SignalInfo) -> SVType:
    """The type that selects the callback ABI; 4-state types (logic, integer) are LOGIC."""
    return _SVTYPE_BY_DTYPE.get(sig.dtype, SVType.LOGIC)


def _is_clock_or_reset(path: str) -> bool:
    """True for clock / reset nets, matched by leaf name (array index stripped)."""
    base = path.rsplit(".", 1)[-1].split("[", 1)[0].lower()
    return any(tok in base for tok in ("clk", "clock", "rst", "reset"))


def build_signal_pool(
    signals: list[SignalInfo],
    rcfg: RandomConfig,
    exclude_paths: frozenset[str] = frozenset(),
) -> list[SignalInfo]:
    """
    Filter + order the injectable signals into a stable, deduplicated pool.

    - ``internal_only`` keeps only direction == NONE signals.
    - clock and reset nets are always excluded: they are not realistic fault
      targets and hooking a clock interacts badly with Verilator's clock scoping.
    - signals of the top module itself are excluded: there it is usually the
      testbench. They can still be configured as explicit targets.
    - ``exclude_paths`` removes paths already used (e.g. by config targets).
    - The result is sorted by path for deterministic, seed-stable sampling.
    """
    seen: set[str] = set()
    pool: list[SignalInfo] = []
    for s in signals:
        if rcfg.internal_only and s.direction.upper() != "NONE":
            continue
        if _is_clock_or_reset(s.path) or s.in_top:
            continue
        if s.path in exclude_paths or s.path in seen:
            continue
        seen.add(s.path)
        pool.append(s)
    pool.sort(key=lambda s: s.path)
    return pool


# ---------------------------------------------------------------------------
# Random helpers
# ---------------------------------------------------------------------------
def _random_window(
    rng: random.Random, timeout_cycles: int, rcfg: RandomConfig
) -> TimeWindow:
    """One random time window with length in [min_window, max_window]."""
    max_len = rcfg.max_window if rcfg.max_window > 0 else timeout_cycles
    max_len = min(max_len, timeout_cycles)
    min_len = min(rcfg.min_window, max_len)
    length = rng.randint(min_len, max_len)
    begin = rng.randint(0, timeout_cycles - length)
    return TimeWindow(begin=begin, end=begin + length)


def _make_target(
    rng: random.Random, sig: SignalInfo, timeout_cycles: int, rcfg: RandomConfig
) -> FaultTarget:
    fault_type = rng.choice(rcfg.fault_types)
    window = _random_window(rng, timeout_cycles, rcfg)
    return FaultTarget(
        name=f"random_{sig.path.split('.')[-1]}",
        path=sig.path,
        sv_type=_sv_type(sig),
        width=sig.width,
        fault_types=[fault_type],
        time_windows=[window],
    )


def _make_combination(
    rng: random.Random,
    by_base: dict[str, list[SignalInfo]],
    base_names: list[str],
    timeout_cycles: int,
    rcfg: RandomConfig,
    index: int,
) -> FaultCombination:
    # Pick distinct signal NAMES first (the extension can't inject the same
    # name twice in one run), then one instance per chosen name.
    hi = min(rcfg.max_combo_size, len(base_names))
    lo = min(rcfg.min_combo_size, hi)
    size = rng.randint(lo, hi)
    chosen_bases = rng.sample(base_names, size)
    chosen = [rng.choice(by_base[b]) for b in chosen_bases]
    window = _random_window(rng, timeout_cycles, rcfg)
    signals = [
        CombinationSignal(
            path=s.path,
            fault_type=rng.choice(rcfg.fault_types),
            width=s.width,
            sv_type=_sv_type(s),
        )
        for s in chosen
    ]
    return FaultCombination(
        name=f"random_combo_{index}",
        signals=signals,
        time_windows=[window],
    )


# ---------------------------------------------------------------------------
# Top-level generator
# ---------------------------------------------------------------------------
def generate_random(
    signals: list[SignalInfo],
    *,
    n_signals: int,
    n_combos: int,
    seed: int,
    timeout_cycles: int,
    rcfg: RandomConfig,
    exclude_paths: frozenset[str] = frozenset(),
) -> RandomSelection:
    """
    Generate ``n_signals`` random single-signal targets and ``n_combos``
    random combinations from the injectable signal pool.

    ``exclude_paths`` is applied **only** to single-signal target selection
    (so --fill-signals doesn't re-target a path already covered by a config
    target). Combinations always draw from the full pool — they may reuse any
    signal, by design.

    Raises
    ------
    ValueError
        If the pool is empty, if ``n_signals`` exceeds the number of distinct
        injectable signals available after exclusion, or if a combination
        cannot be formed (full pool < 2).

    Notes
    -----
    - Single signals are sampled without replacement (all distinct).
    - Combinations prefer distinct signal-sets; if the pool is too small to
      make ``n_combos`` unique combinations, duplicates are allowed and a
      warning is emitted.
    """
    rng = random.Random(seed)
    full_pool = build_signal_pool(signals, rcfg, frozenset())
    target_pool = build_signal_pool(signals, rcfg, exclude_paths)
    warnings: list[str] = []

    if not full_pool:
        raise ValueError(
            "No injectable signals available for random selection "
            "(pool is empty after filtering)."
        )

    # --- Single-signal targets (distinct, honour exclude_paths) ---
    targets: list[FaultTarget] = []
    if n_signals > 0:
        if n_signals > len(target_pool):
            raise ValueError(
                f"--random/--fill requested {n_signals} signal(s) but only "
                f"{len(target_pool)} injectable signal(s) are available"
                + (" after excluding already-targeted paths." if exclude_paths
                   else ".")
            )
        chosen = rng.sample(target_pool, n_signals)
        targets = [_make_target(rng, s, timeout_cycles, rcfg) for s in chosen]

    # --- Combinations (always from the full pool) ---
    combinations: list[FaultCombination] = []
    if n_combos > 0:
        # Group by signal name: a combination may use each name at most once
        # (the extension can't inject the same name twice in one run).
        by_base: dict[str, list[SignalInfo]] = {}
        for s in full_pool:
            by_base.setdefault(s.path.split(".")[-1], []).append(s)
        base_names = sorted(by_base)

        if len(base_names) < 2:
            raise ValueError(
                f"Cannot build combinations: need at least 2 distinct signal "
                f"names (the Verilator extension cannot inject the same name "
                f"twice in one run, even across instances), but only "
                f"{len(base_names)} distinct name(s) are available in the pool. "
                f"Try --all-signals to widen the pool."
            )

        max_unique = _max_unique_combos(by_base, rcfg)
        if n_combos > max_unique:
            warnings.append(
                f"Requested {n_combos} combination(s) but only {max_unique} "
                f"unique combination(s) are possible from {len(base_names)} "
                f"distinct signal name(s); some combinations will be duplicated."
            )

        seen_sets: set[frozenset[str]] = set()
        for i in range(n_combos):
            combo = _make_combination(rng, by_base, base_names, timeout_cycles, rcfg, i)
            key = frozenset(s.path for s in combo.signals)
            attempts = 0
            while key in seen_sets and len(seen_sets) < max_unique and attempts < 20:
                combo = _make_combination(rng, by_base, base_names, timeout_cycles, rcfg, i)
                key = frozenset(s.path for s in combo.signals)
                attempts += 1
            seen_sets.add(key)
            combinations.append(combo)

    return RandomSelection(
        targets=targets, combinations=combinations, warnings=warnings
    )


def _max_unique_combos(by_base: dict[str, list[SignalInfo]], rcfg: RandomConfig) -> int:
    """
    Number of distinct combinations (distinct full-path sets, each using every
    signal name at most once) of size [min_combo_size, max_combo_size].

    A size-k combination picks k distinct names and one instance per name, so
    the count is the elementary symmetric polynomial e_k of the per-name
    instance counts, summed over the allowed sizes.
    """
    counts = [len(v) for v in by_base.values()]   # instances per name
    n = len(counts)
    # e[k] = sum over k-subsets of names of the product of their instance counts
    e = [0] * (n + 1)
    e[0] = 1
    for c in counts:
        for k in range(n, 0, -1):
            e[k] += e[k - 1] * c
    hi = min(rcfg.max_combo_size, n)
    lo = min(rcfg.min_combo_size, hi)
    return sum(e[k] for k in range(lo, hi + 1))


# ---------------------------------------------------------------------------
# CLI plan resolution (pure logic, unit-testable without Typer)
# ---------------------------------------------------------------------------
@dataclass
class RandomPlan:
    """Resolved intent: how many of what to generate, and whether to replace."""
    mode: str   # "replace" (random) | "fill"
    kind: str   # "signals" | "combs" | "mix"
    count: int  # items to generate (replace) or total item target (fill)


def resolve_random_plan(
    depth: str,
    cfg_kind: str | None,
    cfg_count: int | None,
    *,
    random_signals: int | None = None,
    random_combs: int | None = None,
    random_mix: int | None = None,
    fill_signals: int | None = None,
    fill_combs: int | None = None,
    fill_mix: int | None = None,
) -> RandomPlan | None:
    """
    Decide what (if anything) to generate from CLI flags + config.

    Returns None for a plain manual campaign (no random/fill involved).

    Rules
    -----
    - At most one of the six flags may be set.
    - --random-* requires depth in {custom, random}; it REPLACES manual items.
    - --fill-* requires depth == custom; it ADDS to manual items up to N.
    - With no flag and depth == random: config-driven; random.count required,
      random.kind defaults to 'signals'.
    - With no flag and depth != random: manual campaign (None).
    """
    random_flags = {"signals": random_signals, "combs": random_combs, "mix": random_mix}
    fill_flags   = {"signals": fill_signals, "combs": fill_combs, "mix": fill_mix}
    set_random = {k: v for k, v in random_flags.items() if v is not None}
    set_fill   = {k: v for k, v in fill_flags.items() if v is not None}

    if len(set_random) + len(set_fill) > 1:
        raise ValueError(
            "Only one of --random-signals/--random-combs/--random-mix/"
            "--fill-signals/--fill-combs/--fill-mix may be used at a time."
        )

    if set_random:
        kind, count = next(iter(set_random.items()))
        if depth not in ("custom", "random"):
            raise ValueError(
                f"--random-{kind} requires depth='custom' or depth='random' "
                f"(config has depth='{depth}')."
            )
        if count < 1:
            raise ValueError(f"--random-{kind} must be >= 1 (got {count}).")
        return RandomPlan(mode="replace", kind=kind, count=count)

    if set_fill:
        kind, count = next(iter(set_fill.items()))
        if depth != "custom":
            raise ValueError(
                f"--fill-{kind} requires depth='custom' (config has depth='{depth}')."
            )
        if count < 1:
            raise ValueError(f"--fill-{kind} must be >= 1 (got {count}).")
        return RandomPlan(mode="fill", kind=kind, count=count)

    # No flags.
    if depth == "random":
        if cfg_count is None:
            raise ValueError(
                "depth='random' requires [simulation.fault_injection.random] "
                "with 'count' (and optionally 'kind'), or a --random-* flag."
            )
        return RandomPlan(mode="replace", kind=cfg_kind or "signals", count=cfg_count)

    return None


def compute_counts(
    plan: RandomPlan, existing_items: int
) -> tuple[int, int, list[str]]:
    """
    Translate a plan into (n_signals, n_combos) plus warnings.

    - replace: generate exactly ``count`` items.
    - fill: generate ``count - existing_items`` items (warn + nothing if <= 0).
    - mix: signals get the rounded-up half (N=5 -> 3 signals + 2 combos).
    """
    warnings: list[str] = []

    if plan.mode == "fill":
        to_gen = plan.count - existing_items
        if to_gen <= 0:
            warnings.append(
                f"--fill-{plan.kind} target ({plan.count}) is <= existing items "
                f"({existing_items}); nothing to add."
            )
            return 0, 0, warnings
    else:
        to_gen = plan.count

    if plan.kind == "signals":
        return to_gen, 0, warnings
    if plan.kind == "combs":
        return 0, to_gen, warnings
    # mix: signals rounded up
    n_sig = (to_gen + 1) // 2
    n_comb = to_gen // 2
    return n_sig, n_comb, warnings