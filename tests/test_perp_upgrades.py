import sys, tempfile, os, time
sys.path.insert(0,'/workspace/desk')
from db import DeskDB, load_settings
from governor import RiskGovernor
from agents.monitor import MonitorAgent
from agents.scout import ScoutAgent
from agents.planner import PlannerAgent
from agents.cost import CostGateAgent
from agents.executor import ExecutorAgent, PaperVenueLedger
st=load_settings(); assert st['mode']=='PAPER' and st['perp_leverage']==20
st['scout']['perp_allow_shorts']=True  # this script tests both sides explicitly
for _k in ('perp_htf_trend_filter','reject_late_breakouts','use_perp_min_breakout_bp','use_perp_min_body_ratio','use_perp_min_close_strength','use_perp_max_adverse_funding'): st['optional_entry_filters'][_k]=True  # optional perp filters: enable explicitly to test them
st['optional_entry_filters']['use_btc_htf_trend_gate']=False
st['optional_entry_filters']['use_short_pullback_ema']=False
st['perp_exit'].update(breakeven_r=1.0, breakeven_offset_r=0.0, use_fee_covered_breakeven=False, use_extended_5m_time_stop=False, trail_activation_r=2.0, early_trail_r=1.0, partial_fraction=0.5, runner_trail_r=1.0, tight_trail_r=999.0, disable_time_exit_when_trailing=False, profit_aware_time_exit=False)  # legacy exit model; stepped trail covered in test_perp_stepped_trail.py
tmp=tempfile.mkdtemp(); db=DeskDB(os.path.join(tmp,'t.db')); db.init_schema()
assert 'desk.db' not in db.__dict__.get('path', '') or tmp in str(getattr(db,'path',tmp))
gov=RiskGovernor(db,st); mon=MonitorAgent(db,gov,st); sc=ScoutAgent(db,st)
ok=lambda c,m: print(("PASS " if c else "FAIL ")+m) or (c or sys.exit(1))
NOW=int(time.time()*1000)
def bars(last_c, last_v=500.0, base=100.0):
    out=[]
    for i in range(25):
        t=NOW-(26-i)*300000
        out.append({"t":t,"T":t+299999,"o":base,"h":base*1.002,"l":base*0.998,"c":base,"v":100.0})
    t=NOW-310000
    out[-1]={"t":t,"T":NOW-10001,"o":base,"h":max(base,last_c)*1.001,"l":min(base,last_c)*0.999,"c":last_c,"v":last_v}
    return out
UP={"close":105.0,"ema20":102.0,"ema50":100.0}; DN={"close":95.0,"ema20":98.0,"ema50":100.0}
kw=dict(lane="perp",spread_bp=1.0,vol_24h_usd=5e8,quote_age_s=0.5)
r=sc.evaluate_bars("TST",bars(100.5),htf=UP,funding_rate_hourly=0.00001,**kw); ok(r['passed'] and r['side']=='LONG',f"LONG breakout + 1h uptrend passes ({r['first_fail']})")
r=sc.evaluate_bars("TST",bars(100.5),htf=DN,funding_rate_hourly=0.00001,**kw); ok(not r['passed'] and r['first_fail'].startswith('htf_counter_trend'),'counter-trend LONG rejected: '+r['first_fail'])
r=sc.evaluate_bars("TST",bars(100.5),htf=UP,funding_rate_hourly=0.0002,**kw); ok(not r['passed'] and r['first_fail'].startswith('crowded_funding'),'crowded +funding LONG rejected: '+r['first_fail'])
r=sc.evaluate_bars("TST",bars(99.5),htf=DN,funding_rate_hourly=-0.00001,**kw); ok(r['passed'] and r['side']=='SHORT',f"SHORT breakdown + 1h downtrend passes ({r['first_fail']})")
r=sc.evaluate_bars("TST",bars(99.5),htf=UP,funding_rate_hourly=-0.00001,**kw); ok(not r['passed'] and r['first_fail'].startswith('htf_counter_trend'),'counter-trend SHORT rejected: '+r['first_fail'])
r=sc.evaluate_bars("TST",bars(99.5),htf=DN,funding_rate_hourly=-0.0002,**kw); ok(not r['passed'] and r['first_fail'].startswith('crowded_funding'),'crowded -funding SHORT rejected: '+r['first_fail'])
r=sc.evaluate_bars("TST",bars(99.5),htf=None,funding_rate_hourly=0.0,**kw); ok(r['first_fail']=='htf_trend_unavailable','missing 1h data -> htf_trend_unavailable fail-safe skip')
r=sc.evaluate_bars("TST",bars(100.1),htf=UP,funding_rate_hourly=0.0,**kw); ok(not r['passed'] and r['first_fail'].startswith('no_breakout'),'inside range -> no_breakout')
# ATR clamp
ok(sc.atr_stop_pct(0.1,100)==0.010 and sc.atr_stop_pct(1.0,100)==0.015 and sc.atr_stop_pct(5,100)==0.030,'ATR stop clamps to [1.0%,3.0%] (low/mid/high vol)')
pl=PlannerAgent(db,gov,st)
for side,stop in (("LONG",98.8),("SHORT",101.2)):
    t=pl.build_ticket("TST","perp",100,100,stop,NOW,10,side=side)
    exp=100+(2.4 if side=="LONG" else -2.4)
    ok(abs(t['target_price']-exp)<1e-6 and t['side']==side and t['qty']>0,f"{side} 1.2% stop -> exact 2R target {t['target_price']}")
# same-side cap
def openpos(pid,side,entry,stop,target,qty=10,lane='perp'):
    with db.connect() as c:
        c.execute("""INSERT INTO positions (id,ticket_id,opened_at,lane,venue,symbol,group_name,side,entry_price,stop_price,target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,max_bars,rule_hash,status,fees_usd,slippage_usd)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,12,'t','OPEN',0.3,0.1)""",(pid,pid,time.time(),lane,'hyperliquid',pid,'g',side,entry,stop,target,abs(entry-stop),qty,entry*qty,abs(entry-stop)*qty,0.001))
    mon.rebuild_state()
st2=dict(st); st2['open_positions_max']=10; st2['max_same_side_perps']=2; gov2=RiskGovernor(db,st2)
openpos('L1','LONG',100,99,102); openpos('L2','LONG',100,99,102)
ok((gov2.can_open_symbol('L3','perp','LONG') or '').startswith('max_same_side_perps'),'3rd simultaneous LONG blocked: '+str(gov2.can_open_symbol('L3','perp','LONG')))
ok(gov2.can_open_symbol('S1','perp','SHORT') is None,'SHORT still allowed with 2 LONGs open')
with db.connect() as c: c.execute("UPDATE positions SET status='CLOSED', closed_at=0 WHERE id IN ('L1','L2')")
mon.rebuild_state()
# BE ratchet + BREAKEVEN_STOP
bar=lambda h,l,c: {"h":h,"l":l,"c":c,"t":NOW,"T":NOW}
openpos('BL','LONG',100,99,102)
mon.check_bar('BL',bar(101.05,100.2,101)); ok(abs(mon.active_positions['BL']['stop_price']-100)<1e-9,'LONG +1R -> stop ratcheted to BE 100')
with db.connect() as c: ok(abs(c.execute("select stop_price from positions where id='BL'").fetchone()[0]-100)<1e-9,'LONG BE stop persisted to SQLite')
mon.rebuild_state(); ok(abs(mon.active_positions['BL']['stop_price']-100)<1e-9,'BE stop survives restart rebuild')
e=mon.check_bar('BL',bar(100.5,99.9,99.95)); ok(e and e[-1]['exit_reason']=='BREAKEVEN_STOP' and e[-1]['side']=='LONG','LONG reverses before 2R -> BREAKEVEN_STOP')
openpos('BS','SHORT',100,101,98)
mon.check_bar('BS',bar(99.8,98.95,99)); ok(abs(mon.active_positions['BS']['stop_price']-100)<1e-9,'SHORT +1R -> stop ratcheted to BE 100')
e=mon.check_bar('BS',bar(100.1,99.5,100.05)); ok(e and e[-1]['exit_reason']=='BREAKEVEN_STOP' and e[-1]['side']=='SHORT','SHORT reverses before 2R -> BREAKEVEN_STOP')
openpos('HL','LONG',100,99,102)
e=mon.check_bar('HL',bar(100.5,98.9,99)); ok(e and e[-1]['exit_reason']=='STOP','LONG never reaching +1R -> hard STOP at -1R')
# 2R partial + 1R trail
openpos('PL','LONG',100,99,102,qty=10)
mon.check_bar('PL',bar(101.2,100.1,101)); e=mon.check_bar('PL',bar(102.5,101.5,102.4))
p=mon.active_positions['PL']; ok(e and e[0]['exit_reason']=='PARTIAL_2R' and abs(p['qty']-5)<1e-9 and abs(p['stop_price']-101.5)<1e-9,f"LONG +2R -> PARTIAL_2R 50%, runner trail stop {p['stop_price']}")
e=mon.check_bar('PL',bar(102,101.4,101.5)); ok(e and e[-1]['exit_reason']=='TRAILING_STOP','LONG runner exits TRAILING_STOP')
openpos('PS','SHORT',100,101,98,qty=10)
mon.check_bar('PS',bar(99.9,98.9,99)); e=mon.check_bar('PS',bar(98.5,97.0,97.2))
p=mon.active_positions['PS']; ok(e and e[0]['exit_reason']=='PARTIAL_2R' and e[0]['side']=='SHORT' and abs(p['qty']-5)<1e-9 and abs(p['stop_price']-98)<1e-9,f"SHORT +2R -> PARTIAL_2R 50%, runner trail stop {p['stop_price']}")
e=mon.check_bar('PS',bar(98.2,97.5,98.1)); ok(e and e[-1]['exit_reason']=='TRAILING_STOP' and e[-1]['net_pnl_usd']>0,'SHORT runner exits TRAILING_STOP in profit')
# SHORT end-to-end paper: cost gate -> planner -> executor
cg=CostGateAgent(db,st)
book={"fetched_at":time.time(),"mid":100.0,"best_ask":100.01,"best_bid":99.99,"spread_bp":2.0,
      "asks":[(100.01+i*0.01,50) for i in range(20)],"bids":[(99.99-i*0.01,50) for i in range(20)]}
g=cg.find_largest_passing_perp_size("ZZZ",book,500,reward_bp=240,funding_rate_hourly=-0.00001,side="SHORT")
ok(g['passed'] and g['worst_entry_price']<g['entry_vwap']<=99.99 and g['funding_bp']>0,f"SHORT cost gate uses bid side, adverse -funding counted ({g['total_cycle_bp']:.2f}bp)")
d=0.012; entry=99.99; tk=pl.build_ticket("ZZZ","perp",99.99,g['worst_entry_price'],entry*(1+d),NOW,g['total_cycle_bp'],side="SHORT")
ex=ExecutorAgent(db,gov,pl,PaperVenueLedger(),st)
res=ex.execute_ticket(tk,fill_price_override=g['entry_vwap'])
with db.connect() as c:
    pr=dict(c.execute("select * from positions where id=?",(res['position_id'],)).fetchone())
    o=dict(c.execute("select side from orders where cloid=?",(res['cloid'],)).fetchone())
    so=dict(c.execute("select side from orders where cloid=?",(res['stop_cloid'],)).fetchone())
ok(res['status']=='OPENED' and pr['side']=='SHORT' and pr['stop_price']>pr['entry_price']>pr['target_price'] and o['side']=='SELL' and so['side']=='BUY',
   f"SHORT paper fill: entry {pr['entry_price']:.4f} stop {pr['stop_price']:.4f} target {pr['target_price']:.4f}, entry SELL / stop BUY")
ok(abs((pr['entry_price']-pr['target_price'])-2*(pr['stop_price']-pr['entry_price']))<1e-6,'SHORT target exactly 2R below fill')
print("ALL PERP UPGRADE TESTS PASSED")
