"""Decimal money helpers. All rupee arithmetic is Decimal, rounded half-even to paise."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

D = Decimal
ZERO = D(0)
ONE = D(1)
PAISE = D("0.01")


def dec(x) -> Decimal:
    return x if isinstance(x, Decimal) else D(str(x))


def q(x) -> Decimal:
    return dec(x).quantize(PAISE, rounding=ROUND_HALF_EVEN)


def monthly_rate(annual) -> Decimal:
    with localcontext() as c:
        c.prec = 34
        return (1 + dec(annual)) ** (ONE / 12) - 1


def escalate(amount, annual_inflation, months: int) -> Decimal:
    """Escalate a today's-money amount to `months` from now (compounded monthly-equivalent)."""
    with localcontext() as c:
        c.prec = 34
        return q(dec(amount) * (1 + dec(annual_inflation)) ** (D(months) / 12))


def month_index(asof: date, d: date) -> int:
    return (d.year - asof.year) * 12 + d.month - asof.month


def month_date(asof: date, m: int) -> date:
    y, mo = divmod(asof.month - 1 + m, 12)
    return date(asof.year + y, mo + 1, 1)


def apportion(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Split `total` (paise precision) by weights using largest remainder so the parts sum exactly."""
    tp = int(q(total) / PAISE)
    s = sum(weights)
    raw = [tp * w / s for w in weights]
    fl = [int(r) for r in raw]
    rem = tp - sum(fl)
    order = sorted(range(len(raw)), key=lambda i: (-(raw[i] - fl[i]), i))
    for i in order[:rem]:
        fl[i] += 1
    return [D(x) * PAISE for x in fl]


def jsonable(o):
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if isinstance(o, dict):
        return {str(k): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set)):
        return [jsonable(v) for v in o]
    return o


def canonical_hash(obj) -> str:
    s = json.dumps(jsonable(obj), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(s.encode()).hexdigest()
