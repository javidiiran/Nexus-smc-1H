"""Research-only 1h five-indicator scoring and causal trade replay for NEXUS Engine 2.
No production engine imports or mutations. All signals use closed bars; fills use next bar open.
"""
from __future__ import annotations
import csv, json, os, sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nexus.market_data import KrakenPublicClient

BTC = "PF_XBTUSD"
SYMBOLS = """PF_ETHUSD PF_SOLUSD PF_HYPEUSD PF_ZECUSD PF_XRPUSD PF_NEARUSD PF_ADAUSD PF_TAOUSD PF_LTCUSD PF_XMRUSD PF_ENAUSD PF_RIVERUSD PF_STRKUSD PF_DOTUSD PF_SUIUSD PF_PEPEUSD PF_LINKUSD PF_AAVEUSD PF_NOTUSD PF_XAUTUSD PF_PUMPUSD PF_ALGOUSD PF_TRUMPUSD PF_ICPUSD PF_QNTUSD PF_INJUSD PF_FARTCOINUSD PF_ARBUSD PF_UNIUSD PF_AVAXUSD PF_XLMUSD PF_FILUSD PF_FETUSD PF_WLDUSD PF_WIFUSD PF_PENGUUSD PF_TRXUSD PF_APTUSD PF_DASHUSD PF_ONDOUSD PF_BCHUSD PF_ZROUSD PF_CRVUSD PF_SEIUSD PF_NIGHTUSD PF_ETCUSD PF_LDOUSD PF_OPUSD PF_RAYUSD PF_PONSUSD""".split()
H1=3_600_000
LOOKBACK=int(os.getenv("STUDY_LOOKBACK_HOURS","720"))
OUT=Path(os.getenv("STUDY_OUTPUT_DIR","artifacts/engine2-five-score"))
OUT.mkdir(parents=True,exist_ok=True)
FEE_SIDE=float(os.getenv("FEE_SIDE_BPS","5"))/10000
SLIP_SIDE=float(os.getenv("SLIPPAGE_SIDE_BPS","5"))/10000
FUNDING_8H=float(os.getenv("FUNDING_8H_BPS","1"))/10000
THRESHOLDS=(50,60,70)

def norm(raw):
    now=int(datetime.now(timezone.utc).timestamp()*1000); d={}
    for x in raw:
        try:
            t=int(float(x["time"])); t=t if t>10_000_000_000 else t*1000
            r={"time":t,**{k:float(x[k]) for k in ("open","high","low","close")}, "volume":float(x.get("volume") or 0)}
            if t+H1<=now and r["low"]<=min(r["open"],r["close"]) and r["high"]>=max(r["open"],r["close"]): d[t]=r
        except Exception: pass
    return [d[k] for k in sorted(d)]

def ema(v,p):
    if len(v)<p:return None
    z=sum(v[:p])/p; a=2/(p+1)
    for x in v[p:]:z=a*x+(1-a)*z
    return z

def indicators(bars,i):
    h=bars[:i+1]; c=[x["close"] for x in h]; n=len(h)
    if n<30:return None
    tr=[]
    for j in range(1,n):
        p=h[j-1]["close"]; tr.append(max(h[j]["high"]-h[j]["low"],abs(h[j]["high"]-p),abs(h[j]["low"]-p)))
    atr=sum(tr[-14:])/14
    if atr<=0:return None
    mean=sum(c[-20:])/20
    sd=(sum((x-mean)**2 for x in c[-20:])/20)**.5
    upper,lower=mean+2*sd,mean-2*sd
    bb=max(0,min(1,(upper-c[-1])/max(upper-lower,1e-12))) # high near 1 = lower band
    hh=max(x["high"] for x in h[-14:]); ll=min(x["low"] for x in h[-14:])
    wr=-100*(hh-c[-1])/max(hh-ll,1e-12)
    # ATR regime: favor active but not extreme volatility, normalized by price.
    atrp=atr/c[-1]
    atr_score=max(0,min(1,1-abs(atrp-0.018)/0.018))
    # Chaikin money flow, 20 bars.
    mfv=[]; vols=[]
    for x in h[-20:]:
        span=max(x["high"]-x["low"],1e-12)
        mfv.append(((2*x["close"]-x["high"]-x["low"])/span)*x["volume"]); vols.append(x["volume"])
    cmf=sum(mfv)/max(sum(vols),1e-12)
    e12,e26=ema(c,12),ema(c,26)
    macd=e12-e26
    # causal MACD signal/histogram from rolling prefixes
    hist=[]
    start=max(25,n-40)
    for j in range(start,n+1):
        cc=c[:j]; m=ema(cc,12)-ema(cc,26)
        # use current MACD vs EMA of past MACD values
        ms=[]
        for k in range(max(26,j-35),j+1):
            ms.append(ema(c[:k],12)-ema(c[:k],26))
        sig=ema(ms,9) if len(ms)>=9 else sum(ms)/len(ms)
        hist.append(m-sig)
    mh=hist[-1] if hist else 0
    return atr,bb,wr,atr_score,cmf,mh

def scores(v):
    atr,bb,wr,atrq,cmf,mh=v
    out={}
    for d in ("BUY","SELL"):
        # BB and W%R measure location; CMF and MACD histogram measure independent flow/momentum evidence.
        loc_bb=bb if d=="BUY" else 1-bb
        loc_wr=max(0,min(1,(-wr-80)/20)) if d=="BUY" else max(0,min(1,(wr+20)/20))
        flow=max(0,min(1,(cmf+0.12)/0.24)) if d=="BUY" else max(0,min(1,(0.12-cmf)/0.24))
        mom=max(0,min(1,0.5+mh/(2*atr))) if d=="BUY" else max(0,min(1,0.5-mh/(2*atr)))
        score=100*(.20*loc_bb+.15*loc_wr+.15*atrq+.25*flow+.25*mom)
        out[d]=score
    return out

def run_symbol(sym,bars,btc_dir):
    trades=[]
    if len(bars)<100:return trades
    for threshold in THRESHOLDS:
        for direction in ("BUY","SELL"):
            pos=None; last_exit=-1
            for i in range(80,len(bars)-2):
                v=indicators(bars,i)
                if v is None:continue
                atr,bb,wr,atrq,cmf,mh=v; sc=scores(v)[direction]
                # BTC daily permission proxy: 24h return sign; neutral bars are skipped.
                if btc_dir is not None and btc_dir[i] not in (direction,None): continue
                if pos is None:
                    if i<=last_exit or sc<threshold:continue
                    entry=bars[i+1]["open"]
                    prior=bars[max(0,i-24):i+1]
                    if direction=="BUY":
                        stop=min(x["low"] for x in prior)-.20*atr
                        target=max(x["high"] for x in bars[max(0,i-48):i+1])
                        risk=entry-stop
                        if risk<=0 or target<=entry or (target-entry)/risk<1.2:continue
                    else:
                        stop=max(x["high"] for x in prior)+.20*atr
                        target=min(x["low"] for x in bars[max(0,i-48):i+1])
                        risk=stop-entry
                        if risk<=0 or target>=entry or (entry-target)/risk<1.2:continue
                    pos={"entry_i":i+1,"entry":entry,"stop":stop,"target":target,"direction":direction,"score":sc,"atr":atr}
                else:
                    # stop/target evaluated intrabar; conservative if both touched -> stop first.
                    b=bars[i]
                    exit_px=None; reason=None
                    if direction=="BUY":
                        if b["low"]<=pos["stop"]:exit_px=pos["stop"];reason="stop"
                        elif b["high"]>=pos["target"]:exit_px=pos["target"];reason="structure_target"
                    else:
                        if b["high"]>=pos["stop"]:exit_px=pos["stop"];reason="stop"
                        elif b["low"]<=pos["target"]:exit_px=pos["target"];reason="structure_target"
                    if exit_px is None and i-pos["entry_i"]>=48:
                        exit_px=b["close"];reason="time_exit"
                    if exit_px is not None:
                        sign=1 if direction=="BUY" else -1
                        gross=(exit_px/pos["entry"]-1)*sign
                        hours=i-pos["entry_i"]+1
                        costs=2*(FEE_SIDE+SLIP_SIDE)+max(0,hours/8)*FUNDING_8H
                        trades.append({"symbol":sym,"threshold":threshold,"direction":direction,"entry_time":bars[pos["entry_i"]]["time"],"exit_time":b["time"],"entry":pos["entry"],"exit":exit_px,"score":round(pos["score"],2),"gross_pct":gross*100,"net_pct":(gross-costs)*100,"reason":reason,"holding_hours":hours})
                        last_exit=i;pos=None
            if pos is not None:
                b=bars[-1]; sign=1 if direction=="BUY" else -1
                gross=(b["close"]/pos["entry"]-1)*sign; hours=len(bars)-1-pos["entry_i"]
                costs=2*(FEE_SIDE+SLIP_SIDE)+max(0,hours/8)*FUNDING_8H
                trades.append({"symbol":sym,"threshold":threshold,"direction":direction,"entry_time":bars[pos["entry_i"]]["time"],"exit_time":b["time"],"entry":pos["entry"],"exit":b["close"],"score":round(pos["score"],2),"gross_pct":gross*100,"net_pct":(gross-costs)*100,"reason":"end_of_sample","holding_hours":hours})
    return trades

def main():
    client=KrakenPublicClient(timeout=30,workers=8)
    raw,fail=client.get_many_1h([BTC]+SYMBOLS,LOOKBACK)
    data={s:norm(raw.get(s,[])) for s in [BTC]+SYMBOLS}
    btc=data.get(BTC,[])
    btcdir={}
    for i,b in enumerate(btc):
        # Use 24h BTC direction as a broad permission proxy, never future data.
        past=[x for x in btc[:i+1] if x["time"]<=b["time"]]
        btcdir[b["time"]]=("BUY" if len(past)>=25 and past[-1]["close"]>past[-25]["close"] else "SELL" if len(past)>=25 and past[-1]["close"]<past[-25]["close"] else None)
    alltr=[]
    for s in SYMBOLS:
        bars=data.get(s,[])
        if not bars:continue
        aligned=[]
        for b in bars:
            candidates=[(abs(t-b["time"]),d) for t,d in btcdir.items() if abs(t-b["time"])<=H1]
            aligned.append(min(candidates)[1] if candidates else None)
        alltr.extend(run_symbol(s,bars,aligned))
    # Chronological 70/30 split by each trade's entry timestamp.
    summary={}
    for th in THRESHOLDS:
        rows=[x for x in alltr if x["threshold"]==th]
        if rows:
            cutoff=sorted(x["entry_time"] for x in rows)[int(.7*(len(rows)-1))]
        else:cutoff=0
        for label,subset in (("train",[x for x in rows if x["entry_time"]<=cutoff]),("oos",[x for x in rows if x["entry_time"]>cutoff])):
            vals=[x["net_pct"] for x in subset]; wins=[x for x in vals if x>0]
            gross_profit=sum(x for x in vals if x>0); gross_loss=abs(sum(x for x in vals if x<0))
            equity=peak=1.0; mdd=0
            for x in sorted(subset,key=lambda z:z["exit_time"]):
                equity*=1+x/100; peak=max(peak,equity);mdd=min(mdd,equity/peak-1)
            summary[f"{th}_{label}"]={"trades":len(vals),"win_rate_pct":round(100*len(wins)/len(vals),2) if vals else None,"mean_net_pct":round(sum(vals)/len(vals),4) if vals else None,"median_net_pct":round(sorted(vals)[len(vals)//2],4) if vals else None,"profit_factor":round(gross_profit/gross_loss,3) if gross_loss else None,"compound_return_pct":round((equity-1)*100,3),"max_drawdown_pct":round(mdd*100,3)}
    with (OUT/"trades.csv").open("w",newline="",encoding="utf-8") as f:
        w=csv.DictWriter(f,fieldnames=list(alltr[0]) if alltr else ["symbol","threshold"]);w.writeheader();w.writerows(alltr)
    result={"study":"five-indicator 1h score causal replay","generated_at_utc":datetime.now(timezone.utc).isoformat(),"source":"Kraken Futures public closed 1h candles","lookback_hours":LOOKBACK,"symbols_requested":len(SYMBOLS)+1,"symbols_fetched":len(data)-len(fail),"fetch_failures":fail,"score_weights":{"Bollinger":20,"WilliamsR":15,"ATR_regime":15,"CMF":25,"MACD_histogram":25},"thresholds":list(THRESHOLDS),"cost_assumptions":{"fee_each_side_bps":FEE_SIDE*10000,"slippage_each_side_bps":SLIP_SIDE*10000,"funding_adverse_bps_per_8h":FUNDING_8H*10000},"exit":"prior 24h swing stop with 0.2 ATR buffer; prior 48h structural target if reward/risk >=1.2; otherwise no trade; max 48h time exit; stop prioritized if both touched","btc_permission":"causal 24h BTC close-to-close sign proxy; not Engine 1 daily regime","results":summary,"limitations":["ATR is a volatility-regime quality term, not a directional vote.","Williams %R and Bollinger are correlated; ablation is still required.","Funding is a conservative fixed adverse assumption, not historical realized funding.","Single 30-day sample; per-threshold chronological split is a preliminary OOS test, not robust multi-fold walk-forward.","No portfolio concurrency cap across symbols; results are per-symbol sequential, so portfolio compound returns are not directly deployable.","The structural target is a prior rolling swing extreme and may be stale; inspect trade-level outcomes before any production change."]}
    (OUT/"summary.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
    print(json.dumps(result,indent=2),flush=True)
if __name__=="__main__":main()
