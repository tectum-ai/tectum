"""One quorum run: the same prompt to every contributor, then divergence analysis,
then synthesis from the claim table. Calls models; touches no database."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Sequence

from tectum_common.modelguard import is_resident

from . import analysis, planner, prompts
from .config import Lineup, ReasonConfig
from .llm import ModelClient, ModelError, ModelInfo

log = logging.getLogger("tectum.reason.quorum")


@dataclass
class Answer:
    model: str
    endpoint: str
    ok: bool
    batch: int
    content: str = ""
    thinking: str = ""
    error: str | None = None
    unreachable: bool = False
    duration_ms: int | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    drift: float | None = None


@dataclass
class RunResult:
    answers: list[Answer]
    plan: dict[str, Any]
    notes: list[str] = field(default_factory=list)
    similarities: dict[tuple[str, str], float] = field(default_factory=dict)
    agreement: float | None = None
    similarity_method: str = "embedding"
    claims: list[dict[str, Any]] = field(default_factory=list)       # the claim table
    mentions: list[dict[str, Any]] = field(default_factory=list)     # each claim as worded
    drift: list[dict[str, Any]] = field(default_factory=list)        # one row per model
    synthesis: str = ""
    synthesis_model: str = ""
    synthesis_method: str = ""
    synthesis_thinking: str = ""

    @property
    def answered(self) -> list[Answer]:
        return [a for a in self.answers if a.ok]

    @property
    def endpoint_unreachable(self) -> bool:
        """Nobody answered and every failure was the endpoint itself not answering:
        the model host is off, which is a reason to wait, not a failed run."""
        return not self.answered and bool(self.answers) and all(a.unreachable for a in self.answers)


class Quorum:
    def __init__(self, client: ModelClient, config: ReasonConfig, lineup: Lineup) -> None:
        self.client = client
        self.cfg = config
        self.lineup = lineup

    # ── steps ────────────────────────────────────────────────────────────────

    async def _ask(self, model: ModelInfo, messages: list[dict[str, str]], batch: int,
                   keep_alive: str | int | None = None) -> Answer:
        started = time.monotonic()

        def took() -> int:   # a failed call is timed too: a timeout is where the minutes went
            return int((time.monotonic() - started) * 1000)

        try:
            reply = await self.client.chat(model, messages, timeout_s=self.cfg.model_timeout_s,
                                           temperature=self.cfg.temperature, keep_alive=keep_alive,
                                           think=self._think(model))
        except ModelError as exc:
            return Answer(model=model.name, endpoint=model.endpoint, ok=False, batch=batch,
                          error=str(exc)[:300], unreachable=exc.unreachable, duration_ms=took())
        except Exception as exc:  # one model's failure must never take the others down
            log.exception("contributor call crashed", extra={"model": model.name})
            return Answer(model=model.name, endpoint=model.endpoint, ok=False, batch=batch,
                          error=f"internal error: {type(exc).__name__}", duration_ms=took())
        return Answer(model=model.name, endpoint=model.endpoint, ok=True, batch=batch,
                      content=reply.content, thinking=reply.thinking,
                      duration_ms=reply.duration_ms, tokens_in=reply.tokens_in,
                      tokens_out=reply.tokens_out)

    def _think(self, model: ModelInfo) -> bool | str | None:
        """Ollama's ``think`` for this model (models.think, or its entry's own)."""
        return self.lineup.think_for(model.name) if model.kind == "ollama" else None

    async def _vectors(self, texts: Sequence[str], result: RunResult) -> list[list[float]]:
        """Embeddings when a model provides them; otherwise the lexical fallback, noted once."""
        if result.similarity_method == "embedding":
            ep, model = self.lineup.embed_endpoint, self.lineup.embed_model
            if ep and model:
                try:
                    return await self.client.embed(ep, model, list(texts),
                                                   timeout_s=self.cfg.model_timeout_s)
                except ModelError as exc:
                    result.notes.append(f"embedding model unavailable ({exc}); "
                                        "similarity is by shared wording only")
            else:
                result.notes.append("no embedding model configured; similarity is by shared "
                                    "wording only")
            result.similarity_method = "lexical"
        return [analysis.lexical_vector(t) for t in texts]

    async def _claims_of(self, answer: Answer, extractor: ModelInfo | None,
                         result: RunResult) -> list[str]:
        limit = self.cfg.max_claims_per_answer
        if extractor is not None:
            try:
                reply = await self.client.chat(
                    extractor, prompts.claims_messages(answer.content, limit),
                    timeout_s=self.cfg.model_timeout_s, temperature=0.0, json_mode=True,
                    think=self._think(extractor))
                claims = analysis.parse_claims(reply.content, limit)
                if claims:
                    return claims
            except (ModelError, ValueError) as exc:
                result.notes.append(f"claim extraction for {answer.model} fell back to "
                                    f"sentences ({type(exc).__name__})")
        return analysis.sentence_claims(answer.content, limit)

    def plan(self, contributors: Sequence[ModelInfo],
             large_ok: Callable[[str], bool] | None = None) -> planner.Plan:
        cfg = self.cfg
        return planner.plan(
            contributors, budget_gb=self.lineup.vram_budget_gb, overhead=cfg.vram_overhead,
            unknown_gb=cfg.unknown_model_gb, allow_over_budget=cfg.allow_over_budget,
            large_ok=large_ok or self.lineup.may_be_large,
            sequential=cfg.contributors_one_at_a_time)

    # ── the run ──────────────────────────────────────────────────────────────

    async def run(self, question: str, context: str, contributors: Sequence[ModelInfo],
                  synthesis_model: ModelInfo | None, claims_model: ModelInfo | None = None,
                  notes: Sequence[str] = (), *,
                  admit: Callable[[Sequence[ModelInfo], Mapping[str, float], bool],
                                  Awaitable[Mapping[str, float] | None]] | None = None,
                  embed_model: ModelInfo | None = None,
                  large_ok: Callable[[str], bool] | None = None) -> RunResult:
        """``admit(models, needs, later)`` is asked before every batch and before the
        analysis models; it returns when they may be used (with what the host had resident
        at that moment, if it knows) and raises (room.NoRoom) when the host has no room,
        which ends the run without a result. Nothing is loaded before its batch is asked."""
        cfg = self.cfg
        the_plan = self.plan(contributors, large_ok)
        analyst = claims_model or synthesis_model
        the_plan.kept = analyst.name if analyst is not None else None
        result = RunResult(answers=[], plan=the_plan.to_dict(), notes=list(notes))
        for model, reason in the_plan.skipped:
            result.notes.append(f"{model} not run: {reason}")

        # 1. Fan-out. One prompt, identical for everyone. Batches follow the VRAM plan:
        #    parallel inside a batch, one batch after another.
        messages = prompts.contributor_messages(question, context[: cfg.context_chars])
        for index, batch in enumerate(the_plan.batches):
            resident = await admit(batch, the_plan.needs, index > 0) if admit is not None else None
            # One at a time: the model leaves as soon as it has answered (keep_alive 0), so
            # the next one never shares the host with it. A model that was resident before
            # this run asked for it is somebody else's, or shared: it is left as it was.
            drop = {m.name for m in batch
                    if the_plan.unloads(index, m.name) and m.kind == "ollama"
                    and not is_resident(m.name, resident or {})}
            result.answers += await asyncio.gather(*(
                self._ask(m, messages, index, 0 if m.name in drop else None) for m in batch))
        for answer in result.answers:
            if not answer.ok:
                result.notes.append(f"{answer.model} did not answer: {answer.error}")
        answered = result.answered
        if not answered:
            return result
        names = [a.model for a in answered]

        # The models the analysis needs (embedding, claim extraction, synthesis) pass the
        # same gate. Usually they are resident already: the synthesis model is a contributor.
        if admit is not None:
            stage = list({m.name: m for m in (embed_model, claims_model or synthesis_model,
                                              synthesis_model) if m is not None}.values())
            if stage:
                await admit(stage, {m.name: planner.vram_need(
                    m, overhead=cfg.vram_overhead, unknown_gb=cfg.unknown_model_gb) for m in stage}, True)

        # 2. Answers as vectors: pairwise similarity and drift from the group centroid.
        vectors = await self._vectors([a.content for a in answered], result)
        result.similarities = analysis.similarity_matrix(names, vectors)
        result.agreement = analysis.mean_agreement(result.similarities)
        drift = analysis.drift_from_centroid(names, vectors)
        for answer in answered:
            answer.drift = drift[answer.model]

        # 3. Claims: extracted per answer, clustered across models, labelled by support.
        extractor = claims_model or synthesis_model
        mentions: list[tuple[str, str]] = []
        for answer in answered:
            mentions += [(answer.model, c) for c in await self._claims_of(answer, extractor, result)]
        clusters = analysis.cluster_claims(
            mentions, await self._vectors([c for _, c in mentions], result),
            cfg.claim_match_threshold) if mentions else []
        contradictions: set[frozenset[int]] = set()
        if len(clusters) >= 2 and len(answered) >= 2 and extractor is not None:
            try:
                reply = await self.client.chat(
                    extractor, prompts.judge_messages([c.representative for c in clusters]),
                    timeout_s=cfg.model_timeout_s, temperature=0.0, json_mode=False,
                    think=self._think(extractor))
                contradictions = analysis.parse_pairs(reply.content, len(clusters))
            except (ModelError, ValueError) as exc:
                result.notes.append("contradiction check unavailable "
                                    f"({type(exc).__name__}); claims labelled by support only")
        analysis.label_clusters(clusters, len(answered), contradictions)
        result.claims = [
            {"cluster": c.index, "label": c.label, "claim": c.representative, "models": c.models,
             "support": len(c.models), "answered": len(answered), "contradicts": c.contradicts}
            for c in clusters
        ]
        result.mentions = [{"cluster": c.index, "model": m, "claim": text}
                           for c in clusters for m, text in c.mentions]
        counts = analysis.per_model_counts(clusters, names)
        result.drift = [
            {"model": a.model, "drift": a.drift,
             "mean_similarity": analysis.mean_similarity_to_others(a.model, result.similarities),
             "answered": len(answered), "method": result.similarity_method, **counts[a.model]}
            for a in answered
        ]

        # 4. Synthesis, written from the claim table and nothing else.
        table = prompts.claim_table(result.claims, names)
        if synthesis_model is not None and result.claims:
            try:
                reply = await self.client.chat(
                    synthesis_model, prompts.synthesis_messages(question, table),
                    timeout_s=cfg.model_timeout_s, temperature=cfg.temperature,
                    think=self._think(synthesis_model))
                result.synthesis, result.synthesis_thinking = reply.content, reply.thinking
                result.synthesis_model, result.synthesis_method = synthesis_model.name, "model"
                if not any(name in reply.content for name in names):
                    result.notes.append("the synthesis text cites no model by name; "
                                        "see the claim table for who backed what")
            except ModelError as exc:
                warning = (f"{planner.WARNING}synthesis model {synthesis_model.name} did not answer "
                           f"({exc}); synthesis written from the claim table by template")
                log.warning("synthesis model did not answer; the template wrote the synthesis",
                            extra={"model": synthesis_model.name, "error": str(exc)})
                result.notes.append(warning)
        if not result.synthesis:
            result.synthesis = prompts.template_synthesis(result.claims, names)
            result.synthesis_method = "template"
        return result
