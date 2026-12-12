import os, time, asyncio, sqlite3, logging, math
from datetime import datetime, timezone
from typing import Any
import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("futures-v2")
BASE = "https://fapi.binance.com"
SCAN_SECONDS = max(120, int(os.getenv("SCAN_SECONDS", "180")))
ENRICH_LIMIT = max(20, min(150, int(os.getenv("ENRICH_LIMIT", "80"))))
ALERT_SCORE = int(os.getenv("ALERT_SCORE", "72"))
RISK_MAX = int(os.getenv("RISK_MAX", "69"))
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT = os.getenv("TELEGRAM_CHAT_ID", "").strip()
BINANCE_API_KEY = os.getenv("BINANCE_API_KEY", "").strip()  # optional read-only key for top-trader ratios
DB_PATH = os.getenv("DB_PATH", "/data/alerts.db")
app = FastAPI(title="Binance Futures Intelligence v2")
state = {"status":"starting","updated":None,"universe":0,"enriched":0,"rows":[],"error":None,"note":"等待首次扫描"}
last_sent = {}
sem = asyncio.Semaphore(18)

def db_init():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS signals(
          id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, symbol TEXT, direction TEXT,
          long_score INTEGER, short_score INTEGER, risk_score INTEGER, price REAL,
          entry_low REAL, entry_high REAL, stop REAL, tp1 REAL, tp2 REAL, reason TEXT)""")
        c.commit()

async def get(client, path, params=None, headers=None):
    async with sem:
        r = await client.get(BASE+path, params=params, headers=headers, timeout=18)
        r.raise_for_status()
        return r.json()

def f(x, default=0.0):
    try: return float(x)
    except: return default

def pct(a,b):
    return (a/b-1)*100 if b else 0.0

async def telegram(msg):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT): return
    try:
        async with httpx.AsyncClient() as c:
            await c.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                         data={"chat_id":TELEGRAM_CHAT,"text":msg}, timeout=12)
    except Exception as e: log.warning("telegram: %s",e)

async def enrich(client, symbol):
    """Enrich candidate with futures statistics. Missing endpoints remain missing, never fabricated."""
    out = {"oi_change":None,"ls":None,"taker":None,"top_ls":None}
    jobs = [
        ("oi_change","/futures/data/openInterestHist",{"symbol":symbol,"period":"15m","limit":3}),
        ("ls","/futures/data/globalLongShortAccountRatio",{"symbol":symbol,"period":"15m","limit":3}),
        ("taker","/futures/data/takerlongshortRatio",{"symbol":symbol,"period":"15m","limit":3}),
    ]
    if BINANCE_API_KEY:
        jobs.append(("top_ls","/futures/data/topLongShortPositionRatio",{"symbol":symbol,"period":"15m","limit":2}))
    async def one(key,path,params):
        try:
            headers={"X-MBX-APIKEY":BINANCE_API_KEY} if key=="top_ls" else None
            return key, await get(client,path,params,headers)
        except Exception as e:
            log.debug("%s %s: %s",symbol,key,e)
            return key,None
    vals = await asyncio.gather(*(one(*j) for j in jobs))
    for key,val in vals:
        if val and len(val)>=2:
            if key=="oi_change":
                out[key]=pct(f(val[-1].get("sumOpenInterestValue")), f(val[-2].get("sumOpenInterestValue")))
            elif key=="ls":
                out[key]=f(val[-1].get("longShortRatio"))
            elif key=="taker":
                out[key]=f(val[-1].get("buySellRatio"))
            elif key=="top_ls":
                out[key]=f(val[-1].get("longShortRatio"))
    return out

def analyse(symbol, ks, premium, extra):
    # last fully closed 15m candle
    if len(ks)<25: return None
    closed=ks[-2]; prev=ks[-3]
    op, hi, lo, close = map(f, [closed[1],closed[2],closed[3],closed[4]])
    prev_close=f(prev[4])
    if not close or not op: return None
    change=pct(close,op)
    change_prev=pct(op,prev_close)
    vols=[f(x[5]) for x in ks[-22:-2]]
    avg_vol=sum(vols)/max(1,len(vols))
    vol_ratio=f(closed[5])/avg_vol if avg_vol else 0
    # ATR approximation from last 14 completed candles
    ranges=[]
    for x in ks[-16:-2]:
        h,l,c= f(x[2]),f(x[3]),f(x[4])
        ranges.append(max(h-l, abs(h-c), abs(l-c)))
    atr=sum(ranges)/len(ranges) if ranges else close*0.02
    prior_high=max(f(x[2]) for x in ks[-22:-2])
    prior_low=min(f(x[3]) for x in ks[-22:-2])
    breakout_up=close>prior_high
    breakout_dn=close<prior_low
    fund=f(premium.get("lastFundingRate"))*100
    oi=extra.get("oi_change")
    ls=extra.get("ls")
    taker=extra.get("taker")
    top=extra.get("top_ls")
    # scores are directional evidence, not probabilities
    L=S=0; lr=[]; sr=[]
    if change>=1.0: L+=10; lr.append(f"15m上涨{change:.2f}%")
    elif change<=-1.0: S+=10; sr.append(f"15m下跌{change:.2f}%")
    if change_prev>0 and change>0: L+=5; lr.append("连续K线偏强")
    if change_prev<0 and change<0: S+=5; sr.append("连续K线偏弱")
    if vol_ratio>=1.8:
        if change>0: L+=15; lr.append(f"成交量{vol_ratio:.1f}倍")
        elif change<0: S+=15; sr.append(f"成交量{vol_ratio:.1f}倍")
    if taker is not None:
        if taker>=1.2: L+=15; lr.append(f"主动买卖比{taker:.2f}")
        elif taker<=0.83: S+=15; sr.append(f"主动买卖比{taker:.2f}")
    if oi is not None:
        if oi>=2 and change>0: L+=20; lr.append(f"价格与OI同升，OI+{oi:.1f}%")
        elif oi>=2 and change<0: S+=20; sr.append(f"价格下跌且OI增加{oi:.1f}%")
        elif oi<=-2 and change>0: L+=15; lr.append(f"上涨伴随OI下降{oi:.1f}%，可能空头回补")
        elif oi<=-2 and change<0: S+=15; sr.append(f"下跌伴随OI下降{oi:.1f}%，可能多头平仓")
    if ls is not None:
        if ls<=0.65 and change>0: L+=10; lr.append(f"账户空头相对拥挤(多空比{ls:.2f})")
        elif ls>=1.8 and change<0: S+=10; sr.append(f"账户多头相对拥挤(多空比{ls:.2f})")
    if top is not None:
        if top>1.15: L+=10; lr.append(f"大户持仓偏多({top:.2f})")
        elif top<0.87: S+=10; sr.append(f"大户持仓偏空({top:.2f})")
    if fund<=-0.03 and change>0: L+=5; lr.append(f"负资金费率{fund:.4f}%")
    elif fund>=0.03 and change<0: S+=5; sr.append(f"正资金费率{fund:.4f}%")
    if breakout_up: L+=10; lr.append("突破近20根15m高点")
    if breakout_dn: S+=10; sr.append("跌破近20根15m低点")
    L=min(100,L); S=min(100,S)
    # risk score: illiquidity, abnormal volatility, missing data, extreme funding
    risk=0; risks=[]
    if vol_ratio>=8: risk+=25; risks.append("成交量极端放大")
    if abs(change)>=8: risk+=25; risks.append("单根15m波动过大")
    if abs(fund)>=0.15: risk+=20; risks.append("资金费率极端")
    if oi is None or taker is None or ls is None: risk+=15; risks.append("关键衍生品数据缺失")
    if close and atr/close>=0.06: risk+=15; risks.append("ATR波动率过高")
    risk=min(100,risk)
    direction="LONG" if L>=S else "SHORT"
    score=max(L,S)
    reasons=lr if direction=="LONG" else sr
    # ATR-based conditional plan, not a live executable order
    if direction=="LONG":
        entry_low=close-0.20*atr; entry_high=close+0.05*atr
        stop=close-1.5*atr; r=max(entry_high-stop,atr)
        tp1=entry_high+1.5*r; tp2=entry_high+2.5*r
    else:
        entry_low=close-0.05*atr; entry_high=close+0.20*atr
        stop=close+1.5*atr; r=max(stop-entry_low,atr)
        tp1=entry_low-1.5*r; tp2=entry_low-2.5*r
    # recommendation requires both score and data quality/risk filters
    if score<ALERT_SCORE or risk>RISK_MAX or abs(L-S)<15:
        action="WAIT"
        why="；".join(risks) if risk>RISK_MAX else ("多空方向分差不足" if abs(L-S)<15 else "评分未达入场观察阈值")
    else:
        action="CONSIDER_LONG" if direction=="LONG" else "CONSIDER_SHORT"
        why="；".join(reasons) or "方向信号满足"
    return {
      "symbol":symbol,"price":close,"change15":round(change,3),"volume_ratio":round(vol_ratio,2),
      "oi_change":None if oi is None else round(oi,3),"long_short":None if ls is None else round(ls,3),
      "taker":None if taker is None else round(taker,3),"top_ls":None if top is None else round(top,3),
      "funding":round(fund,5),"long_score":L,"short_score":S,"risk_score":risk,
      "direction":direction,"action":action,"entry_low":entry_low,"entry_high":entry_high,
      "stop":stop,"tp1":tp1,"tp2":tp2,"reason":why,"risk_reasons":"；".join(risks),
      "breakout_up":breakout_up,"breakout_dn":breakout_dn,"atr":atr
    }

async def save_signal(x):
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""INSERT INTO signals(ts,symbol,direction,long_score,short_score,risk_score,price,
        entry_low,entry_high,stop,tp1,tp2,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (datetime.now(timezone.utc).isoformat(),x["symbol"],x["direction"],x["long_score"],x["short_score"],
         x["risk_score"],x["price"],x["entry_low"],x["entry_high"],x["stop"],x["tp1"],x["tp2"],x["reason"]))
        c.commit()

async def scan_loop():
    await asyncio.sleep(2)
    while True:
        t=time.time()
        try:
            async with httpx.AsyncClient(headers={"User-Agent":"FuturesIntelligenceV2/2.0"}) as c:
                info,tickers,premiums=await asyncio.gather(
                    get(c,"/fapi/v1/exchangeInfo"),get(c,"/fapi/v1/ticker/24hr"),get(c,"/fapi/v1/premiumIndex"))
                symbols=[s["symbol"] for s in info["symbols"] if s.get("quoteAsset")=="USDT" and s.get("contractType")=="PERPETUAL" and s.get("status")=="TRADING"]
                ticker_map={x["symbol"]:x for x in tickers}
                premium_map={x["symbol"]:x for x in premiums}
                # Every eligible contract receives a 15m candle scan; expensive derivative statistics are
                # requested only for the strongest preliminary candidates to respect API limits.
                async def candle(sym):
                    try:
                        k=await get(c,"/fapi/v1/klines",{"symbol":sym,"interval":"15m","limit":30})
                        return sym,k
                    except Exception: return sym,None
                pairs=await asyncio.gather(*(candle(s) for s in symbols))
                valid=[]
                for sym,k in pairs:
                    if k:
                        qv=f(ticker_map.get(sym,{}).get("quoteVolume"))
                        prelim=analyse(sym,k,premium_map.get(sym,{}),{})
                        if prelim:
                            prelim["_k"]=k; prelim["_qv"]=qv
                            valid.append(prelim)
                # Enrich broad candidate pool: high absolute 15m moves, relative volume, and top quote volume.
                candidates=sorted(valid,key=lambda x:(abs(x["change15"])*2 + max(0,x["volume_ratio"]-1)*2 + math.log10(max(x["_qv"],1))),reverse=True)[:ENRICH_LIMIT]
                enriched=await asyncio.gather(*(enrich(c,x["symbol"]) for x in candidates))
                extra_map={x["symbol"]:e for x,e in zip(candidates,enriched)}
                rows=[]
                for x in valid:
                    e=extra_map.get(x["symbol"],{})
                    row=analyse(x["symbol"],x["_k"],premium_map.get(x["symbol"],{}),e)
                    if row: rows.append(row)
                rows.sort(key=lambda x:(x["action"]!="WAIT",max(x["long_score"],x["short_score"]),-x["risk_score"]),reverse=True)
                state.update({"status":"running","updated":datetime.now(timezone.utc).isoformat(),
                    "universe":len(symbols),"enriched":len(candidates),"rows":rows[:250],"error":None,
                    "note":f"全量K线扫描 {len(symbols)} 个合约；其中 {len(candidates)} 个候选币补充OI/多空/主动买卖数据"})
                for x in rows:
                    if x["action"]!="WAIT":
                        now=time.time(); key=x["symbol"]+x["action"]
                        if now-last_sent.get(key,0)>3600:
                            await save_signal(x)
                            msg=(f"📣 合约交易机会观察（非自动下单）\\n{x['symbol']} {x['action']}\\n"
                              f"多头分 {x['long_score']} / 空头分 {x['short_score']} / 风险分 {x['risk_score']}\\n"
                              f"参考价 {x['price']}\\n入场观察区间 {x['entry_low']:.6g} - {x['entry_high']:.6g}\\n"
                              f"止损参考 {x['stop']:.6g}\\n止盈参考 {x['tp1']:.6g} / {x['tp2']:.6g}\\n"
                              f"依据：{x['reason']}\\n仅供研究，人工核对后决定是否交易。")
                            await telegram(msg); last_sent[key]=now
        except Exception as e:
            log.exception("scan failed")
            state.update({"status":"error","error":str(e)})
        await asyncio.sleep(max(20,SCAN_SECONDS-(time.time()-t)))

@app.on_event("startup")
async def startup():
    db_init()
    asyncio.create_task(scan_loop())

@app.get("/health")
async def health(): return {"ok":True}
@app.get("/api/status")
async def api_status(): return JSONResponse({k:v for k,v in state.items() if k!="rows"})
@app.get("/api/signals")
async def api_signals(): return JSONResponse(state["rows"])
@app.get("/api/history")
async def api_history():
    with sqlite3.connect(DB_PATH) as c:
        c.row_factory=sqlite3.Row
        return [dict(x) for x in c.execute("SELECT * FROM signals ORDER BY id DESC LIMIT 50").fetchall()]
@app.get("/",response_class=HTMLResponse)
async def home(): return HTMLResponse(PAGE)

PAGE=r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#0b1220"><title>币安合约智能监控V2</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#0b1220;color:#edf3ff;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
header{padding:18px 15px;background:#111d30;border-bottom:1px solid #293b56;position:sticky;top:0;z-index:2}
h1{font-size:20px;margin:0 0 5px}.muted{color:#96a9c4;font-size:12px}.wrap{max-width:1000px;margin:auto;padding:13px}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}.box,.card{background:#132139;border:1px solid #293b56;border-radius:12px;padding:12px}
.big{font-size:20px;font-weight:750;margin-top:4px}.section{font-size:16px;margin:18px 0 9px}
table{width:100%;border-collapse:collapse;font-size:12px;white-space:nowrap}td,th{padding:9px 6px;border-bottom:1px solid #293b56;text-align:right}td:first-child,th:first-child{text-align:left}
.scroll{overflow:auto}.green{color:#42d6a0}.red{color:#ff7288}.amber{color:#ffd166}.tag{padding:3px 7px;border-radius:20px;background:#293b56;font-size:11px}
.signal{margin:9px 0;padding:12px;border:1px solid #334b6b;border-radius:12px;background:#132139}
.signal h3{margin:0 0 7px;font-size:16px}.params{display:grid;grid-template-columns:repeat(2,1fr);gap:7px;margin-top:9px}
.param{background:#0d192b;padding:8px;border-radius:8px}.param b{display:block;margin-top:3px}
button{background:#263b5b;color:#fff;border:0;border-radius:8px;padding:8px 11px}
@media(max-width:520px){.grid{grid-template-columns:repeat(3,1fr)}.box{padding:9px}.big{font-size:16px}}
</style></head><body><header><h1>🛰️ 币安合约智能监控 V2</h1><div class="muted">全量USDT永续 · 15分钟 · 激进机会筛选 · 人工下单</div></header>
<div class="wrap">
<div class="grid">
<div class="box"><div class="muted">合约总数</div><div class="big" id="universe">--</div></div>
<div class="box"><div class="muted">深度分析币种</div><div class="big" id="enriched">--</div></div>
<div class="box"><div class="muted">运行状态</div><div class="big" id="status">连接中</div></div></div>
<div class="card" style="margin-top:9px"><div class="muted">最近扫描（本地时间）</div><div id="updated" style="margin-top:5px">等待首次扫描</div><div class="muted" id="note" style="margin-top:5px"></div><div class="red" id="error"></div></div>
<h2 class="section">交易机会推荐</h2><div id="recommend"><div class="card muted">等待扫描结果…</div></div>
<h2 class="section">全市场异动榜</h2><div class="card scroll"><table><thead><tr><th>币种</th><th>方向分</th><th>风险分</th><th>15m%</th><th>量倍数</th><th>OI%</th><th>多空比</th></tr></thead><tbody id="rows"></tbody></table></div>
<h2 class="section">历史推荐</h2><div class="card" id="history"><span class="muted">暂无记录</span></div>
<p class="muted" style="line-height:1.7;margin:18px 2px">重要：评分是规则化信号，不是胜率或收益概率。全市场每轮抓取所有合约15分钟K线；为控制币安接口频率，仅对优先候选补充OI、多空账户比和主动买卖比，因此非候选币的数据可能显示“—”。信号只作观察，不自动下单。入场区间、止损和止盈为ATR计算的参考值，交易前必须核对实时盘口、合约规则、滑点和风险。</p>
</div>
<script>
const n=(v,d=2)=>v===null||v===undefined?'—':Number(v).toFixed(d);
function card(x){let long=x.direction==='LONG',cls=long?'green':'red',label=x.action==='WAIT'?'等待/观望':(long?'考虑做多':'考虑做空');
return `<div class="signal"><h3>${x.symbol} <span class="${cls}">${label}</span></h3>
<div class="muted">做多 ${x.long_score}分 · 做空 ${x.short_score}分 · 风险 ${x.risk_score}分</div>
<div class="params">
<div class="param"><span class="muted">参考现价</span><b>${n(x.price,6)}</b></div>
<div class="param"><span class="muted">15分钟涨跌</span><b class="${x.change15>=0?'green':'red'}">${n(x.change15)}%</b></div>
<div class="param"><span class="muted">入场观察区间</span><b>${n(x.entry_low,6)} – ${n(x.entry_high,6)}</b></div>
<div class="param"><span class="muted">止损参考</span><b class="red">${n(x.stop,6)}</b></div>
<div class="param"><span class="muted">止盈1 / 止盈2</span><b class="green">${n(x.tp1,6)} / ${n(x.tp2,6)}</b></div>
<div class="param"><span class="muted">OI / 主动买卖比</span><b>${n(x.oi_change)}% / ${n(x.taker)}</b></div></div>
<div class="muted" style="margin-top:9px">依据：${x.reason||'—'} ${x.risk_reasons?'<br>风险：'+x.risk_reasons:''}</div></div>`}
async function refresh(){try{
let s=await(await fetch('/api/status')).json(),a=await(await fetch('/api/signals')).json();
document.getElementById('universe').textContent=s.universe||'--';document.getElementById('enriched').textContent=s.enriched||'--';
document.getElementById('status').textContent=s.status==='running'?'运行中':s.status;
document.getElementById('updated').textContent=s.updated?new Date(s.updated).toLocaleString():'等待首次扫描';
document.getElementById('note').textContent=s.note||'';document.getElementById('error').textContent=s.error||'';
let rec=a.filter(x=>x.action!=='WAIT').slice(0,12);
document.getElementById('recommend').innerHTML=rec.length?rec.map(card).join(''):'<div class="card muted">当前没有同时满足评分、方向差和风险门槛的交易机会。观望也是有效结论。</div>';
document.getElementById('rows').innerHTML=a.slice(0,100).map(x=>`<tr><td><b>${x.symbol}</b></td><td>${Math.max(x.long_score,x.short_score)} <span class="muted">${x.direction}</span></td><td class="${x.risk_score>69?'red':'amber'}">${x.risk_score}</td><td class="${x.change15>=0?'green':'red'}">${n(x.change15)}%</td><td>${n(x.volume_ratio)}x</td><td>${n(x.oi_change)}%</td><td>${n(x.long_short)}</td></tr>`).join('');
let h=await(await fetch('/api/history')).json();document.getElementById('history').innerHTML=h.length?h.slice(0,8).map(x=>`<div style="padding:8px 0;border-bottom:1px solid #293b56"><b>${x.symbol}</b> ${x.direction} · 多${x.long_score}/空${x.short_score}/风险${x.risk_score}<div class="muted">${new Date(x.ts).toLocaleString()} · ${x.reason}</div></div>`).join(''):'<span class="muted">暂无记录</span>';
}catch(e){document.getElementById('status').textContent='连接失败'}}
refresh();setInterval(refresh,20000);
</script></body></html>"""
