"""One command, four models, three proven repos, one verdict.

gemini-tradingagents AAPL:
  1. Hydrogen -> Vibe-Trading   2. Argon -> ai-hedge-fund   3. Neon -> TradingAgents   4. Carbon (ADK) judge
  then hard Python rules, then a target position (entry, stop, Target 1 at 1R, Target 2) for the optional Alpaca PAPER order.
"""
import json
import os
from datetime import datetime, timezone

from pathlib import Path

from . import brain, data, laws, progress, rules, stages
from .judge import SCHEMA as JUDGE_SCHEMA, judge
from .roles import model_for


def add_targets(v, fallback_rr=2.5):
    """Two targets from the judge's levels: Target 1 at 1R, Target 2 = the judge's target (or 2.5R if it gave none).
    The reward:risk rule then checks Target 2."""
    try:
        e, s = float(v["entry"]), float(v["stop"])
    except (KeyError, TypeError, ValueError):
        return v
    if v.get("decision") not in ("long", "short") or e == s:
        return v
    sg, r = (1 if v["decision"] == "long" else -1), abs(e - s)
    try:
        t2 = float(v["target"])
    except (KeyError, TypeError, ValueError):
        t2 = e + sg * fallback_rr * r
    v["target_1"], v["target_2"], v["target"] = round(e + sg * r, 6), t2, t2
    return v


def sizing(plan, m, capital):
    """Position size and reward:risk computed in Python from the judge's levels."""
    try:
        e, s, t = float(plan["entry"]), float(plan["stop"]), float(plan["target"])
    except (KeyError, TypeError, ValueError):
        return {}
    risk_usd = capital * rules.mandate()["max_risk_pct"] / 100
    per_unit = abs(e - s)
    if not per_unit:
        return {}
    qty = risk_usd / per_unit
    return {"risk_usd": risk_usd, "risk_per_unit": per_unit, "quantity": qty, "position_usd": qty * e,
            "position_pct_capital": qty * e / capital * 100, "reward_risk": abs(t - e) / per_unit,
            "stop_in_atr": per_unit / m["atr14"] if m.get("atr14") else None, "entry_vs_last_pct": (e / m["last_close"] - 1) * 100}


def data_pack(sym, mtxt, evidence, out_dir, stamp, plan_txt="", *, subscription=False, market=None):
    """Save price metrics, the research plan and the backtest evidence as JSON and Markdown."""
    plan_key, plan_label = ("research_plan", "Antigravity plan") if subscription else ("neon_plan", "Neon plan")
    evidence_key, label = ("python_backtest", "Python backtest") if subscription else ("vibe_trading", "Vibe-Trading")
    source = "Binance public spot klines" if subscription and data.is_crypto(sym) else "Yahoo Finance chart endpoint"
    pack = {"symbol": sym, plan_key: plan_txt, "python_metrics": {"source": f"{source}, computed by gemini-tradingagents", "text": mtxt},
            evidence_key: {"model": evidence.get("model"), "status": evidence["status"], "output": evidence["output"]}}
    if subscription:
        pack[evidence_key]["results"] = evidence["results"]
        pack["market_evidence"] = market
    md = f"""# Data pack {sym}

## {plan_label}
{plan_txt}

## Python metrics ({source})
```
{mtxt}
```

## {label} ({evidence.get('model')}, {evidence['status']})
{evidence['output'] or '(no output)'}
"""
    if subscription:
        md += f"\n## News and fundamentals\n```json\n{json.dumps(market, indent=2, ensure_ascii=False)}\n```\n"
    out = Path(out_dir)
    (out / f"{sym}-{stamp}-datapack.json").write_text(json.dumps(pack, indent=1), encoding="utf-8")
    (out / f"{sym}-{stamp}-datapack.md").write_text(md, encoding="utf-8")
    return md


DEBATE = """You are an investment committee in one pass: a bull advocate, a bear advocate, a risk officer and a
portfolio manager. Asset: {sym}. Debate the lead analyst's thesis against the data pack. Use only numbers in the pack.
Write: BULL (3 points), BEAR (3 points), RISK (3 points with numbers), PM DECISION (long / short / no trade, size
small / normal / none, and why). The risk officer must answer: who is on the other side of this trade and why,
which risks are we paid for and which are not, and what happens if price gaps through the stop. Under 400 words.

LEAD ANALYST PLAN
{plan}

DATA PACK
{pack}"""


def argon_debate(llm, sym, plan_txt, pack, dry_run=False):
    """--fast: one Argon call instead of Vibe-Trading's 4-agent committee."""
    model = model_for("analyst")
    try:
        text = llm.ask("committee (one call)", model, "You run a buy-side investment committee.",
                       DEBATE.format(sym=sym, plan=plan_txt, pack=pack[:16_000]))
        return {"stage": "Investment committee (one Argon call)", "status": "ok", "model": model, "command": "", "output": text, "stderr": ""}
    except Exception as e:
        return {"stage": "Investment committee (one Argon call)", "status": "failed", "model": model, "command": "", "output": "", "stderr": str(e)[:600]}


def run(llm, sym, out_dir, capital=10_000, dry_run=False, only=None, deep=False, fast=False):
    sym = sym.upper()
    stages.providers.reset_run()  # every report starts with all providers available
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    with progress.step("Market data", sym):
        m = data.metrics(data.daily_bars(sym))
    mtxt = data.fmt_metrics(m)
    todo = only or ["brain", "vibe", "committee"] + (["aihf"] if stages.has_aihf_data() else [])
    st = []
    # 1. Neon is the brain and runs first: thesis + test plan
    if "brain" in todo:
        plan, brain_stage = brain.think(llm, sym, mtxt, dry_run)
        st.append(brain_stage)
    else:
        plan = dict(brain.DEFAULT_PLAN)
    ptxt = brain.plan_text(plan)
    # 2. Hydrogen backtests Neon's plan, 3. Argon's committee debates, at the same time
    from concurrent.futures import ThreadPoolExecutor
    iters = os.environ.get("GD_VIBE_MAX_ITER_FAST", "4") if fast else None
    with ThreadPoolExecutor(2) as ex:
        f_vibe = ex.submit(stages.vibe_trading, sym, dry_run, deep, ptxt, iters) if "vibe" in todo else None
        f_com = ex.submit(stages.committee, sym, dry_run) if "committee" in todo and not fast else None
        vibe = f_vibe.result() if f_vibe else {"stage": "Vibe-Trading", "status": "not run", "output": "", "model": ""}
        com = f_com.result() if f_com else None
    if "vibe" in todo:
        st.append(vibe)
    pack_md = data_pack(sym, mtxt, vibe, out_dir, stamp, ptxt)
    if com:
        st.append(com)
    if fast and "committee" in todo:
        st.append(argon_debate(llm, sym, ptxt, pack_md, dry_run))
    if "aihf" in todo:
        st.append(stages.ai_hedge_fund(sym, out_dir, dry_run))
    mand = rules.mandate()
    try:
        with progress.step("Judge", model_for("judge")) as shown:
            verdict, engine = judge(llm, sym, mtxt, st, mand, dry_run)
            shown["status"] = verdict.get("verdict", "done")
    except Exception as e:
        verdict, engine = {"verdict": "NO-GO", "decision": "no trade", "reasons": [f"judge failed: {str(e)[:300]}"]}, "failed"
    return _finalize(sym, out_dir, capital, m, mtxt, plan, ptxt, st, vibe.get("output", ""), verdict, engine)


def _finalize(sym, out_dir, capital, m, mtxt, plan, ptxt, st, backtest_text, verdict, engine, *, check_history=True):
    # limits are frozen: keep only the fields the judge is allowed to return (no limit or kill-switch fields)
    verdict = {k: x for k, x in verdict.items() if k in JUDGE_SCHEMA["properties"]}
    verdict = add_targets(verdict)
    calc = sizing(verdict, m, capital)
    rv, rreasons, factor = rules.check(verdict, calc, capital)
    if calc and factor < 1:
        for k in ("quantity", "position_usd", "position_pct_capital"):
            calc[k] *= factor
    final = rules.combine(rv, verdict.get("verdict", "NO-GO"))
    committee = next((s for s in st if "ommittee" in s["stage"] and s["status"] == "ok" and s.get("output")), {})
    hist = None
    try:
        from . import score
        if check_history and (Path(out_dir) / "journal.csv").exists():
            hist = score.history(score.resolve_all(Path(out_dir) / "journal.csv", data.daily_bars))
    except Exception:
        hist = None
    lv, lres, lfactor, lnums = laws.check(verdict, calc, m, capital, sym, committee_text=committee.get("output"),
                                          plan_direction=plan.get("direction"), backtest_text=backtest_text, history=hist,
                                          committee_signal=committee.get("committee_signal"))
    if calc and lfactor < 1:
        for k in ("quantity", "position_usd", "position_pct_capital"):
            calc[k] *= lfactor
    final = laws.combine(final, lv)
    order = None
    if final in ("GO", "GO SMALLER") and calc:
        order = {"symbol": sym, "side": "buy" if verdict["decision"] == "long" else "sell", "qty": round(calc["quantity"], 6),
                 "entry": float(verdict["entry"]), "stop": float(verdict["stop"]), "target_1": verdict["target_1"], "target_2": verdict["target_2"],
                 "target": verdict["target_2"], "verdict": final}
    return {"plan_txt": ptxt, "symbol": sym, "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "metrics_txt": mtxt,
            "stages": st, "judge": verdict, "judge_engine": engine, "calc": calc,
            "rules": {"verdict": rv, "reasons": rreasons, "size_factor": factor},
            "laws": {"verdict": lv, "results": lres, "size_factor": lfactor, "numbers": lnums}, "final": final, "order": order}


def laws_table(r):
    rows = (r.get("laws") or {}).get("results") or []
    if not rows:
        return "- (not checked)"
    icon = {"pass": "pass", "cut": "SIZE CUT", "fail": "FAIL"}
    return "\n".join(f"- {icon[x['status']]} · {x['name']}: {x['detail']} ({x['source']})" for x in rows)


def report_md(r, usage_table):
    b = lambda xs: "\n".join(f"- {x}" for x in (xs or [])) or "- (none)"
    j = r["judge"]
    judge_model = r.get("judge_model") or model_for("judge")
    plan_label = "Antigravity thesis and test plan" if r.get("subscription") else "Neon's thesis and test plan"
    conflicts_label = "Conflicting evidence" if r.get("subscription") else "Where the systems disagree"
    tested = ""
    if r.get("subscription"):
        usage = f"## Antigravity usage\n{usage_table}"
        tested = f"\nBacktest selected by the judge: {r.get('tested_strategy') or 'none'}\n"
    else:
        usage = f"""## Cost
{tool_cost_table(r['stages'])}

Direct Gemini calls by gemini-tradingagents:
{usage_table}

List prices per 1M tokens: Hydrogen $1.50/$7.50, Argon and Carbon $2/$10 (until Nov 30 2026), Neon $3/$15. Cached input is billed lower by Google, so real cost is at or below these numbers. On the free tier (Hydrogen) the actual cost is $0."""
    calc = "\n".join(f"- {k.replace('_', ' ')}: {v:,.2f}" for k, v in r["calc"].items() if isinstance(v, (int, float))) or "- no complete levels"
    sec = []
    for s in r["stages"]:
        sec.append(f"""### {s['stage']} · {s.get('model', '')} · {s['status']}
Command: `{s['command'] or '(not run)'}`

```
{(s['output'] or s.get('stderr') or '(no output)')[:6000]}
```""")
    return f"""# {r['symbol']} · gemini-tradingagents

{r['generated']}. Research and paper trading only. Not financial advice.

## Final verdict: **{r['final']}**
Hard rules (Python): **{r['rules']['verdict']}**
{b(r['rules']['reasons'])}

Trading laws (Python): **{(r.get('laws') or {}).get('verdict', 'n/a')}**
{laws_table(r)}

Judge ({judge_model}, {r['judge_engine']}): **{j.get('verdict', 'n/a')}**, {j.get('decision', 'n/a')} · entry {j.get('entry')} · stop {j.get('stop')} · Target 1 {j.get('target_1')} · Target 2 {j.get('target_2')}
{b(j.get('reasons'))}
{tested}
{conflicts_label}:
{b(j.get('conflicts'))}

Computed in Python:
{calc}

## Target position (input for `--paper`)
```
{json.dumps(r['order'], indent=1) if r['order'] else 'none: verdict is ' + r['final']}
```

## {plan_label}
{r['plan_txt']}

## What each system said (in pipeline order)
""" + "\n\n".join(sec) + f"""

## Price metrics (Python)
```
{r['metrics_txt']}
```

{usage}
"""


def tool_cost_table(stages_):
    from .roles import PRICES
    rows = ["| Stage | Model | Calls | Input tokens | Cached | Output tokens | List price (USD) |", "|---|---|---|---|---|---|---|"]
    for s in stages_:
        u = s.get("usage")
        if not u:
            continue
        pin, pout = PRICES.get(s.get("model", ""), (None, None))
        usd = "n/a" if pin is None else f"{u['input_tokens'] / 1e6 * pin + u['output_tokens'] / 1e6 * pout:.3f}"
        rows.append(f"| {s['stage']} | {s.get('model', '')} | {u.get('calls', '')} | {u['input_tokens']:,} | {u.get('cache_read_tokens', 0):,} | {u['output_tokens']:,} | {usd} |")
    return "\n".join(rows) if len(rows) > 2 else "(no tool usage reported)"
