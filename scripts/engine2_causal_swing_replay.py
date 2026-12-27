"""Causal historical replay of the current NEXUS Engine 2 on the same 50 Kraken Futures symbols.
At each hourly close, only bars available by that timestamp are passed to Engine 2 helpers.
This is a discovery-timing study, not a P&L backtest.
"""
from __future__ import annotations
import csv, json, os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from nexus.market_data import KrakenPublicClient
from nexus.engine2 import _asset_score, _e2_dmi_adx, _e2_efficiency_ratio

BTC = "PF_XBTUSD"
SYMBOLS = """PF_ETHUSD PF_SOLUSD PF_HYPEUSD PF_ZECUSD PF_XRPUSD PF_NEARUSD PF_ADAUSD PF_TAOUSD PF_LTCUSD PF_XMRUSD PF_ENAUSD PF_RIVERUSD PF_STRKUSD PF_DOTUSD PF_SUIUSD PF_PEPEUSD PF_LINKUSD PF_AAVEUSD PF_NOTUSD PF_XAUTUSD PF_PUMPUSD PF_ALGOUSD PF_TRUMPUSD PF_ICPUSD PF_QNTUSD PF_INJUSD PF_FARTCOINUSD PF_ARBUSD PF_UNIUSD PF_AVAXUSD PF_XLMUSD PF_FILUSD PF_FETUSD PF_WLDUSD PF_WIFUSD PF_PENGUUSD PF_TRXUSD PF_APTUSD PF_DASHUSD PF_ONDOUSD PF_BCHUSD PF_ZROUSD PF_CRVUSD PF_SEIUSD PF_NIGHTUSD PF_ETCUSD PF_LDOUSD PF_OPUSD PF_RAYUSD PF_PONSUSD""".split()
H1=3_600_000
LOOKBACK=int(os.getenv("REPLAY_LOOKBACK_HOURS","720"))
OUT=Path("artifacts/engine2-causal-replay")
OUT.mkdir(parents=True,exist_ok=True)

def norm(raw):
    now=int(datetime.now(timezone.utc).timestamp()*1000); d={}
    for x in raw:
        try:
            t=int(float(x["time"])); t=t if t>10_000_000_000 else t*1000
            row={"time":t,**{k:float(x[k]) for k in ("open","high","low","close")},"volume":float(x.get("volume") or 0)}
            if t+H1<=now and row["low"]<=min(row["open"],row["close"]) and row["high"]>=max(row["open"],row["close"]): d[t]=row
        except Exception: pass
    return [d[k] for k in sorted(d)]

def aggregate(bars, step):
    out=[]
    for i in range(0,len(bars)-step+1,step):
        w=bars[i:i+step]
        if len(w)!=step: continue
        out.append({"time":w[-1]["time"],"open":w[0]["open"],"high":max(x["high"] for x in w),
                    "low":min(x["low"] for x in w),"close":w[-1]["close"],"volume":sum(x["volume"] for x in w)})
    return out

def trend(bars, direction_period):
    if len(bars)<30:return {}
    closes=[x["close"] for x in bars]
    dmi=_e2_dmi_adx(bars,14); er=_e2_efficiency_ratio(closes,14)
    move=(closes[-1]/closes[-1-direction_period]-1)*100 if len(closes)>direction_period else 0
    return {"direction":"bullish" if move>0 else "bearish" if move<0 else "neutral",
            "momentum_pct":{"1bar":(closes[-1]/closes[-2]-1)*100},
            "dmi_adx14":dmi,"efficiency_ratio_14":er,"trend_score":min(100,abs(move)*4)}

def build_asset(symbol,bars,i):
    hist=bars[:i+1]
    if len(hist)<80:return None
    h1=trend(hist,24)
    h4bars=aggregate(hist,4); h4=trend(h4bars,6)
    dbars=aggregate(hist,24); daily=trend(dbars,14)
    ret24=(hist[-1]["close"]/hist[-25]["close"]-1)*100 if len(hist)>=25 else 0
    daily.update({"return_24h_pct":ret24,"adx14":(daily.get("dmi_adx14") or {}).get("adx"),
                  "efficiency_ratio_7d":daily.get("efficiency_ratio_14d"),
                  "efficiency_ratio_14d":daily.get("efficiency_ratio_14")})
    qv=sum(x["volume"]*x["close"] for x in hist[-24:])
    return {"symbol":symbol,"data_status":"ok","last_price":hist[-1]["close"],
            "last_closed_price":hist[-1]["close"],"discovery_1h_candles":hist[-240:],
            "derivatives":{"quote_volume_24h":qv},"daily_trend":daily,
            "timeframes":{"1h":h1,"4h":h4}}

def main():
    client=KrakenPublicClient(timeout=45,workers=8)
    raw,fail=client.get_many_1h([BTC]+SYMBOLS,LOOKBACK)
    data={s:norm(raw.get(s,[])) for s in [BTC]+SYMBOLS}
    btc=data.get(BTC,[])
    if len(btc)<100: raise RuntimeError(f"BTC history too short: {len(btc)}")
    by_time={s:{b["time"]:i for i,b in enumerate(rows)} for s,rows in data.items()}
    common=sorted(set(by_time[BTC]).intersection(*(set(by_time[s]) for s in SYMBOLS if data.get(s))))
    if not common: raise RuntimeError("No common hourly timestamps across universe")
    events=[]; rejection=Counter(); snapshot_rows=[]
    # Warm up 80 bars, then replay each common closed hourly candle chronologically.
    for ts in common:
        bi=by_time[BTC][ts]
        if bi<80: continue
        btc_hist=btc[:bi+1]
        btc_ret=(btc_hist[-1]["close"]/btc_hist[-25]["close"]-1)*100
        btc_dir="bullish" if btc_ret>0 else "bearish" if btc_ret<0 else None
        if not btc_dir: continue
        assets=[]
        for sym in SYMBOLS:
            idx=by_time.get(sym,{}).get(ts)
            if idx is None: continue
            asset=build_asset(sym,data[sym],idx)
            if asset: assets.append(asset)
        maxvol=max((a["derivatives"]["quote_volume_24h"] for a in assets),default=0)
        scored=[]
        for a in assets:
            item=_asset_score(a,maxvol,direction_override=btc_dir)
            rejection.update(item.get("rejection_reasons") or [])
            if item.get("eligible"): scored.append(item)
        scored.sort(key=lambda x:(x.get("daily_leader",False),
                    (x.get("components") or {}).get("daily_adx_er",0),
                    x.get("score",0)),reverse=True)
        selected=scored[:20]
        snapshot_rows.append({"time":ts,"btc_direction":btc_dir,"universe":len(assets),
                              "eligible":len(scored),"selected":len(selected)})
        for rank,item in enumerate(selected,1):
            sym=item["symbol"]; idx=by_time[sym][ts]; rows=data[sym]
            entry=rows[idx]["close"]
            forward={}
            for h in (6,12,24):
                if idx+h<len(rows) and rows[idx+h]["time"]==ts+h*H1:
                    forward[str(h)]=round((rows[idx+h]["close"]/entry-1)*(1 if btc_dir=="bullish" else -1)*100,4)
                else: forward[str(h)]=None
            future=rows[idx+1:min(len(rows),idx+25)]
            if future:
                if btc_dir=="bullish":
                    mfe=(max(x["high"] for x in future)/entry-1)*100
                    mae=(min(x["low"] for x in future)/entry-1)*100
                else:
                    mfe=(entry/min(x["low"] for x in future)-1)*100
                    mae=(entry/max(x["high"] for x in future)-1)*100
            else:mfe=mae=None
            zone=(item.get("discovery_setup") or {}).get("zone") or {}
            events.append({"time":ts,"symbol":sym,"direction":btc_dir,"rank":rank,"score":item["score"],
                "price":entry,"zone_low":zone.get("zone_low"),"zone_high":zone.get("zone_high"),
                "zone_score":zone.get("zone_score"),"pivot_age_bars":zone.get("age_bars"),
                "confirmation_count":(item.get("discovery_setup") or {}).get("swing_trigger",{}).get("confirmation_count"),
                "fwd_6h_pct":forward["6"],"fwd_12h_pct":forward["12"],"fwd_24h_pct":forward["24"],
                "mfe_24h_pct":round(mfe,4) if mfe is not None else None,
                "mae_24h_pct":round(mae,4) if mae is not None else None})
    # Event-level summaries: snapshots are correlated; do not treat them as independent trades.
    summary={}
    for key in ("fwd_6h_pct","fwd_12h_pct","fwd_24h_pct","mfe_24h_pct","mae_24h_pct"):
        vals=[x[key] for x in events if x.get(key) is not None]
        summary[key]={"n":len(vals),"mean":round(sum(vals)/len(vals),4) if vals else None,
                      "median":round(sorted(vals)[len(vals)//2],4) if vals else None,
                      "positive_pct":round(100*sum(v>0 for v in vals)/len(vals),2) if vals else None}
    result={"study":"NEXUS Engine2 causal hourly replay","generated_at_utc":datetime.now(timezone.utc).isoformat(),
      "symbols_requested":len(SYMBOLS),"symbols_fetched":sum(bool(data.get(s)) for s in SYMBOLS),
      "btc_bars":len(btc),"lookback_hours_requested":LOOKBACK,"replay_snapshots":len(snapshot_rows),
      "eligible_events_top20":len(events),"fetch_failures":fail,"btc_permission":"causal BTC 24h close-to-close 1H direction proxy",
      "swing_timing":"engine2 swing-zone and reversal helpers evaluated on each historical prefix only; pivots can only be confirmed by bars already closed at that snapshot",
      "limitations":["BTC 1H direction is a causal 24h return proxy, not the full Engine1 regime/stage classifier.",
        "Daily/4H context is causally aggregated from hourly OHLCV; daily technical-rating feed is unavailable in this replay.",
        "Events across adjacent hourly snapshots overlap and are correlated; metrics are discovery follow-through, not independent trade P&L.",
        "No fees, slippage, funding, or Engine3 entry/exit logic are modeled."],
      "rejection_counts":dict(rejection),"forward_metrics":summary,
      "snapshot_stats":{"mean_eligible":round(sum(x["eligible"] for x in snapshot_rows)/len(snapshot_rows),2) if snapshot_rows else 0,
                        "mean_selected":round(sum(x["selected"] for x in snapshot_rows)/len(snapshot_rows),2) if snapshot_rows else 0,
                        "snapshots_with_zero":sum(x["selected"]==0 for x in snapshot_rows)},
      "snapshots":snapshot_rows}
    (OUT/"summary.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
    for name,rows in (("discovery_events.csv",events),("hourly_snapshots.csv",snapshot_rows)):
        with (OUT/name).open("w",newline="",encoding="utf-8") as f:
            w=csv.DictWriter(f,fieldnames=list(rows[0]) if rows else ["empty"]);w.writeheader();w.writerows(rows)
    print(json.dumps(result,indent=2),flush=True)
if __name__=="__main__":main()
