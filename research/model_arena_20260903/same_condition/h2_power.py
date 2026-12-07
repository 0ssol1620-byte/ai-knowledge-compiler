"""Power statement for the Arena H2 comparison, from the RTR-10 dev2 matrix. Offline, stdlib only.

Everything here is a PROJECTION from 60 dev2 pages per stratum to the 225 H2 pages per stratum. It
assumes dev2's per-page variability carries over and that pages are independent. It is UNCALIBRATED:
it says which margins H2 cannot resolve, it does not calibrate any threshold. No gold is read: the
input is the per-page count matrix (fields exact / fields total / all-exact flag), never field text.

    resolvable margin = (z_a + z_b) x projected SE   (non-inferiority, true difference 0,
                                                       one-sided alpha 0.025, power 0.80)
"""

from __future__ import annotations

import json
import math
import random
from collections.abc import Callable, Sequence
from typing import Any

Z_ALPHA = 1.959964  # one-sided 0.025 (equals two-sided 0.05 for an interval)
Z_BETA = 0.841621  # power 0.80
BOOT_B = 2000
BOOT_SEED = 20261207
H2_PAGES = 225  # RTR-9 H2 ("eg04"): 225 source pages per stratum (build receipt census.documents)
DEV2_PAGES = 60


class PowerError(ValueError):
    """Named refusal: the inputs cannot support a power statement."""


def _pmf(n: int, k: int, p: float) -> float:
    if k < 0 or k > n:
        return 0.0
    if p <= 0.0:
        return 1.0 if k == 0 else 0.0
    if p >= 1.0:
        return 1.0 if k == n else 0.0
    log = math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
    return math.exp(log + k * math.log(p) + (n - k) * math.log1p(-p))


def _critical(nd: int, alpha: float) -> int:
    """Largest k with P(Bin(nd, 1/2) <= k) * 2 <= alpha, or -1 (never rejects). Exact McNemar."""
    cum, k_best = 0.0, -1
    for k in range(nd // 2 + 1):
        cum += _pmf(nd, k, 0.5)
        if 2 * cum <= alpha:
            k_best = k
        else:
            break
    return k_best


def mcnemar_power(n: int, pd: float, d: float, alpha: float = 0.05) -> float:
    """Exact power of the two-sided exact McNemar test on n pairs.

    pd = probability a pair is discordant; d = P(b-type) - P(c-type), 0 <= d <= pd.
    """
    if n < 1 or not 0.0 < pd <= 1.0 or not 0.0 <= d <= pd:
        raise PowerError(f"bad inputs n={n} pd={pd} d={d}")
    q = (pd + d) / (2 * pd)  # P(b-type | discordant)
    total = 0.0
    for nd in range(1, n + 1):
        pn = _pmf(n, nd, pd)
        if pn < 1e-15:
            continue
        k = _critical(nd, alpha)
        if k < 0:
            continue
        tail = sum(_pmf(nd, b, q) for b in range(k + 1)) + sum(
            _pmf(nd, b, q) for b in range(nd - k, nd + 1)
        )
        total += pn * tail
    return min(1.0, total)


def min_detectable_d(n: int, pd: float, target: float = 0.80, alpha: float = 0.05) -> float | None:
    """Smallest |b-c| / n (steps of 0.005) the exact McNemar detects with the target power; None if
    even d = pd is not enough (only the discordance it could ever see is below the target)."""
    step = 0.005
    d = step
    while d <= pd + 1e-12:
        if mcnemar_power(n, pd, min(d, pd), alpha) >= target:
            return round(d, 3)
        d += step
    return None


Page = tuple[int, int, bool]  # (fields exact, fields total, all fields exact and no failure)


def _boot(
    pages: Sequence[tuple[Page, ...]],
    stat: Callable[[Sequence[tuple[Page, ...]]], float],
    b: int,
    seed: int,
) -> float:
    rng = random.Random(seed)  # noqa: S311 - a seeded bootstrap, not a secret
    n = len(pages)
    vals = [stat([pages[rng.randrange(n)] for _ in range(n)]) for _ in range(b)]
    mean = sum(vals) / b
    return math.sqrt(sum((v - mean) ** 2 for v in vals) / (b - 1))


def yield_diff_se(
    a: Sequence[Page], b: Sequence[Page], *, boot: int = BOOT_B, seed: int = BOOT_SEED
) -> dict[str, Any]:
    """Page-clustered paired bootstrap SE of (yield A - yield B); yield = exact / all fields."""
    if len(a) != len(b) or not a:
        raise PowerError("paired arms need the same non-empty page list")
    pairs = [(x, y) for x, y in zip(a, b, strict=True)]

    def stat(sample: Sequence[tuple[Page, ...]]) -> float:
        n_tot = sum(p[0][1] for p in sample)
        return (sum(p[0][0] for p in sample) - sum(p[1][0] for p in sample)) / n_tot

    point = stat(pairs)
    se = _boot(pairs, stat, boot, seed)
    return {"point": round(point, 4), "se_dev2": round(se, 5), "pages": len(pairs)}


def log_trusted_ratio_se(
    a: Sequence[Page], b: Sequence[Page], *, boot: int = BOOT_B, seed: int = BOOT_SEED
) -> dict[str, Any]:
    """Page-clustered paired bootstrap SE of ln(T_B / T_A), T = pages with every field exact.

    Cost per trusted page = cost per page-run / (T / pages), so ln of the cost-per-trusted ratio of
    A over B is ln(cA/cB) + ln(T_B/T_A); the price part is a constant and drops out of the SE."""
    pairs = [(x, y) for x, y in zip(a, b, strict=True)]
    if sum(1 for p in pairs if p[0][2]) == 0 or sum(1 for p in pairs if p[1][2]) == 0:
        raise PowerError("an arm with zero trusted pages has no cost-per-trusted ratio")

    def stat(sample: Sequence[tuple[Page, ...]]) -> float:
        ta = sum(1 for p in sample if p[0][2])
        tb = sum(1 for p in sample if p[1][2])
        if ta == 0 or tb == 0:
            return float("nan")
        return math.log(tb / ta)

    rng = random.Random(seed)  # noqa: S311 - a seeded bootstrap, not a secret
    n = len(pairs)
    vals = []
    for _ in range(boot):
        v = stat([pairs[rng.randrange(n)] for _ in range(n)])
        if not math.isnan(v):
            vals.append(v)
    mean = sum(vals) / len(vals)
    se = math.sqrt(sum((v - mean) ** 2 for v in vals) / (len(vals) - 1))
    ta = sum(1 for p in pairs if p[0][2])
    tb = sum(1 for p in pairs if p[1][2])
    return {
        "point_ln": round(math.log(tb / ta), 4),
        "se_dev2": round(se, 5),
        "trusted_a": ta,
        "trusted_b": tb,
        "pages": n,
    }


def project(se_dev2: float, *, dev2_pages: int = DEV2_PAGES, h2_pages: int = H2_PAGES) -> float:
    """Pages are independent: the SE shrinks with the square root of the page count."""
    if dev2_pages < 1 or h2_pages < 1:
        raise PowerError("page counts must be positive")
    return se_dev2 * math.sqrt(dev2_pages / h2_pages)


def resolvable(se_h2: float) -> float:
    """Smallest non-inferiority margin H2 resolves at 80% power, one-sided 0.025, true diff 0."""
    return (Z_ALPHA + Z_BETA) * se_h2


def verdict(margin: float, se_h2: float) -> str:
    """UNDERPOWERED is declared BEFORE H2 opens, from the dev2 projection, never after."""
    return "RESOLVABLE" if margin >= resolvable(se_h2) else "UNDERPOWERED"


def dump(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True) + "\n"
