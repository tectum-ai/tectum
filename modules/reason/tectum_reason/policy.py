"""When a finished run's synthesis may go into memory.

Memory answers the next person who asks the same thing, with no model involved, so
only an answer worth repeating belongs there. Agreement between models is not truth
(two small models can share a mistake), and a polite refusal is not an answer.

A synthesis is stored only when

  * the run was grounded by fetch (the models were given fetched sources), or
  * at least `store_min_contributors` models answered and their agreement was at
    least `store_min_agreement`,

and never when the synthesis is the template fallback (the synthesis model did not
answer) or is a non-answer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Phrases by which a model says it has nothing to say. Matched near the start of the
# text: an answer that ends with a caveat is still an answer.
_NON_ANSWER = re.compile(
    r"\b("
    r"i (do not|don't|cannot|can't|could not|couldn't) (have|know|find|answer|provide|determine|access)"
    r"|i('m| am) (not able|unable|not sure|sorry)"
    r"|i have no (information|data|knowledge)"
    r"|(there is|there's) (no|not enough|insufficient) (information|data|evidence|context)"
    r"|no (relevant |reliable |usable )?(information|data|claims?|answers?) (is |are |was |were )?(available|found|provided)"
    r"|(not|isn't|is not) (enough|sufficient) information"
    r"|(cannot|can't|could not|unable to) (be )?(answer(ed)?|determine[d]?|provide[d]?)"
    r"|the (provided |given |available )?(context|reference|sources?|claims?|table) (does|do) not (contain|include|provide|mention|address)"
    r"|as an ai\b"
    r")",
    re.IGNORECASE,
)
_HEAD_CHARS = 240
_MIN_ANSWER_CHARS = 12


def is_non_answer(text: str) -> bool:
    """True for an empty or trivially short text, or one that opens by declining to answer.

    A heuristic over wording, and deliberately one-sided: a real answer that opens like a
    refusal is not stored (cost: the question is answered by the models again next time),
    which is cheaper than serving a stored refusal to everyone who asks afterwards."""
    stripped = (text or "").strip()
    if len(stripped) < _MIN_ANSWER_CHARS:
        return True
    return bool(_NON_ANSWER.search(stripped[:_HEAD_CHARS]))


@dataclass(frozen=True)
class StoreDecision:
    store: bool
    reason: str          # one sentence, recorded in the run's notes when the answer is not kept
    grounded: bool
    agreement: float | None
    contributors: int


def decide(*, grounded: bool, contributors: int, agreement: float | None, synthesis: str,
           synthesis_method: str, claims: int, min_contributors: int,
           min_agreement: float) -> StoreDecision:
    def out(store: bool, reason: str) -> StoreDecision:
        return StoreDecision(store, reason, grounded, agreement, contributors)

    if synthesis_method != "model":
        return out(False, "the synthesis is the template fallback, not a model's synthesis")
    if claims == 0 or is_non_answer(synthesis):
        return out(False, "the synthesis is a non-answer")
    if grounded:
        return out(True, "grounded by fetched sources")
    if contributors >= min_contributors and agreement is not None and agreement >= min_agreement:
        return out(True, f"{contributors} models agreed ({agreement:.2f})")
    if contributors < min_contributors:
        return out(False, f"not grounded, and only {contributors} model(s) answered "
                          f"({min_contributors} needed)")
    shown = "unknown" if agreement is None else f"{agreement:.2f}"
    return out(False, f"not grounded, and agreement {shown} is below {min_agreement:.2f}")
