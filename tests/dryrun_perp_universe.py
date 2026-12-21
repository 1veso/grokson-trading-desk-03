import sys, time
sys.path.insert(0,'/workspace/desk')
from db import load_settings
from feeds import hl_meta_and_ctxs, hl_perp_universe, hl_htf_trend, hl_l2_book, hl_candles
from agents.scout import ScoutAgent
st=load_settings(); s=st['scout']
class _NoDB:
    def connect(self): raise RuntimeError
sc=ScoutAgent(_NoDB(),st); sc._persist_signal=lambda r: None
t0=time.time(); m=hl_meta_and_ctxs()['by_coin']
u=hl_perp_universe(m,s['perp_universe_size'],s['perp_min_24h_vol_usd'],s['spot_perp_vol_24h_min'])
print('universe',len(u),u)
errs=0; trends={}; crowded=[]; gates={}
for c in u:
    try:
        b=hl_l2_book(c); bars=hl_candles(c,'5m',2); h=hl_htf_trend(c)
        if not h: errs+=1; continue
        trends[h['trend']]=trends.get(h['trend'],0)+1
        f=m[c]['funding']
        if abs(f)>0.00015: crowded.append((c,round(f*1e4,3)))
        r=sc.evaluate_bars(c,bars,lane='perp',spread_bp=b['spread_bp'],vol_24h_usd=m[c]['day_ntl_vlm'],quote_age_s=time.time()-b['fetched_at'],funding_rate_hourly=f,htf=h)
        k=str(r['first_fail'] or 'PASS').split(':')[0]; gates[k]=gates.get(k,0)+1
        print(f"{c:6s} vol=${m[c]['day_ntl_vlm']/1e6:,.0f}M fund={f*1e4:+.3f}bp/h 1h={h['trend']:5s} atr_stop={r.get('stop_dist_pct',0)*100:.2f}% -> {r['first_fail'] or 'PASS '+r['side']}")
    except Exception as e:
        errs+=1; print('ERR',c,e)
dt=time.time()-t0
t1=time.time()
for c in u: hl_htf_trend(c)
print(f"errors={errs} cycle={dt:.1f}s cached_htf_pass={time.time()-t1:.2f}s trends={trends} crowded={crowded} gates={gates}")
