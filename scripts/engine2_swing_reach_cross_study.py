"""Causal lifecycle audit of the latest confirmed 1H swing per coin.
Separate diagnostic only; does not change production Engine 2.
"""
import csv,json,os
from collections import Counter
from datetime import datetime,timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nexus.market_data import KrakenPublicClient
from nexus.engine2 import _e2_atr

BTC="PF_XBTUSD"
SYMBOLS="""PF_ETHUSD PF_SOLUSD PF_HYPEUSD PF_ZECUSD PF_XRPUSD PF_NEARUSD PF_ADAUSD PF_TAOUSD PF_LTCUSD PF_XMRUSD PF_ENAUSD PF_RIVERUSD PF_STRKUSD PF_DOTUSD PF_SUIUSD PF_PEPEUSD PF_LINKUSD PF_AAVEUSD PF_NOTUSD PF_XAUTUSD PF_PUMPUSD PF_ALGOUSD PF_TRUMPUSD PF_ICPUSD PF_QNTUSD PF_INJUSD PF_FARTCOINUSD PF_ARBUSD PF_UNIUSD PF_AVAXUSD PF_XLMUSD PF_FILUSD PF_FETUSD PF_WLDUSD PF_WIFUSD PF_PENGUUSD PF_TRXUSD PF_APTUSD PF_DASHUSD PF_ONDOUSD PF_BCHUSD PF_ZROUSD PF_CRVUSD PF_SEIUSD PF_NIGHTUSD PF_ETCUSD PF_LDOUSD PF_OPUSD PF_RAYUSD PF_PONSUSD""".split()
H=3600000
OUT=Path("artifacts/engine2-swing-reach-cross"); OUT.mkdir(parents=True,exist_ok=True)

def norm(raw):
    now=int(datetime.now(timezone.utc).timestamp()*1000); d={}
    for x in raw:
        try:
            t=int(float(x["time"])); t=t if t>10_000_000_000 else t*1000
            r={"time":t,**{k:float(x[k]) for k in ("open","high","low","close")},"volume":float(x.get("volume") or 0)}
            if t+H<=now and r["low"]<=min(r["open"],r["close"]) and r["high"]>=max(r["open"],r["close"]): d[t]=r
        except Exception: pass
    return [d[k] for k in sorted(d)]

def audit(symbol,rows,direction):
    if len(rows)<80:return {"symbol":symbol,"status":"insufficient_history"}
    w=rows[-168:]; off=len(rows)-len(w); side="low" if direction=="bullish" else "high"
    piv={}
    for rad in (2,3):
        for i in range(rad,len(w)-rad):
            b=w[i]
            if side=="low":
                ok=b["low"]<=min(x["low"] for x in w[i-rad:i+rad+1]) and b["low"]<min(x["low"] for x in w[i-rad:i]); level=b["low"]
            else:
                ok=b["high"]>=max(x["high"] for x in w[i-rad:i+rad+1]) and b["high"]>max(x["high"] for x in w[i-rad:i]); level=b["high"]
            if ok and (i not in piv or rad>piv[i]["radius"]):piv[i]={"i":i,"radius":rad,"level":level}
    candidates=[]
    for p in piv.values():
        ci=p["i"]+p["radius"]; age=len(w)-1-p["i"]
        if age>120 or ci>=len(w):continue
        atr=_e2_atr(rows[:off+ci+1],14)
        if not atr or atr<=0:continue
        price=w[-1]["close"]; inward=max(.45*atr,min(.85*atr,.0075*price)); outward=.12*atr
        lo,hi=(p["level"]-outward,p["level"]+inward) if side=="low" else (p["level"]-inward,p["level"]+outward)
        post=w[ci+1:min(len(w),ci+9)]
        if len(post)<3:continue
        reaction=(max(x["high"] for x in post)-p["level"])/atr if side=="low" else (p["level"]-min(x["low"] for x in post))/atr
        candidates.append((p,ci,atr,lo,hi,reaction))
    if not candidates:return {"symbol":symbol,"status":"no_confirmed_1h_swing"}
    p,ci,atr,lo,hi,react=max(candidates,key=lambda x:x[0]["i"])
    touch=cross=react_i=None
    for j in range(ci+1,len(w)):
        c=w[j]; hit=c["high"]>=lo and c["low"]<=hi
        broken=c["close"]<lo-.20*atr if side=="low" else c["close"]>hi+.20*atr
        if touch is None and hit:touch=j
        if cross is None and broken:cross=j
        if touch is not None and react_i is None and j<=touch+3:
            if (c["close"]>hi if side=="low" else c["close"]<lo):react_i=j
        if cross is not None and (touch is None or cross<=touch+3):break
    status="crossed_invalidated" if cross is not None else "not_reached" if touch is None else "touched_reacted" if react_i is not None else "touched_no_reaction"
    def t(j):return w[j]["time"] if j is not None else None
    return {"symbol":symbol,"status":status,"direction":direction,"pivot_type":side,
      "pivot_price":p["level"],"zone_low":lo,"zone_high":hi,"pivot_time":w[p["i"]]["time"],
      "confirmation_time":w[ci]["time"],"confirmation_delay_bars":p["radius"],
      "first_touch_time":t(touch),"cross_time":t(cross),"reaction_time":t(react_i),
      "pivot_age_bars":len(w)-1-p["i"],"reaction_atr_first_8h":round(react,4),
      "current_price":w[-1]["close"],"current_position":"inside" if lo<=w[-1]["close"]<=hi else "above" if w[-1]["close"]>hi else "below"}

def main():
    client=KrakenPublicClient(timeout=45,workers=8)
    raw,fail=client.get_many_1h([BTC]+SYMBOLS,int(os.getenv("REACH_CROSS_LOOKBACK_HOURS","720")))
    data={s:norm(raw.get(s,[])) for s in [BTC]+SYMBOLS}; btc=data[BTC]
    if len(btc)<100:raise RuntimeError("BTC history too short")
    maps={s:{x["time"]:i for i,x in enumerate(v)} for s,v in data.items()}
    snapshot=next(((b["time"],sum(b["time"] in maps.get(s,{}) for s in SYMBOLS)) for b in reversed(btc)
                   if sum(b["time"] in maps.get(s,{}) for s in SYMBOLS)>=40),None)
    if snapshot is None:raise RuntimeError("No BTC hour with >=40 coins")
    ts,coverage=snapshot; bi=maps[BTC][ts]
    direction="bullish" if btc[bi]["close"]>btc[max(0,bi-24)]["close"] else "bearish"
    rows=[]
    for sym in SYMBOLS:
        idx=maps.get(sym,{}).get(ts)
        rows.append(audit(sym,data[sym][:idx+1],direction) if idx is not None else {"symbol":sym,"status":"missing_at_snapshot"})
    counts=dict(Counter(x["status"] for x in rows))
    def iso(ms):return datetime.fromtimestamp(ms/1000,timezone.utc).isoformat() if ms else None
    for x in rows:
        for k in ("pivot_time","confirmation_time","first_touch_time","cross_time","reaction_time"):
            if x.get(k):x[k+"_utc"]=iso(x[k])
    result={"study":"NEXUS Engine2 1H swing reach/cross lifecycle","generated_at_utc":datetime.now(timezone.utc).isoformat(),
      "lookback_hours":720,"symbols_requested":len(SYMBOLS),"symbols_fetched":sum(bool(data.get(s)) for s in SYMBOLS),
      "snapshot_utc":iso(ts),"snapshot_tehran":datetime.fromtimestamp(ts/1000,timezone.utc).astimezone(ZoneInfo("Asia/Tehran")).isoformat(),
      "coverage":coverage,"btc_direction_proxy_24h":direction,"counts":counts,
      "definitions":{"not_reached":"No post-confirmation candle range intersected the zone.",
      "touched_reacted":"Zone touched, then close exited in permitted direction within 3 bars.",
      "touched_no_reaction":"Zone touched without qualifying close-away reaction in 3 bars.",
      "crossed_invalidated":"1H close beyond far box edge plus 0.20 ATR.",
      "confirmation":"2/3 right-side candles must close; monitoring starts on following candle."},
      "limitations":["One latest confirmed pivot per coin at final shared snapshot; not every pivot event.",
      "Pivot lifecycle diagnostic only; full production zone score/reversal/ranking gates are not applied.",
      "BTC direction is a causal 24h return proxy, not Engine 1 regime classifier.",
      "OHLC overlap cannot reveal intrabar path."],"fetch_failures":fail,"coins":rows}
    (OUT/"summary.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
    with (OUT/"coins.csv").open("w",newline="",encoding="utf-8") as f:
        keys=sorted({k for x in rows for k in x}); w=csv.DictWriter(f,fieldnames=keys);w.writeheader();w.writerows(rows)
    print(json.dumps(result,indent=2),flush=True)
if __name__=="__main__":main()
