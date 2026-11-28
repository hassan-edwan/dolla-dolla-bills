"""More data for the allocator: a pool of industry ETFs (2010+) to train the shared scorer.

The tracked database covers 9 industries from 2016, i.e. ~2,800 sleeve-weeks: too few
to learn when to rotate between them. The scorer (ddb.rl.alloc.p_tilt) uses the SAME
weights for every industry, so it can learn from any industry: here ~45 sector and
industry ETFs, weekly from 2010, ~25,000 industry-weeks including 2011, 2015-16, 2018
and 2020.

Features per ETF match the sleeve features (ddb.rl.dataset): 4 / 12 / 26-week return,
12-week volatility, distance from the 200-day average, each standardized with that
series' own earlier weeks only (expanding, shifted one week). Breadth and the candidate
features don't exist for ETFs: marked missing (the scorer zeroes missing inputs).
Market features: the regime file (2009+) and the 3-month T-bill yield, standardized the
same way.

Trading: decision at a week's last close, fill at the next open (open-to-open returns,
dividends added). Costs are set to the tracked sleeves' median round-trip cost and
monthly churn, not the ETFs' tiny spreads, so the cost / signal trade-off learned here is
the one the sleeves face. Taxes as in the fast env.

Survivorship: the list holds ETFs that trade today; funds that closed are missing.
Acceptable for TRAINING data (the policy is evaluated on the sleeves, not on ETFs).

    python -m ddb.rl.pool download     # Yahoo daily bars + dividends -> data/db/etf/
    python -m ddb.rl.pool build        # arrays -> data/db/rl/pool/
"""
from __future__ import annotations

import argparse
import json
import time

import numpy as np
import pandas as pd

from ..config import DATA_DIR, load
from .dataset import REGIME, REGIME_COLS, weekly_dates

RAW = DATA_DIR / "db" / "etf"
OUT = DATA_DIR / "db" / "rl" / "pool"
ETFS = [
    # sector SPDRs
    "XLK", "XLE", "XLF", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB", "XLRE", "XLC",
    # industries
    "SMH", "SOXX", "IGV", "FDN", "SKYY", "HACK", "IYZ", "IBB", "XBI", "IHI", "IHF", "PPH",
    "KRE", "KBE", "IAI", "KIE", "IYR", "ITB", "XHB", "XRT", "PEJ", "IYT", "JETS", "ITA", "XAR",
    "XME", "COPX", "REMX", "GDX", "GDXJ", "SIL", "OIH", "XOP", "XES", "PBW", "TAN", "ICLN",
    "URA", "LIT", "BOTZ", "ARKK", "MOO", "WOOD", "PHO",
]
HAVEN = {"gold": "GLD", "tbills": "BIL"}
TOK = ["ret_4w", "ret_12w", "ret_26w", "vol_12w", "trend", "breadth", "n_candidates", "cand_score", "median_score"]
START = "2009-01-01"


def download(symbols=None) -> dict:
    from ..data.prices import fetch_yahoo_daily
    RAW.mkdir(parents=True, exist_ok=True)
    ok, bad = 0, []
    for s in symbols or (ETFS + list(HAVEN.values())):
        try:
            bars, ev = fetch_yahoo_daily(s, "2005-01-01")
            bars.reset_index().to_parquet(RAW / f"{s}.parquet", index=False)
            ev.to_parquet(RAW / f"{s}_events.parquet", index=False)
            ok += 1
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{s}: {exc}")
    return {"downloaded": ok, "failed": bad}


def _load(sym):
    b = pd.read_parquet(RAW / f"{sym}.parquet").set_index("date").sort_index()
    b.index = pd.to_datetime(b.index)
    ev = pd.read_parquet(RAW / f"{sym}_events.parquet")
    div = ev[ev["type"] == "dividend"].groupby("date")["value"].sum() if len(ev) else pd.Series(dtype=float)
    div.index = pd.to_datetime(div.index)
    return b, div


def _pit_z(df: pd.DataFrame, min_periods: int = 26) -> pd.DataFrame:
    m = df.expanding(min_periods=min_periods).mean().shift(1)
    s = df.expanding(min_periods=min_periods).std().shift(1)
    return (df - m) / s.where(s > 1e-12)


def build() -> dict:
    t0 = time.time()
    syms = [s for s in ETFS if (RAW / f"{s}.parquet").exists()]
    B = {s: _load(s) for s in syms + list(HAVEN.values()) if (RAW / f"{s}.parquet").exists()}
    cal = pd.DatetimeIndex(sorted(set().union(*[b.index for b, _ in B.values()])))
    cal = cal[cal >= START]
    dates = weekly_dates(cal, START)
    W = len(dates)

    def series(sym):
        b, div = B[sym]
        b = b.reindex(cal)
        tr = b["adjclose"] if "adjclose" in b else b["close"]                  # total-return index
        return b["open"], b["close"], tr, div.reindex(cal).fillna(0.0)

    def feats(tr):
        r = tr.pct_change(fill_method=None)
        return pd.DataFrame({"ret_4w": tr / tr.shift(20) - 1, "ret_12w": tr / tr.shift(60) - 1,
                             "ret_26w": tr / tr.shift(130) - 1,
                             "vol_12w": r.rolling(60, min_periods=40).std() * np.sqrt(252),
                             "trend": tr / tr.rolling(200, min_periods=150).mean() - 1}).reindex(dates)

    def fwd(op, cl, div):
        """open after decision i -> open after decision i+1, plus dividends paid in between."""
        pos = cal.get_indexer(dates)
        nxt = np.minimum(pos + 1, len(cal) - 1)
        o = op.to_numpy(float)
        R = np.full(W - 1, np.nan)
        INC = np.zeros(W - 1)
        cs = np.concatenate([[0.0], np.cumsum(div.to_numpy(float))])
        for i in range(W - 1):
            a, b = nxt[i], nxt[i + 1]
            if b <= a or not (np.isfinite(o[a]) and np.isfinite(o[b])) or o[a] <= 0:
                continue
            d = cs[b] - cs[a]                                    # dividends with ex-date in (a, b]
            R[i] = (o[b] + d) / o[a] - 1
            INC[i] = d / o[a]
        return R, INC

    names = syms + list(HAVEN)
    N = len(syms)
    TOKZ = np.zeros((W, N + 2, len(TOK)), np.float32)
    MISS = np.ones((W, N + 2, len(TOK)), np.float32)
    R = np.full((W - 1, N + 2), np.nan)
    INC = np.zeros((W - 1, N + 2))
    for j, s in enumerate(syms + list(HAVEN.values())):
        op, cl, tr, div = series(s)
        f = feats(tr)
        if j >= N:                                            # havens: same 3 inputs the dataset has
            f = f[["ret_4w", "ret_12w", "trend"]]
        z = _pit_z(f)
        for k, c in enumerate(TOK):
            if c in z:
                v = z[c].to_numpy(float)
                TOKZ[:, j, k] = np.nan_to_num(np.clip(v, -10, 10))
                MISS[:, j, k] = ~np.isfinite(v)
        R[:, j], INC[:, j] = fwd(op, cl, div)
    # an ETF is available when its features exist and it trades through the next week
    AVAIL = ((MISS[:-1, :, :5].sum(2) == 0) & np.isfinite(R)).astype(np.float32)
    AVAIL[:, N:] = np.isfinite(R[:, N:])
    R = np.nan_to_num(R)
    # market features, as in the RL dataset
    reg = pd.read_parquet(REGIME).set_index("d")
    reg.index = pd.to_datetime(reg.index)
    mk = reg[REGIME_COLS].astype(float).reindex(dates, method="ffill").add_prefix("mkt__")
    from ..db.schema import connect
    con = connect(DATA_DIR / "ddb.duckdb", read_only=True)
    macro = con.execute("SELECT date, value FROM macro WHERE series = 'DGS3MO' ORDER BY date").df()
    con.close()
    tb = macro.assign(date=pd.to_datetime(macro["date"]) + pd.Timedelta(days=1)).set_index("date")["value"].sort_index()
    mk["tbill_yield"] = tb.reindex(tb.index.union(dates)).ffill().reindex(dates)
    mz = _pit_z(mk)
    MKT = np.nan_to_num(np.clip(mz.to_numpy(float), -10, 10)).astype(np.float32)
    MKT_MISS = (~np.isfinite(mz.to_numpy(float))).astype(np.float32)
    # costs: the tracked sleeves' median round trip and churn (the regime the policy will face)
    from .fast import FAST
    fc, fch, fav = np.load(FAST / "COST.npy"), np.load(FAST / "CHURN.npy"), np.load(FAST / "AVAIL.npy")
    ind = np.arange(fc.shape[1] - 2)
    cost = float(np.nanmedian(np.where(fav[:, ind] > 0, fc[:, ind], np.nan)))
    churn = float(np.nanmedian(np.where(fav[:, ind] > 0, fch[:, ind], np.nan)))
    COST = np.full((W - 1, N + 2), cost)
    COST[:, N:] = np.nanmedian(fc[:, -2:])
    CHURN = np.full((W - 1, N + 2), churn)
    CHURN[:, N:] = 0.0
    OUT.mkdir(parents=True, exist_ok=True)
    for n, a in (("TOK", TOKZ), ("MISS", MISS), ("R", R), ("INC", INC), ("AVAIL", AVAIL), ("COST", COST),
                 ("CHURN", CHURN), ("MKT", MKT), ("MKT_MISS", MKT_MISS)):
        np.save(OUT / f"{n}.npy", a)
    np.save(OUT / "dates.npy", dates.to_numpy().astype("datetime64[D]"))
    meta = {"assets": names, "n_etfs": N, "tok": TOK, "mkt": list(mk.columns), "cost_rt": cost, "churn": churn,
            "built": pd.Timestamp.now(tz="UTC").isoformat()}
    (OUT / "meta.json").write_text(json.dumps(meta, indent=1))
    first_ok = {s: str(dates[np.argmax(AVAIL[:, j] > 0)].date()) for j, s in enumerate(syms) if AVAIL[:, j].any()}
    return {"weeks": W, "etfs": N, "etf_weeks_available": int(AVAIL[:, :N].sum()), "cost_rt": round(cost, 5),
            "churn": round(churn, 4), "first_available": first_ok, "seconds": round(time.time() - t0)}



# ------------------------------------------------------------------ environment over the pool
class _Gather:
    """arr [W, N] viewed per episode: obj[t] -> arr[t_b, sel_b] for each episode b."""
    def __init__(self, arr, env):
        self.arr, self.env = arr, env

    def __getitem__(self, t):
        return self.arr[np.asarray(t)[:, None], self.env.sel]

    def __len__(self):
        return len(self.arr)


class _ZView:
    """Builds the fast env's observation layout (ddb.rl.dataset feature order) from the pool,
    with episode b's 9 drawn ETFs in the 9 industry slots."""
    def __init__(self, env, which: str):
        self.env, self.which = env, which
        self.shape = (len(env.TOK), len(env.features))

    def __getitem__(self, t):
        e = self.env
        t = np.asarray(t)
        out = np.zeros((len(t), len(e.features)), np.float32)
        src_tok = e.MISS_ if self.which == "miss" else e.TOK
        src_mkt = e.MKT_MISS if self.which == "miss" else e.MKT
        for j, (kind, a, b) in enumerate(e.fmap):
            if kind == "mkt":
                out[:, j] = src_mkt[t, a]
            elif kind == "tok":
                out[:, j] = src_tok[t, e.sel[:, a], b]
            else:
                out[:, j] = 1.0 if self.which == "miss" else 0.0
        return out


def pool_env(lo, hi, n_envs: int = 1, weeks: int = 104, seed: int = 0):
    """A FastAllocatorEnv whose 9 industry sleeves are 9 ETFs drawn at each reset (from those
    available through the whole window), plus gold (GLD) and T-bills (BIL)."""
    from .fast import FastAllocatorEnv
    meta_rl = json.loads((DATA_DIR / "db" / "rl" / "meta.json").read_text())
    m = json.loads((OUT / "meta.json").read_text())
    env = FastAllocatorEnv.__new__(FastAllocatorEnv)
    env.cfg = load("rl")
    acc = load("sim")["account"]
    env.st_rate = acc.get("short_term_tax_rate", 0.32) if acc.get("pay_taxes", True) else 0.0
    env.assets = meta_rl["assets"]
    env.n_assets = A = len(env.assets)
    ld = lambda n: np.load(OUT / f"{n}.npy")   # noqa: E731
    env.TOK, env.MISS_, env.MKT, env.MKT_MISS = ld("TOK"), ld("MISS"), ld("MKT"), ld("MKT_MISS")
    raw = {n: ld(n) for n in ("R", "INC", "COST", "CHURN", "AVAIL")}
    env.dates = pd.DatetimeIndex(ld("dates"))
    env.features = meta_rl["features"]
    N = m["n_etfs"]
    inds = [a for a in env.assets if a not in ("gold", "tbills")]
    mk = {c: i for i, c in enumerate(m["mkt"])}
    fmap = []
    for f in env.features:
        pre, _, k = f.partition("__")
        if f == "tbill_yield":
            fmap.append(("mkt", mk["tbill_yield"], 0))
        elif pre == "mkt":
            fmap.append(("mkt", mk[f], 0))
        elif pre in inds and k in TOK:
            fmap.append(("tok", inds.index(pre), TOK.index(k)))
        elif pre in ("gold", "tbills") and k in TOK:
            fmap.append(("tok", A - 2 + (pre == "tbills"), TOK.index(k)))
        else:
            fmap.append(("none", 0, 0))
    env.fmap = fmap
    env.N = N
    env.sel = np.tile(np.r_[np.arange(9), N, N + 1], (n_envs, 1))
    for n, a in raw.items():
        setattr(env, n, _Gather(a, env))
    env.Z, env.MISS = _ZView(env, "z"), _ZView(env, "miss")
    env.raw_avail = raw["AVAIL"]
    d = env.dates
    env.idx = np.where((d >= pd.Timestamp(lo)) & (d <= pd.Timestamp(hi)))[0]
    env.idx = env.idx[env.idx < len(raw["R"])]
    env.idx = env.idx[raw["AVAIL"][env.idx, :N].sum(1) >= 9]        # weeks with at least 9 ETFs ready
    env.B = n_envs
    env.weeks = min(weeks, len(env.idx)) if weeks else len(env.idx)
    env.rw = env.cfg["env"]["reward"]
    env.rng = np.random.default_rng(seed)
    env.obs_dim = 2 * len(env.features) + A + 2
    env.year = d.year.to_numpy()
    return env


def draw(env, starts: np.ndarray, rng) -> np.ndarray:
    """For each episode, 9 distinct ETFs available through its whole window (fewer if not
    enough: the rest repeat an available one, which then just gets two slots)."""
    B = len(starts)
    sel = np.zeros((B, 11), int)
    sel[:, 9], sel[:, 10] = env.N, env.N + 1
    for b, s in enumerate(starts):
        t0 = env.idx[s]
        win = env.raw_avail[t0:t0 + env.weeks, :env.N]
        ok = np.where(win.min(0) > 0)[0]
        if len(ok) < 9:
            ok = np.where(win[0] > 0)[0]
        pick = rng.choice(ok, size=9, replace=len(ok) < 9)
        sel[b, :9] = pick
    return sel


# ------------------------------------------------------------------ training and evaluation
def train(lo, hi, iters: int = 200, pop: int = 48, windows: int = 32, weeks: int = 104, sigma: float = 0.1,
          lr: float = 0.03, decay: float = 0.01, band: float = 0.10, seed: int = 0, log=None) -> np.ndarray:
    """ES for the bounded tilt policy (ddb.rl.alloc.p_tilt) on ETF windows in [lo, hi]:
    each iteration draws `windows` (start, 9 ETFs) pairs shared by the whole population."""
    from . import alloc as A
    rng = np.random.default_rng(seed)
    env = pool_env(lo, hi, weeks=weeks)
    L = A.layout(env)
    theta0 = A.tilt_init(L)
    theta = theta0.copy()
    D = len(theta)
    mo, vo = np.zeros(D), np.zeros(D)
    n_start = len(env.idx) - env.weeks + 1
    for it in range(iters):
        eps = rng.standard_normal((pop // 2, D))
        eps = np.concatenate([eps, -eps])
        P = theta + sigma * eps
        st = rng.integers(0, n_start, windows)
        sel = draw(env, st, rng)
        env.sel = np.tile(sel, (pop, 1))
        r = A.rollout(env, A.p_tilt, np.repeat(P, windows, 0), np.tile(st, pop), band, state={"L": L})
        r = r["log_growth"].reshape(pop, windows).mean(1)
        rk = np.empty(pop)
        rk[np.argsort(r)] = np.arange(pop)
        f = rk / (pop - 1) - 0.5
        g = (f[:, None] * eps).sum(0) / (pop * sigma) - decay * (theta - theta0)
        mo = 0.9 * mo + 0.1 * g
        vo = 0.999 * vo + 0.001 * g * g
        theta = theta + lr * (mo / (1 - 0.9 ** (it + 1))) / (np.sqrt(vo / (1 - 0.999 ** (it + 1))) + 1e-8)
        if log and (it % 50 == 0 or it == iters - 1):
            log(f"    it {it:4d}  mean window log-growth {r.mean():+.4f}")
    return theta


def pool_score(theta, lo, hi, band=0.10, n: int = 256, weeks: int = 52, seed: int = 99) -> dict:
    """Out-of-sample check on the pool itself: random 9-ETF draws in [lo, hi], tilt vs equal."""
    from . import alloc as A
    rng = np.random.default_rng(seed)
    env = pool_env(lo, hi, weeks=weeks)
    L = A.layout(env)
    st = rng.integers(0, len(env.idx) - env.weeks + 1, n)
    sel = draw(env, st, rng)
    env.sel = sel
    t = A.rollout(env, A.p_tilt, np.tile(theta, (n, 1)), st, band, state={"L": L})["log_growth"]
    env.sel = sel
    e = A.rollout(env, A.p_equal, np.zeros((n, 1)), st, 0.0, state={"L": L})["log_growth"]
    env.sel = sel
    i0 = A.rollout(env, A.p_tilt, np.tile(A.tilt_init(L), (n, 1)), st, band, state={"L": L})["log_growth"]
    d = t - i0                                   # what training added (same band, same draws)
    return {"tilt": float(t.mean()), "untrained": float(i0.mean()), "equal": float(e.mean()), "diff": float(d.mean()),
            "diff_t": float(d.mean() / (d.std(ddof=1) / np.sqrt(n))), "win_rate": float((d > 0).mean())}


def folds(seeds=(0, 1, 2), iters: int = 200, log=print) -> pd.DataFrame:
    """For Y in 2019..2021: train on ETFs through Y-1 (3 seeds, averaged), then
    (a) score on ETF draws in year Y, (b) score on the real sleeves in year Y in the full backtester."""
    from . import alloc as A
    rows = []
    A.OUT.mkdir(parents=True, exist_ok=True)
    for y in A.FOLD_YEARS:
        ths = []
        for s in seeds:
            f = A.OUT / f"pool_fold{y}_seed{s}.npy"
            if f.exists():
                th = np.load(f)
            else:
                log(f"  pool fold {y} seed {s}: ETFs 2010-{y - 1}")
                th = train("2010-01-01", f"{y - 1}-12-31", iters=iters, seed=s, log=log)
                np.save(f, th)
            ths.append(th)
        th = np.mean(ths, 0)
        ps = pool_score(th, f"{y}-01-01", f"{y}-12-31")
        eq = A.eval_full(A.p_equal, np.zeros(1), "train", f"{y}-01-01", f"{y}-12-31")
        tl = A.eval_full(A.p_tilt, th, "train", f"{y}-01-01", f"{y}-12-31", 0.10)
        rows.append({"fold": y, "etf_tilt": ps["tilt"], "etf_untrained": ps["untrained"], "etf_equal": ps["equal"],
                     "etf_diff_t": ps["diff_t"],
                     "etf_win_rate": ps["win_rate"], "sleeves_equal": eq["log_growth"], "sleeves_tilt": tl["log_growth"],
                     "sleeves_tilt_dd": tl.get("max_drawdown"), "sleeves_equal_dd": eq.get("max_drawdown"),
                     "sleeves_tilt_tax": tl.get("taxes_paid"), "sleeves_equal_tax": eq.get("taxes_paid")})
        log(pd.DataFrame(rows[-1:]).to_string(index=False, float_format=lambda v: f"{v:+.4f}"))
    df = pd.DataFrame(rows)
    df.to_json(A.OUT / "pool_folds.json", orient="records", indent=1)
    return df


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["download", "build", "folds"])
    a = ap.parse_args()
    if a.what == "folds":
        df = folds()
        print("\nmean:\n", df.mean(numeric_only=True).to_string(float_format=lambda v: f"{v:+.4f}"))
    else:
        print(download() if a.what == "download" else build())
