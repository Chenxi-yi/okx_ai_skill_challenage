#!/usr/bin/env python3
"""
dashboard.py — OKX Quant Trading Dashboard
Serves a Plotly.js frontend with live + backtest data.

Usage:
    python3 dashboard.py            # http://localhost:8080
    python3 dashboard.py --port 9000 --open
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

BASE_DIR   = Path(__file__).resolve().parent
LOGS_DIR   = BASE_DIR / "logs"
STATIC_DIR = BASE_DIR / "dashboard"

# Cache backtest result so repeated page loads don't re-run it
_backtest_cache: Dict[str, Any] = {}
_backtest_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Data readers
# ---------------------------------------------------------------------------

def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text()) if path.exists() else None
    except Exception:
        return None


def read_csv_as_dicts(path: Path) -> List[Dict]:
    if not path.exists():
        return []
    try:
        with open(path) as f:
            reader = csv.DictReader(f)
            return list(reader)
    except Exception:
        return []


def read_jsonl_tail(path: Path, n: int = 50) -> List[Dict]:
    if not path.exists():
        return []
    try:
        lines = path.read_text().splitlines()
        return [json.loads(l) for l in lines[-n:] if l.strip()]
    except Exception:
        return []


def api_live(_qs: Dict) -> Dict:
    summary  = read_json(LOGS_DIR / "summary.json") or {}
    hb       = read_json(LOGS_DIR / "heartbeat.json") or {}
    pid_file = BASE_DIR / "control" / "trading.pid"
    pid_raw  = pid_file.read_text().strip() if pid_file.exists() else None
    alive = False
    if pid_raw:
        try:
            os.kill(int(pid_raw), 0)
            alive = True
        except Exception:
            pass
    return {"summary": summary, "heartbeat": hb, "daemon_alive": alive}


def api_performance(qs: Dict) -> List[Dict]:
    pid = qs.get("portfolio", [None])[0]
    rows = read_csv_as_dicts(LOGS_DIR / "performance.csv")
    if pid:
        rows = [r for r in rows if r.get("portfolio_id") == pid]
    return rows


def api_trades(qs: Dict) -> List[Dict]:
    pid   = qs.get("portfolio", [None])[0]
    limit = int(qs.get("limit", ["200"])[0])
    rows  = read_csv_as_dicts(LOGS_DIR / "trades.csv")
    if pid:
        rows = [r for r in rows if r.get("portfolio_id") == pid]
    return rows[-limit:]


def api_signals(qs: Dict) -> List[Dict]:
    pid   = qs.get("portfolio", ["daily_combined"])[0]
    limit = int(qs.get("limit", ["30"])[0])
    return read_jsonl_tail(LOGS_DIR / "signals" / f"{pid}.jsonl", limit)


def api_risk(_qs: Dict) -> Dict:
    """Risk matrix: per-portfolio CB, vol regime, correlation, exposure, drawdown."""
    summary = read_json(LOGS_DIR / "summary.json") or {}
    portfolios = summary.get("portfolios", {})
    result = {}
    for pid, snap in portfolios.items():
        risk = snap.get("risk", {})
        result[pid] = {
            "nav":          snap.get("nav", 0),
            "capital":      snap.get("capital", 0),
            "pnl_pct":      snap.get("pnl_pct", 0),
            "drawdown_pct": snap.get("drawdown_pct", 0),
            "peak_nav":     snap.get("peak_nav", 0),
            "gross_exp":    snap.get("gross_exp", 0),
            "net_exp":      snap.get("net_exp", 0),
            "long_exposure": snap.get("long_exposure", 0),
            "short_exposure": snap.get("short_exposure", 0),
            "n_positions":  snap.get("n_positions", 0),
            "cb_state":     risk.get("cb", "NORMAL"),
            "vol_regime":   risk.get("vol", "MEDIUM"),
            "risk_scalar":  risk.get("scalar", 1.0),
            "total_fees":   snap.get("total_fees", 0),
        }

    # Also collect recent risk events from portfolio JSONL
    risk_events = []
    for pid in portfolios:
        events = read_jsonl_tail(LOGS_DIR / f"{pid}.jsonl", 100)
        for e in events:
            if e.get("event") in ("risk_check", "rebalance"):
                r = e.get("risk", {})
                if r:
                    risk_events.append({
                        "ts":        e.get("ts", ""),
                        "portfolio": pid,
                        "cb":        r.get("circuit_breaker_state", r.get("cb", "")),
                        "vol":       r.get("vol_regime", r.get("vol", "")),
                        "scalar":    r.get("combined_scalar", r.get("scalar", 1.0)),
                        "dd_pct":    r.get("drawdown_pct", e.get("drawdown_pct", 0)),
                        "action":    e.get("action", r.get("action", "")),
                    })
    risk_events.sort(key=lambda x: x.get("ts", ""), reverse=True)

    return {"portfolios": result, "events": risk_events[:50]}


def api_account(_qs: Dict) -> Dict:
    """Live account data from OKX — balance + positions. Competition-focused."""
    result = {"balance": {}, "positions": [], "error": None}

    # Balance
    try:
        r = subprocess.run(
            ["python3", str(BASE_DIR / ".." / ".claude" / "tools" / "check_balance.py"), "--json"],
            capture_output=True, text=True, timeout=15, cwd=str(BASE_DIR),
        )
        if r.returncode == 0 and r.stdout.strip():
            result["balance"] = json.loads(r.stdout)
    except Exception as e:
        result["error"] = f"balance: {e}"

    # Positions
    try:
        r = subprocess.run(
            ["python3", str(BASE_DIR / ".." / ".claude" / "tools" / "check_positions.py"), "--json"],
            capture_output=True, text=True, timeout=15, cwd=str(BASE_DIR),
        )
        if r.returncode == 0 and r.stdout.strip():
            result["positions"] = json.loads(r.stdout)
    except Exception as e:
        result["error"] = (result.get("error") or "") + f" positions: {e}"

    # Custom strategy status from logs — legacy top-level + session-based
    strategies = {}
    for name in ("elite_flow",):
        logfile = LOGS_DIR / f"{name}.log"
        if logfile.exists():
            lines = logfile.read_text().splitlines()
            strategies[name] = {
                "log_lines": len(lines),
                "last_line": lines[-1] if lines else "",
                "modified": datetime.fromtimestamp(logfile.stat().st_mtime, tz=timezone.utc).isoformat(),
            }
    # Session-based logs (all strategies under SessionDaemon)
    sessions_dir = LOGS_DIR / "sessions"
    if sessions_dir.exists():
        for session_dir in sorted(sessions_dir.iterdir()):
            if session_dir.is_dir():
                logfile = session_dir / "strategy.log"
                if logfile.exists():
                    try:
                        lines = logfile.read_text().splitlines()
                        strategies[session_dir.name] = {
                            "log_lines": len(lines),
                            "last_line": lines[-1] if lines else "",
                            "modified": datetime.fromtimestamp(
                                logfile.stat().st_mtime, tz=timezone.utc
                            ).isoformat(),
                        }
                    except Exception:
                        pass
    result["custom_strategies"] = strategies

    return result


def api_model_signals(qs: Dict) -> Dict:
    """Read custom strategy logs (elite_flow) + portfolio signal logs."""
    limit = int(qs.get("limit", ["100"])[0])
    result = {}

    # Custom strategy logs — scan session directories + legacy top-level logs
    log_sources: Dict[str, Path] = {}

    # Session-based logs (logs/sessions/<id>/strategy.log)
    sessions_dir = LOGS_DIR / "sessions"
    if sessions_dir.exists():
        for session_dir in sorted(sessions_dir.iterdir()):
            if session_dir.is_dir():
                logfile = session_dir / "strategy.log"
                if logfile.exists():
                    log_sources[session_dir.name] = logfile

    # Legacy top-level logs (logs/elite_flow.log)
    for name in ("elite_flow",):
        logfile = LOGS_DIR / f"{name}.log"
        if logfile.exists() and name not in log_sources:
            log_sources[name] = logfile

    for name, logfile in log_sources.items():
        try:
            lines = logfile.read_text().splitlines()
            entries = []
            for line in lines[-limit:]:
                if not line.strip():
                    continue
                entry = {"raw": line}
                parts = line.split("] ", 1)
                if len(parts) >= 2:
                    ts_level = parts[0]
                    entry["message"] = parts[1]
                    if "[" in ts_level:
                        ts_part, level_part = ts_level.rsplit("[", 1)
                        entry["ts"] = ts_part.strip()
                        entry["level"] = level_part.strip()
                raw = line.lower()
                if "signal=" in raw or "conviction=" in raw or "best=" in raw:
                    entry["type"] = "signal"
                elif "placed" in raw or "order" in raw:
                    entry["type"] = "order"
                elif "stop" in raw or "exit" in raw or "closed" in raw:
                    entry["type"] = "exit"
                elif "reconcile" in raw:
                    entry["type"] = "reconcile"
                elif "error" in raw or "fail" in raw:
                    entry["type"] = "error"
                else:
                    entry["type"] = "info"
                entries.append(entry)
            result[name] = entries
        except Exception:
            result[name] = []

    # Portfolio signal logs (bar-based strategies)
    sig_dir = LOGS_DIR / "signals"
    if sig_dir.exists():
        for f in sig_dir.glob("*.jsonl"):
            pid = f.stem
            entries = read_jsonl_tail(f, min(limit, 30))
            # Flatten signal data for display
            flat = []
            for e in entries:
                rec = {
                    "ts":     e.get("ts", ""),
                    "type":   "rebalance",
                    "n_raw":  e.get("n_raw_signals", 0),
                    "n_final": e.get("n_final_positions", 0),
                }
                # Top signals
                fw = e.get("final_weights", {})
                if fw:
                    top = sorted(fw.items(), key=lambda x: abs(x[1]), reverse=True)[:5]
                    rec["top_signals"] = {k: round(v, 4) for k, v in top}
                # Sleeve breakdown
                sleeves = e.get("sleeves", {})
                rec["sleeves"] = {
                    sl: {"n_long": d.get("n_long", 0), "n_short": d.get("n_short", 0)}
                    for sl, d in sleeves.items() if not d.get("error")
                }
                # Risk state
                risk = e.get("risk", {})
                if risk:
                    rec["risk"] = {
                        "cb": risk.get("circuit_breaker_state", ""),
                        "vol": risk.get("vol_regime", ""),
                        "scalar": risk.get("combined_scalar", 1.0),
                    }
                flat.append(rec)
            result[f"portfolio_{pid}"] = flat

    return result


def api_backtest(qs: Dict) -> Dict:
    global _backtest_cache
    profile = qs.get("profile", ["daily"])[0]
    force   = qs.get("force", ["0"])[0] == "1"
    key     = profile

    with _backtest_lock:
        if not force and key in _backtest_cache:
            return _backtest_cache[key]

    try:
        result = subprocess.run(
            [sys.executable, "run_backtest.py",
             "--engine", "unified",
             "--profile", profile,
             "--quick-test",
             "--no-plot"],
            cwd=str(BASE_DIR),
            capture_output=True, text=True, timeout=180,
        )
        # Parse metrics lines from stdout
        metrics_raw = {}
        nav_data: List[Dict] = []
        for line in result.stdout.splitlines():
            if "│" in line or "─" in line or "═" in line:
                continue
            if "%" in line or "$" in line or "." in line:
                parts = [p.strip() for p in line.strip().split() if p.strip()]
                if len(parts) >= 2:
                    k = " ".join(parts[:-1])
                    v = parts[-1]
                    metrics_raw[k] = v

        # Also get performance CSV written during backtest (if any temp output)
        perf = read_csv_as_dicts(LOGS_DIR / "performance.csv")
        nav_data = [
            {"ts": r["ts"], "nav": float(r["nav"]), "portfolio": r["portfolio_id"]}
            for r in perf if r.get("nav")
        ]

        out = {
            "profile": profile,
            "stdout": result.stdout[-3000:],
            "nav_data": nav_data,
            "ran_at": datetime.now(timezone.utc).isoformat(),
            "error": result.stderr[-1000:] if result.returncode != 0 else None,
        }
        with _backtest_lock:
            _backtest_cache[key] = out
        return out
    except Exception as e:
        return {"error": str(e), "profile": profile}


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

def api_bills(qs: Dict) -> List[Dict]:
    """Fetch live fill history from OKX for all traded instruments."""
    instruments = qs.get("instId", [])
    if not instruments:
        instruments = [
            "BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP",
            "BNB-USDT-SWAP", "ADA-USDT-SWAP", "AVAX-USDT-SWAP",
        ]

    CT_VAL = {
        "BTC-USDT-SWAP": 0.01, "ETH-USDT-SWAP": 0.1, "SOL-USDT-SWAP": 1.0,
        "BNB-USDT-SWAP": 0.01, "ADA-USDT-SWAP": 100.0, "AVAX-USDT-SWAP": 1.0,
    }

    all_fills: List[Dict] = []
    for inst in instruments:
        try:
            r = subprocess.run(
                ["okx", "--profile", "demo", "--json", "swap", "fills", "--instId", inst],
                capture_output=True, text=True, timeout=15,
            )
            if r.returncode == 0 and r.stdout.strip():
                import json as _json
                fills = _json.loads(r.stdout)
                for f in (fills if isinstance(fills, list) else []):
                    # Convert epoch ms to ISO
                    ts_ms = int(f.get("ts") or f.get("fillTime") or 0)
                    ts_iso = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).isoformat() if ts_ms else ""
                    fill_px = float(f.get("fillPx", 0) or 0)
                    fill_sz = float(f.get("fillSz", 0) or 0)
                    ct_val = CT_VAL.get(f.get("instId", ""), 1.0)
                    notional = fill_sz * ct_val * fill_px

                    all_fills.append({
                        "time":       ts_iso,
                        "instId":     f.get("instId", ""),
                        "side":       f.get("side", ""),
                        "fillPx":     fill_px,
                        "fillSz":     fill_sz,
                        "notional":   round(notional, 2),
                        "fee":        float(f.get("fee", 0) or 0),
                        "pnl":        float(f.get("fillPnl", 0) or 0),
                        "ordId":      f.get("ordId", ""),
                        "tag":        f.get("tag", ""),
                    })
        except Exception:
            pass

    # Sort by time descending (newest first)
    all_fills.sort(key=lambda x: x.get("time", ""), reverse=True)
    return all_fills


def api_nav_history(_qs: Dict) -> List[Dict]:
    """NAV history — prefer yolo orchestrator state, fall back to nav_history.jsonl."""
    # Try yolo orchestrator first (it tracks per-slot nav_history)
    yolo = read_json(LOGS_DIR / "yolo_orchestrator.json")
    if yolo and yolo.get("slots"):
        slots_with_history = [
            s for s in yolo["slots"]
            if s.get("nav_history") and s.get("status") in ("running", "succeeded", "drained")
        ]
        if slots_with_history:
            # Merge all slot timelines into {ts -> {slot_id: nav}} entries
            ts_map: Dict[str, Dict[str, float]] = {}
            for slot in slots_with_history:
                key = f"slot_{slot.get('id', '?')}"
                for pt in slot["nav_history"]:
                    ts = pt.get("ts", "")
                    if ts not in ts_map:
                        ts_map[ts] = {}
                    ts_map[ts][key] = pt.get("nav", 0)

            # Build sorted rows, forward-filling missing slots
            sorted_ts = sorted(ts_map.keys())
            slot_keys = sorted({k for m in ts_map.values() for k in m})
            last_vals = {k: 0.0 for k in slot_keys}
            rows = []
            for ts in sorted_ts:
                entry = {"ts": ts}
                for k in slot_keys:
                    if k in ts_map[ts]:
                        last_vals[k] = ts_map[ts][k]
                    entry[k] = last_vals[k]
                entry["total"] = round(sum(entry[k] for k in slot_keys), 2)
                rows.append(entry)
            return rows[-2000:]

    # Fallback to session daemon's nav_history.jsonl
    nav_path = LOGS_DIR / "nav_history.jsonl"
    return read_jsonl_tail(nav_path, n=2000)


def api_nav_events(_qs: Dict) -> List[Dict]:
    """Extract trade events + capital deployments from yolo orchestrator for chart annotations."""
    yolo = read_json(LOGS_DIR / "yolo_orchestrator.json")
    if not yolo:
        return []

    events: List[Dict] = []
    for slot in yolo.get("slots", []):
        sid = slot.get("id", "?")
        status = slot.get("status", "")
        if status not in ("running", "succeeded", "drained"):
            continue

        started = slot.get("started_at")
        round_margins = [50, 100, 200, 400]
        trades = slot.get("trades", [])
        close_trades = [t for t in trades if t.get("action") == "close"]
        pos = slot.get("current_position")
        current_round = slot.get("round", 1)
        nh = slot.get("nav_history", [])

        def find_nav_jump(after_ts: str, threshold: float, positive_only: bool = False) -> str:
            """Find the nav_history timestamp where NAV jumps by >= threshold after after_ts."""
            for i in range(1, len(nh)):
                if nh[i]["ts"] < after_ts:
                    continue
                delta = nh[i].get("nav", 0) - nh[i-1].get("nav", 0)
                if positive_only and delta < threshold:
                    continue
                if not positive_only and abs(delta) < threshold:
                    continue
                return nh[i]["ts"]
            return after_ts

        # Round 1 capital at slot start
        if started:
            events.append({
                "ts": started,
                "type": "capital",
                "label": f"Slot {sid}: +${round_margins[0]} deployed",
                "color": "#58a6ff",
            })

        # For each closed trade: infer entry before it, then exit, then top-up for next round
        for trade in close_trades:
            ts = trade.get("ts")
            if not ts:
                continue
            inst = trade.get("inst_id", "").replace("-USDT-SWAP", "")
            side = trade.get("side", "?")
            pnl = trade.get("pnl", 0)
            reason = trade.get("reason", "")
            rd = trade.get("round", 1)

            # Infer entry time — round 1 at start, later rounds at positive NAV jump (capital injection)
            if rd == 1:
                entry_ts = started
            else:
                prev = [t for t in close_trades if t.get("round", 1) < rd]
                prev_ts = prev[-1].get("ts", started) if prev else started
                entry_ts = find_nav_jump(prev_ts, 10, positive_only=True)

            events.append({
                "ts": entry_ts,
                "type": "entry",
                "label": f"Slot {sid}: {side} {inst}",
                "color": "#3fb950" if side == "long" else "#f85149",
            })

            pnl_str = f"+${pnl:.1f}" if pnl >= 0 else f"-${abs(pnl):.1f}"
            events.append({
                "ts": ts,
                "type": "exit",
                "label": f"Slot {sid}: exit {inst} {pnl_str} ({reason})",
                "color": "#3fb950" if pnl >= 0 else "#f85149",
            })

            # Capital top-up for next round — align to actual positive NAV jump
            next_margin_idx = rd
            if next_margin_idx < len(round_margins) and next_margin_idx < current_round:
                jump_ts = find_nav_jump(ts, round_margins[next_margin_idx] * 0.5, positive_only=True)
                events.append({
                    "ts": jump_ts,
                    "type": "capital",
                    "label": f"Slot {sid}: top-up +${round_margins[next_margin_idx]}",
                    "color": "#58a6ff",
                })

        # Current open position entry — align to NAV jump after last close
        if pos and pos.get("inst_id"):
            inst = pos["inst_id"].replace("-USDT-SWAP", "")
            side = pos.get("side", "?")
            lev = pos.get("leverage", "?")
            if close_trades:
                entry_ts = find_nav_jump(close_trades[-1].get("ts", started), 10, positive_only=True)
            else:
                entry_ts = started
            events.append({
                "ts": entry_ts,
                "type": "entry",
                "label": f"Slot {sid}: {side} {inst} {lev}x",
                "color": "#3fb950" if side == "long" else "#f85149",
            })

        # Slot finished
        finished = slot.get("finished_at")
        if finished and status == "succeeded":
            total_pnl = slot.get("total_pnl", 0)
            pnl_str = f"+${total_pnl:.1f}" if total_pnl >= 0 else f"-${abs(total_pnl):.1f}"
            events.append({
                "ts": finished,
                "type": "slot_done",
                "label": f"Slot {sid}: done {pnl_str}",
                "color": "#3fb950" if total_pnl >= 0 else "#f85149",
            })

    events.sort(key=lambda x: x.get("ts", ""))
    return events


CT_VAL_MAP = {
    "BTC-USDT-SWAP": 0.01, "ETH-USDT-SWAP": 0.1, "SOL-USDT-SWAP": 1.0,
    "BNB-USDT-SWAP": 0.01, "ADA-USDT-SWAP": 100.0, "AVAX-USDT-SWAP": 1.0,
    "THETA-USDT-SWAP": 10.0, "DOGE-USDT-SWAP": 1000.0,
}
ROUND_MARGINS = [50, 100, 200, 400]


def api_yolo(_qs: Dict) -> Dict:
    """YOLO orchestrator state for the /yolo dashboard page."""
    data = read_json(LOGS_DIR / "yolo_orchestrator.json") or {
        "updated_at": None, "total_budget": 10000, "total_deployed": 0,
        "total_succeeded": 0, "total_drained": 0, "total_running": 0,
        "total_pending": 10, "overall_roi_pct": 0, "overall_pnl": 0,
        "overall_invested": 0, "slots": [],
    }
    # Backfill margin/fees on trades missing them
    for slot in data.get("slots", []):
        for t in slot.get("trades", []):
            if t.get("margin") is not None:
                continue
            inst = t.get("inst_id", "")
            ct_val = CT_VAL_MAP.get(inst, 1.0)
            sz = t.get("capital_deployed", 0)
            rd = t.get("round", 1)
            lev = t.get("leverage") or 50  # default
            # Infer entry price from PnL and round margin
            margin_budget = ROUND_MARGINS[rd - 1] if rd <= len(ROUND_MARGINS) else 50
            entry_px = (sz * ct_val) and (margin_budget * lev) / (sz * ct_val) if sz * ct_val else 0
            notional = sz * ct_val * entry_px if entry_px else margin_budget * lev
            margin = notional / lev if lev else 0
            fee_est = notional * 0.0005 * 2
            t["leverage"] = lev
            t["margin"] = round(margin, 2)
            t["fee_est"] = round(fee_est, 4)
    return data


ROUTES = {
    "/api/yolo":           api_yolo,
    "/api/live":           api_live,
    "/api/account":        api_account,
    "/api/performance":    api_performance,
    "/api/trades":         api_trades,
    "/api/signals":        api_signals,
    "/api/risk":           api_risk,
    "/api/model_signals":  api_model_signals,
    "/api/backtest":       api_backtest,
    "/api/bills":          api_bills,
    "/api/nav_history":    api_nav_history,
    "/api/nav_events":     api_nav_events,
}


class Handler(BaseHTTPRequestHandler):

    def do_GET(self):
        parsed = urlparse(self.path)
        path   = parsed.path.rstrip("/") or "/"
        qs     = parse_qs(parsed.query)

        # API routes
        if path in ROUTES:
            data = ROUTES[path](qs)
            body = json.dumps(data, default=str).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
            return

        # Static files
        if path == "/":
            static = STATIC_DIR / "index.html"
        elif path == "/yolo":
            static = STATIC_DIR / "yolo.html"
        else:
            static = STATIC_DIR / path.lstrip("/")

        if static.exists() and static.is_file():
            ct = {
                ".html": "text/html",
                ".js":   "application/javascript",
                ".css":  "text/css",
            }.get(static.suffix, "application/octet-stream")
            body = static.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *_):
        pass  # suppress access log


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()

    url = f"http://localhost:{args.port}"
    print(f"Dashboard → {url}  (Ctrl+C to stop)")

    if args.open:
        subprocess.Popen(["open", url])

    HTTPServer(("", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
