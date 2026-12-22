from __future__ import annotations
import csv, json, statistics
from datetime import datetime, timezone
from pathlib import Path
import sys
from bisect import bisect_right
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from nexus.market_data import KrakenPublicClient
from nexus.fatigue_guard import evaluate_hourly_fatigue
from nexus.btc_regime import _classify_timeframe

SYMBOLS = [
"PF_ETHUSD","PF_SOLUSD","PF_HYPEUSD","PF_ZECUSD","PF_XRPUSD","PF_NEARUSD","PF_ADAUSD","PF_TAOUSD","PF_LTCUSD","PF_XMRUSD",
"PF_ENAUSD","PF_RIVERUSD","PF_STRKUSD","PF_DOTUSD","PF_SUIUSD","PF_PEPEUSD","PF_LINKUSD","PF_AAVEUSD","PF_NOTUSD","PF_XAUTUSD",
"PF_PUMPUSD","PF_ALGOUSD","PF_TRUMPUSD","PF_ICPUSD","PF_QNTUSD","PF_INJUSD","PF_FARTCOINUSD","PF_ARBUSD","PF_UNIUSD","PF_AVAXUSD",
"PF_XLMUSD","PF_FILUSD","PF_FETUSD","PF_WLDUSD","PF_WIFUSD","PF_PENGUUSD","PF_TRXUSD","PF_APTUSD","PF_DASHUSD","PF_ONDOUSD",
"PF_BCHUSD","PF_ZROUSD","PF_CRVUSD","PF_SEIUSD","PF_NIGHTUSD","PF_ETCUSD","PF_LDOUSD","PF_OPUSD","PF_RAYUSD","PF_PONSUSD"]
HOUR=3600000; FOUR_HOUR=4*HOUR; DAY=24*HOUR

def normalize(raw, interval):
    now=int(datetime.now(timezone.utc).timestamp()*1000); rows=[]
    for c in raw:
        try:
            t=int(float(c.get("time",0))); t=t*1000 if t<10_000_000_000 else t
            if t+interval>now: continue
            x={"time":t}
            for k in ("open","high","low","close","volume"): x[k]=float(c.get(k,0) or 0)
            if x["high"]<max(x["open"],x["close"],x["low"]) or x["low"]>min(x["open"],x["close"],x["high"]): continue
            rows.append(x)
        except (TypeError,ValueError): pass
    return [dict({ "time":t },**{k:v for k,v in x.items() if k!="time"}) for t,x in sorted({x["time"]:x for x in rows}.items())]

def main():
    client=KrakenPublicClient(timeout=25,workers=8)
    # Match Engine 1: use the live Kraken eligible crypto-perpetual universe.
    tickers=client.get_perpetual_tickers()
    symbols=sorted({str(x.get("symbol","")).upper() for x in tickers if x.get("symbol") and str(x.get("symbol","")).upper()!="PF_XBTUSD"})
    # BTC regime and fatigue are evaluated strictly on closed 1H candles.
    hourly, hf=client.get_many_1h(["PF_XBTUSD"],lookback_hours=24*35)
    assets, af=client.get_many_1h(symbols,lookback_hours=24*35)
    assets4, af4=client.get_many_4h(symbols,lookback_hours=24*60)
    btc1=normalize(hourly.get("PF_XBTUSD",[]),HOUR)
    asset_rows={sym:normalize(assets.get(sym,[]),HOUR) for sym in symbols}
    asset_rows4={sym:normalize(assets4.get(sym,[]),FOUR_HOUR) for sym in symbols}
    asset_times4={sym:[x["time"] for x in rows] for sym,rows in asset_rows4.items()}
    if len(btc1)<250: raise RuntimeError(f"BTC 1H history insufficient: {len(btc1)}")
    eval_after=int(datetime.now(timezone.utc).timestamp()*1000)-7*24*HOUR
    aligned_rows=[]
    btc_hour_state={}
    for i,b in enumerate(btc1):
        if b["time"]<eval_after or i<220: continue
        hist=btc1[:i+1]
        trend=_classify_timeframe(hist)
        direction=trend.get("direction","unknown")
        fatigue=evaluate_hourly_fatigue(hist,direction)
        btc_hour_state[b["time"]]={"direction":direction,"fatigue":fatigue}
    for t,bstate in btc_hour_state.items():
        bdir=bstate["direction"]
        bfat=bstate["fatigue"]
        aligned=[]
        for sym,rows in asset_rows.items():
            idx=next((j for j,x in enumerate(rows) if x["time"]==t),None)
            if idx is None or idx<60: continue
            hist=rows[:idx+1]
            ar=_classify_timeframe(hist)
            adir=ar.get("direction","unknown")
            if adir!=bdir or bdir not in ("bullish","bearish"): continue
            rows4=asset_rows4.get(sym,[])
            times4=asset_times4.get(sym,[])
            idx4=bisect_right(times4,t+HOUR-FOUR_HOUR)-1
            if idx4<199: continue
            regime4=_classify_timeframe(rows4[:idx4+1])
            if regime4.get("direction","unknown")!=bdir: continue
            afat=evaluate_hourly_fatigue(hist,bdir)
            future=rows[idx+1:idx+13]
            if len(future)<12: continue
            atr=afat.get("atr14") or 0
            peak=max(x["high"] for x in future); trough=min(x["low"] for x in future)
            if atr<=0: continue
            if bdir=="bullish":
                ext=(peak-rows[idx]["close"])/atr; adverse=(rows[idx]["close"]-trough)/atr
            else:
                ext=(rows[idx]["close"]-trough)/atr; adverse=(peak-rows[idx]["close"])/atr
            aligned.append({"symbol":sym,"asset_fatigue":bool(afat.get("blocked")),"asset_score":afat.get("score"),"asset_evidence_group_count":afat.get("evidence_group_count"),"asset_reversal_confirmed":bool(afat.get("reversal_confirmed")),"next12_favorable_atr":round(ext,3),"next12_adverse_atr":round(adverse,3)})
        if not aligned: continue
        n=len(aligned); nfat=sum(x["asset_fatigue"] for x in aligned)
        btc_block=bool(bfat.get("blocked"))
        aligned_rows.append({"time_utc":datetime.fromtimestamp(t/1000,timezone.utc).isoformat(),"btc_1h_direction":bdir,"btc_1h_fatigue":btc_block,"btc_1h_fatigue_score":bfat.get("score"),"btc_1h_fatigue_evidence_groups":bfat.get("evidence_groups"),"btc_1h_fatigue_evidence_group_count":bfat.get("evidence_group_count"),"btc_1h_fatigue_reversal_confirmed":bool(bfat.get("reversal_confirmed")),"btc_global_gate":btc_block,"aligned_assets":n,"aligned_asset_fatigue_count":nfat,"aligned_asset_fatigue_rate":round(nfat/n,4),"median_next12_favorable_atr":round(statistics.median(x["next12_favorable_atr"] for x in aligned),3),"median_next12_adverse_atr":round(statistics.median(x["next12_adverse_atr"] for x in aligned),3),"assets":aligned})
    active=[x for x in aligned_rows if x["btc_1h_direction"] in ("bullish","bearish")]
    gated=[x for x in active if x["btc_global_gate"]]
    open_rows=[x for x in active if not x["btc_global_gate"]]
    def med(rows,key): return round(statistics.median([x[key] for x in rows]),3) if rows else None
    candidate_gate_comparison=[]
    for threshold in (40,45,50,55,60):
      for min_groups in (2,3):
        gated_candidate=[x for x in active if (x.get("btc_1h_fatigue_score") or 0)>=threshold and (x.get("btc_1h_fatigue_evidence_group_count") or 0)>=min_groups]
        open_candidate=[x for x in active if x not in gated_candidate]
        on_coins=[a for row in gated_candidate for a in row["assets"]]
        off_coins=[a for row in open_candidate for a in row["assets"]]
        coin_flags_on=[a for a in on_coins if (a.get("asset_score") or 0)>=60 and (a.get("asset_evidence_group_count") or 0)>=2]
        coin_flags_off=[a for a in off_coins if (a.get("asset_score") or 0)>=60 and (a.get("asset_evidence_group_count") or 0)>=2]
        healthy_on=[a for a in on_coins if not ((a.get("asset_score") or 0)>=60 and (a.get("asset_evidence_group_count") or 0)>=2)]
        healthy_off=[a for a in off_coins if not ((a.get("asset_score") or 0)>=60 and (a.get("asset_evidence_group_count") or 0)>=2)]
        candidate_gate_comparison.append({
          "btc_rule":"score>="+str(threshold)+"_and_evidence_groups>="+str(min_groups),
          "gated_market_hours":len(gated_candidate),"market_hours":len(active),
          "gate_rate":round(len(gated_candidate)/len(active),4) if active else None,
          "median_aligned_coin_candidate_fatigue_rate_when_gate_on":round(statistics.median([sum(1 for a in row["assets"] if (a.get("asset_score") or 0)>=60 and (a.get("asset_evidence_group_count") or 0)>=2)/len(row["assets"]) for row in gated_candidate]),3) if gated_candidate else None,
          "median_aligned_coin_candidate_fatigue_rate_when_gate_off":round(statistics.median([sum(1 for a in row["assets"] if (a.get("asset_score") or 0)>=60 and (a.get("asset_evidence_group_count") or 0)>=2)/len(row["assets"]) for row in open_candidate]),3) if open_candidate else None,
          "candidate_coin_fatigue_rate_when_btc_gate_on":round(len(coin_flags_on)/len(on_coins),4) if on_coins else None,
          "candidate_coin_fatigue_rate_when_btc_gate_off":round(len(coin_flags_off)/len(off_coins),4) if off_coins else None,
          "healthy_coin_hours_blocked_by_btc_gate":len(healthy_on),
          "median_healthy_coin_next12_favorable_atr_when_gate_on":round(statistics.median([a["next12_favorable_atr"] for a in healthy_on]),3) if healthy_on else None,
          "median_healthy_coin_next12_adverse_atr_when_gate_on":round(statistics.median([a["next12_adverse_atr"] for a in healthy_on]),3) if healthy_on else None,
          "median_healthy_coin_next12_favorable_atr_when_gate_off":round(statistics.median([a["next12_favorable_atr"] for a in healthy_off]),3) if healthy_off else None,
          "median_healthy_coin_next12_adverse_atr_when_gate_off":round(statistics.median([a["next12_adverse_atr"] for a in healthy_off]),3) if healthy_off else None
        })
    breadth_gate_comparison=[]
    for btc_threshold in (45,50):
      for breadth_threshold in (0.01,0.03,0.05,0.10):
        gated_breadth=[x for x in active if
          (x.get("btc_1h_fatigue_score") or 0)>=btc_threshold and
          (x.get("btc_1h_fatigue_evidence_group_count") or 0)>=2 and
          x.get("aligned_asset_fatigue_rate",0)>=breadth_threshold]
        open_breadth=[x for x in active if x not in gated_breadth]
        on_assets=[a for row in gated_breadth for a in row["assets"]]
        off_assets=[a for row in open_breadth for a in row["assets"]]
        healthy_on=[a for a in on_assets if not ((a.get("asset_score") or 0)>=60 and (a.get("asset_evidence_group_count") or 0)>=2)]
        healthy_off=[a for a in off_assets if not ((a.get("asset_score") or 0)>=60 and (a.get("asset_evidence_group_count") or 0)>=2)]
        breadth_gate_comparison.append({
          "btc_rule":"score>="+str(btc_threshold)+"_and_evidence_groups>=2",
          "aligned_coin_fatigue_breadth_minimum":breadth_threshold,
          "gated_market_hours":len(gated_breadth),"market_hours":len(active),
          "gate_rate":round(len(gated_breadth)/len(active),4) if active else None,
          "aligned_coin_hours_blocked":len(on_assets),
          "healthy_coin_hours_blocked":len(healthy_on),
          "median_all_gated_coins_next12_favorable_atr":round(statistics.median([a["next12_favorable_atr"] for a in on_assets]),3) if on_assets else None,
          "median_all_gated_coins_next12_adverse_atr":round(statistics.median([a["next12_adverse_atr"] for a in on_assets]),3) if on_assets else None,
          "median_healthy_gated_coins_next12_favorable_atr":round(statistics.median([a["next12_favorable_atr"] for a in healthy_on]),3) if healthy_on else None,
          "median_healthy_gated_coins_next12_adverse_atr":round(statistics.median([a["next12_adverse_atr"] for a in healthy_on]),3) if healthy_on else None,
          "median_healthy_open_coins_next12_favorable_atr":round(statistics.median([a["next12_favorable_atr"] for a in healthy_off]),3) if healthy_off else None,
          "median_healthy_open_coins_next12_adverse_atr":round(statistics.median([a["next12_adverse_atr"] for a in healthy_off]),3) if healthy_off else None,
          "healthy_gated_share_adverse_ge_1_atr":round(sum(a["next12_adverse_atr"]>=1 for a in healthy_on)/len(healthy_on),3) if healthy_on else None,
          "healthy_open_share_adverse_ge_1_atr":round(sum(a["next12_adverse_atr"]>=1 for a in healthy_off)/len(healthy_off),3) if healthy_off else None
        })
    summary={
      "study":"BTC 1H fatigue global gate vs per-coin aligned 1H fatigue",
      "generated_at_utc":datetime.now(timezone.utc).isoformat(),"universe":len(symbols),
      "fetch_failures":{"btc_1h":hf,"assets_1h":af,"assets_4h":af4},
      "symbols_with_data":sum(bool(v) for v in asset_rows.values()),
      "symbols_with_4h_data":sum(bool(v) for v in asset_rows4.values()),
      "btc_1h_bars":len(btc1),"evaluation_days":7,"asset_4h_lookback_days":60,
      "hourly_market_observations":len(active),"btc_1h_fatigue_gate_observations":len(gated),
      "btc_1h_gate_rate":round(len(gated)/len(active),4) if active else None,
      "median_aligned_coin_fatigue_rate_when_btc_1h_gate_on":med(gated,"aligned_asset_fatigue_rate"),
      "median_aligned_coin_fatigue_rate_when_btc_1h_gate_off":med(open_rows,"aligned_asset_fatigue_rate"),
      "median_next12_favorable_atr_when_gate_on":med(gated,"median_next12_favorable_atr"),
      "median_next12_favorable_atr_when_gate_off":med(open_rows,"median_next12_favorable_atr"),
      "median_next12_adverse_atr_when_gate_on":med(gated,"median_next12_adverse_atr"),
      "median_next12_adverse_atr_when_gate_off":med(open_rows,"median_next12_adverse_atr"),
      "candidate_coin_rule":"score >=60 and >=2 independent evidence groups; reversal is not a standalone block",
      "candidate_gate_comparison":candidate_gate_comparison,
      "btc_coin_breadth_gate_comparison":breadth_gate_comparison,
      "limitations":["The universe is dynamically sourced from Kraken eligible crypto perpetuals, matching Engine 1; other Engine 2 eligibility filters and top-20 selection are not reconstructed.","BTC direction and BTC fatigue are both evaluated on closed 1H candles using production classifiers.","Asset fatigue is evaluated directionally on each coin's closed 1H candles only when both its production 1H and latest fully closed 4H regimes agree with BTC 1H.","Forward 12h movement grades decisions only; it is not used by either classifier.","The BTC 1H global gate is hypothetical and has not been installed in Engine 2."]
    }
    out=Path("artifacts/btc-1h-fatigue-study"); out.mkdir(parents=True,exist_ok=True)
    (out/"summary.json").write_text(json.dumps(summary,indent=2),encoding="utf-8")
    with (out/"hourly_panel.csv").open("w",newline="",encoding="utf-8") as f:
        w=csv.DictWriter(f,fieldnames=[k for k in (active[0] if active else {"time_utc":"","btc_1h_direction":"","btc_1h_fatigue":False,"btc_1h_fatigue_score":None,"btc_1h_fatigue_evidence_groups":None,"btc_1h_fatigue_evidence_group_count":None,"btc_1h_fatigue_reversal_confirmed":False,"btc_global_gate":False,"aligned_assets":0,"aligned_asset_fatigue_count":0,"aligned_asset_fatigue_rate":None,"median_next12_favorable_atr":None,"median_next12_adverse_atr":None}) if k!="assets"]); w.writeheader(); w.writerows([{k:v for k,v in x.items() if k!="assets"} for x in active])
    with (out/"coin_panel.csv").open("w",newline="",encoding="utf-8") as f:
        rows=[{"time_utc":x["time_utc"],"btc_1h_direction":x["btc_1h_direction"],"btc_1h_fatigue":x["btc_1h_fatigue"],**a} for x in active for a in x["assets"]]
        w=csv.DictWriter(f,fieldnames=list(rows[0]) if rows else ["time_utc","btc_1h_direction","btc_1h_fatigue","symbol","asset_fatigue","asset_score","asset_evidence_group_count","asset_reversal_confirmed","next12_favorable_atr","next12_adverse_atr"]); w.writeheader(); w.writerows(rows)
    print(json.dumps(summary,indent=2))
if __name__=="__main__": main()
