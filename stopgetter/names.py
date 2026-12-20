from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Mapping, Sequence

from rapidfuzz import fuzz, process

_WORD = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class NameKey:
    tokens: tuple[str, ...]

    @property
    def compact(self) -> str:
        return "".join(self.tokens)

    @property
    def spaced(self) -> str:
        return " ".join(self.tokens)

    @property
    def sorted_spaced(self) -> str:
        return " ".join(sorted(self.tokens))


class NameNormaliser:
    def __init__(self, abbreviations: Mapping[str, str] | None = None, stopwords: Sequence[str] = ()):
        self.abbreviations = {k.lower(): v.lower() for k, v in (abbreviations or {}).items()}
        self.stopwords = {w.lower() for w in stopwords}

    def key(self, name: object) -> NameKey:
        if not isinstance(name, str):
            return NameKey(())
        text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").lower()
        text = text.replace("&", " and ").replace("'", "").replace("\u2019", "")
        tokens: list[str] = []
        for word in _WORD.findall(text):
            expanded = self.abbreviations.get(word, word)
            for part in expanded.split():
                if part not in self.stopwords:
                    tokens.append(part)
        return NameKey(tuple(tokens))

    def normalise(self, name: object) -> str:
        return self.key(name).compact

    def similarity(self, a: object, b: object) -> float:
        ka = self.key(a)
        kb = self.key(b)
        return similarity_keys(ka, kb)


def similarity_keys(a: NameKey, b: NameKey) -> float:
    if not a.tokens or not b.tokens:
        return 0.0
    plain = fuzz.ratio(a.compact, b.compact)
    reordered = fuzz.ratio(a.sorted_spaced, b.sorted_spaced)
    return max(plain, reordered) / 100.0


class NameIndex:
    def __init__(self, names: Sequence[object], normaliser: NameNormaliser):
        self.normaliser = normaliser
        self.keys = [normaliser.key(n) for n in names]
        self._by_compact: dict[str, list[int]] = {}
        for i, k in enumerate(self.keys):
            if k.compact:
                self._by_compact.setdefault(k.compact, []).append(i)
        self._unique_compact = list(self._by_compact.keys())
        self._unique_sorted: dict[str, list[str]] = {}
        for compact in self._unique_compact:
            first = self.keys[self._by_compact[compact][0]]
            self._unique_sorted.setdefault(first.sorted_spaced, []).append(compact)
        self._sorted_list = list(self._unique_sorted.keys())

    def exact(self, name: object) -> list[int]:
        compact = self.normaliser.normalise(name)
        return list(self._by_compact.get(compact, [])) if compact else []

    def fuzzy(self, name: object, cutoff: float, limit: int = 20) -> list[tuple[int, float]]:
        key = self.normaliser.key(name)
        if not key.tokens or not self._unique_compact:
            return []
        scores: dict[str, float] = {}
        for match, score, _ in process.extract(
            key.compact, self._unique_compact, scorer=fuzz.ratio, score_cutoff=cutoff * 100, limit=limit
        ):
            scores[match] = max(scores.get(match, 0.0), score / 100.0)
        for match, score, _ in process.extract(
            key.sorted_spaced, self._sorted_list, scorer=fuzz.ratio, score_cutoff=cutoff * 100, limit=limit
        ):
            for compact in self._unique_sorted[match]:
                scores[compact] = max(scores.get(compact, 0.0), score / 100.0)
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
        out: list[tuple[int, float]] = []
        for compact, score in ranked:
            for i in self._by_compact[compact]:
                out.append((i, score))
        return out
