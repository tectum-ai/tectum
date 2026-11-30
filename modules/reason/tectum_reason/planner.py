"""Resolving the configured lineup and fitting it into the VRAM budget.

``defaults`` decides which contributors and synthesis model a run uses when the request
names none: the ones configured, else the smallest models that fit on one GPU card (of
different families where possible). A model is never selected just because the endpoint
has it; ``picker`` lists every model, with only the defaults selected.
``choose`` turns the contributors and synthesis model into models the endpoints
actually have; it adds nothing to what it was given. A
named contributor larger than ``models.max_model_gb`` is refused unless its entry says
``allow_large: true``. The synthesis model is not held to that cap: one model writes
the synthesis, after the contributors, so it may be larger, as long as it fits on one
GPU card (``fits_one_card``, the check the defaults use). When it may not be used, the
run falls back to a template synthesis and says so in a warning (``synthesis_refusal``). ``plan`` then packs the contributors into batches: models
that fit ``models.vram_budget_gb`` together run in parallel as one batch; when they
do not, they run one at a time, each unloaded before the next (``Plan``). Nothing is
ever loaded ahead of the moment it is asked. ``suggest`` proposes a lineup from
what is installed, for a person to read and copy into the configuration.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Sequence

from tectum_common.modelguard import size_refusal

from .llm import ModelInfo

if TYPE_CHECKING:
    from .config import Lineup

NO_CONTRIBUTORS = ("no contributor model: models.contributors is empty and no model on the "
                   "endpoints fits on one GPU card within the size cap")
NO_SYNTHESIS = ("no synthesis model: models.synthesis is empty and no contributor was chosen "
                "to stand in for it")
CONTRIBUTOR_COUNTS = (1, 3, 5)   # odd, so a vote between contributors can break a tie


@dataclass
class Choice:
    contributors: list[ModelInfo]
    synthesis: ModelInfo | None
    notes: list[str] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)   # (model, why): over the size cap
    error: str | None = None       # the lineup is not configured: no run can be planned
    synthesis_warning: str | None = None   # why the named synthesis model will not write it


WARNING = "WARNING: "


def synthesis_fallback(why: str) -> str:
    """The warning a run (and the picker) carries when the synthesis is left to the template."""
    return (f"{WARNING}synthesis model refused: {why}. The synthesis will be written from the "
            "claim table by template, not by a model.")


@dataclass
class Plan:
    """``parallel``: everything fits Tectum's share at once, one batch. ``sequential``: it does
    not, so the contributors run one at a time, each loaded when it is asked and unloaded
    again before the next one, and the run never holds more than one of them."""

    batches: list[list[ModelInfo]]
    skipped: list[tuple[str, str]]  # (model, reason)
    budget_gb: float
    needs: dict[str, float]         # model -> planned VRAM in GB
    mode: str = "parallel"          # parallel | sequential
    exclusive: bool = False         # a model larger than Tectum's share: the run needs the whole host
    kept: str | None = None         # sequential: the last model, when the analysis needs it next

    def unloads(self, index: int, model: str) -> bool:
        """Is this model dropped as soon as it has answered? In a sequential plan, yes:
        except the last one when the claim extraction and synthesis are about to use it,
        since unloading it only to load it again a moment later gains nothing."""
        if not self.unload_after_each:
            return False
        return not (index == len(self.batches) - 1 and model == self.kept)

    @property
    def unload_after_each(self) -> bool:
        return self.mode == "sequential"

    def to_dict(self) -> dict[str, Any]:
        steps = []
        for index, batch in enumerate(self.batches):
            names = " + ".join(m.name for m in batch)
            if not self.unload_after_each:
                steps.append(f"load {names} when asked, answer together")
            elif all(self.unloads(index, m.name) for m in batch):
                steps.append(f"load {names} when asked, answer, unload")
            else:
                steps.append(f"load {names} when asked, answer, keep for the synthesis")
        return {
            "vram_budget_gb": self.budget_gb,
            "mode": self.mode,
            "exclusive": self.exclusive,
            "batches": [
                {"parallel": [m.name for m in batch],
                 "vram_gb": round(sum(self.needs[m.name] for m in batch), 2),
                 "unload_after": all(self.unloads(index, m.name) for m in batch)}
                for index, batch in enumerate(self.batches)
            ],
            "sequence": steps,   # in order; nothing is loaded before its step
            "model_vram_gb": {name: round(gb, 2) for name, gb in self.needs.items()},
            "skipped": [{"model": m, "reason": r} for m, r in self.skipped],
        }


def vram_need(model: ModelInfo, *, overhead: float, unknown_gb: float) -> float:
    """Planned VRAM for a model: its file size plus working overhead. A model that runs
    somewhere else (an OpenAI-compatible endpoint) needs none of ours."""
    if not model.local:
        return 0.0
    return (model.size_gb if model.size_gb is not None else unknown_gb) * overhead


def _find(name: str, available: Sequence[ModelInfo]) -> ModelInfo | None:
    """A configured name: ``model`` or ``endpoint/model``. ``qwen3`` also finds ``qwen3:latest``."""
    for model in available:  # the model name as given first: names may contain "/"
        if model.name in (name, f"{name}:latest"):
            return model
    endpoint, sep, rest = name.partition("/")
    if sep:
        for model in available:
            if model.endpoint == endpoint and model.name in (rest, f"{rest}:latest"):
                return model
    return None


def too_large(model: ModelInfo, max_model_gb: float, allow_large: bool) -> str | None:
    """Why a named model is refused for its size, or None. Only local models have a size."""
    if not model.local:
        return None
    return size_refusal(model.name, model.size_gb, max_model_gb, allow_large)


def synthesis_refusal(model: ModelInfo, *, max_model_gb: float, allow_large: bool,
                      card_gb: float | None, overhead: float, unknown_gb: float) -> str | None:
    """Why the synthesis model may not be used, or None. Within the size cap (or allowed
    large): yes. Over the cap: yes when it fits whole on one GPU card, by the same check
    the defaults use (``fits_one_card``); no when it does not, or there is no card size."""
    cap = too_large(model, max_model_gb, allow_large)
    if cap is None:
        return None
    if card_gb is not None and fits_one_card(model, card_gb, overhead=overhead,
                                             unknown_gb=unknown_gb) is not False:
        return None
    need = vram_need(model, overhead=overhead, unknown_gb=unknown_gb)
    card = f"more than one {card_gb:g} GB card (models.gpu_card_gb)" if card_gb is not None \
        else "and no card size is known"
    return (f"{model.name} is {model.size_gb:g} GB, over models.max_model_gb ({max_model_gb:g}), "
            f"and needs about {need:.1f} GB, {card}; set allow_large: true on models.synthesis "
            "to use it anyway")


def choose(
    available: Sequence[ModelInfo],
    *,
    contributors: Sequence[str],
    synthesis: str,
    max_model_gb: float,
    allow_large: Callable[[str], bool] = lambda name: False,
    card_gb: float | None = None,
    overhead: float = 1.2,
    unknown_gb: float = 8.0,
    card_for: Callable[[str], float | None] | None = None,
) -> Choice:
    """The named models, as found on the endpoints. Nothing is added to what was named.
    Contributors are held to the size cap; the synthesis model to fitting on one card
    (``synthesis_refusal``). A synthesis model that cannot be used is a warning, not an
    error: the run goes on and the template writes the synthesis. ``card_for`` gives the
    card of the endpoint a model is on (the pool); without it, ``card_gb`` for all."""
    if not contributors:
        return Choice([], None, error=NO_CONTRIBUTORS)
    if not synthesis:
        return Choice([], None, error=NO_SYNTHESIS)
    chat = [m for m in available if not m.is_embedding]
    choice = Choice([], None)

    def resolve(name: str, role: str) -> ModelInfo | None:
        model = _find(name, chat)
        if model is None:
            choice.notes.append(f"configured {role} {name} is not on any endpoint")
            return None
        why = too_large(model, max_model_gb, allow_large(name) or allow_large(model.name))
        if why is not None:
            choice.refused.append((model.name, why))
            choice.notes.append(f"{role} refused: {why}")
            return None
        return model

    for name in contributors:
        model = resolve(name, "contributor")
        if model is not None and model not in choice.contributors:
            choice.contributors.append(model)
    model = _find(synthesis, chat)
    if model is None:
        why = f"{synthesis} is not on any endpoint"
    else:
        why = synthesis_refusal(model, max_model_gb=max_model_gb,
                                allow_large=allow_large(synthesis) or allow_large(model.name),
                                card_gb=card_for(model.endpoint) if card_for else card_gb,
                                overhead=overhead, unknown_gb=unknown_gb)
    if why is None:
        choice.synthesis = model
    else:
        if model is not None:
            choice.refused.append((model.name, why))
        choice.synthesis_warning = synthesis_fallback(why)
        choice.notes.append(choice.synthesis_warning)
    return choice


def suggest(
    available: Sequence[ModelInfo],
    *,
    max_contributors: int,
    budget_gb: float,
    max_model_gb: float,
    overhead: float,
    unknown_gb: float,
    card_gb: float | None = None,
) -> dict[str, Any]:
    """A lineup a person could configure, from what the endpoints have. Advice only: nothing
    uses it. Different model families first (agreement between unrelated models means
    more), the largest of each that is within the size cap and the VRAM budget, and fits
    on one GPU card when ``card_gb`` is given."""
    def usable(m: ModelInfo) -> bool:
        return (too_large(m, max_model_gb, False) is None
                and vram_need(m, overhead=overhead, unknown_gb=unknown_gb)
                <= min(budget_gb, card_gb if card_gb is not None else budget_gb))

    def weight(m: ModelInfo) -> float:
        return m.size_gb if m.size_gb is not None else unknown_gb

    chat = sorted((m for m in available if not m.is_embedding and usable(m)), key=weight, reverse=True)
    by_family: dict[str, list[ModelInfo]] = {}
    for m in chat:
        by_family.setdefault(m.family or m.name.split(":")[0], []).append(m)
    picked: list[ModelInfo] = []
    rank = 0
    while len(picked) < max_contributors and any(len(v) > rank for v in by_family.values()):
        for family in sorted(by_family, key=lambda f: -weight(by_family[f][0])):
            if len(by_family[family]) > rank and len(picked) < max_contributors:
                picked.append(by_family[family][rank])
        rank += 1
    embedders = sorted((m for m in available if m.is_embedding and too_large(m, max_model_gb, False) is None),
                       key=weight)
    return {
        "contributors": [m.name for m in picked],
        "synthesis": picked[0].name if picked else None,   # one already loaded for the run
        "embed": embedders[0].name if embedders else None,
        "note": "A suggestion only. Nothing uses it until these names are written under "
                "models.contributors and models.synthesis.",
    }


def plan(
    contributors: Sequence[ModelInfo],
    *,
    budget_gb: float,
    overhead: float,
    unknown_gb: float,
    allow_over_budget: bool = False,
    large_ok: Callable[[str], bool] = lambda name: False,
    sequential: bool = False,
) -> Plan:
    """One parallel batch when everything fits the budget together (and ``sequential``
    is not asked for); otherwise one model at a time, in the order given. A model that alone is over the budget runs (alone, the
    host to itself) only when it is an allowed large model; otherwise it is left out."""
    needs = {m.name: vram_need(m, overhead=overhead, unknown_gb=unknown_gb) for m in contributors}
    usable: list[ModelInfo] = []
    skipped: list[tuple[str, str]] = []
    exclusive = False
    for model in contributors:
        need = needs[model.name]
        if need > budget_gb:
            if allow_over_budget or large_ok(model.name):
                exclusive = True
            else:
                skipped.append((model.name,
                                f"needs about {need:.1f} GB, over the {budget_gb:g} GB budget"))
                continue
        usable.append(model)
    if not sequential and not exclusive and sum(needs[m.name] for m in usable) <= budget_gb:
        ordered = sorted(usable, key=lambda m: -needs[m.name])
        return Plan(batches=[ordered] if ordered else [], skipped=skipped, budget_gb=budget_gb,
                    needs=needs, mode="parallel")
    return Plan(batches=[[m] for m in usable], skipped=skipped, budget_gb=budget_gb, needs=needs,
                mode="sequential", exclusive=exclusive)


# ── defaults and the picker ──────────────────────────────────────────────────


@dataclass
class Defaults:
    """What a run uses when the request names nothing, and why."""

    contributors: list[str]
    synthesis: str
    contributors_source: str            # configured | auto
    synthesis_source: str               # configured | auto | none
    count: int
    missing: list[str] = field(default_factory=list)   # configured names no endpoint has
    reasons: list[str] = field(default_factory=list)   # why each auto choice was (not) made

    def key(self) -> tuple:
        return (tuple(self.contributors), self.synthesis, self.contributors_source,
                tuple(self.missing))


def _chat_models(available: Sequence[ModelInfo]) -> list[ModelInfo]:
    """Models that can answer, each name once (an endpoint may list a name twice)."""
    seen: set[str] = set()
    out = []
    for m in available:
        if m.is_embedding or m.name in seen:
            continue
        seen.add(m.name)
        out.append(m)
    return out


def fits_one_card(model: ModelInfo, card_gb: float, *, overhead: float, unknown_gb: float) -> bool | None:
    """Does the model fit whole on one GPU card? None for a model that runs elsewhere."""
    if not model.local:
        return None
    return vram_need(model, overhead=overhead, unknown_gb=unknown_gb) <= card_gb


def effective_count(count: int, max_contributors: int) -> int:
    allowed = [c for c in CONTRIBUTOR_COUNTS if c <= max_contributors] or [1]
    return count if count in allowed else max(c for c in allowed if c <= max(count, 1))


def defaults(available: Sequence[ModelInfo], lineup: "Lineup", *, count: int, overhead: float,
             unknown_gb: float) -> Defaults:
    """Configured contributors (found ones, those that fit one card first, at most
    ``count``); with none configured, the ``count`` smallest local models that fit one
    card and the size cap, a new family before a second of one already picked."""
    count = effective_count(count, lineup.max_contributors)
    chat = _chat_models(available)

    def card_of(m: ModelInfo) -> float:
        return lineup.gpu_card_for(m.endpoint)     # the cards of the endpoint it runs on

    def fits(m: ModelInfo) -> bool:
        return fits_one_card(m, card_of(m), overhead=overhead, unknown_gb=unknown_gb) is not False

    out = Defaults([], "", "configured" if lineup.contributors else "auto",
                   "configured" if lineup.synthesis else "none", count)
    if lineup.contributors:
        found = []
        for name in lineup.contributors:
            m = _find(name, chat)
            if m is None:
                out.missing.append(name)
            elif m.name not in found:
                found.append(m)
        found.sort(key=lambda m: not fits(m))           # stable: one-card models first
        out.contributors = [m.name for m in found[:count]]
    else:
        candidates = []
        for m in sorted(chat, key=lambda m: (m.size_gb if m.size_gb is not None else 1e9, m.name)):
            if not m.local or m.size_gb is None:
                continue        # remote or unsized: only when named
            if too_large(m, lineup.max_model_gb, lineup.may_be_large(m.name)):
                out.reasons.append(f"{m.name} not picked: {m.size_gb:g} GB is over "
                                   f"models.max_model_gb ({lineup.max_model_gb:g})")
            elif not fits(m):
                out.reasons.append(f"{m.name} not picked: needs about "
                                   f"{vram_need(m, overhead=overhead, unknown_gb=unknown_gb):.1f} GB, "
                                   f"more than one {card_of(m):g} GB card")
            else:
                candidates.append(m)
        picked: list[ModelInfo] = []
        families: set[str] = set()
        for m in candidates:                            # pass 1: a family each
            fam = m.family or m.name.split(":")[0]
            if len(picked) < count and fam not in families:
                picked.append(m)
                families.add(fam)
                out.reasons.append(f"{m.name} picked: {m.size_gb:g} GB, the smallest of family "
                                   f"{fam} that fits one {card_of(m):g} GB card")
        for m in candidates:                            # pass 2: fill up, smallest first
            if len(picked) < count and m not in picked:
                picked.append(m)
                out.reasons.append(f"{m.name} picked: {m.size_gb:g} GB, next smallest that "
                                   f"fits one card (too few families to pick only one of each)")
        out.contributors = [m.name for m in picked]
    if lineup.synthesis:
        out.synthesis = lineup.synthesis
        if _find(lineup.synthesis, chat) is None and lineup.synthesis not in out.missing:
            out.missing.append(lineup.synthesis)
    elif out.contributors:
        sized = [m for m in chat if m.name in out.contributors]
        out.synthesis = max(sized, key=lambda m: m.size_gb or 0.0).name
        out.synthesis_source = "auto"
        out.reasons.append(f"{out.synthesis} writes the synthesis: models.synthesis is empty, "
                           "so the largest default contributor stands in")
    return out


def picker(available: Sequence[ModelInfo], lineup: "Lineup", *, count: int, overhead: float,
           unknown_gb: float) -> dict[str, Any]:
    """Every model that can answer, once, with only the defaults selected. Configured
    names that no endpoint has are listed too, marked missing, never selected."""
    d = defaults(available, lineup, count=count, overhead=overhead, unknown_gb=unknown_gb)
    chat = _chat_models(available)
    rows = []
    for m in chat:
        cap = too_large(m, lineup.max_model_gb, lineup.may_be_large(m.name))
        rows.append({
            "model": m.name, "endpoint": m.endpoint, "family": m.family, "size_gb": m.size_gb,
            "vram_gb": round(vram_need(m, overhead=overhead, unknown_gb=unknown_gb), 1),
            "fits_one_gpu": fits_one_card(m, lineup.gpu_card_for(m.endpoint), overhead=overhead,
                                          unknown_gb=unknown_gb),
            "over_cap": cap, "missing": False,
            "configured": any(_find(n, [m]) for n in lineup.contributors),
            "selected": m.name in d.contributors and cap is None,   # over the cap: refused anyway
        })
    for name in d.missing:
        if name in lineup.contributors:
            rows.append({"model": name, "endpoint": None, "family": "", "size_gb": None,
                         "vram_gb": None, "fits_one_gpu": None, "over_cap": None, "missing": True,
                         "configured": True, "selected": False})
    selected = [r["model"] for r in rows if r["selected"]]
    order = {name: i for i, name in enumerate(d.contributors)}
    rows.sort(key=lambda r: (0, order[r["model"]]) if r["selected"]
              else (1 if not r["missing"] else 2, r["model"].lower()))
    notes = []
    if d.missing:
        notes.append("configured but on no endpoint: " + ", ".join(d.missing))
    selected.sort(key=order.__getitem__)
    if len(selected) < d.count:
        notes.append(f"{len(selected)} of {d.count} default contributors selected "
                     f"(reason.contributor_count); pick {d.count - len(selected)} more, or "
                     "run with fewer")
    synthesis_warning = None
    if d.synthesis:
        m = _find(d.synthesis, chat)
        why = (f"{d.synthesis} is not on any endpoint" if m is None else synthesis_refusal(
            m, max_model_gb=lineup.max_model_gb, allow_large=lineup.may_be_large(d.synthesis)
            or lineup.may_be_large(m.name), card_gb=lineup.gpu_card_for(m.endpoint), overhead=overhead,
            unknown_gb=unknown_gb))
        if why is not None:
            synthesis_warning = synthesis_fallback(why)
    warnings = [synthesis_warning] if synthesis_warning else []
    return {
        "models": rows, "selected": selected, "synthesis": d.synthesis or None,
        "synthesis_ok": bool(d.synthesis) and synthesis_warning is None,
        "synthesis_warning": synthesis_warning, "warnings": warnings,
        "synthesis_missing": bool(d.synthesis) and d.synthesis in d.missing,
        "contributors_source": d.contributors_source, "synthesis_source": d.synthesis_source,
        "count": d.count, "counts": [c for c in CONTRIBUTOR_COUNTS if c <= lineup.max_contributors] or [1],
        "max_contributors": lineup.max_contributors, "gpu_card_gb": lineup.gpu_card_gb,
        "missing": d.missing, "reasons": d.reasons, "notes": notes,
    }
