import pytest

from tectum_reason import analysis as A


def vec(text):
    return A.lexical_vector(text, 64)


def test_similarity_matrix_agreement_and_drift():
    texts = {"a": "the bridge opened in 1932", "b": "the bridge opened in 1932",
             "c": "bananas are yellow fruit"}
    models, vectors = list(texts), [vec(t) for t in texts.values()]
    sims = A.similarity_matrix(models, vectors)
    assert sims[("a", "b")] == 1.0 and sims[("a", "c")] == 0.0 and set(sims) == {("a", "b"), ("a", "c"), ("b", "c")}
    assert A.mean_agreement(sims) == pytest.approx(1 / 3, abs=1e-3)
    drift = A.drift_from_centroid(models, vectors)
    assert drift["a"] == drift["b"] < drift["c"]  # the odd one out sits furthest from the group
    assert A.drift_from_centroid(["solo"], [vec("x")]) == {"solo": 0.0}
    assert A.mean_agreement({}) is None and A.mean_similarity_to_others("c", sims) == 0.0
    assert A.cosine([1, 0], [1, 0, 0]) == 0.0 and A.cosine([0, 0], [1, 0]) == 0.0


def test_parse_claims_accepts_arrays_objects_and_fences_and_rejects_prose():
    assert A.parse_claims('["One fact.", " Two   facts. ", "one fact.", 7, ""]', 10) == ["One fact.", "Two facts."]
    assert A.parse_claims('```json\n{"claims": [{"claim": "A."}, {"text": "B."}]}\n```', 10) == ["A.", "B."]
    assert A.parse_claims('Here you go: ["A.", "B.", "C."]', 2) == ["A.", "B."]
    for bad in ("I could not find any claims.", '{"note": "none"}', "42"):
        with pytest.raises(ValueError):
            A.parse_claims(bad, 10)


def test_sentence_claims_fallback():
    text = ("The bridge opened in 1932. It spans 503 metres! Is it tall?\n"
            "- It carries eight lanes of traffic.\n2. Tolls were removed in 1988.\nShort.")
    assert A.sentence_claims(text, 10) == [
        "The bridge opened in 1932.", "It spans 503 metres!",
        "It carries eight lanes of traffic.", "Tolls were removed in 1988."]
    assert len(A.sentence_claims(text, 2)) == 2


def test_parse_pairs():
    assert A.parse_pairs("[[1, 2], [2, 3], [3, 3], [9, 1], [1, 2], [true, 2], [1]]", 3) == {
        frozenset({0, 1}), frozenset({1, 2})}
    assert A.parse_pairs('{"contradictions": [[2, 1]]}', 2) == {frozenset({0, 1})}
    assert A.parse_pairs("[]", 5) == set()
    with pytest.raises(ValueError):
        A.parse_pairs("none of them", 3)


def cluster(mentions, threshold=0.8):
    return A.cluster_claims(mentions, [vec(c) for _, c in mentions], threshold)


def test_clustering_groups_the_same_claim_across_models():
    mentions = [("a", "The bridge opened in 1932."), ("b", "the bridge opened in 1932"),
                ("c", "The bridge opened in 1932."), ("a", "It has eight lanes."),
                ("c", "Bananas are yellow.")]
    clusters = cluster(mentions)
    assert [c.models for c in clusters] == [["a", "b", "c"], ["a"], ["c"]]
    assert clusters[0].representative.lower().startswith("the bridge opened in 1932")
    assert len(cluster(mentions, threshold=0.0)) == 1  # everything merges at threshold 0


def test_labels_consensus_majority_contested_solo():
    def labelled(mentions, answered, contradictions=frozenset()):
        clusters = cluster(mentions)
        A.label_clusters(clusters, answered, set(contradictions))
        return [(c.label, c.models, c.contradicts) for c in clusters]

    four = ["a", "b", "c", "d"]
    all_agree = [(m, "Water boils at 100 degrees.") for m in four]
    assert labelled(all_agree, 4) == [("consensus", four, [])]
    three_one = [(m, "Water boils at 100 degrees.") for m in "abc"] + [("d", "Lead melts at 327 degrees.")]
    assert labelled(three_one, 4) == [("majority", ["a", "b", "c"], []), ("solo", ["d"], [])]
    # A 2-2 split with no majority: both sides are contested even with no contradiction found...
    split = [("a", "Opened in 1932."), ("b", "Opened in 1932."), ("c", "Opened in 1937."), ("d", "Opened in 1937.")]
    assert [x[0] for x in labelled(split, 4)] == ["contested", "contested"]
    # ...and a contradiction makes a majority claim contested too, on both sides.
    assert labelled(three_one, 4, {frozenset({0, 1})}) == [
        ("contested", ["a", "b", "c"], [1]), ("contested", ["d"], [0])]
    # One model alone: nothing to agree with, so its claims are solo, never consensus.
    assert labelled([("a", "Opened in 1932.")], 1) == [("solo", ["a"], [])]
    # Two models, both make it: consensus. Two models, one makes it: solo.
    assert labelled([("a", "X is big."), ("b", "X is big.")], 2)[0][0] == "consensus"


def test_per_model_counts_and_topic():
    clusters = cluster([("a", "Fact one is true."), ("b", "Fact one is true."), ("b", "Only b says this.")])
    A.label_clusters(clusters, 2)
    counts = A.per_model_counts(clusters, ["a", "b", "c"])
    assert counts["b"] == {"total_claims": 2, "solo_claims": 1, "contested_claims": 0}
    assert counts["a"]["total_claims"] == 1 and counts["c"]["total_claims"] == 0
    assert A.topic_of("How does a heat pump work in winter?") == "heat pump work"
    assert A.topic_of("what is it") == ""
