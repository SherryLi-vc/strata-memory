"""Bounded, opt-in text MMR over authorized references in lexical priority order."""

from fractions import Fraction


def _overlap(left, right):
    return Fraction(len(left & right), max(1, len(left | right)))


def select(forms: dict[str, frozenset[str]], queries: tuple[frozenset[str], ...]) -> tuple[str, ...]:
    """Keep the caller's first (possibly mandatory) anchor, then diversify.

    Both terms use Jaccard on the same features. Equal weights cancel the
    common 1/2 factor. Stable max preserves the lexical tie break. Equal token
    sets do not imply identical facts, e.g. port values can tokenize alike.
    """
    if len(forms) > 32 or not 1 <= len(queries) <= 2:
        raise ValueError("INVALID_DIVERSITY_INPUT")
    if len(forms) < 2:
        return tuple(forms)
    remaining = dict(forms)
    selected = [next(iter(remaining))]
    relevance = {k: max(_overlap(words, q) for q in queries) for k, words in forms.items()}
    penalty = dict.fromkeys(forms, Fraction())
    while len(selected) < min(3, len(forms)):
        anchor = remaining.pop(selected[-1])
        for key, words in remaining.items():
            penalty[key] = max(penalty[key], _overlap(anchor, words))
        selected.append(max(remaining, key=lambda key: relevance[key] - penalty[key]))
    return tuple(selected)
