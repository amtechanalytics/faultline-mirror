"""Deterministic statistics in pure Python (no numerical libraries, so results are byte-identical everywhere)."""
from __future__ import annotations

import math
import random

SEED = 20261109
B = 10000


def mean(xs):
    return sum(xs) / len(xs) if xs else float("nan")


def bootstrap_ci(xs: list[float], b: int = B, seed: int = SEED, alpha: float = 0.05) -> tuple[float, float]:
    """Percentile CI of the mean; xs are per-event values (events are the resampling clusters)."""
    if not xs:
        return float("nan"), float("nan")
    rng = random.Random(seed)
    n = len(xs)
    ms = []
    for _ in range(b):
        s = 0.0
        for _ in range(n):
            s += xs[rng.randrange(n)]
        ms.append(s / n)
    ms.sort()
    lo = ms[int(math.floor(alpha / 2 * b))]
    hi = ms[min(b - 1, int(math.ceil((1 - alpha / 2) * b)) - 1)]
    return lo, hi


def wilson(k: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    if n == 0:
        return float("nan"), float("nan")
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def _norm_sf(z: float) -> float:
    return 0.5 * math.erfc(z / math.sqrt(2))


def wilcoxon(diffs: list[float]) -> float:
    """Two-sided Wilcoxon signed-rank p-value (zeros dropped; exact for n <= 20, normal approximation with tie
    correction otherwise)."""
    d = [x for x in diffs if x != 0]
    n = len(d)
    if n == 0:
        return 1.0
    order = sorted(range(n), key=lambda i: abs(d[i]))
    ranks = [0.0] * n
    i = 0
    ties = []
    while i < n:
        j = i
        while j + 1 < n and abs(d[order[j + 1]]) == abs(d[order[i]]):
            j += 1
        r = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = r
        ties.append(j - i + 1)
        i = j + 1
    wp = sum(r for r, x in zip(ranks, d) if x > 0)
    if n <= 20 and all(t == 1 for t in ties):
        # exact distribution of W+ by dynamic programming
        tot = n * (n + 1) // 2
        cnt = [0] * (tot + 1)
        cnt[0] = 1
        for k in range(1, n + 1):
            for s in range(tot, k - 1, -1):
                cnt[s] += cnt[s - k]
        allc = 2 ** n
        w = int(round(wp))
        lo = sum(cnt[: w + 1]) / allc
        hi = sum(cnt[w:]) / allc
        return min(1.0, 2 * min(lo, hi))
    mu = n * (n + 1) / 4
    var = n * (n + 1) * (2 * n + 1) / 24 - sum(t ** 3 - t for t in ties) / 48
    if var <= 0:
        return 1.0
    z = (abs(wp - mu) - 0.5) / math.sqrt(var)
    return min(1.0, 2 * _norm_sf(max(z, 0.0)))


def cliffs_delta(a: list[float], b: list[float]) -> float:
    if not a or not b:
        return float("nan")
    gt = lt = 0
    for x in a:
        for y in b:
            gt += x > y
            lt += x < y
    return (gt - lt) / (len(a) * len(b))


def holm(ps: list[float]) -> list[float]:
    m = len(ps)
    order = sorted(range(m), key=lambda i: ps[i])
    adj = [0.0] * m
    run = 0.0
    for rank, i in enumerate(order):
        run = max(run, min(1.0, (m - rank) * ps[i]))
        adj[i] = run
    return adj


def _logcomb(n, k):
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def fisher_exact(a: int, b: int, c: int, d: int) -> float:
    """Two-sided Fisher exact test for [[a, b], [c, d]]."""
    r1, c1, n = a + b, a + c, a + b + c + d
    if n == 0:
        return 1.0

    def p(x):
        return math.exp(_logcomb(c1, x) + _logcomb(n - c1, r1 - x) - _logcomb(n, r1))
    obs = p(a)
    lo, hi = max(0, r1 + c1 - n), min(r1, c1)
    return min(1.0, sum(p(x) for x in range(lo, hi + 1) if p(x) <= obs * (1 + 1e-9)))


def mcnemar_exact(b: int, c: int) -> float:
    """Exact (binomial) McNemar p-value from the discordant counts."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    s = sum(math.exp(_logcomb(n, i) - n * math.log(2)) for i in range(k + 1))
    return min(1.0, 2 * s)


def kappa(a: list, b: list) -> float:
    n = len(a)
    if n == 0:
        return float("nan")
    cats = sorted(set(a) | set(b))
    po = sum(x == y for x, y in zip(a, b)) / n
    pe = sum((a.count(c) / n) * (b.count(c) / n) for c in cats)
    return 1.0 if pe == 1 else (po - pe) / (1 - pe)


def f1(pred: set, gold: set) -> float:
    if not pred and not gold:
        return 1.0
    tp = len(pred & gold)
    if tp == 0:
        return 0.0
    p, r = tp / len(pred), tp / len(gold)
    return 2 * p * r / (p + r)


def fmt(x, nd=4) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return ""
    return f"{x:.{nd}f}"
