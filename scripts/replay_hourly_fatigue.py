from __future__ import annotations

import csv, json, os, sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nexus.market_data import KrakenPublicClient
from nexus.fatigue_guard import evaluate_hourly_fatigue
from nexus.btc_regime import _classify_timeframe

HOUR_MS = 3_600_000

def normalize(raw):
    now_ms = int(datetime.now(timezone.utc).timestamp()*1000)
    unique = {}
    for c in raw:
        try:
            t = int(float(c.get("time", 0)))
            if t < 10_000_000_000: t *= 1000
            if t + HOUR_MS > now_ms: continue
            row = {"time":t}
            for k in ("open","high","low","close","volume"):
                row[k] = float(c.get(k,0) or 0)
            if row["high"] < max(row["open"],row["close"],row["low"]): continue
            if row["low"] > min(row["open"],row["close"],row["high"]): continue
            unique[t] = row
        except (TypeError, ValueError):
            continue
    return [unique[t] for t in sorted(unique)]

def rule_metrics(rows, threshold=None, min_groups=2, persistence=1, use_current=False):
    grouped={}
    for row in rows:
        grouped.setdefault((row["symbol"],row["direction"]),[]).append(row)
    events=[]
    from datetime import timedelta
    for group in grouped.values():
        group.sort(key=lambda x:x["time_utc"])
        mask=[bool(x.get("blocked")) if use_current else
              (int(x.get("score") or 0)>=threshold and int(x.get("evidence_group_count") or 0)>=min_groups)
              for x in group]
        stamps=[datetime.fromisoformat(x["time_utc"]) for x in group]
        for i, active in enumerate(mask):
            if not active or i+1<persistence: continue
            start=i-persistence+1
            if not all(mask[start:i+1]): continue
            if any(stamps[j+1]-stamps[j] != timedelta(hours=1) for j in range(start,i)): continue
            if start>0 and mask[start-1] and stamps[start]-stamps[start-1] == timedelta(hours=1):
                continue
            events.append(group[i])
    if not events: return {"events":0,"coins":0}
    def med(key):
        values=[float(x[key]) for x in events if x.get(key) is not None]
        return round(sorted(values)[len(values)//2],3) if values else None
    return {
        "events":len(events),"coins":len({x["symbol"] for x in events}),
        "median_next12_favorable_atr":med("next12_favorable_atr"),
        "median_next12_adverse_atr":med("next12_adverse_atr"),
        "median_next12_directional_close_atr":med("next12_directional_close_atr"),
        "share_favorable_le_0_75_atr":round(sum(float(x["next12_favorable_atr"])<=0.75 for x in events)/len(events),3),
        "share_adverse_ge_1_atr":round(sum(float(x["next12_adverse_atr"])>=1.0 for x in events)/len(events),3),
        "share_directional_close_negative":round(sum(float(x["next12_directional_close_atr"])<0 for x in events)/len(events),3),
    }

def main():
    lookback = int(os.getenv("FATIGUE_REPLAY_LOOKBACK_HOURS","840"))
    eval_hours = int(os.getenv("FATIGUE_REPLAY_EVAL_HOURS","168"))
    client = KrakenPublicClient(timeout=25, workers=8)
    tickers = client.get_perpetual_tickers()
    symbols = sorted({str(x.get("symbol","")).upper() for x in tickers if x.get("symbol")})
    if not symbols: raise RuntimeError("Kraken returned an empty eligible crypto perpetual universe")
    candles, failures = client.get_many_1h(symbols, lookback_hours=lookback)
    now_ms = int(datetime.now(timezone.utc).timestamp()*1000)
    eval_after = now_ms - eval_hours*HOUR_MS
    bars_out, coin_out, raw_out = [], [], []
    for symbol in symbols:
        rows = normalize(candles.get(symbol, []))
        raw_out.extend({"symbol":symbol, **x} for x in rows)
        if len(rows) < 220:
            coin_out.append({"symbol":symbol,"bars":len(rows),"status":"insufficient_history"})
            continue
        first_block = None
        eligible_bars = blocked_bars = 0
        for i in range(219, len(rows)-12):
            bar = rows[i]
            if bar["time"] < eval_after: continue
            hist = rows[:i+1]
            regime = _classify_timeframe(hist)
            direction = regime.get("direction")
            if direction not in ("bullish","bearish"): continue
            eligible_bars += 1
            result = evaluate_hourly_fatigue(hist, direction)
            is_blocked = bool(result.get("blocked"))
            if is_blocked:
                blocked_bars += 1
                if first_block is None: first_block = (i, direction, result)
            future = rows[i+1:i+13]
            atr = result.get("atr14") or 0
            if len(future) < 12 or atr <= 0: continue
            peak = max(x["high"] for x in future)
            trough = min(x["low"] for x in future)
            if direction == "bullish":
                favorable = (peak-bar["close"])/atr
                adverse = (bar["close"]-trough)/atr
                close_return = (future[-1]["close"]-bar["close"])/atr
            else:
                favorable = (bar["close"]-trough)/atr
                adverse = (peak-bar["close"])/atr
                close_return = (bar["close"]-future[-1]["close"])/atr
            bars_out.append({
                "symbol":symbol,"time_utc":datetime.fromtimestamp(bar["time"]/1000,timezone.utc).isoformat(),
                "direction":direction,"close":bar["close"],"score":result.get("score"),
                "status":result.get("status"),"blocked":is_blocked,
                "reversal_confirmed":bool(result.get("reversal_confirmed")),
                "evidence_group_count":result.get("evidence_group_count"),
                "rsi14":result.get("rsi14"),"extension_atr":result.get("extension_atr_diagnostic_only"),
                "components":json.dumps(result.get("components",{}),sort_keys=True),
                "next12_favorable_atr":round(favorable,3),
                "next12_adverse_atr":round(adverse,3),
                "next12_directional_close_atr":round(close_return,3),
            })
        item={"symbol":symbol,"bars":len(rows),"directional_context_bars":eligible_bars,
              "blocked_bars":blocked_bars,"status":"ok"}
        if first_block:
            i, direction, result = first_block
            bar=rows[i]; future=rows[i+1:i+13]; atr=result.get("atr14") or 0
            peak=max(x["high"] for x in future); trough=min(x["low"] for x in future)
            favorable=((peak-bar["close"]) if direction=="bullish" else (bar["close"]-trough))/atr if atr else None
            adverse=((bar["close"]-trough) if direction=="bullish" else (peak-bar["close"]))/atr if atr else None
            item.update({"first_block_utc":datetime.fromtimestamp(bar["time"]/1000,timezone.utc).isoformat(),
                         "first_block_direction":direction,"first_block_score":result.get("score"),
                         "first_block_reversal":result.get("reversal_confirmed"),
                         "first_block_evidence_groups":result.get("evidence_group_count"),
                         "next12_favorable_atr":round(favorable,3) if favorable is not None else None,
                         "next12_adverse_atr":round(adverse,3) if adverse is not None else None})
        else:
            item.update({"first_block_utc":None,"first_block_direction":None,"first_block_score":None})
        coin_out.append(item)
    out=Path("artifacts/hourly-fatigue-replay"); out.mkdir(parents=True,exist_ok=True)
    for name, data, fields in (
        ("raw_ohlcv.csv",raw_out,["symbol","time","open","high","low","close","volume"]),
        ("coin_summary.csv",coin_out,None),
        ("bar_replay.csv",bars_out,None)):
        if data:
            with (out/name).open("w",newline="",encoding="utf-8") as f:
                w=csv.DictWriter(f,fieldnames=fields or list(data[0].keys()),extrasaction="ignore")
                w.writeheader(); w.writerows(data)
        else:
            (out/name).write_text("",encoding="utf-8")
    valid=[x for x in bars_out if x["next12_favorable_atr"] is not None]
    blocked=[x for x in valid if x["blocked"]]
    open_rows=[x for x in valid if not x["blocked"]]
    def median(rows,key):
        vals=sorted(x[key] for x in rows if x.get(key) is not None)
        return round(vals[len(vals)//2],3) if vals else None
    candidate_comparison=[]
    candidate_comparison.append({"rule":"current_production","threshold":None,"minimum_groups":None,
                                 "persistence_closed_1h_bars":1,
                                 **rule_metrics(bars_out,use_current=True)})
    for threshold in (50,55,60,65,70):
        for minimum_groups in (2,3):
            for persistence in (1,2):
                candidate_comparison.append({
                    "rule":"score_and_independent_evidence_groups",
                    "threshold":threshold,"minimum_groups":minimum_groups,
                    "persistence_closed_1h_bars":persistence,
                    **rule_metrics(bars_out,threshold,minimum_groups,persistence)
                })
    summary={
        "study":"Causal 1H directional fatigue replay across the live Kraken crypto perpetual universe",
        "generated_at_utc":datetime.now(timezone.utc).isoformat(),
        "symbols_requested":len(symbols),"symbols_fetched":len(candles),
        "symbols_with_sufficient_history":sum(x.get("status")=="ok" for x in coin_out),
        "fetch_failures":failures,"lookback_hours":lookback,"evaluation_window_hours":eval_hours,
        "closed_directional_observations":len(valid),"blocked_observations":len(blocked),
        "blocked_observation_rate":round(len(blocked)/len(valid),4) if valid else None,
        "coins_blocked_at_least_once":sum(bool(x.get("first_block_utc")) for x in coin_out),
        "median_next12_favorable_atr_blocked":median(blocked,"next12_favorable_atr"),
        "median_next12_favorable_atr_unblocked":median(open_rows,"next12_favorable_atr"),
        "median_next12_adverse_atr_blocked":median(blocked,"next12_adverse_atr"),
        "median_next12_adverse_atr_unblocked":median(open_rows,"next12_adverse_atr"),
        "median_next12_directional_close_atr_blocked":median(blocked,"next12_directional_close_atr"),
        "median_next12_directional_close_atr_unblocked":median(open_rows,"next12_directional_close_atr"),
        "fatigue_method":"directional_convergent_exhaustion_v5_closed_1h",
        "production_classifier":"nexus.btc_regime._classify_timeframe on causal closed 1H history",
        "production_block_rule":"score >=60 and >=2 independent evidence groups; reversal is diagnostic only",
        "candidate_rule_comparison":candidate_comparison,
        "limitations":[
          "Universe is dynamically obtained from Kraken's current eligible crypto perpetual ticker list, matching Engine 1's universe source.",
          "Each coin is evaluated in its own production 1H direction; neutral/unknown regimes are not counted.",
          "Forward 12h outcomes grade the decision only and never enter the classifier or fatigue score.",
          "This is a one-week holdout replay of the current production guard, not yet a threshold-optimized or BTC-global-gate test.",
          "Historical universe membership can differ from today's live universe; delisted or newly listed contracts may be absent."
        ],
        "coin_summary":coin_out
    }
    (out/"summary.json").write_text(json.dumps(summary,indent=2),encoding="utf-8")
    print(json.dumps({k:v for k,v in summary.items() if k!="coin_summary"},indent=2))

if __name__=="__main__": main()
