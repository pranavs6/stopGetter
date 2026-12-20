from __future__ import annotations

from stopgetter.names import NameIndex, NameNormaliser

ABBREVIATIONS = {"rd": "road", "st": "street", "stn": "station", "sq": "square"}


def test_normalise_handles_case_accents_punctuation_and_abbreviations():
    n = NameNormaliser(ABBREVIATIONS)
    assert n.normalise("St. George's Sq") == n.normalise("street georges square")
    assert n.normalise("Café Rd") == "caferoad"
    assert n.normalise("Elephant & Castle") == "elephantandcastle"
    assert n.normalise(None) == ""


def test_stopwords_are_removed():
    n = NameNormaliser(stopwords=["the"])
    assert n.normalise("The Mall") == n.normalise("Mall")


def test_similarity_tolerates_reordering_and_typos():
    n = NameNormaliser(ABBREVIATIONS)
    assert n.similarity("Station Road / High Street", "High Street / Station Road") == 1.0
    assert n.similarity("Wesminster Abbey", "Westminster Abbey") > 0.9
    assert n.similarity("Camden Town", "Kings Cross") < 0.5
    assert n.similarity("", "Kings Cross") == 0.0


def test_index_exact_and_fuzzy():
    n = NameNormaliser(ABBREVIATIONS)
    idx = NameIndex(["Victoria Station", "Victoria Stn", "Vauxhall", "Oxford Circus"], n)
    assert sorted(idx.exact("VICTORIA STATION")) == [0, 1]
    fuzzy = idx.fuzzy("Viictoria Statoin", cutoff=0.75)
    assert {i for i, _ in fuzzy} == {0, 1}
    assert all(score >= 0.75 for _, score in fuzzy)
    assert idx.fuzzy("Oxford Circus", cutoff=0.75)[0][0] == 3
    assert idx.fuzzy("Paddington", cutoff=0.75) == []
