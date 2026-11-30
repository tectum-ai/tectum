import pytest

from tectum_reason.policy import decide, is_non_answer

GOOD = "The bridge opened in 1932 [m1, m2, m3]. It carries eight lanes of traffic [m1, m2]."


def call(**kw):
    base = dict(grounded=False, contributors=3, agreement=0.9, synthesis=GOOD,
                synthesis_method="model", claims=2, min_contributors=3, min_agreement=0.8)
    return decide(**{**base, **kw})


def test_grounded_runs_are_kept_whatever_the_agreement():
    for contributors, agreement in ((1, None), (2, 0.1), (5, 1.0)):
        d = call(grounded=True, contributors=contributors, agreement=agreement)
        assert d.store and d.grounded and d.agreement == agreement and d.contributors == contributors


@pytest.mark.parametrize("contributors,agreement,store", [
    (3, 0.8, True), (3, 0.95, True), (5, 0.8, True),
    (3, 0.79, False), (2, 1.0, False), (1, None, False), (3, None, False), (4, 0.5, False),
])
def test_ungrounded_runs_need_three_models_at_point_eight(contributors, agreement, store):
    d = call(contributors=contributors, agreement=agreement)
    assert d.store is store and d.grounded is False
    if not store:
        assert d.reason.startswith("not grounded")


def test_template_and_non_answers_are_refused_even_when_grounded_and_unanimous():
    best = dict(grounded=True, contributors=5, agreement=1.0)
    assert not call(**best, synthesis_method="template").store
    assert not call(**best, synthesis_method="").store
    assert not call(**best, claims=0).store
    assert not call(**best, synthesis="").store
    assert not call(**best, synthesis="I do not have information about this topic.").store
    assert call(**best).store


def test_thresholds_are_configurable():
    assert call(contributors=2, agreement=0.6, min_contributors=2, min_agreement=0.5).store
    assert not call(contributors=3, agreement=0.9, min_agreement=0.95).store


@pytest.mark.parametrize("text", [
    "", "   ", "Unknown.", "I do not have information about that.",
    "I don't know the answer to this question.", "I cannot answer this from the claims given.",
    "I'm sorry, but I am unable to help with that.", "I am not sure what you mean.",
    "There is not enough information to answer the question.",
    "There is no information in the table about the bridge.",
    "The provided context does not contain anything about tides.",
    "The claims do not mention a date.", "No relevant information was found.",
    "The question cannot be answered from the available claims.",
    "As an AI language model, I have no access to current events.",
    "Based on the table, I do not have enough data to say.",
])
def test_non_answers(text):
    assert is_non_answer(text)


@pytest.mark.parametrize("text", [
    GOOD,
    "The speed of light in a vacuum is 299,792,458 metres per second [m1, m2].",
    "Models disagree: m1 says 1932, m2 says 1937. There is no consensus on the exact date.",
    "No, the bridge is not the longest of its kind [m1, m2, m3].",
    "Tides are caused by the Moon's gravity [m1, m2]. " * 5
    + "One model added that it could not find the tidal range for this bay.",
])
def test_real_answers_are_not_mistaken_for_refusals(text):
    assert not is_non_answer(text)


def test_the_check_errs_towards_not_storing():
    """A real answer that opens like a refusal is treated as one. Not storing a good answer
    costs one more model run later; storing a refusal answers the next person with it."""
    assert is_non_answer("It cannot be answered with one number: the span is 503 m, the length 1,149 m.")
