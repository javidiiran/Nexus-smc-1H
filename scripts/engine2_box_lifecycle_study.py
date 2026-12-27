"""Research-only replay of 1H support/resistance box lifecycle and directional departure quality."""
from __future__ import annotations
import csv, json, os, sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nexus.engine2 import _hourly_swing_zone, _e2_atr
from nexus.market_data import KrakenPublicClient

SYMBOLS = (
    "PF_ETHUSD PF_SOLUSD PF_HYPEUSD PF_ZECUSD PF_XRPUSD PF_NEARUSD PF_ADAUSD PF_TAOUSD PF_LTCUSD PF_XMRUSD "
    "PF_ENAUSD PF_RIVERUSD PF_STRKUSD PF_DOTUSD PF_SUIUSD PF_PEPEUSD PF_LINKUSD PF_AAVEUSD PF_NOTUSD PF_XAUTUSD "
    "PF_PUMPUSD PF_ALGOUSD PF_TRUMPUSD PF_ICPUSD PF_QNTUSD PF_INJUSD PF_FARTCOINUSD PF_ARBUSD PF_UNIUSD PF_AVAXUSD "
    "PF_XLMUSD PF_FILUSD PF_FETUSD PF_WLDUSD PF_WIFUSD PF_PENGUUSD PF_TRXUSD PF_APTUSD PF_DASHUSD PF_ONDOUSD "
    "PF_BCHUSD PF_ZROUSD PF_CRVUSD PF_SEIUSD PF_NIGHTUSD PF_ETCUSD PF_LDOUSD PF_OPUSD PF_RAYUSD PF_PONSUSD"
).split()
BTC = "PF_XBTUSD"
H1 = 3_600_000
LOOKBACK = int(os.getenv("BOX_STUDY_LOOKBACK_HOURS", "240"))
OUT = Path("artifacts/engine2-box-lifecycle")
OUT.mkdir(parents=True, exist_ok=True)

def num(x: Any) -> float | None:
    try:
        v=float(x)
        return v if v == v and abs(v) != float("inf") else None
    except (TypeError, ValueError):
        return None

def normalize(raw):
    now=int(datetime.now(timezone.utc).timestamp()*1000); rows={}
    for x in raw:
        t=num(x.get("time"))
        vals={k:num(x.get(k)) for k in ("open","high","low","close","volume")}
        if t is None or any(vals[k] is None for k in ("open","high","low","close")): continue
        t=int(t if t>10_000_000_000 else t*1000)
        if t+H1>now: continue
        if vals["high"]<max(vals["open"],vals["close"],vals["low"]) or vals["low"]>min(vals["open"],vals["close"],vals["high"]): continue
        rows[t]={"time":t,**vals}
    return [rows[k] for k in sorted(rows)]

def excursion(rows, start, end, entry, direction, atr):
    w=rows[start:min(len(rows),end)]
    if not w or atr<=0: return {}
    if direction=="bullish":
        mfe=(max(x["high"] for x in w)-entry)/atr
        mae=(entry-min(x["low"] for x in w))/atr
        ret=(w[-1]["close"]/entry-1)*100
    else:
        mfe=(entry-min(x["low"] for x in w))/atr
        mae=(max(x["high"] for x in w)-entry)/atr
        ret=(entry/w[-1]["close"]-1)*100 if w[-1]["close"] else None
    return {"mfe_atr":round(mfe,3),"mae_atr":round(mae,3),"return_pct":round(ret,4) if ret is not None else None}

def replay_symbol(symbol, raw):
    bars=normalize(raw); events=[]; counts=Counter()
    for end in range(80,len(bars)+1):
        hist=bars[:end]; last=hist[-1]; atr=_e2_atr(hist,14)
        if not atr or atr<=0: continue
        asset={"symbol":symbol,"last_price":last["close"],"last_closed_price":last["close"],
               "discovery_1h_candles":hist,"timeframes":{"1h":{"status":"ok","atr14":atr}}}
        for direction in ("bullish","bearish"):
            z=_hourly_swing_zone(asset,direction)
            if z.get("qualified") is not True: continue
            t=last["time"]
            prior=next((e for e in reversed(events) if e["direction"]==direction),None)
            if prior and t-prior["time_ms"]<6*H1: continue
            lo,hi=float(z["zone_low"]),float(z["zone_high"])
            # Favorable departure is away from the support/resistance zone in the signal direction.
            favorable=[]; wrong=[]
            for k,bar in enumerate(bars[end:min(len(bars),end+13)],1):
                if direction=="bullish":
                    if bar["close"]>hi: favorable.append((k,bar))
                    if bar["close"]<lo-0.20*atr: wrong.append((k,bar))
                else:
                    if bar["close"]<lo: favorable.append((k,bar))
                    if bar["close"]>hi+0.20*atr: wrong.append((k,bar))
            first_fav=favorable[0] if favorable else None
            first_wrong=wrong[0] if wrong else None
            favorable_distance=None; retrace3=None; retrace6=None; reentered=False
            forward={}
            label="range_no_directional_departure"
            if first_fav:
                n,bar=first_fav
                boundary=hi if direction=="bullish" else lo
                favorable_distance=((bar["close"]-boundary)/atr if direction=="bullish" else (boundary-bar["close"])/atr)
                post=bars[end+n-1:min(len(bars),end+n+6)]
                if post:
                    if direction=="bullish":
                        extreme=max(x["high"] for x in post)
                        reentered=any(x["close"]<=hi for x in post[:3])
                        if len(post)>=3: retrace3=(extreme-post[min(2,len(post)-1)]["close"])/atr
                        if len(post)>=6: retrace6=(extreme-post[5]["close"])/atr
                    else:
                        extreme=min(x["low"] for x in post)
                        reentered=any(x["close"]>=lo for x in post[:3])
                        if len(post)>=3: retrace3=(post[min(2,len(post)-1)]["close"]-extreme)/atr
                        if len(post)>=6: retrace6=(post[5]["close"]-extreme)/atr
                if first_wrong and first_wrong[0] < n:
                    label="wrong_side_break_first"
                elif favorable_distance>1.0:
                    label="late_extended_departure"
                elif reentered or (retrace3 is not None and retrace3>=0.50):
                    label="favorable_break_then_counter_correction"
                elif n<=3:
                    label="early_clean_directional_departure"
                else:
                    label="delayed_directional_departure"
                entry=bar["close"]; idx=end+n-1
                for h in (3,6,12):
                    forward[str(h)]=excursion(bars,idx+1,idx+1+h,entry,direction,atr)
            elif first_wrong:
                label="wrong_side_break_first"
            events.append({
                "symbol":symbol,"direction":direction,"time_ms":t,"time_utc":datetime.fromtimestamp(t/1000,timezone.utc).isoformat(),
                "zone_low":lo,"zone_high":hi,"atr_1h":atr,"zone_age_bars":z.get("age_bars"),
                "touch_count":z.get("touch_count"),"rejection_atr":z.get("average_rejection_atr"),
                "first_favorable_exit_bars":first_fav[0] if first_fav else None,
                "first_wrong_exit_bars":first_wrong[0] if first_wrong else None,
                "favorable_exit_distance_atr":round(favorable_distance,3) if favorable_distance is not None else None,
                "retracement_3bars_atr":round(retrace3,3) if retrace3 is not None else None,
                "retracement_6bars_atr":round(retrace6,3) if retrace6 is not None else None,
                "reentered_box_within_3bars":reentered,"lifecycle_class":label,"forward_after_departure":forward,
            })
            counts[label]+=1
    return events,dict(counts),len(bars)

def main():
    client=KrakenPublicClient(timeout=45,workers=8)
    raw,fail=client.get_many_1h([BTC]+SYMBOLS,lookback_hours=LOOKBACK)
    all_events=[]; per_symbol={}
    for symbol in [BTC]+SYMBOLS:
        if symbol not in raw:
            per_symbol[symbol]={"status":"fetch_failed"}; continue
        ev,counts,n=replay_symbol(symbol,raw[symbol]); all_events.extend(ev)
        per_symbol[symbol]={"status":"ok","closed_1h_candles":n,"events":len(ev),"classes":counts}
    classes=defaultdict(list)
    for e in all_events: classes[e["lifecycle_class"]].append(e)
    class_summary={}
    for name,rows in classes.items():
        out={"events":len(rows)}
        for h in ("3","6","12"):
            vals=[x["forward_after_departure"].get(h) for x in rows if x.get("forward_after_departure",{}).get(h)]
            for metric in ("mfe_atr","mae_atr","return_pct"):
                a=[v[metric] for v in vals if v.get(metric) is not None]
                out[f"{h}h_{metric}"]={"n":len(a),"median":round(median(a),3) if a else None,
                    "positive_pct":round(100*sum(v>0 for v in a)/len(a),1) if a else None}
        class_summary[name]=out
    summary={"study":"causal 1H support/resistance box lifecycle and directional departure quality",
      "generated_at_utc":datetime.now(timezone.utc).isoformat(),"data_source":"Kraken Futures public closed 1H candles",
      "lookback_hours_requested":LOOKBACK,"symbols_requested":len(SYMBOLS)+1,"symbols_fetched":len(per_symbol)-len(fail),
      "fetch_failures":fail,"event_count":len(all_events),"class_summary":class_summary,"per_symbol":per_symbol,
      "methodology_limits":[
        "Each event uses only candles closed at its timestamp; all forward outcomes use subsequent closed 1H candles.",
        "The box is the current Engine 2 1H S/R zone; the study does not simulate full Engine 1/2/3 handoff, Top-20 churn, fees or signal P&L.",
        "Events are overlapping hourly observations and are not independent trades.",
        "A 1H close beyond a box edge is used to avoid intrabar path assumptions; live quote behavior may differ."
      ]}
    (OUT/"summary.json").write_text(json.dumps(summary,indent=2),encoding="utf-8")
    (OUT/"events.json").write_text(json.dumps(all_events,indent=2),encoding="utf-8")
    with (OUT/"events.csv").open("w",newline="",encoding="utf-8") as f:
        fields=list(all_events[0]) if all_events else ["symbol","direction","lifecycle_class"]
        w=csv.DictWriter(f,fieldnames=fields,extrasaction="ignore");w.writeheader();w.writerows(all_events)
    print(json.dumps({"summary":summary,"artifacts":str(OUT)},indent=2),flush=True)

if __name__=="__main__": main()
