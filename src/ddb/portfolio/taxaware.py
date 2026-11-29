"""Tax-aware trading of the model portfolio's monthly targets.

Same rules as the RL sleeves (ddb.rl.taxaware, configs/rl.yaml -> tax_aware), adapted to a
portfolio of individual names, at each month-end:

  drift    a held name that is still a target keeps its current weight while it is within
           `drift` x target of it (no trade for small drifts)
  buffer   a held WINNER that is no longer a target is kept while it is still eligible
           (tradable, verdict 'buy candidate' or 'hold', no red flag) and its composite is
           at or above the `buffer` percentile; losers are sold (that realizes the loss)
  lt_wait  an eligible winner within `lt_wait` days of long-term treatment is kept while its
           composite is at or above `floor`
  Screens always win: a name that fails a screen, gets a red flag or turns 'weak' / 'avoid'
  is sold whatever the tax.

Risk limits still hold: a kept name is trimmed to `max_weight`; if an industry is over
`max_industry`, its new buys shrink first, then its kept names.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


class TaxAwareTargets:
    def __init__(self, targets: dict, eligible: dict, industry: dict, rules: dict, max_weight: float,
                 max_industry: float):
        """targets: date -> {cik: weight}; eligible: date -> {cik: composite_pct} for names that
        may be kept; industry: cik -> industry."""
        self.targets, self.eligible, self.industry = targets, eligible, industry
        self.r = {"drift": 0.0, "buffer": None, "lt_wait": 0, "floor": 0, **(rules or {})}
        self.max_weight, self.max_industry = max_weight, max_industry
        self.log: dict = {}

    def decide(self, view, pf):
        d = view.date
        self.last_pf, self.last_close = pf, None
        if d not in self.targets:
            return None
        base = dict(self.targets[d])
        cur = {k: v for k, v in (pf.weights or {}).items() if v > 0}
        if not cur:
            return base
        r = self.r
        elig = self.eligible.get(d, {})
        close = view.history("close", 1).iloc[-1]
        kept = {}
        for sym, w_now in cur.items():
            tgt = base.get(sym, 0.0)
            if tgt > 0:
                if r["drift"] and abs(w_now - tgt) <= r["drift"] * tgt:
                    kept[sym] = w_now
                continue
            q = elig.get(sym)
            if q is None:
                continue                                     # failed a screen / flagged / weak: sell
            lots = (pf.lots or {}).get(sym, [])
            p = float(close.get(sym, np.nan))
            if not lots or not np.isfinite(p):
                continue
            gain = p * sum(l.shares for l in lots) - sum(l.basis for l in lots)
            if gain <= 0:
                continue                                     # loser: sell, realizes the loss
            if r["buffer"] is not None and q >= r["buffer"]:
                kept[sym] = w_now
            elif r["lt_wait"] and q >= r["floor"]:
                days_to_lt = 366 - (pd.Timestamp(d) - min(l.acquired for l in lots)).days
                if 0 < days_to_lt <= r["lt_wait"]:
                    kept[sym] = w_now
        if not kept:
            return base
        kept = {k: min(v, self.max_weight) for k, v in kept.items()}
        new = {k: v for k, v in base.items() if k not in kept}
        room = max(1.0 - sum(kept.values()), 0.0)
        tot_new = sum(new.values())
        scale = min(1.0, room / tot_new) if tot_new > 0 else 0.0
        out = {**{k: v * scale for k, v in new.items()}, **kept}
        # industry cap: shrink new buys first, then kept names
        ind = pd.Series({k: self.industry.get(k) for k in out})
        for g, members in ind.groupby(ind).groups.items():
            tot = sum(out[k] for k in members)
            if tot <= self.max_industry + 1e-9:
                continue
            excess = tot - self.max_industry
            for group in ([k for k in members if k not in kept], [k for k in members if k in kept]):
                s = sum(out[k] for k in group)
                if s <= 0 or excess <= 0:
                    continue
                cut = min(excess, s)
                for k in group:
                    out[k] -= out[k] / s * cut
                excess -= cut
        self.log[d] = {"kept": len(kept), "kept_weight": float(sum(out[k] for k in kept)),
                       "kept_names": sorted(kept)}
        return {k: v for k, v in out.items() if v > 1e-6}


def eligible_by_month(cand: dict, cal: pd.DatetimeIndex) -> dict:
    """month-end trading day -> {cik str: composite_pct} for names that may be kept."""
    out = {}
    for m, c in cand.items():
        d = cal[cal <= pd.Timestamp(m)]
        if not len(d):
            continue
        out[d[-1]] = {str(r["cik"]): float(r["composite_pct"]) for r in c["rows"]
                      if r.get("tradable") and r.get("verdict") in ("buy candidate", "hold") and not r.get("flags")
                      and r.get("composite_pct") is not None}
    return out


def liquidation_tax(lots: dict, prices: pd.Series, d, st_rate: float, lt_rate: float) -> float:
    from ..sim.engine import year_tax
    st = lt = 0.0
    for sym, ls in (lots or {}).items():
        p = float(prices.get(sym, np.nan))
        if not np.isfinite(p):
            continue
        for l in ls:
            g = p * l.shares - l.basis
            if (pd.Timestamp(d) - l.acquired).days > 365:
                lt += g
            else:
                st += g
    return float(year_tax(st, lt, 0.0, st_rate, lt_rate)[0])
