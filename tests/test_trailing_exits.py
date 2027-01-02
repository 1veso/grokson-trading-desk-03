import sys, tempfile, os, time
sys.path.insert(0,'/workspace/desk')
from db import DeskDB, load_settings
from governor import RiskGovernor
from agents.monitor import MonitorAgent
import ab_shadow
st=load_settings(); assert st['mode']=='PAPER'; st.setdefault('perp_exit', {})['perp_stop_slippage_bp'] = 0.0
# legacy 50%/1R perp profile pinned here; stepped runner trail is covered in test_perp_stepped_trail.py
st['perp_exit'].update({'partial_fraction':0.5,'runner_trail_r':1.0,'early_trail_r':1.0,'breakeven_offset_r':0.0,'trail_activation_r':1.4,'tight_trail_r':99.0})
# legacy 40%@2R + 12%/10% meme profile pinned here; tuned 25%@2.5R + 18%/14% is covered in test_meme_exit_tuning.py
st['meme_exit'].update({'partial_take_r':2.0,'partial_take_pct':40.0,'trail_pct':12.0,'tight_trail_pct':10.0})
tmp=tempfile.mkdtemp(); db=DeskDB(os.path.join(tmp,'t.db')); db.init_schema()
gov=RiskGovernor(db,st); mon=MonitorAgent(db,gov,st)
def openpos(pid,lane,side,entry,stop,target,qty,fees=0.5,slip=0.2):
    with db.connect() as c:
        c.execute("""INSERT INTO positions (id,ticket_id,opened_at,lane,venue,symbol,group_name,side,entry_price,stop_price,target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,max_bars,rule_hash,status,fees_usd,slippage_usd)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,12,'t','OPEN',?,?)""",(pid,pid,time.time(),lane,'v',pid,'g',side,entry,stop,target,abs(entry-stop),qty,entry*qty,abs(entry-stop)*qty,0.001,fees,slip))
    mon.rebuild_state()
def row(pid):
    with db.connect() as c: return dict(c.execute("select * from positions where id=?",(pid,)).fetchone())
def ab(pid,v):
    with db.connect() as c: return dict(c.execute("select * from ab_shadow_trades where source_position_id=? and variant=?",(pid,v)).fetchone())
def a_total(pid):
    with db.connect() as c: return round(sum(r[0] for r in c.execute("select net_pnl_usd from positions where id in (?,?) and status='CLOSED'",(pid,pid+'-P2R'))),4)
ok=lambda c,m: print(("PASS " if c else "FAIL ")+m) or (c or sys.exit(1))
FR=0.0025
# --- hard stop unchanged
openpos('M1','meme','LONG',1.0,0.9,1.2,100)
ok(ab('M1','A')['status']=='OPEN' and ab('M1','C')['status']=='OPEN','A+C rows opened on identical entry')
e=mon.check_meme_price('M1',0.85); ok(e and e['exit_reason']=='STOP' and e['exit_price']==0.9,'hard -1R STOP')
ok(ab('M1','C')['exit_reason']=='STOP','C hard STOP on same tick')
# --- (a) small pump +20% fade
dp0=gov.get_daily_pnl()
openpos('SP','meme','LONG',1.0,0.9,1.2,100)
for px in (1.10,1.15): mon.check_meme_price('SP',px)
p=mon.active_positions['SP']; ok(p['trailing_active']==1 and p['stop_price']>=1.0,'a +1.5R trailing on, stop>=BE')
ev=mon.check_meme_price('SP',1.20)
ok(ev and ev.get('partial') and abs(ev['fraction']-0.4)<1e-9 and abs(p['qty']-60)<1e-9 and abs(p['notional_usd']-60)<1e-9,'a PARTIAL 40% @2R, 60% remains')
ok(abs(p['stop_price']-1.056)<1e-9 and abs(ab('SP','C')['stop_price']-1.02)<1e-9,f"a A trail 12% stop=${p['stop_price']:.4f} | C trail 15% stop=${ab('SP','C')['stop_price']:.4f}")
e=mon.check_meme_price('SP',1.05); ok(e and e['exit_reason']=='TRAILING_STOP','a A exits TRAILING_STOP at 1.056')
ok(ab('SP','C')['status']=='OPEN' and 'SP' in [r['source_position_id'] for r in mon.ab_open_orphans()],'a C still open after A closed (orphan polled)')
mon.ab_tick('SP',1.01,1.01,1.01)
exp_a=round((0.2*40-(0.2+1.2*40*FR)-0.08)+(0.056*60-(0.3+1.056*60*FR)-0.12),4)
exp_c=round(0.02*100-(0.5+1.02*100*FR)-0.2,4)
A_sp,C_sp=ab('SP','A')['net_pnl_usd'],ab('SP','C')['net_pnl_usd']
ok(abs(a_total('SP')-exp_a)<1e-3 and abs(A_sp-exp_a)<1e-3,f"a A net ledger=${a_total('SP')} mirror=${A_sp} exp=${exp_a}")
ok(abs(C_sp-exp_c)<1e-3,f"a C net=${C_sp} exp=${exp_c}")
ok(A_sp>C_sp,f"a SMALL PUMP: A ${A_sp:+.2f} beats C ${C_sp:+.2f}")
ok(abs((gov.get_daily_pnl()-dp0)-a_total('SP'))<1e-6,'a equity moved by A only (no double count, C not in governor)')
# --- (b1) monster 5x clean run
openpos('MX','meme','LONG',1.0,0.9,1.2,100)
for px in (1.1,1.2,1.5,1.8,2.2,2.7,3.3,4.0,4.8,5.0): mon.check_meme_price('MX',px)
p=mon.active_positions['MX']; ok(abs(p['stop_price']-4.5)<1e-9 and abs(ab('MX','C')['stop_price']-4.5)<1e-9,'b1 both tight 10% trail -> stop 4.5 at 5x')
mon.check_meme_price('MX',4.4)
A_mx,C_mx=ab('MX','A')['net_pnl_usd'],ab('MX','C')['net_pnl_usd']
ok(ab('MX','A')['status']=='CLOSED' and ab('MX','C')['status']=='CLOSED' and C_mx>A_mx>0,f"b1 5x RUNNER: A(60% + banked 40%) ${A_mx:+.2f} vs C(100%) ${C_mx:+.2f}")
# --- (b2) 13% shakeout before +4R: A exits, C survives, (c) reload, then 5x
openpos('SH','meme','LONG',1.0,0.9,1.2,100)
for px in (1.15,1.2,1.35): mon.check_meme_price('SH',px)
e=mon.check_meme_price('SH',1.17)
ok(e and e['exit_reason']=='TRAILING_STOP' and abs(e['exit_price']-1.188)<1e-9,'b2 A exits on 13% pullback (12% trail stop 1.188)')
ok(ab('SH','C')['status']=='OPEN' and abs(ab('SH','C')['stop_price']-1.1475)<1e-9,'b2 C survives (15% trail stop 1.1475)')
mon2=MonitorAgent(db,gov,st)
orph=[r['source_position_id'] for r in mon2.ab_open_orphans()]
ok('SH' in orph and ab('SH','C')['peak_price']==1.35,'c reload: open shadow C survives restart with peak/stop intact')
dp1=gov.get_daily_pnl()
for px in (1.2,1.5,1.85,2.3,2.85,3.5,4.3,5.0,4.6): mon2.ab_tick('SH',px,px,px)
ok(ab('SH','C')['status']=='OPEN','c reloaded tracker keeps polling (still open at 4.6)')
mon2.ab_tick('SH',4.4,4.4,4.4)
A_sh,C_sh=ab('SH','A')['net_pnl_usd'],ab('SH','C')['net_pnl_usd']
ok(ab('SH','C')['exit_reason']=='TRAILING_STOP' and C_sh>300 and gov.get_daily_pnl()==dp1,f"b2 SHAKEOUT->5x: A ${A_sh:+.2f} (exited early) vs C ${C_sh:+.2f} (rode 5x); governor untouched by C")
# --- rug tripwire closes both
openpos('RG','meme','LONG',1.0,0.9,1.2,100)
mon.check_meme_tripwires('RG',0.0,0.0); mon.check_meme_tripwires('RG',0.0,0.0)  # empty Dex answers 1 and 2: stays open
mon.check_meme_tripwires('RG',0.0,0.0)  # 3rd empty answer in a row, no Jupiter -> POOL_GONE at 0
ok(ab('RG','A')['exit_reason']=='POOL_GONE' and ab('RG','C')['exit_reason']=='POOL_GONE','rug tripwire closes A and C')
mon=mon2
# e perps LONG
eq0=gov.get_equity(); dp0=gov.get_daily_pnl()
openpos('PL','perp','LONG',100.0,99.0,102.0,10,fees=0.35,slip=0.1)
ev=mon.check_bar('PL',{'h':102.5,'l':100.5,'c':102.2}); p=mon.active_positions['PL']
ok(len(ev)==1 and ev[0]['exit_reason']=='PARTIAL_2R' and p['qty']==5 and p['stop_price']>=100 and p['partial_taken']==1,f"e LONG partial 50% @2R, stop={p['stop_price']}")
ok(abs(p['stop_price']-101.5)<1e-9,'e LONG runner trails 1R behind peak 102.5')
for i in range(13): mon.check_bar('PL',{'h':103,'l':102.2,'c':102.5})
ok('PL' in mon.active_positions and abs(p['stop_price']-102.0)<1e-9,'e LONG TIME_12 off, ratchet to 102')
ev2=mon.check_bar('PL',{'h':102.3,'l':101.9,'c':102})
ok(ev2[0]['exit_reason']=='TRAILING_STOP' and ev2[0]['exit_price']==102.0,'e LONG runner TRAILING_STOP')
part=round(2*5-(0.175+102*5*0.00045)-0.05,4); run=round(2*5-(0.175+102*5*0.00045)-0.05,4)
tot=sum(r['net_pnl_usd'] for r in [row('PL-P2R'),row('PL')])
ok(abs(tot-(part+run))<1e-6 and abs((gov.get_daily_pnl()-dp0)-tot)<1e-6,f"e LONG ledger exact, no double count: partial={row('PL-P2R')['net_pnl_usd']} runner={row('PL')['net_pnl_usd']} daily_delta={gov.get_daily_pnl()-dp0:.4f}")
ok(abs(row('PL-P2R')['fees_usd']+row('PL')['fees_usd']-(0.35+102*10*0.00045))<1e-6,'e LONG fees split exactly')
# SHORT
dp1=gov.get_daily_pnl()
openpos('PS','perp','SHORT',100.0,101.0,98.0,10,fees=0.35,slip=0.1)
ev=mon.check_bar('PS',{'h':99.5,'l':97.6,'c':97.8}); p=mon.active_positions['PS']
ok(ev[0]['exit_reason']=='PARTIAL_2R' and p['qty']==5 and abs(p['stop_price']-98.6)<1e-9,f"e SHORT partial + runner stop {p['stop_price']}")
mon.check_bar('PS',{'h':97.5,'l':96.0,'c':96.2}); ok(abs(p['stop_price']-97.0)<1e-9,'e SHORT ratchets down to 97')
ev2=mon.check_bar('PS',{'h':97.2,'l':96.5,'c':97.1})
r1,r2=row('PS-P2R'),row('PS')
ok(ev2[0]['exit_reason']=='TRAILING_STOP' and r1['gross_pnl_usd']==10.0 and r2['gross_pnl_usd']==15.0 and abs(gov.get_daily_pnl()-dp1-(r1['net_pnl_usd']+r2['net_pnl_usd']))<1e-6,f"e SHORT exact: partial net={r1['net_pnl_usd']} runner net={r2['net_pnl_usd']}")
# perp plain stop
openpos('PX','perp','LONG',100.0,99.0,102.0,10); ev=mon.check_bar('PX',{'h':100.2,'l':98.8,'c':99}); ok(ev[0]['exit_reason']=='STOP','e perp hard stop -1R')
print("perp checks pass; temp db", tmp)

# --- (e) /profit scorecard
from telegram_bot import TelegramController
tg=TelegramController.__new__(TelegramController); tg.db=db; tg.governor=gov
rep=tg._format_profit_report()
card=rep[rep.index('SOLANA MEME A/B TEST'):]
print(card)
ok('Strategy A (40%@2R + 12%/10% trail):' in card and 'Strategy C (100% 15%/10% trail):' in card and 'Leader: Strategy' in card and len(rep)<=4000,'e /profit A/B scorecard formatted')
print(f"SUMMARY small_pump A=${A_sp:+.2f} C=${C_sp:+.2f} | 5x A=${A_mx:+.2f} C=${C_mx:+.2f} | shakeout->5x A=${A_sh:+.2f} C=${C_sh:+.2f}")
print("ALL TESTS PASSED")
