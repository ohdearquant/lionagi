# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Callable, Sequence
from difflib import SequenceMatcher
from typing import Literal

__all__ = ("string_similarity",)


def cosine_similarity(s1: str, s2: str) -> float:
    if not s1 or not s2:
        return 0.0
    set1, set2 = set(s1), set(s2)
    return len(set1 & set2) / ((len(set1) * len(set2)) ** 0.5)


def hamming_similarity(s1: str, s2: str) -> float:
    if not s1 or len(s1) != len(s2):
        return 0.0
    return sum(c1 == c2 for c1, c2 in zip(s1, s2, strict=True)) / len(s1)


def jaro_distance(s: str, t: str) -> float:
    s_len = len(s)
    t_len = len(t)

    if s_len == 0 and t_len == 0:
        return 1.0

    match_distance = (max(s_len, t_len) // 2) - 1
    match_distance = max(0, match_distance)

    s_matches = [False] * s_len
    t_matches = [False] * t_len

    matches = 0
    transpositions = 0

    for i in range(s_len):
        start = max(0, i - match_distance)
        end = min(i + match_distance + 1, t_len)

        for j in range(start, end):
            if t_matches[j] or s[i] != t[j]:
                continue
            s_matches[i] = t_matches[j] = True
            matches += 1
            break

    if matches == 0:
        return 0.0

    k = 0
    for i in range(s_len):
        if not s_matches[i]:
            continue
        while not t_matches[k]:
            k += 1
        if s[i] != t[k]:
            transpositions += 1
        k += 1

    transpositions //= 2

    return (matches / s_len + matches / t_len + (matches - transpositions) / matches) / 3.0


def jaro_winkler_similarity(s: str, t: str, scaling: float = 0.1) -> float:
    if not 0 <= scaling <= 0.25:
        raise ValueError("Scaling factor must be between 0 and 0.25")

    jaro_sim = jaro_distance(s, t)
    prefix_len = 0
    for s_char, t_char in zip(s, t, strict=False):
        if s_char != t_char:
            break
        prefix_len += 1
        if prefix_len == 4:
            break

    return jaro_sim + (prefix_len * scaling * (1 - jaro_sim))


def levenshtein_distance(a: str, b: str) -> int:
    row = list(range(len(b) + 1))  # the distance of what was read of `a` to each beginning of `b`
    for i, one in enumerate(a, 1):
        above, row = row, [i]
        for j, other in enumerate(b, 1):
            row.append(min(above[j] + 1, row[-1] + 1, above[j - 1] + (one != other)))
    return row[-1]


def levenshtein_similarity(s1: str, s2: str) -> float:
    longest = max(len(s1), len(s2))
    return 1 - levenshtein_distance(s1, s2) / longest if longest else 1.0


def sequence_matcher_similarity(s1: str, s2: str) -> float:
    return SequenceMatcher(None, s1, s2).ratio()


SIMILARITY_ALGO_MAP = {
    "jaro_winkler": jaro_winkler_similarity,
    "levenshtein": levenshtein_similarity,
    "sequence_matcher": sequence_matcher_similarity,
    "hamming": hamming_similarity,
    "cosine": cosine_similarity,
}


SIMILARITY_TYPE = Literal[
    "jaro_winkler",
    "levenshtein",
    "sequence_matcher",
    "hamming",
    "cosine",
]

SimilarityFunc = Callable[[str, str], float]


def string_similarity(
    word: str,
    correct_words: Sequence[str],
    algorithm: SIMILARITY_TYPE | SimilarityFunc = "jaro_winkler",
    threshold: float = 0.0,
    case_sensitive: bool = False,
    return_most_similar: bool = False,
) -> str | list[str] | None:
    """The words that are as like `word` as `threshold` asks, the most alike first, or None when there is none.

    With `case_sensitive` only those that are most alike, and with `return_most_similar` the first of them alone.
    """
    if not correct_words:
        raise ValueError("correct_words must not be empty")
    if not 0.0 <= threshold <= 1.0:
        raise ValueError("threshold must be between 0.0 and 1.0")
    measure = SIMILARITY_ALGO_MAP.get(algorithm) if isinstance(algorithm, str) else algorithm
    if not callable(measure):
        raise ValueError(f"algorithm must be a callable or one of {[*SIMILARITY_ALGO_MAP]}")

    def read(text: str) -> str:
        return text if case_sensitive else text.lower()

    asked = read(str(word))
    scored = []
    for name in map(str, correct_words):
        if algorithm == "hamming" and len(read(name)) != len(asked):
            continue
        if (score := measure(asked, read(name))) >= threshold:
            scored.append((score, name))
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)  # equal ones keep their order
    if return_most_similar:
        return scored[0][1]
    return [name for score, name in scored if not case_sensitive or score == scored[0][0]]
