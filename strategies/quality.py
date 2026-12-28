"""Deterministic paper-entry quality gates."""
import pandas as pd

def _adx(df, period=14):
    if df is None or len(df)<period*3:return 0.0
    h,l,c=(df[k].astype(float) for k in ("high","low","close"))
    tr=pd.concat([h-l,(h-c.shift()).abs(),(l-c.shift()).abs()],axis=1).max(axis=1)
    atr=tr.ewm(alpha=1/period,adjust=False,min_periods=period).mean()
    up,down=h.diff(),-l.diff()
    plus=up.where((up>down)&(up>0),0.0); minus=down.where((down>up)&(down>0),0.0)
    pdi=100*plus.ewm(alpha=1/period,adjust=False).mean()/atr.replace(0,float("nan"))
    mdi=100*minus.ewm(alpha=1/period,adjust=False).mean()/atr.replace(0,float("nan"))
    dx=100*(pdi-mdi).abs()/(pdi+mdi).replace(0,float("nan"))
    v=dx.ewm(alpha=1/period,adjust=False).mean().iloc[-1]
    return float(v) if pd.notna(v) else 0.0

def rsi14(df):
    if df is None or len(df)<16:return 50.0
    d=df.close.astype(float).diff()
    g=d.clip(lower=0).ewm(alpha=1/14,adjust=False).mean()
    loss=(-d.clip(upper=0)).ewm(alpha=1/14,adjust=False).mean()
    v=100-100/(1+g/loss.clip(lower=1e-9))
    return float(v.iloc[-1]) if pd.notna(v.iloc[-1]) else 50.0

def long_entry_quality(stock,index,entry,reference,atr,*,pullback=False):
    if stock is None or index is None or len(stock)<22 or len(index)<51:return False,"missing_stock_or_nifty50_history",{}
    sc,ic=stock.close.astype(float),index.close.astype(float)
    rs=(float(sc.iloc[-1]/sc.iloc[-21]-1)-float(ic.iloc[-1]/ic.iloc[-21]-1))*100
    e20=ic.ewm(span=20,adjust=False).mean().iloc[-1]; e50=ic.ewm(span=50,adjust=False).mean().iloc[-1]
    adx=_adx(index); rsi=rsi14(stock)
    ext=(float(entry)-float(reference))/float(atr) if atr and atr>0 else float("inf")
    detail={"rsi14":round(rsi,2),"extension_atr":round(ext,3),"rs_vs_index":round(rs,4),"index_adx":round(adx,2)}
    if rsi>75 and not pullback:return False,"rsi_over_75_without_pullback",detail
    if ext>0.35:return False,"entry_extended_more_than_0.35_atr",detail
    if not(float(ic.iloc[-1])>e20>e50 and adx>=20):return False,"nifty50_trend_alignment_failed",detail
    if rs<0:return False,"relative_strength_vs_nifty50_negative",detail
    return True,"quality_checks_passed",detail


def gross_target_covers_friction(gross_target, estimated_friction):
    return float(gross_target) >= 3.0 * max(0.0, float(estimated_friction))
