"""Tax-aware holding inside the industry sleeves (full backtester: real lots, short / long-term
rates, wash sales).

The allocator (equal weight across sleeves, see docs/RL.md) is fixed; this changes how each
sleeve's NAMES are traded. Plain behaviour: every week each name is traded back to its exact
inverse-volatility weight, and each month the names that leave the top 5 are sold, mostly
at short-term rates. Rules (each can be switched off):

  drift      keep a held name's current weight while it is within `drift` x target of its
             target (no trade for small drifts)
  buffer     a held WINNER that left the top 5 is kept while its composite stays in the top
             `buffer` percentile of its industry (selling would realize a gain)
             -- losers are still sold when they leave (that realizes the loss: harvesting)
  lt_wait    a held winner whose oldest lot turns long-term within `lt_wait` days is kept
             even below the buffer, unless its composite falls below `floor` percentile
  Kept names hold their current weight; the sleeve's remaining weight goes to its current
  top 5, as before.

Scoring: after-tax LIQUIDATION value (final equity minus the tax due if everything were
sold at the end), so deferring a tax doesn't look free.

    python -m ddb.rl.taxaware train        # grid on the training period (2016-2021)
    python -m ddb.rl.taxaware validate     # chosen rules vs plain, validation (one look)
"""
from __future__ import annotations

import argparse
import itertools
import json
import time

import numpy as np
import pandas as pd

from ..config import DATA_DIR
from ..sim.engine import year_tax
from .env import AllocatorEnv

OUT = DATA_DIR / "db" / "rl" / "taxaware"
SCORES = DATA_DIR / "db" / "signals" / "scores.parquet"
PLAIN = {"drift": 0.0, "buffer": None, "lt_wait": 0, "floor": 0}


class TaxAwareEnv(AllocatorEnv):
    def __init__(self, *a, rules: dict | None = None, **kw):
        super().__init__(*a, **kw)
        self.rules = {**PLAIN, **(rules or {})}
        sc = pd.read_parquet(SCORES, columns=["d", "cik", "industry", "composite"])
        sc["d"] = pd.to_datetime(sc["d"])
        sc["pct"] = sc.groupby(["d", "industry"])["composite"].rank(pct=True) * 100
        self._pct = sc.pivot_table(index="d", columns="cik", values="pct", aggfunc="last").sort_index()
        self._pct.columns = [str(c) for c in self._pct.columns]
        self.kept_log = []

    def _pct_at(self, d) -> pd.Series:
        p = self._pct.loc[:d]
        return p.iloc[-1] if len(p) else pd.Series(dtype=float)

    def _home(self, d) -> dict:
        """symbol -> the sleeve it was bought into (latest sleeve row <= d)."""
        s = self.sleeves[self.sleeves["month"] <= d]
        return {str(r.cik): r.industry for r in s.itertuples()}

    def targets(self, action, d) -> dict:
        base = super().targets(action, d)
        r = self.rules
        pf = getattr(self, "_pf", None)
        if pf is None or not pf.shares or (not r["drift"] and r["buffer"] is None and not r["lt_wait"]):
            return base
        a = np.clip(np.nan_to_num(np.asarray(action, dtype=float)), 0, None)
        if a.sum() > 1:
            a = a / a.sum()
        sleeve_w = dict(zip(self.assets, a))
        home = self._home(d)
        pct = self._pct_at(d)
        cur = pf.weights or {}
        px = self.px["close"].loc[:d].iloc[-1]
        kept, out = {}, dict(base)
        for sym, w_now in cur.items():
            if w_now <= 0:
                continue
            ind = home.get(sym)
            if ind is None or sleeve_w.get(ind, 0) <= 0:
                continue                                   # haven or a sleeve being closed: plain rules
            tgt = base.get(sym, 0.0)
            if tgt > 0:
                if r["drift"] and abs(w_now - tgt) <= r["drift"] * tgt:
                    kept[sym] = w_now                      # small drift: no trade
                continue
            # left the sleeve: keep a winner if the rules say so
            lots = pf.lots.get(sym, [])
            p = float(px.get(sym, np.nan))
            if not lots or not np.isfinite(p):
                continue
            sh = sum(l.shares for l in lots)
            gain = p * sh - sum(l.basis for l in lots)
            if gain <= 0:
                continue                                   # loser: sell (realizes the loss)
            q = float(pct.get(sym, np.nan))
            if not np.isfinite(q):
                continue                                   # no longer in the liquid universe: sell
            if r["buffer"] is not None and q >= r["buffer"]:
                kept[sym] = w_now
                continue
            if r["lt_wait"] and q >= r["floor"]:
                oldest = min(l.acquired for l in lots)
                days_to_lt = 366 - (pd.Timestamp(d) - oldest).days
                if 0 < days_to_lt <= r["lt_wait"]:
                    kept[sym] = w_now
        if not kept:
            return base
        # each sleeve: kept names hold their weight, the rest of the sleeve goes to its targets
        by_ind: dict = {}
        for sym, w in kept.items():
            by_ind[home[sym]] = by_ind.get(home[sym], 0.0) + w
        for ind, kw in by_ind.items():
            members = [s for s in base if home.get(s) == ind and s not in kept]
            room = max(sleeve_w.get(ind, 0) - kw, 0.0)
            tot = sum(base[s] for s in members)
            for s in members:
                out[s] = base[s] / tot * room if tot > 0 else 0.0
        out.update(kept)
        tot = sum(out.values())
        if tot > 1:
            out = {k: v / tot for k, v in out.items()}
        self.kept_log.append((d, len(kept), sum(kept.values())))
        return out


def equal_action(env: AllocatorEnv) -> np.ndarray:
    a = np.zeros(env.n_assets)
    live = [i for i, x in enumerate(env.assets) if x in env.industries and len(env._sleeve(x, env._d))]
    a[live] = 1 / max(len(live), 1)
    return a


def liquidation_tax(env: AllocatorEnv) -> float:
    """Tax due if every position were sold at the final close."""
    pf = env._pf
    if pf is None or not pf.lots:
        return 0.0
    d = pf.date
    px = env.px["close"].loc[:d].iloc[-1]
    st = lt = 0.0
    for sym, lots in pf.lots.items():
        p = float(px.get(sym, np.nan))
        if not np.isfinite(p):
            continue
        for l in lots:
            g = p * l.shares - l.basis
            if (d - l.acquired).days > 365:
                lt += g
            else:
                st += g
    acc = env.sim_cfg["account"]
    return float(year_tax(st, lt, 0.0, acc.get("short_term_tax_rate", 0.32), acc.get("long_term_tax_rate", 0.15))[0])


def run(rules: dict, split: str, lo=None, hi=None) -> dict:
    from ..metrics import summary
    env = TaxAwareEnv(split=split, episode_weeks=None, rules=rules)
    if lo or hi:
        k = np.ones(len(env.dates), bool)
        if lo:
            k &= env.dates >= pd.Timestamp(lo)
        if hi:
            k &= env.dates <= pd.Timestamp(hi)
        env.dates = env.dates[k]
    obs, _ = env.reset()
    done = False
    while not done:
        obs, _, done, _, _ = env.step(equal_action(env))
    eq = env.equity_curve()
    liq = float(eq.iloc[-1]) - liquidation_tax(env)
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    res = env.result
    rz = res.realized if hasattr(res, "realized") else pd.DataFrame()
    out = {**{k: (v if v is not None else "none") for k, v in rules.items()},
           "liq_cagr": (liq / float(eq.iloc[0])) ** (1 / yrs) - 1,
           "cagr": summary(eq).get("cagr"), "max_dd": summary(eq).get("max_drawdown"),
           "taxes_paid": (float(res.taxes_paid.sum()) + getattr(env, "tax_due_end", 0.0)) / float(eq.iloc[0]),
           "deferred_tax": liquidation_tax(env) / float(eq.iloc[0]), "trades": int(len(res.trades)),
           "avg_kept": float(np.mean([k[1] for k in env.kept_log])) if env.kept_log else 0.0}
    if len(rz):
        g = rz[rz.get("kind", "sale") != "dividend"] if "kind" in rz else rz
        out["lt_share_of_gains"] = float(g.loc[g["term"] == "long", "gain"].clip(lower=0).sum()
                                         / max(g["gain"].clip(lower=0).sum(), 1e-9))
    return out


GRID = [dict(drift=d, buffer=b, lt_wait=w, floor=f)
        for d, b, (w, f) in itertools.product((0.0, 0.5), (None, 70, 50), ((0, 0), (90, 30)))]


def train(log=print) -> pd.DataFrame:
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    for g in GRID:
        t0 = time.time()
        r = run(g, "train")
        r["seconds"] = round(time.time() - t0)
        rows.append(r)
        log({k: (round(v, 4) if isinstance(v, float) else v) for k, v in r.items()})
    df = pd.DataFrame(rows)
    df.to_json(OUT / "train_grid.json", orient="records", indent=1)
    return df


def validate(rules: dict, log=print) -> pd.DataFrame:
    rows = [{"name": "plain", **run(PLAIN, "validation")}, {"name": "tax_aware", **run(rules, "validation")}]
    with (OUT / "validation_looks.log").open("a") as fh:
        fh.write(f"{pd.Timestamp.now(tz='UTC').isoformat()}\t{json.dumps(rules)}\n")
    df = pd.DataFrame(rows)
    df.to_json(OUT / "validation.json", orient="records", indent=1)
    return df


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["train", "validate"])
    ap.add_argument("--rules", help="JSON rules for validate")
    a = ap.parse_args()
    if a.what == "train":
        df = train()
        cols = ["drift", "buffer", "lt_wait", "floor", "liq_cagr", "cagr", "max_dd", "taxes_paid", "deferred_tax",
                "trades", "avg_kept", "lt_share_of_gains"]
        print(df[[c for c in cols if c in df]].sort_values("liq_cagr", ascending=False)
              .to_string(index=False, float_format=lambda v: f"{v:+.4f}"))
    else:
        print(validate(json.loads(a.rules)).to_string(index=False, float_format=lambda v: f"{v:+.4f}"))
