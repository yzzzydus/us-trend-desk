"""dashboard-report skill: dashboard/data.json plus a self-contained dashboard/index.html.

Metrics come from all daily equity journal segments. Fewer than two daily
returns -> the ratio is reported as "missing", never estimated.
"""

from __future__ import annotations

import argparse
import copy
import html
import json
import math
import sys
from datetime import date, datetime
from pathlib import Path

from desk_common import (DASHBOARD_DIR, DATA_DIR, LOGS_DIR, MEMORY_FILE_BYTES, STATE_DIR, MissingData,
                         market_tz, read_json, ticker_group, write_json, write_text)
from load_config import RISK_PATH, STRATEGY_PATH, load_config
from trade_journal import daily_closes, daily_returns_pct, participation_status, read_decisions

TRADING_DAYS = 252


def metrics(closes: list[tuple[str, float]], start_equity: float) -> dict:
    series = [("start", start_equity)] + closes
    rets = [r / 100 for r in daily_returns_pct(series)]
    peak, max_dd, curve = -math.inf, 0.0, []
    for d, v in series:
        peak = max(peak, v)
        dd = (peak - v) / peak * 100 if peak > 0 else 0.0
        max_dd = max(max_dd, dd)
        curve.append({"date": d, "equity": v, "dd_pct": dd})
    total = (series[-1][1] / start_equity - 1) * 100
    out = {"total_return_pct": total, "max_dd_pct": max_dd, "sharpe": "missing", "sortino": "missing",
           "return_over_maxdd": total / max_dd if max_dd > 0 else "missing", "sessions": len(closes),
           "curve": curve}
    if len(rets) >= 2:
        mean = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
        down = math.sqrt(sum(min(r, 0.0) ** 2 for r in rets) / len(rets))
        out["sharpe"] = mean / sd * math.sqrt(TRADING_DAYS) if sd > 0 else "missing"
        out["sortino"] = mean / down * math.sqrt(TRADING_DAYS) if down > 0 else "missing"
    return out


def exposure(positions: list[dict], quotes: dict, strategy: dict, equity: float) -> dict:
    out = {"market": {}, "sector": {}, "cluster": {}}
    for p in positions:
        last = (quotes.get(p["ticker"]) or {}).get("last_price")
        if not isinstance(last, (int, float)):
            continue
        pct = last * p["shares"] / equity * 100
        for key, name in (("market", p.get("market", "US")),
                          ("sector", ticker_group(p["ticker"], strategy["sectors"])),
                          ("cluster", ticker_group(p["ticker"], strategy["clusters"]))):
            out[key][name] = out[key].get(name, 0.0) + pct
    return out


def build(config, ledger: dict, quotes: dict, control: str, logs_dir: Path, last_run: dict | None,
          nlv: dict | None = None) -> dict:
    strategy = config.strategy
    start = strategy["accounts"]["starting_equity_usd"]
    m = metrics(daily_closes(logs_dir), start)
    equity = m["curve"][-1]["equity"]
    heat, open_rows = 0.0, []
    for p in ledger.get("positions", []):
        last = (quotes.get(p["ticker"]) or {}).get("last_price")
        risk = p["entry_price"] - p["initial_stop"]
        r_now = (last - p["entry_price"]) / risk if isinstance(last, (int, float)) and risk > 0 else "missing"
        if isinstance(last, (int, float)):
            heat += max(0.0, (last - p["stop"]) * p["shares"])
        open_rows.append({"ticker": p["ticker"], "shares": p["shares"], "entry": p["entry_price"],
                          "stop": p["stop"], "last": last if isinstance(last, (int, float)) else "missing",
                          "r": r_now})
    decisions = read_decisions(logs_dir)
    breaches = [d for d in decisions if d.get("action") in ("REJECT", "RESIZE") and d.get("rule_fired")]
    session = (last_run or {}).get("session_date")
    today = date.fromisoformat(session) if session else datetime.now(market_tz(strategy)).date()
    participation = participation_status(strategy, logs_dir, today, (last_run or {}).get("run", "daily_review"))
    return {
        "as_of": (last_run or {}).get("ts_sgt", "missing"), "control_state": control,
        "participation": participation,
        "metrics": {k: v for k, v in m.items() if k != "curve"}, "equity_curve": m["curve"],
        "exposure_pct": exposure(ledger.get("positions", []), quotes, strategy, equity),
        "heat_pct": heat / equity * 100 if equity else "missing",
        "heat_limit_pct": config.risk["limits"]["max_portfolio_heat_pct"],
        "risk_multiplier": ledger.get("risk_multiplier"), "open_positions": open_rows,
        "rule_breaches": breaches[-20:], "last_decisions": decisions[-20:],
        "rules_fired_last_run": (last_run or {}).get("rules_fired", []),
        "nlv": nlv if nlv is not None else "missing",
    }


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>US Trend Desk</title>
<style>body{font:14px system-ui,sans-serif;margin:24px;color:#111}h1{font-size:20px}h2{font-size:16px;margin-top:28px}
table{border-collapse:collapse;margin:8px 0}td,th{border:1px solid #ccc;padding:4px 8px;text-align:left}
.k{display:inline-block;margin-right:24px}.st{font-weight:700}svg{border:1px solid #ddd}</style></head><body>
<h1>US Trend Desk (paper)</h1><div id="hdr"></div>
<h2>Participation (test trades excluded)</h2><div id="participation"></div>
<h2>Test trades</h2><div id="tests"></div>
<h2>Equity and drawdown</h2><svg id="eq" width="720" height="180"></svg><svg id="dd" width="720" height="100"></svg>
<h2>Daily NLV (broker close)</h2><div id="nlv"></div><div id="sharpe"></div>
<h2>Metrics</h2><div id="met"></div><h2>Exposure (% equity)</h2><div id="exp"></div>
<h2>Open positions (R)</h2><div id="pos"></div><h2>Rule breaches</h2><div id="br"></div>
<h2>Last 20 decisions</h2><div id="dec"></div>
<script id="data" type="application/json">__DATA__</script>
<script>
const D=JSON.parse(document.getElementById('data').textContent);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const f=v=>typeof v==='number'?v.toFixed(2):esc(v);
function table(rows,cols){if(!rows.length)return'<p>none</p>';return'<table><tr>'+cols.map(c=>'<th>'+esc(c)+'</th>').join('')+'</tr>'+rows.map(r=>'<tr>'+cols.map(c=>'<td>'+f(r[c]??'')+'</td>').join('')+'</tr>').join('')+'</table>'}
function line(id,ys,inv){const s=document.getElementById(id),w=+s.getAttribute('width'),h=+s.getAttribute('height');if(ys.length<2){s.innerHTML='<text x="8" y="20">missing: fewer than two points</text>';return}
const lo=Math.min(...ys),hi=Math.max(...ys),sp=(hi-lo)||1;const pts=ys.map((y,i)=>[8+i*(w-16)/(ys.length-1),inv?8+(y-lo)/sp*(h-16):h-8-(y-lo)/sp*(h-16)]);
s.innerHTML='<polyline fill="none" stroke="'+(inv?'#c33':'#36c')+'" stroke-width="2" points="'+pts.map(p=>p.join(',')).join(' ')+'"/>'}
document.getElementById('hdr').innerHTML='<span class="k">as of '+esc(D.as_of)+'</span><span class="k st">control: '+esc(D.control_state)+'</span><span class="k">heat '+f(D.heat_pct)+'% / '+f(D.heat_limit_pct)+'%</span><span class="k">risk multiplier '+f(D.risk_multiplier)+'</span>';
const P=D.participation;
document.getElementById('participation').textContent='Distinct tickers traded: '+P.count+' / '+P.target+'; '+(P.distinct_tickers??[]).join(', ')+'; test trades: '+P.test_trade_count+(P.warning?' — PARTICIPATION warning': '')+(P.reason?' — missing: '+P.reason:'');
document.getElementById('tests').innerHTML=table(P.test_trades,['session_date','trade_id','ticker','side','filled_qty','fill_price','test_fire']);
line('eq',D.equity_curve.map(p=>p.equity));line('dd',D.equity_curve.map(p=>p.dd_pct),true);
document.getElementById('met').innerHTML=table([D.metrics],Object.keys(D.metrics));
const N=D.nlv;
document.getElementById('nlv').innerHTML=N==='missing'?'<p>missing: nlv.json not built yet</p>':table(N.sessions,['session_date','nlv','status','after_close','captured_sgt']);
document.getElementById('sharpe').textContent=N==='missing'?'':('Sharpe: daily mean '+f(N.sharpe.mean)+', daily sd '+f(N.sharpe.sd)+' over '+N.sharpe.n+' returns; annualised '+f(N.sharpe.sharpe_annualised)+' (mean/sd*sqrt(252)); missing sessions: '+(N.missing.length?N.missing.join(', '):'none'));
document.getElementById('exp').innerHTML=['market','sector','cluster'].map(k=>'<b>'+k+'</b>'+table(Object.entries(D.exposure_pct[k]).map(([n,v])=>({name:n,pct:v})),['name','pct'])).join('');
document.getElementById('pos').innerHTML=table(D.open_positions,['ticker','shares','entry','stop','last','r']);
document.getElementById('br').innerHTML=table(D.rule_breaches,['ts_sgt','run','ticker','action','rule_fired']);
document.getElementById('dec').innerHTML=table(D.last_decisions,['ts_sgt','run','ticker','action','technical_score','shares','price','rule_fired']);
</script></body></html>"""


def render(data: dict) -> str:
    payload = json.dumps(data, default=str).replace("</", "<\\/")
    return PAGE.replace("__DATA__", payload)


def _display(data):
    if isinstance(data, str):
        return data[:2048] + " [display shortened; full text in data.json]" if len(data) > 2048 else data
    if isinstance(data, dict):
        return {key: _display(value) for key, value in data.items()}
    if isinstance(data, list):
        return [_display(value) for value in data]
    return data


def _pages(data: dict) -> list[dict]:
    if len(render(data).encode("utf-8")) <= MEMORY_FILE_BYTES - 1024:
        return [data]
    collections = [(data, key) for key in ("equity_curve", "rule_breaches", "last_decisions", "open_positions")]
    collections.append((data["participation"], "test_trades"))
    splittable = [(parent, key) for parent, key in collections if len(parent[key]) > 1]
    if not splittable:
        raise MissingData("dashboard display exceeds page capacity")
    parent, key = max(splittable, key=lambda item: len(json.dumps(item[0][item[1]]).encode("utf-8")))
    midpoint = len(parent[key]) // 2
    pages = []
    for values in (parent[key][:midpoint], parent[key][midpoint:]):
        part = copy.deepcopy(data)
        target = part["participation"] if parent is data["participation"] else part
        target[key] = values
        pages.extend(_pages(part))
    return pages


def write(data: dict, out_dir: Path = DASHBOARD_DIR) -> None:
    out_dir = Path(out_dir)
    pages = _pages(_display(data))
    write_json(out_dir / "data.json", data)
    for index, page in enumerate(pages):
        links = []
        if index:
            previous = "index.html" if index == 1 else f"page-{index:06d}.html"
            links.append(f'<a href="{previous}">Previous</a>')
        if index + 1 < len(pages):
            links.append(f'<a href="page-{index + 2:06d}.html">Next</a>')
        nav = (f'<nav>Page {index + 1} of {len(pages)} — ' + " | ".join(links)
               + " — display only; full records in data.json and journal segments.</nav>")
        text = render(page).replace("<h1>", nav + "<h1>", 1)
        name = "index.html" if index == 0 else f"page-{index + 1:06d}.html"
        write_text(out_dir / name, text)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy", default=str(STRATEGY_PATH))
    p.add_argument("--risk", default=str(RISK_PATH))
    p.add_argument("--tickers", default=None, help="unused filter kept for a uniform skill interface")
    p.add_argument("--state-dir", default=str(STATE_DIR))
    p.add_argument("--logs-dir", default=str(LOGS_DIR))
    p.add_argument("--out-dir", default=str(DASHBOARD_DIR))
    args = p.parse_args(argv)
    config = load_config(args.strategy, args.risk)
    state = Path(args.state_dir)
    ledger = read_json(state / "ledger.json", default={"positions": []})
    quotes = read_json(DATA_DIR / "cache" / "quotes.json", default={"quotes": {}}).get("quotes", {})
    control = (state / "CONTROL.md").read_text(encoding="utf-8").strip() if (state / "CONTROL.md").exists() else "missing"
    runs = read_json(state / "runs.json", default=[])
    nlv = read_json(state / "nlv.json", default={}) or None
    data = build(config, ledger, quotes, control, Path(args.logs_dir), runs[-1] if runs else None, nlv)
    write(data, Path(args.out_dir))
    print(f"wrote {html.escape(str(Path(args.out_dir) / 'index.html'))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
