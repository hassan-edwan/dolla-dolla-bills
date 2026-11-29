"""Tax-aware sleeve rules and the allocator helpers (synthetic data)."""
import numpy as np
import pytest


def test_taxaware_rules_trade_less_and_stay_valid(synth, monkeypatch):
    root, _ = synth
    from ddb.rl import taxaware as T
    monkeypatch.setattr(T, "SCORES", root / "db" / "signals" / "scores.parquet")
    plain = T.run(T.PLAIN, "train")
    aware = T.run(dict(drift=0.5, buffer=0, lt_wait=90, floor=0), "train")     # keep every winner that leaves
    assert aware["trades"] < plain["trades"]
    assert np.isfinite(aware["liq_cagr"]) and np.isfinite(plain["liq_cagr"])
    assert aware["deferred_tax"] >= 0 and plain["taxes_paid"] >= 0


def test_taxaware_targets_never_lever(synth, monkeypatch):
    root, _ = synth
    from ddb.rl import taxaware as T
    monkeypatch.setattr(T, "SCORES", root / "db" / "signals" / "scores.parquet")
    env = T.TaxAwareEnv(split="train", episode_weeks=None, rules=dict(drift=0.5, buffer=0, lt_wait=90, floor=0))
    env.reset()
    done = False
    while not done:
        a = T.equal_action(env)
        t = env.targets(a, env._d)
        assert sum(t.values()) <= 1 + 1e-9 and min(t.values(), default=0) >= 0
        _, _, done, _, _ = env.step(a)


def test_tilt_policy_starts_at_equal_weight(synth):
    from ddb.rl import alloc as A
    env = A.make_env("train", 4)
    L = A.layout(env)
    obs, _ = env.reset(options={"start_index": np.zeros(4, int)})
    checked = 0
    for _ in range(len(env.idx) - 1):
        eq = A.p_equal(obs, np.zeros((4, 1)), env, {})
        if eq.sum() > 0:                                                    # some sleeve has names
            w = A.p_tilt(obs, np.tile(A.tilt_init(L), (4, 1)), env, {})
            assert w.sum(1) == pytest.approx(np.ones(4), abs=1e-6)
            assert np.abs(w - eq * (1 - 0.5 / (1 + np.exp(4)))).max() < 0.02   # equal weight, ~1% haven
            checked += 1
        obs, _, done, _, _ = env.step(eq)
        if done.all():
            break
    assert checked > 0
