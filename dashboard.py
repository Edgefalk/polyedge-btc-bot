"""
PolyEdge BTC Bot — Web Dashboard
Rodar: python dashboard.py
Acesse: http://localhost:8000
"""

import asyncio
import queue
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ─── Patch logger._write ANTES de qualquer import do bot ─────────────────────

import logger as _logger

_log_queue: "queue.Queue[dict]" = queue.Queue(maxsize=2000)
_orig_write = _logger._write


def _patched_write(level: str, message: str, color: str):
    _orig_write(level, message, color)
    try:
        _log_queue.put_nowait({
            "level": level.strip().lower(),
            "msg": str(message),
            "ts": datetime.now().strftime("%H:%M:%S.%f")[:-3],
        })
    except queue.Full:
        pass


_logger._write = _patched_write

# ─── Imports do bot (após patch) ─────────────────────────────────────────────

import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

from config import TARGET_WHALE, TARGET_WHALE_LABEL, PAPER_TRADING, MIN_CONFIDENCE
from portfolio import (
    load as _load_portfolio, save as _save_portfolio,
    reset_daily_if_needed, can_trade, calculate_size,
    open_position,
)
import watcher as _watcher
from analyst import analyze
from executor import execute
from self_improver import (
    load_params, analyze_and_improve, should_improve, generate_daily_report,
)

# ─── Estado global do dashboard ──────────────────────────────────────────────

_bot_thread:      Optional[threading.Thread] = None
_bot_running:     bool                        = False
_bot_start_time:  Optional[float]             = None
_stop_event                                   = threading.Event()

# ─── FastAPI ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    asyncio.create_task(_log_broadcaster())
    yield

app = FastAPI(title="PolyEdge Dashboard", docs_url=None, redoc_url=None, lifespan=lifespan)

# ─── WebSocket clients ────────────────────────────────────────────────────────

_ws_clients: set[WebSocket] = set()
_ws_lock = asyncio.Lock()


async def _broadcast(msg: dict):
    if not _ws_clients:
        return
    dead: set[WebSocket] = set()
    async with _ws_lock:
        for ws in list(_ws_clients):
            try:
                await ws.send_json(msg)
            except Exception:
                dead.add(ws)
        for d in dead:
            _ws_clients.discard(d)


async def _log_broadcaster():
    """Drena a fila de logs a cada 50ms e faz broadcast para todos os WS conectados."""
    while True:
        items = []
        try:
            while True:
                items.append(_log_queue.get_nowait())
        except queue.Empty:
            pass
        for item in items:
            await _broadcast({"type": "log", **item})
        await asyncio.sleep(0.05)


# ─── Thread do bot ────────────────────────────────────────────────────────────

def _run_bot():
    global _bot_running
    _bot_running = True
    _logger.info("Bot iniciado pelo dashboard")

    try:
        portfolio      = _load_portfolio()
        learned_params = load_params()
        port_lock      = threading.Lock()
        exec_times: list[float] = []
        last_improve   = [0.0]
        CONF_MAP       = {"low": 0, "medium": 1, "high": 2}
        min_conf       = CONF_MAP.get(MIN_CONFIDENCE, 1)

        portfolio = reset_daily_if_needed(portfolio)

        # ── auto-melhoria ──────────────────────────────────────────────────────
        def _check_improve():
            now = time.time()
            if now - last_improve[0] < 3600:
                return
            last_improve[0] = now
            if should_improve(learned_params):
                _logger.improve("Auto-melhoria iniciada...")
                with port_lock:
                    history = list(portfolio.get("trade_history", []))
                new_params = analyze_and_improve(history)
                learned_params.update(new_params)
                _logger.improve(f"Ciclo #{new_params.get('improvement_count','?')} concluído")

        # ── callback de novo trade ─────────────────────────────────────────────
        def on_new_trade(trade: dict):
            nonlocal portfolio
            if _stop_event.is_set():
                return
            _check_improve()
            detected_at = datetime.now(timezone.utc)

            _logger.watch(
                f"{TARGET_WHALE_LABEL} → "
                f"{trade.get('side','BUY')} {trade.get('outcome','?')} "
                f"${trade.get('size',0):.0f} @ {trade.get('price',0)*100:.1f}%"
            )

            market = _watcher.get_market_details(trade.get("market", ""))
            if not market:
                _logger.skip("Mercado não encontrado ou fechado")
                return
            if not _watcher.is_btc_market(market):
                _logger.skip(f"Não é mercado BTC: {(market.get('question') or '')[:55]}")
                return

            q       = market.get("question", "")
            q_short = (q[:55] + "...") if len(q) > 55 else q
            lp      = learned_params

            try:
                ends       = datetime.fromisoformat(market.get("endsAt", "").replace("Z", "+00:00"))
                hours_left = (ends - datetime.now(timezone.utc)).total_seconds() / 3600
            except Exception:
                hours_left = 9999

            if market.get("liquidity", 0) < lp.get("min_liquidity", 3000):
                _logger.skip(f"Liquidez baixa ${market.get('liquidity',0):.0f} | {q_short}")
                return
            if hours_left < lp.get("min_hours_until_end", 12):
                _logger.skip(f"Encerra em {hours_left:.1f}h | {q_short}")
                return
            if trade.get("size", 0) < lp.get("min_whale_trade_size", 15):
                _logger.skip(f"Trade pequeno ${trade.get('size',0):.0f} | {q_short}")
                return

            price_history = _watcher.get_price_history(trade.get("market", ""))
            _logger.ai(f"Analisando: {q_short}")
            analysis = analyze(trade, market, price_history, lp)

            if not analysis.get("should_copy"):
                _logger.skip(f"IA: {analysis.get('skip_reason','sem motivo')} | {q_short}")
                return
            if CONF_MAP.get(analysis.get("confidence", "low"), 0) < min_conf:
                _logger.skip(f"Confiança {analysis.get('confidence')} < mínimo | {q_short}")
                return
            if not analysis.get("entry_still_valid"):
                _logger.skip(f"Slippage alto | {q_short}")
                return
            if analysis.get("btc_relevance", 0) < lp.get("btc_relevance_threshold", 0.7):
                _logger.skip(f"Relevância BTC baixa ({analysis.get('btc_relevance',0):.2f}) | {q_short}")
                return

            with port_lock:
                size    = calculate_size(portfolio, analysis.get("suggested_size_pct", 0.03), trade.get("size", 0))
                ok, why = can_trade(portfolio, size)
            if not ok:
                _logger.risk(f"{why} | {q_short}")
                return

            outcome     = trade.get("outcome", "YES")
            whale_price = trade.get("price", 0)
            result      = execute(market, outcome, size, whale_price)
            if not result:
                _logger.error(f"Falha na execução | {q_short}")
                return

            ms = (datetime.now(timezone.utc) - detected_at).total_seconds() * 1000
            exec_times.append(ms)
            pid      = str(uuid.uuid4())[:8]
            token_id = market.get("tokenYes") if outcome == "YES" else market.get("tokenNo")

            with port_lock:
                portfolio = open_position(
                    portfolio,
                    id=pid,
                    market_question=market.get("question", ""),
                    market_id=market.get("conditionId", ""),
                    outcome=outcome,
                    entry_price=result.get("price", whale_price),
                    size_usdc=size,
                    token_id=token_id or "",
                    paper=PAPER_TRADING,
                )
                _save_portfolio(portfolio)

            tag = "PAPER" if PAPER_TRADING else "LIVE"
            ln  = f"[{tag}] BUY {outcome} ${size:.2f} @ {result.get('price',whale_price)*100:.1f}% | {ms:.0f}ms | {q_short}"
            (getattr(_logger, "paper" if PAPER_TRADING else "trade"))(ln)
            _logger.trade(f"IA: {analysis.get('reasoning','')[:120]}")

        # ── monitor de posições ────────────────────────────────────────────────
        def _pos_monitor():
            nonlocal portfolio
            last_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            while not _stop_event.is_set():
                for _ in range(60):
                    if _stop_event.is_set():
                        return
                    time.sleep(1)
                try:
                    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    with port_lock:
                        portfolio = reset_daily_if_needed(portfolio)
                    if today != last_date:
                        with port_lock:
                            snap = dict(portfolio)
                        _logger.info(generate_daily_report(snap))
                        last_date = today
                    with port_lock:
                        portfolio = _watcher.monitor_open_positions(portfolio)
                except Exception as e:
                    _logger.error(f"position_monitor: {e}")

        threading.Thread(target=_pos_monitor, daemon=True, name="pos-monitor").start()

        # ── websocket worker ───────────────────────────────────────────────────
        threading.Thread(
            target=_watcher._ws_worker,
            args=(on_new_trade,),
            daemon=True,
            name="ws-worker",
        ).start()

        # ── polling loop principal ─────────────────────────────────────────────
        _watcher._consecutive_errors = 0
        _logger.info(f"Watcher iniciado — polling a cada {_watcher.POLL_INTERVAL}s")

        while not _stop_event.is_set():
            try:
                new_trades = _watcher.detect_new_trades()
                _watcher._consecutive_errors = 0
                for trade in new_trades:
                    if _stop_event.is_set():
                        break
                    if _watcher._already_seen(trade.get("id", "")):
                        continue
                    try:
                        on_new_trade(trade)
                    except Exception as cb_err:
                        _logger.error(f"Callback error: {cb_err}")
            except Exception as e:
                _watcher._consecutive_errors += 1
                _logger.error(f"Watcher error ({_watcher._consecutive_errors}x): {e}")
                if _watcher._consecutive_errors >= 3:
                    _logger.error(f"3 erros consecutivos — aguardando {_watcher.ERROR_BACKOFF}s")
                    for _ in range(_watcher.ERROR_BACKOFF):
                        if _stop_event.is_set():
                            break
                        time.sleep(1)
                    _watcher._consecutive_errors = 0
                    continue

            for _ in range(_watcher.POLL_INTERVAL):
                if _stop_event.is_set():
                    break
                time.sleep(1)

        if exec_times:
            avg = sum(exec_times) / len(exec_times)
            _logger.info(f"Velocidade média de execução: {avg:.0f}ms")
        _logger.info("Bot encerrado")

    except Exception as e:
        _logger.error(f"Bot crashou: {e}")
        import traceback
        traceback.print_exc()
    finally:
        _bot_running = False


# ─── API endpoints ────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(content=_HTML)


@app.get("/api/status")
async def api_status():
    uptime = None
    if _bot_start_time:
        secs   = int(time.time() - _bot_start_time)
        h, rem = divmod(secs, 3600)
        m, s   = divmod(rem, 60)
        uptime = f"{h:02d}:{m:02d}:{s:02d}"
    import llm as _llm
    info = _llm.provider_info()
    return {
        "running":       _bot_running,
        "mode":          "PAPER" if PAPER_TRADING else "LIVE",
        "whale":         TARGET_WHALE_LABEL,
        "whale_address": TARGET_WHALE,
        "uptime":        uptime,
        "llm_provider":  info["provider"],
        "llm_model":     info["model"],
    }


@app.get("/api/portfolio")
async def api_portfolio():
    try:
        p     = _load_portfolio()
        total = p["wins"] + p["losses"]
        wr    = (p["wins"] / total * 100) if total else 0.0
        return {
            "bankroll":       p["bankroll"],
            "available":      p["available"],
            "daily_pnl":      p["daily_pnl"],
            "total_pnl":      p["total_pnl"],
            "total_trades":   p["total_trades"],
            "wins":           p["wins"],
            "losses":         p["losses"],
            "win_rate":       round(wr, 1),
            "open_positions": p.get("open_positions", []),
            "trade_history":  p.get("trade_history", [])[-20:],
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/api/start")
async def api_start():
    global _bot_thread, _bot_running, _bot_start_time
    if _bot_running:
        return {"ok": False, "message": "Bot já está rodando"}
    from config import validate
    try:
        validate()
    except RuntimeError as e:
        return {"ok": False, "message": f"Configuração inválida: {e}"}
    _stop_event.clear()
    _bot_start_time = time.time()
    _bot_thread = threading.Thread(target=_run_bot, daemon=True, name="bot-main")
    _bot_thread.start()
    return {"ok": True, "message": "Bot iniciado"}


@app.post("/api/stop")
async def api_stop():
    if not _bot_running:
        return {"ok": False, "message": "Bot não está rodando"}
    _stop_event.set()
    return {"ok": True, "message": "Sinal de parada enviado"}


@app.post("/api/improve")
async def api_improve():
    if not _bot_running:
        return {"ok": False, "message": "Bot não está rodando"}
    _logger.improve("Ciclo de auto-melhoria solicitado via dashboard")
    return {"ok": True, "message": "Solicitado"}


@app.websocket("/ws/logs")
async def ws_logs(websocket: WebSocket):
    await websocket.accept()
    async with _ws_lock:
        _ws_clients.add(websocket)
    try:
        while True:
            await asyncio.wait_for(websocket.receive_text(), timeout=25)
    except (WebSocketDisconnect, asyncio.TimeoutError, Exception):
        pass
    finally:
        async with _ws_lock:
            _ws_clients.discard(websocket)




# ─── HTML Dashboard ───────────────────────────────────────────────────────────

_HTML = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PolyEdge BTC Bot</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#0d1117;--surf:#161b22;--brd:#30363d;
  --tx:#e6edf3;--mt:#8b949e;
  --gn:#3fb950;--rd:#f85149;--yw:#d29922;
  --bl:#58a6ff;--cy:#39d353;--pu:#bc8cff;--or:#ff7b72;
}
html,body{height:100%;overflow:hidden}
body{background:var(--bg);color:var(--tx);font-family:'Consolas','Monaco',monospace;font-size:13px}

/* ── Header ── */
.hdr{background:var(--surf);border-bottom:1px solid var(--brd);
  padding:0 20px;height:46px;display:flex;align-items:center;gap:10px;flex-shrink:0}
.logo{font-size:15px;font-weight:bold;color:var(--bl);letter-spacing:1px}
.badge{padding:2px 9px;border-radius:10px;font-size:10px;font-weight:bold;text-transform:uppercase;letter-spacing:.4px}
.bm-paper{background:#1c2d3f;color:var(--bl)}
.bm-live{background:#3b1414;color:var(--rd)}
.bs-run{background:#0d2710;color:var(--gn)}
.bs-stop{background:#1c1c1c;color:var(--mt)}
.bllm-gemini{background:#1a2e1a;color:#4ade80;border:1px solid #2d5a2d}
.bllm-openai{background:#1a1a30;color:#a78bfa;border:1px solid #3730a3}
.whale{color:var(--mt);font-size:11px}
.r{margin-left:auto;display:flex;align-items:center;gap:14px}
.uptime{color:var(--mt);font-size:12px;font-variant-numeric:tabular-nums;min-width:56px;text-align:right}
.ws-wrap{display:flex;align-items:center;gap:5px;font-size:11px;color:var(--mt)}
.dot{width:7px;height:7px;border-radius:50%;background:var(--mt);display:inline-block}
.dot.on{background:var(--gn);animation:pulse 2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.3}}

/* ── Page ── */
.page{display:flex;flex-direction:column;height:calc(100vh - 46px)}

/* ── Controls ── */
.ctrl{background:var(--surf);border-bottom:1px solid var(--brd);
  padding:7px 20px;display:flex;align-items:center;gap:8px;flex-shrink:0}
.btn{padding:5px 14px;border-radius:5px;border:1px solid;cursor:pointer;
  font-family:inherit;font-size:12px;font-weight:bold;transition:opacity .15s;user-select:none}
.btn:hover:not(:disabled){opacity:.72}
.btn:disabled{opacity:.32;cursor:not-allowed}
.btn-s{background:#0b2010;border-color:var(--gn);color:var(--gn)}
.btn-p{background:#1f0a0a;border-color:var(--rd);color:var(--rd)}
.btn-i{background:#160b2a;border-color:var(--pu);color:var(--pu)}
.pdot{width:8px;height:8px;border-radius:50%;background:var(--mt);display:inline-block;margin-right:4px}
.pdot.on{background:var(--gn);animation:pulse 1.5s infinite}
.amsg{color:var(--mt);font-size:11px;margin-left:6px}

/* ── Metrics ── */
.metrics{display:flex;gap:1px;background:var(--brd);border-bottom:1px solid var(--brd);flex-shrink:0}
.mc{flex:1;background:var(--surf);padding:9px 16px}
.mc-l{color:var(--mt);font-size:10px;text-transform:uppercase;letter-spacing:.5px;margin-bottom:3px}
.mc-v{font-size:18px;font-weight:bold;font-variant-numeric:tabular-nums}
.mc-s{color:var(--mt);font-size:10px;margin-top:1px}
.pos{color:var(--gn)}.neg{color:var(--rd)}

/* ── Content grid ── */
.grid{flex:1;display:grid;grid-template-columns:1fr 340px;min-height:0;overflow:hidden}

/* ── Log panel ── */
.log-panel{display:flex;flex-direction:column;border-right:1px solid var(--brd);min-height:0}
.phdr{padding:5px 14px;border-bottom:1px solid var(--brd);font-size:10px;color:var(--mt);
  text-transform:uppercase;letter-spacing:.5px;display:flex;justify-content:space-between;
  align-items:center;flex-shrink:0}
.log-body{flex:1;overflow-y:auto;padding:3px 2px}

/* ── Log entries ── */
.le{display:flex;gap:7px;font-size:11.5px;line-height:1.5;padding:1px 6px;border-radius:2px}
.le:hover{background:rgba(255,255,255,.03)}
.ts{color:var(--mt);min-width:84px;flex-shrink:0;font-size:10.5px;padding-top:1px}
.lv{min-width:48px;flex-shrink:0;font-weight:bold;font-size:10.5px;padding-top:1px}
.mg{word-break:break-word}
.le.info .lv{color:var(--mt)}
.le.watch .lv,.le.watch .mg{color:var(--cy)}
.le.ai .lv{color:var(--yw)}
.le.trade .lv,.le.trade .mg{color:var(--gn)}
.le.paper .lv,.le.paper .mg{color:var(--bl)}
.le.skip .lv,.le.skip .mg{color:#4a4a4a}
.le.risk .lv,.le.risk .mg{color:var(--rd)}
.le.improve .lv,.le.improve .mg{color:var(--pu)}
.le.error .lv,.le.error .mg{color:var(--or)}

/* ── Side panels ── */
.side{display:flex;flex-direction:column;overflow:hidden}
.sp{display:flex;flex-direction:column;flex:1;min-height:0;border-bottom:1px solid var(--brd)}
.sp:last-child{border-bottom:none}
.sb{flex:1;overflow-y:auto;padding:3px}

/* ── Tables ── */
table{width:100%;border-collapse:collapse}
th{padding:5px 8px;color:var(--mt);font-size:10px;text-transform:uppercase;
  border-bottom:1px solid var(--brd);text-align:left;
  position:sticky;top:0;background:var(--surf);z-index:1}
td{padding:5px 8px;border-bottom:1px solid rgba(48,54,61,.35);font-size:11.5px}
tr:last-child td{border-bottom:none}
.empty{text-align:center;color:var(--mt);padding:22px;font-size:11px}

/* ── Scrollbar ── */
::-webkit-scrollbar{width:3px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--brd);border-radius:2px}
</style>
</head>
<body>

<div class="hdr">
  <div class="logo">&#11041; POLYEDGE BTC BOT</div>
  <span class="badge" id="mbadge">...</span>
  <span class="badge" id="sbadge">...</span>
  <span class="badge" id="llmbadge" title="">LLM</span>
  <span class="whale" id="whale">carregando...</span>
  <div class="r">
    <div class="ws-wrap">
      <span class="dot" id="wsdot"></span>
      <span id="wslbl">WS</span>
    </div>
    <span class="uptime" id="uptime">--:--:--</span>
  </div>
</div>

<div class="page">

  <div class="ctrl">
    <span class="pdot" id="pdot"></span>
    <button class="btn btn-s" id="btnS" onclick="startBot()">&#9654; Iniciar</button>
    <button class="btn btn-p" id="btnP" onclick="stopBot()" disabled>&#9632; Parar</button>
    <button class="btn btn-i" onclick="forceImprove()">&#10227; Auto-Melhorar</button>
    <span class="amsg" id="amsg"></span>
  </div>

  <div class="metrics">
    <div class="mc"><div class="mc-l">Bankroll</div><div class="mc-v" id="mbank">$&mdash;</div></div>
    <div class="mc"><div class="mc-l">Dispon&iacute;vel</div><div class="mc-v" id="mavail">$&mdash;</div></div>
    <div class="mc"><div class="mc-l">PnL Hoje</div><div class="mc-v" id="mdpnl">&mdash;</div></div>
    <div class="mc"><div class="mc-l">PnL Total</div><div class="mc-v" id="mtpnl">&mdash;</div></div>
    <div class="mc">
      <div class="mc-l">Win Rate</div>
      <div class="mc-v" id="mwr">&mdash;</div>
      <div class="mc-s" id="mwl">&mdash;</div>
    </div>
    <div class="mc">
      <div class="mc-l">Posi&ccedil;&otilde;es</div>
      <div class="mc-v" id="mpos">&mdash;</div>
      <div class="mc-s" id="mtot">&mdash;</div>
    </div>
  </div>

  <div class="grid">

    <div class="log-panel">
      <div class="phdr">
        <span>Live Feed</span>
        <span id="lcnt" style="font-variant-numeric:tabular-nums">0 logs</span>
      </div>
      <div class="log-body" id="logbody"></div>
    </div>

    <div class="side">
      <div class="sp">
        <div class="phdr"><span>Posi&ccedil;&otilde;es Abertas</span><span id="pcnt">0</span></div>
        <div class="sb" id="posbody"><div class="empty">Nenhuma posi&ccedil;&atilde;o aberta</div></div>
      </div>
      <div class="sp">
        <div class="phdr"><span>Hist&oacute;rico Recente</span><span id="hcnt">0</span></div>
        <div class="sb" id="histbody"><div class="empty">Nenhum trade ainda</div></div>
      </div>
    </div>

  </div>
</div>

<script>
// ─── WebSocket ────────────────────────────────────────────────────────────────
let ws=null, logCount=0;
const MAX=600, lb=document.getElementById('logbody');
const LVL={info:'INFO',watch:'WATCH',ai:'AI',trade:'TRADE',
  paper:'PAPER',skip:'SKIP',risk:'RISK',improve:'IMPROV',error:'ERROR'};

function connectWS(){
  const p=location.protocol==='https:'?'wss:':'ws:';
  ws=new WebSocket(p+'//'+location.host+'/ws/logs');
  ws.onopen=()=>{
    setWS(true);
    setInterval(()=>{if(ws.readyState===1)ws.send('ping');},20000);
  };
  ws.onclose=()=>{setWS(false);setTimeout(connectWS,3000)};
  ws.onerror=()=>setWS(false);
  ws.onmessage=e=>{const d=JSON.parse(e.data);if(d.type==='log')addLog(d)};
}

function setWS(on){
  document.getElementById('wsdot').className='dot'+(on?' on':'');
  document.getElementById('wslbl').textContent=on?'WS ●':'WS ○';
}

let autoScroll=true;
lb.addEventListener('scroll',()=>{
  autoScroll=lb.scrollHeight-lb.scrollTop-lb.clientHeight<40;
});

function addLog(d){
  logCount++;
  document.getElementById('lcnt').textContent=logCount+' logs';
  const el=document.createElement('div');
  el.className='le '+(d.level||'info');
  el.innerHTML='<span class="ts">'+d.ts+'</span>'
    +'<span class="lv">'+(LVL[d.level]||d.level.toUpperCase())+'</span>'
    +'<span class="mg">'+esc(d.msg)+'</span>';
  lb.appendChild(el);
  while(lb.children.length>MAX)lb.removeChild(lb.firstChild);
  if(autoScroll)lb.scrollTop=lb.scrollHeight;
}

function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}

// ─── Polling ──────────────────────────────────────────────────────────────────
async function fetchStatus(){
  try{
    const d=await fetch('/api/status').then(r=>r.json());
    const mb=document.getElementById('mbadge');
    mb.textContent=d.mode; mb.className='badge bm-'+(d.mode==='LIVE'?'live':'paper');
    const sb=document.getElementById('sbadge'),pd=document.getElementById('pdot'),
          bs=document.getElementById('btnS'),bp=document.getElementById('btnP');
    if(d.running){
      sb.textContent='RODANDO';sb.className='badge bs-run';
      pd.className='pdot on';bs.disabled=true;bp.disabled=false;
    }else{
      sb.textContent='PARADO';sb.className='badge bs-stop';
      pd.className='pdot';bs.disabled=false;bp.disabled=true;
    }
    document.getElementById('whale').textContent=d.whale+' — '+d.whale_address.slice(0,10)+'...';
    document.getElementById('uptime').textContent=d.uptime||'--:--:--';
    const lb2=document.getElementById('llmbadge');
    const prov=(d.llm_provider||'').toLowerCase();
    lb2.textContent=(d.llm_provider||'LLM')+' · '+(d.llm_model||'');
    lb2.className='badge bllm-'+(prov==='openai'?'openai':'gemini');
    lb2.title='Provider: '+(d.llm_provider||'?')+' | Modelo: '+(d.llm_model||'?');
  }catch(e){}
}

async function fetchPortfolio(){
  try{
    const d=await fetch('/api/portfolio').then(r=>r.json());
    if(d.error)return;
    document.getElementById('mbank').textContent='$'+d.bankroll.toFixed(2);
    document.getElementById('mavail').textContent='$'+d.available.toFixed(2);
    const dp=document.getElementById('mdpnl');
    dp.textContent=(d.daily_pnl>=0?'+':'')+'$'+d.daily_pnl.toFixed(2);
    dp.className='mc-v '+(d.daily_pnl>=0?'pos':'neg');
    const tp=document.getElementById('mtpnl');
    tp.textContent=(d.total_pnl>=0?'+':'')+'$'+d.total_pnl.toFixed(2);
    tp.className='mc-v '+(d.total_pnl>=0?'pos':'neg');
    document.getElementById('mwr').textContent=d.win_rate+'%';
    document.getElementById('mwl').textContent=d.wins+'W / '+d.losses+'L';
    const op=d.open_positions||[];
    document.getElementById('mpos').textContent=op.length+' abertas';
    document.getElementById('mtot').textContent=d.total_trades+' total';
    document.getElementById('pcnt').textContent=op.length;

    // posições
    const pb=document.getElementById('posbody');
    if(!op.length){
      pb.innerHTML='<div class="empty">Nenhuma posição aberta</div>';
    }else{
      pb.innerHTML='<table><thead><tr><th>ID</th><th>Mercado</th><th>Side</th><th>$</th><th>Entrada</th></tr></thead><tbody>'
        +op.map(p=>'<tr>'
          +'<td style="color:var(--mt)">'+p.id+'</td>'
          +'<td title="'+esc(p.market_question||'')+'">'+esc((p.market_question||'?').slice(0,26))+'…</td>'
          +'<td class="'+(p.outcome==='YES'?'pos':'neg')+'">'+p.outcome+'</td>'
          +'<td>$'+(p.size_usdc||0).toFixed(2)+'</td>'
          +'<td>'+((p.entry_price||0)*100).toFixed(1)+'%</td>'
          +'</tr>').join('')
        +'</tbody></table>';
    }

    // histórico
    const hist=(d.trade_history||[]).slice().reverse().slice(0,15);
    document.getElementById('hcnt').textContent=hist.length;
    const hb=document.getElementById('histbody');
    if(!hist.length){
      hb.innerHTML='<div class="empty">Nenhum trade ainda</div>';
    }else{
      hb.innerHTML='<table><thead><tr><th>Res.</th><th>Mercado</th><th>PnL</th></tr></thead><tbody>'
        +hist.map(t=>{
          const pnl=t.pnl||0,cls=pnl>=0?'pos':'neg';
          return '<tr>'
            +'<td class="'+cls+'">'+(pnl>=0?'WIN':'LOSS')+'</td>'
            +'<td title="'+esc(t.market_question||'')+'">'+esc((t.market_question||'?').slice(0,26))+'…</td>'
            +'<td class="'+cls+'">'+(pnl>=0?'+':'')+'$'+pnl.toFixed(2)+'</td>'
            +'</tr>';
        }).join('')
        +'</tbody></table>';
    }
  }catch(e){}
}

// ─── Controles ────────────────────────────────────────────────────────────────
async function startBot(){
  const d=await fetch('/api/start',{method:'POST'}).then(r=>r.json());
  msg(d.message);
}
async function stopBot(){
  const d=await fetch('/api/stop',{method:'POST'}).then(r=>r.json());
  msg(d.message);
}
async function forceImprove(){
  const d=await fetch('/api/improve',{method:'POST'}).then(r=>r.json());
  msg(d.message||'Solicitado');
}

let _mt=null;
function msg(s){
  const el=document.getElementById('amsg');
  el.textContent=s;clearTimeout(_mt);
  _mt=setTimeout(()=>el.textContent='',5000);
}

// ─── Init ─────────────────────────────────────────────────────────────────────
connectWS();
fetchStatus();fetchPortfolio();
setInterval(fetchStatus,2000);
setInterval(fetchPortfolio,5000);
</script>
</body>
</html>"""


# ─── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import webbrowser

    def _open_browser():
        time.sleep(1.5)
        webbrowser.open("http://localhost:8000")

    threading.Thread(target=_open_browser, daemon=True).start()
    _logger.info("Dashboard iniciando em http://localhost:8000")
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")
