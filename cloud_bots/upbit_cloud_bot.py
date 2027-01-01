#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""업비트 모의 자동매매 — GitHub Actions 클라우드 봇 (Python 표준 라이브러리만 사용).

피클 크레딧이 소진돼 미니앱 서버 봇이 멈춰도, 집 PC가 꺼져 있어도 24시간 돌아가는 백업 봇.
실제 업비트 주문은 절대 하지 않는다 — 업비트 public 시세로만 가상 체결.

규칙 (미니앱 paper_bot / 집 PC 1초 봇과 동일):
  · 최대 2코인, 슬롯 50% 풀매수(총자산 기준 복리)
  · 손절 -2.0% · 1차 익절 +4.5%(1/3) · 2차 익절 +9.0%(남은 절반 → 1/3) · 3차 고점 대비 -2.0% 트레일링
  · 1차 익절 후 본전 스탑(평단×1.001 = 본전+0.1% 수수료 버퍼) · 과열 2/4↑ & +2%↑ 조기 익절 · 손절 코인 30분 진입 쿨타임
  · 3연속 손절 서킷브레이커: 최근 SELL 3건이 모두 손실이면 마지막 손절로부터 2시간 신규 진입 차단(보유 종목 청산은 계속)
  · 24h 거래대금 500억↑ · 단가 100원↑ · 스테이블코인 제외
  · 신규 진입을 건너뛴 사유는 한 줄 JSON(entry_skip)으로 항상 출력

안전장치:
  · upbit_state.json 의 source 가 "pc_1s_daemon" 이고 updatedAt 이 2시간 이내면 → 집 PC 장부를 존중하고
    아무 매매도 하지 않는다(로그에 상태 요약만). PC가 꺼져 2시간 넘게 갱신이 없으면 클라우드 봇이 인수.
  · 디스코드 알림은 DISCORD_WEBHOOK_URL 환경변수(Secret)로만 전송하며, 체결 즉시 최우선 발송한다.

실행:
  python3 cloud_bots/upbit_cloud_bot.py           # 실제 상태 갱신(+알림)
  python3 cloud_bots/upbit_cloud_bot.py --dry-run # 상태 저장·알림 없이 시뮬레이션
"""
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from cloud_common import (  # noqa: E402
    KST, REPO_ROOT, emit, fmt_money, fmt_price, fmt_qty, http_json, load_json,
    now_kst, parse_kst, save_json_atomic,
)
import discord_notify as dn  # noqa: E402

UPBIT = "https://api.upbit.com/v1"
STATE_PATH = os.environ.get("UPBIT_STATE_FILE") or os.path.join(REPO_ROOT, "upbit_state.json")
BOT_LABEL = "☁️ 업비트 클라우드봇"
PC_DAEMON_FRESH_SEC = 7200

SEED_CASH = 10_000_000.0
MIN_ORDER_WON = 5_000
MAX_POSITIONS = 999  # 종목 수 무제한 (현금 남는 만큼 진입)
SLOT_PCT = 0.20      # 1종목당 총자산 20%

TP1_PCT = 4.5
TP2_PCT = 9.0
TRAIL_DROP_PCT = 2.0
BREAKEVEN_STOP_MULT = 1.001   # 1차 익절 후 본전 스탑 바닥 = 평단 × 1.001 (본전 + 0.1% 수수료 버퍼)
SL_PCT = -2.0
SL_COOLDOWN_SEC = 1800

# 서킷브레이커 — 최근 SELL 3건이 연속 손실이면 마지막 손절 시각부터 2시간 신규 진입 차단
CIRCUIT_BREAKER_LOSSES = 3
CIRCUIT_BREAKER_COOLDOWN_SEC = 7200

# 사고팔기 직전 예비 알림 (동일 종목·종류 30분 중복 방지)
PREALERT_COOLDOWN_SEC = 1800
PREALERT_SL_PCT = -1.3
PREALERT_TP1_NEAR_PCT = 4.0

MIN_24H_VOL_KRW = 50_000_000_000   # 24시간 거래대금 500억 원 이상
MIN_COIN_PRICE = 100.0             # 단가 100원 이상

STABLECOINS = {
    "KRW-USDT", "KRW-USDC", "KRW-RLUSD", "KRW-USD1", "KRW-USDE",
    "KRW-DAI", "KRW-TUSD", "KRW-FDUSD", "KRW-PYUSD", "KRW-USDS", "KRW-EURC",
}


# ─── 업비트 공개 API ─────────────────────────────────────────────────────────
def get_krw_markets():
    """{market: korean_name} — KRW 마켓 전체."""
    data = http_json(f"{UPBIT}/market/all?is_details=false", timeout=10)
    out = {}
    for m in data or []:
        code = str(m.get("market", ""))
        if code.startswith("KRW-"):
            out[code] = m.get("korean_name", code.replace("KRW-", ""))
    return out


def fetch_tickers(markets):
    """{market: ticker dict}. 80개씩 끊어 호출(업비트 제한)."""
    out = {}
    mk = [m for m in markets if m]
    for i in range(0, len(mk), 80):
        chunk = ",".join(mk[i:i + 80])
        try:
            rows = http_json(f"{UPBIT}/ticker?markets={chunk}", timeout=8)
            for r in rows or []:
                out[r["market"]] = r
        except Exception as e:  # noqa: BLE001
            print(f"[warn] ticker 조회 실패 {chunk[:40]}: {str(e)[:100]}", flush=True)
    return out


def fetch_day_candles(market, count=70):
    """일봉 오름차순(과거→현재)."""
    raw = http_json(f"{UPBIT}/candles/days?market={market}&count={count}", timeout=8)
    rows = []
    for it in reversed(raw or []):
        rows.append({
            "date": str(it.get("candle_date_time_kst", ""))[:10],
            "open": float(it.get("opening_price", 0) or 0),
            "high": float(it.get("high_price", 0) or 0),
            "low": float(it.get("low_price", 0) or 0),
            "close": float(it.get("trade_price", 0) or 0),
            "volume": float(it.get("candle_acc_trade_volume", 0) or 0),
            "value": float(it.get("candle_acc_trade_price", 0) or 0),
        })
    return rows


# ─── 지표 (순수 파이썬) ──────────────────────────────────────────────────────
def _sma(arr, n):
    out = [None] * len(arr)
    s = 0.0
    for i, v in enumerate(arr):
        s += v
        if i >= n:
            s -= arr[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def _rsi(closes, n=14):
    out = [None] * len(closes)
    if len(closes) < n + 1:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        if d >= 0:
            gains += d
        else:
            losses -= d
    ag, al = gains / n, losses / n
    out[n] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(0.0, d)) / n
        al = (al * (n - 1) + max(0.0, -d)) / n
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def _bb_pctb(closes, n=20, k=2.0):
    out = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        win = closes[i - n + 1:i + 1]
        m = sum(win) / n
        sd = (sum((x - m) ** 2 for x in win) / n) ** 0.5
        u, lo = m + k * sd, m - k * sd
        out[i] = ((closes[i] - lo) / (u - lo) * 100.0) if (u - lo) > 0 else 50.0
    return out


def _stoch_k(highs, lows, closes, n=14, s=3):
    raw = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        hh = max(highs[i - n + 1:i + 1])
        ll = min(lows[i - n + 1:i + 1])
        raw[i] = ((closes[i] - ll) / (hh - ll) * 100.0) if hh > ll else 50.0
    out = [None] * len(closes)
    for i in range(n - 1 + s - 1, len(closes)):
        vals = [raw[j] for j in range(i - s + 1, i + 1) if raw[j] is not None]
        if vals:
            out[i] = sum(vals) / len(vals)
    return out


def _cci(highs, lows, closes, n=20):
    tp = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(len(closes))]
    out = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        win = tp[i - n + 1:i + 1]
        m = sum(win) / n
        md = sum(abs(x - m) for x in win) / n
        out[i] = ((tp[i] - m) / (0.015 * md)) if md > 0 else 0.0
    return out


def _round_price(p):
    if p >= 10000:
        return round(p)
    if p >= 100:
        return round(p, 1)
    if p >= 1:
        return round(p, 2)
    return round(p, 4)


# ─── 매매 규칙 (순수 함수 — 단위 테스트 대상) ────────────────────────────────
def is_tp1_done(pos):
    """1차 익절 완료 여부 — tp1Done 플래그 또는 sellStage >= 1."""
    return bool(pos.get("tp1Done")) or int(pos.get("sellStage", 0) or 0) >= 1


def breakeven_stop_price(avg, pos):
    """본전 스탑 바닥가(avg × 1.001). 1차 익절 전이면 None(미적용)."""
    if not is_tp1_done(pos):
        return None
    return float(avg) * BREAKEVEN_STOP_MULT


def evaluate_sell_rule(price, avg, qty, s_stage, tp1_done, trail_dd, sell_hits, peak=0.0):
    """보유 종목 청산 판정(순수 함수).

    반환: {rule, sell_qty, close_all, new_s_stage, reason}
    청산 규칙 우선순위:
      1) 본전 스탑 — 1차 익절 완료(tp1Done 또는 sellStage>=1) 후 price <= avg×1.001 이면 전량 청산
      2) 트레일링(2차 후 고점 대비 -2.0%) → 3) 원칙 칼손절(-2.0%) → 4) 과열 조기익절 → 5) 2차 분할 → 6) 1차 분할
    """
    pnl_pct = ((price / avg) - 1.0) * 100.0 if avg > 0 else 0.0
    armed = bool(tp1_done) or int(s_stage) >= 1
    if armed and avg > 0 and price <= avg * BREAKEVEN_STOP_MULT:
        return {
            "rule": "breakeven_stop", "sell_qty": qty, "close_all": True, "new_s_stage": int(s_stage),
            "reason": f"본전 스탑 청산 ({pnl_pct:+.2f}% · 평단×{BREAKEVEN_STOP_MULT:.3f} 이탈)",
        }
    if s_stage >= 2 and trail_dd <= -TRAIL_DROP_PCT:
        return {
            "rule": "trailing", "sell_qty": qty, "close_all": True, "new_s_stage": 3,
            "reason": f"트레일링 스탑 익절 ({pnl_pct:+.2f}%, 고점 {peak:,.1f} 대비 {trail_dd:+.2f}%)",
        }
    if pnl_pct <= SL_PCT:
        return {
            "rule": "stop_loss", "sell_qty": qty, "close_all": True, "new_s_stage": int(s_stage),
            "reason": f"원칙 칼손절 ({pnl_pct:+.2f}%)",
        }
    if sell_hits >= 2 and pnl_pct > 2.0 and s_stage < 2:
        return {
            "rule": "overheat_tp", "sell_qty": qty, "close_all": True, "new_s_stage": 3,
            "reason": f"과열 {sell_hits}/4 조기 익절 ({pnl_pct:+.2f}%)",
        }
    if s_stage == 1 and pnl_pct >= TP2_PCT:
        return {
            "rule": "tp2", "sell_qty": qty * 0.5, "close_all": False, "new_s_stage": 2,
            "reason": f"2차 분할 익절 1/3 ({pnl_pct:+.2f}% · 3차 트레일링 활성)",
        }
    if s_stage == 0 and pnl_pct >= TP1_PCT:
        return {
            "rule": "tp1", "sell_qty": qty / 3.0, "close_all": False, "new_s_stage": 1,
            "reason": f"1차 분할 익절 1/3 ({pnl_pct:+.2f}%)",
        }
    return {
        "rule": None, "sell_qty": 0.0, "close_all": False,
        "new_s_stage": int(s_stage), "reason": None,
    }


_TIMELBL_RE = re.compile(r"^(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})$")


def log_ts_seconds(log, now_dt=None):
    """로그 시각을 epoch 초로. ts(ms 또는 초) 우선, 없으면 'M/D HH:MM'(KST) 파싱. 실패 시 None."""
    if not isinstance(log, dict):
        return None
    ts = log.get("ts")
    if ts not in (None, ""):
        try:
            v = float(ts)
            return v / 1000.0 if v > 1e11 else v
        except (TypeError, ValueError):
            pass
    m = _TIMELBL_RE.match(str(log.get("time") or "").strip())
    if not m:
        return None
    mo, da, hh, mm = map(int, m.groups())
    now_dt = now_dt or now_kst()
    year = now_dt.year - (1 if mo > now_dt.month else 0)  # 12월→1월 연도 넘김 보정
    try:
        return datetime(year, mo, da, hh, mm, tzinfo=KST).timestamp()
    except ValueError:
        return None


def circuit_breaker_status(logs, now_ts, now_dt=None):
    """3연속 손절 서킷브레이커.

    logs 는 최신순. SELL 로그만 추려 최근 3건이 모두 pnl < 0 이면
    마지막 손절 로그 시각 + 2시간까지 신규 진입을 차단한다(보유 종목 청산은 별도로 계속).
    """
    sells = [l for l in (logs or []) if isinstance(l, dict) and l.get("side") == "SELL"]
    streak = 0
    for l in sells:
        try:
            pnl = float(l.get("pnl", 0) or 0)
        except (TypeError, ValueError):
            break
        if pnl < 0:
            streak += 1
        else:
            break
    base = {"active": False, "reason": None, "streak": streak, "until": None,
            "latestLossTs": None, "retryAfterSec": 0}
    recent = sells[:CIRCUIT_BREAKER_LOSSES]
    if len(recent) < CIRCUIT_BREAKER_LOSSES or streak < CIRCUIT_BREAKER_LOSSES:
        return base
    ts_list = [t for t in (log_ts_seconds(l, now_dt) for l in recent) if t is not None]
    if not ts_list:
        return base  # 시각을 알 수 없으면 차단하지 않는다
    latest = max(ts_list)
    until = latest + CIRCUIT_BREAKER_COOLDOWN_SEC
    if now_ts < until:
        return {"active": True, "reason": "circuit_breaker_cooling", "streak": streak,
                "until": until, "latestLossTs": latest, "retryAfterSec": round(until - now_ts)}
    return {**base, "until": until, "latestLossTs": latest}


def log_entry_skip(reason, **detail):
    """신규 진입을 건너뛴 이유를 한 줄 JSON으로 남긴다."""
    payload = {"event": "entry_skip", "reason": reason}
    payload.update({k: v for k, v in detail.items() if v is not None})
    print(json.dumps(payload, ensure_ascii=False), flush=True)
    return payload


def overheat_hits(rows):
    """과열 4지표 (미니앱 업비트 _analyze_coin 과 동일 기준): RSI≥70 · %B≥90 · %K≥80 · CCI≥100."""
    if not rows or len(rows) < 25:
        return 0, ""
    closes = [r["close"] for r in rows]
    highs = [r["high"] for r in rows]
    lows = [r["low"] for r in rows]
    r_val = _rsi(closes, 14)[-1]
    b_val = _bb_pctb(closes, 20, 2.0)[-1]
    s_val = _stoch_k(highs, lows, closes, 14, 3)[-1]
    c_val = _cci(highs, lows, closes, 20)[-1]
    r_val = 50.0 if r_val is None else r_val
    b_val = 50.0 if b_val is None else b_val
    s_val = 50.0 if s_val is None else s_val
    c_val = 0.0 if c_val is None else c_val
    hits = int(r_val >= 70) + int(b_val >= 90) + int(s_val >= 80) + int(c_val >= 100)
    return hits, f"RSI {r_val:.0f} / %B {b_val:.0f} / %K {s_val:.0f} / CCI {c_val:.0f}"


# ─── 스크리너 (미니앱 _run_screener 이식) ────────────────────────────────────
def run_screener():
    names = get_krw_markets()
    all_mkts = list(names.keys())
    tickers = []
    for i in range(0, len(all_mkts), 80):
        chunk = ",".join(all_mkts[i:i + 80])
        try:
            tickers.extend(http_json(f"{UPBIT}/ticker?markets={chunk}", timeout=8) or [])
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 스크리너 ticker 실패: {str(e)[:90]}", flush=True)
    tickers.sort(key=lambda x: x.get("acc_trade_price_24h", 0) or 0, reverse=True)
    top = [
        t for t in tickers
        if t.get("market") not in STABLECOINS and float(t.get("trade_price") or 0) >= 10
    ][:20]

    def eval_one(t):
        mkt = t["market"]
        try:
            time.sleep(0.15)
            rows = fetch_day_candles(mkt, 70)
            if len(rows) < 25:
                return None
            closes = [r["close"] for r in rows]
            highs = [r["high"] for r in rows]
            lows = [r["low"] for r in rows]
            vols = [r["volume"] for r in rows]
            ma20 = _sma(closes, 20)[-1] or closes[-1]
            ma60 = _sma(closes, 60)[-1] or ma20
            pctb = _bb_pctb(closes, 20, 2.0)[-1]
            rsi_v = _rsi(closes, 14)[-1]
            st_v = _stoch_k(highs, lows, closes, 14, 3)[-1]
            cc_v = _cci(highs, lows, closes, 20)[-1]
            pctb = 50.0 if pctb is None else pctb
            rsi_v = 50.0 if rsi_v is None else rsi_v
            st_v = 50.0 if st_v is None else st_v
            cc_v = 0.0 if cc_v is None else cc_v
            v_avg = sum(vols[-21:-1]) / 20.0 if len(vols) >= 21 else vols[-1]
            vr = (vols[-1] / v_avg) if v_avg > 0 else 1.0
            price = float(t.get("trade_price", closes[-1]))
            chg = float(t.get("signed_change_rate", 0) or 0) * 100.0
            val_eok = float(t.get("acc_trade_price_24h", 0) or 0) / 1e8
            hi20 = max(highs[-20:])
            lo20 = min(lows[-20:])
            pos20 = ((price - lo20) / max(1e-9, hi20 - lo20)) * 100.0
            dist20 = ((price / ma20) - 1.0) * 100.0

            p_hits = sum([rsi_v <= 38, pctb <= 20, st_v <= 25, cc_v <= -90])
            pb_hits = sum([price >= ma60 * 0.98, ma20 >= ma60 * 0.99, 36 <= rsi_v <= 62, -6 <= dist20 <= 6])
            bo_hits = sum([2.5 <= chg <= 15.0, vr >= 1.3, pos20 >= 70, 52 <= rsi_v <= 68])
            overheated = (rsi_v >= 70) or (chg >= 18.0)

            return {
                "market": mkt,
                "symbol": mkt.replace("KRW-", ""),
                "name": names.get(mkt, mkt),
                "price": _round_price(price),
                "ratio": round(chg, 2),
                "val24Eok": round(val_eok, 1),
                "rsi": round(rsi_v, 1),
                "volRatio": round(vr, 2),
                "pos20": round(pos20, 0),
                "panicHits": p_hits,
                "pullbackHits": 0 if (rsi_v >= 68 or chg >= 15.0) else pb_hits,
                "boHits": 0 if overheated else bo_hits,
                "overheated": overheated,
            }
        except Exception:  # noqa: BLE001
            return None

    items = []
    with ThreadPoolExecutor(max_workers=2) as ex:
        for res in ex.map(eval_one, top):
            if res:
                items.append(res)

    panic = sorted([x for x in items if x["panicHits"] >= 2], key=lambda x: (-x["panicHits"], x["rsi"]))[:8]
    pullback = sorted([x for x in items if x["pullbackHits"] >= 3], key=lambda x: (-x["pullbackHits"], -x["val24Eok"]))[:8]
    breakout = sorted([x for x in items if x["boHits"] >= 2 and not x.get("overheated")], key=lambda x: (-x["boHits"], -x["val24Eok"]))[:8]

    return {
        "scanned": len(items),
        "modes": {
            "panic": {"title": "패닉 과매도 (역발상)", "items": panic},
            "pullback": {"title": "정배열 눌림 (스윙)", "items": pullback},
            "breakout": {"title": "거래대금 돌파 (모멘텀)", "items": breakout},
        },
    }


# ─── 상태 ────────────────────────────────────────────────────────────────────
def load_state():
    st = load_json(STATE_PATH)
    if not isinstance(st, dict):
        st = {}
    st.setdefault("seedCash", SEED_CASH)
    st.setdefault("cash", SEED_CASH)
    st.setdefault("positions", {})
    st.setdefault("logs", [])
    st.setdefault("mode", "breakout")
    st.setdefault("slCooldown", {})
    return st


def main():
    dry_run = "--dry-run" in sys.argv
    force_takeover = "--force-takeover" in sys.argv
    now = now_kst()
    now_ts = now.timestamp()
    time_lbl = f"{now.month}/{now.day} {now.strftime('%H:%M')}"

    st = load_state()
    seed_cash = float(st.get("seedCash") or SEED_CASH)
    cash = float(st.get("cash", SEED_CASH))
    positions = dict(st.get("positions") or {})
    logs = list(st.get("logs") or [])
    sl_cd = dict(st.get("slCooldown") or {})
    pre_sent = dict(st.get("prealertSent") or {})
    mode = str(st.get("mode") or "breakout")
    if mode not in ("panic", "pullback", "breakout"):
        mode = "breakout"

    state_dirty = False
    trades = []
    notice_results = []

    def portfolio_eval(price_map):
        ev = 0.0
        rows = []
        for mk, p in positions.items():
            px = float(price_map.get(mk) or p.get("avg") or 0)
            qty = float(p.get("qty") or 0)
            avg = float(p.get("avg") or 0)
            ev += qty * px
            rows.append({
                "market": mk, "symbol": p.get("symbol", mk.replace("KRW-", "")), "name": p.get("name", mk),
                "qty": round(qty, 6), "avg": round(avg, 2), "price": px,
                "buyStage": p.get("buyStage", 1), "sellStage": p.get("sellStage", 0),
                "pnl": round((px - avg) * qty),
                "pnlPct": round(((px / avg) - 1.0) * 100.0, 2) if avg > 0 else 0.0,
            })
        total = cash + ev
        ret = ((total / seed_cash) - 1.0) * 100.0 if seed_cash > 0 else 0.0
        return total, ret, rows

    def save_state():
        st["seedCash"] = seed_cash
        st["cash"] = round(cash)
        st["positions"] = positions
        st["logs"] = logs[:300]
        st["slCooldown"] = {k: v for k, v in sl_cd.items() if float(v) > now_ts - 86400}
        st["prealertSent"] = pre_sent
        st["mode"] = mode
        st["updatedAt"] = now.strftime("%Y-%m-%d %H:%M:%S")
        st["source"] = "github_actions"
        st["engine"] = "cloud_bots/upbit_cloud_bot.py"
        save_json_atomic(STATE_PATH, st)

    def send_alerts(batch, price_map):
        """체결 알림을 즉시(블로킹 없이 순서대로) 전송한다."""
        if not batch:
            return
        total, ret, _ = portfolio_eval(price_map)
        footer = (f"현금 `{fmt_money(round(cash))}` · 총자산 `{fmt_money(round(total))}` "
                  f"({ret:+.2f}%) · ☁️ GitHub Actions")
        for t in batch:
            ok, res = dn.notify_trade(
                BOT_LABEL, t["side"], t.get("name", ""), t.get("symbol") or str(t.get("market", "")).replace("KRW-", ""),
                t.get("qty", 0), t.get("price", 0), currency="KRW", stage=t.get("stage", ""),
                pnl=t.get("pnl"), pnl_pct=t.get("pnlPct"), cost=t.get("cost"),
                reason=t.get("reason", ""), footer=footer, dry_run=dry_run, log_label="upbit-cloud",
            )
            notice_results.append({"ok": ok, "result": res, "side": t["side"], "symbol": t.get("symbol")})

    def try_prealert(key, text):
        if now_ts - float(pre_sent.get(key, 0)) < PREALERT_COOLDOWN_SEC:
            return False
        pre_sent[key] = now_ts
        ok, res = dn.send(dn.compose_prealert(BOT_LABEL, text), dry_run=dry_run, label="upbit-cloud")
        notice_results.append({"ok": ok, "result": res, "prealert": key})
        return bool(ok)

    # ── 0) 집 PC 1초 봇 장부 존중 ─────────────────────────────────────────
    src = st.get("source")
    upd = parse_kst(st.get("updatedAt"))
    age_sec = (now - upd).total_seconds() if upd else None
    if (src == "pc_1s_daemon" and age_sec is not None and -300 <= age_sec <= PC_DAEMON_FRESH_SEC
            and not force_takeover):
        price_map = {}
        if positions:
            ticks = fetch_tickers(list(positions.keys()))
            price_map = {m: float((ticks.get(m) or {}).get("trade_price", 0) or 0) for m in positions}
        total, ret, pos_rows = portfolio_eval(price_map)
        emit({
            "ok": True, "skipped": "pc_daemon_fresh", "dry_run": dry_run,
            "source": src, "pc_updated_at": st.get("updatedAt"), "age_sec": round(age_sec),
            "time": now.strftime("%Y-%m-%d %H:%M"), "cash": round(cash), "total": round(total),
            "totalReturnPct": round(ret, 2), "positions": pos_rows, "trades": [],
        })
        return

    if st.get("paused") is True:
        emit({"ok": True, "skipped": "paused", "time": now.strftime("%Y-%m-%d %H:%M"), "trades": []})
        return
    if st.get("autoOn") is False and not dry_run:
        emit({"ok": True, "skipped": "auto_off", "time": now.strftime("%Y-%m-%d %H:%M"),
              "cash": round(cash), "positions": len(positions), "trades": []})
        return

    # ── 1) 보유 종목 관리 (손절·분할익절·트레일링·조기익절·예비알림) ────────
    price_map = {}
    if positions:
        ticks = fetch_tickers(list(positions.keys()))
        for m in positions:
            price_map[m] = float((ticks.get(m) or {}).get("trade_price", 0) or 0)

    phase1_trades = []
    for mkt, pos in list(positions.items()):
        price = float(price_map.get(mkt) or 0)
        if price <= 0:
            t2 = fetch_tickers([mkt])
            price = float((t2.get(mkt) or {}).get("trade_price", 0) or 0)
        if price <= 0:
            print(f"[warn] 현재가 조회 실패 {mkt} — 이번 주기 건너뜀", flush=True)
            continue
        price_map[mkt] = price

        try:
            rows = fetch_day_candles(mkt, 120)
            sell_hits, oh_detail = overheat_hits(rows)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 지표 조회 실패 {mkt}: {str(e)[:90]}", flush=True)
            sell_hits, oh_detail = 0, ""

        avg = float(pos.get("avg") or 0)
        qty = float(pos.get("qty") or 0)
        b_stage = int(pos.get("buyStage", 1))
        s_stage = int(pos.get("sellStage", 0))
        sym = pos.get("symbol", mkt.replace("KRW-", ""))
        pnl_pct = ((price / avg) - 1.0) * 100.0 if avg > 0 else 0.0

        peak = max(float(pos.get("peakPrice", 0) or 0), price)
        if peak != float(pos.get("peakPrice", 0) or 0):
            pos["peakPrice"] = peak
            state_dirty = True
        trail_dd = ((price / peak) - 1.0) * 100.0 if peak > 0 else 0.0

        # ⚡ 사고팔기 직전 예비 알림
        if pnl_pct <= PREALERT_SL_PCT and pnl_pct > SL_PCT:
            try_prealert(f"pre_sl_{mkt}",
                         f"예비 손절 · {pos['name']}({sym}) 현재 {pnl_pct:+.2f}% @ {fmt_price(price)} "
                         f"| {SL_PCT:+.1f}% 손절선 접근 중!")
        elif s_stage == 0 and PREALERT_TP1_NEAR_PCT <= pnl_pct < TP1_PCT:
            try_prealert(f"pre_tp1_{mkt}",
                         f"예비 익절 · {pos['name']}({sym}) 현재 {pnl_pct:+.2f}% @ {fmt_price(price)} "
                         f"| +{TP1_PCT:.1f}% 1차 익절 접근 중!")
        elif s_stage < 2 and 2.0 < pnl_pct < PREALERT_TP1_NEAR_PCT and sell_hits >= 1:
            try_prealert(f"pre_oh_{mkt}",
                         f"예비 조기익절 · {pos['name']}({sym}) 현재 {pnl_pct:+.2f}% @ {fmt_price(price)} "
                         f"| 과열 {sell_hits}/4 ({oh_detail})")

        decision = evaluate_sell_rule(price, avg, qty, s_stage, is_tp1_done(pos), trail_dd, sell_hits, peak=peak)
        sell_qty = decision["sell_qty"]
        sell_reason = decision["reason"]
        new_s_stage = decision["new_s_stage"]
        close_all = decision["close_all"]
        if decision["rule"] == "tp2":
            pos["peakPrice"] = price

        if sell_qty > 0:
            sell_qty = min(sell_qty, qty)
            proceed = sell_qty * price
            pnl_won = (price - avg) * sell_qty
            cash += proceed
            trade = {
                "side": "SELL", "stage": "전량" if close_all else f"{new_s_stage}차",
                "market": mkt, "symbol": sym, "name": pos.get("name", mkt), "qty": round(sell_qty, 6),
                "price": price, "pnl": round(pnl_won), "pnlPct": round(pnl_pct, 2), "reason": sell_reason,
            }
            trades.append(trade)
            phase1_trades.append(trade)
            sell_tag = "익절" if pnl_won > 0 else ("손절" if pnl_won < 0 else "본전")
            logs.insert(0, {
                "side": "SELL", "market": mkt, "symbol": sym, "name": pos.get("name", mkt),
                "qty": sell_qty, "price": price, "avg": avg, "pnl": round(pnl_won),
                "pnlPct": round(pnl_pct, 2), "tag": sell_tag, "reason": sell_reason,
                "time": time_lbl, "auto": True, "ts": int(now_ts * 1000),
            })
            if "손절" in str(sell_reason):
                sl_cd[mkt] = now_ts + SL_COOLDOWN_SEC
            if close_all or (qty - sell_qty) * price < 1000:
                del positions[mkt]
            else:
                pos["qty"] = qty - sell_qty
                pos["sellStage"] = new_s_stage
                if new_s_stage >= 1:
                    pos["tp1Done"] = True   # 1차 익절 완료 → 다음 주기부터 본전 스탑(avg×1.001) 무장
                positions[mkt] = pos
            state_dirty = True
            continue

        positions[mkt] = pos

    # 매도 체결 → 상태 저장 → 디스코드 즉시 전송 (느린 스크리너보다 먼저!)
    if phase1_trades:
        if not dry_run:
            save_state()
        send_alerts(phase1_trades, price_map)

    # ── 2) 신규 진입 (종목 수 무제한, 슬롯 20% · 3연속 손절 서킷브레이커) ────
    screener_info = {}
    phase2_trades = []
    entry_skips = []
    cb = circuit_breaker_status(logs, now_ts, now)
    if cb["active"]:
        entry_skips.append(log_entry_skip(
            "circuit_breaker_cooling", streak=cb["streak"], retryAfterSec=cb["retryAfterSec"],
            until=datetime.fromtimestamp(cb["until"], KST).strftime("%Y-%m-%d %H:%M:%S")))
    elif len(positions) >= MAX_POSITIONS:
        entry_skips.append(log_entry_skip("max_positions", positions=len(positions), maxPositions=MAX_POSITIONS))
    elif cash < MIN_ORDER_WON:
        entry_skips.append(log_entry_skip("low_cash", cash=round(cash), minOrder=MIN_ORDER_WON))
    else:
        scr = None
        try:
            scr = run_screener()
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 스크리너 실패: {str(e)[:120]}", flush=True)
        if not scr:
            entry_skips.append(log_entry_skip("screener_unavailable", mode=mode))
        if scr:
            md = (scr.get("modes") or {}).get(mode) or {}
            cands = md.get("items") or []
            screener_info = {"scanned": scr.get("scanned"), "mode": mode,
                             "candidates": [f"{c['symbol']}({c.get('boHits' if mode == 'breakout' else ('panicHits' if mode == 'panic' else 'pullbackHits'))}/4)" for c in cands]}
            hits_key = {"panic": "panicHits", "pullback": "pullbackHits", "breakout": "boHits"}[mode]
            if not cands:
                entry_skips.append(log_entry_skip("no_candidates", mode=mode))
            for c in cands:
                sym_c = c.get("symbol", str(c.get("market", "")).replace("KRW-", ""))
                if len(positions) >= MAX_POSITIONS:
                    entry_skips.append(log_entry_skip("max_positions", symbol=sym_c, positions=len(positions), maxPositions=MAX_POSITIONS))
                    break
                if cash < MIN_ORDER_WON:
                    entry_skips.append(log_entry_skip("low_cash", symbol=sym_c, cash=round(cash), minOrder=MIN_ORDER_WON))
                    break
                mkt = c["market"]
                if mkt in positions:
                    entry_skips.append(log_entry_skip("already_holding", symbol=sym_c))
                    continue
                if mkt in STABLECOINS:
                    entry_skips.append(log_entry_skip("stablecoin", symbol=sym_c))
                    continue
                price = float(c.get("price") or 0)
                if price < MIN_COIN_PRICE:
                    entry_skips.append(log_entry_skip("price_too_low", symbol=sym_c, price=price, minPrice=MIN_COIN_PRICE))
                    continue
                if float(c.get("val24Eok", 0) or 0) * 1e8 < MIN_24H_VOL_KRW:
                    entry_skips.append(log_entry_skip("low_volume", symbol=sym_c, val24Eok=c.get("val24Eok")))
                    continue
                if float(sl_cd.get(mkt, 0) or 0) > now_ts:
                    entry_skips.append(log_entry_skip("sl_cooldown", symbol=sym_c, remainSec=round(float(sl_cd.get(mkt, 0) or 0) - now_ts)))
                    continue
                if mode in ("breakout", "pullback") and (
                        float(c.get("rsi", 50)) >= 75 or float(c.get("ratio", 0)) >= 18.0):
                    entry_skips.append(log_entry_skip("overheated_filter", symbol=sym_c, rsi=c.get("rsi"), ratio=c.get("ratio")))
                    continue

                est_total = cash + sum(float(p.get("qty", 0)) * float(p.get("avg", 0)) for p in positions.values())
                slot = max(MIN_ORDER_WON * 2, round(est_total * SLOT_PCT))
                budget = min(cash, slot)
                if budget < MIN_ORDER_WON:
                    entry_skips.append(log_entry_skip("low_cash", symbol=sym_c, cash=round(cash), minOrder=MIN_ORDER_WON))
                    break
                qty = budget / price
                cash -= budget
                sym = c.get("symbol", mkt.replace("KRW-", ""))
                reason = f"1차 분할 매수 · {md.get('title', mode)} {c.get(hits_key, 0)}/4"
                # ⚡ 선행 매매용 60초 사전 예고 알림 (실제 모의 진입 1분 전에 디스코드 먼저 발송)
                pre_buy_ok = try_prealert(
                    f"pre_buy_{mkt}",
                    f"예비 매수 · {c.get('name', mkt)}({sym}) @ {fmt_price(price)} | 60초 뒤 모의 진입 예정 ({reason})",
                )
                if pre_buy_ok and not dry_run:
                    time.sleep(60)
                pos_obj = {
                    "market": mkt, "symbol": sym, "name": c.get("name", mkt),
                    "qty": qty, "avg": price, "peakPrice": price,
                    "buyStage": 1, "sellStage": 0, "enteredAt": now.strftime("%Y-%m-%d %H:%M"),
                }
                positions[mkt] = pos_obj
                price_map[mkt] = price
                trade = {
                    "side": "BUY", "stage": "1차", "market": mkt, "symbol": sym, "name": c.get("name", mkt),
                    "qty": round(qty, 6), "price": price, "cost": round(budget), "reason": reason,
                }
                trades.append(trade)
                phase2_trades.append(trade)
                logs.insert(0, {
                    "side": "BUY", "market": mkt, "symbol": sym, "name": c.get("name", mkt),
                    "qty": qty, "price": price, "time": time_lbl, "auto": True,
                    "reason": reason, "ts": int(now_ts * 1000),
                })
                state_dirty = True

    if phase2_trades:
        if not dry_run:
            save_state()
        send_alerts(phase2_trades, price_map)

    # ── 3) 상태 저장 (peakPrice 갱신, 예비알림 기록 등) ────────────────────
    if state_dirty and not dry_run and not (phase1_trades or phase2_trades):
        save_state()

    # ── 4) 포트폴리오 평가 & 요약 ─────────────────────────────────────────
    total, ret, pos_rows = portfolio_eval(price_map)
    n_sent = sum(1 for r in notice_results if r.get("ok"))
    n_fail = sum(1 for r in notice_results if not r.get("ok"))
    result = {
        "ok": True, "dry_run": dry_run, "time": now.strftime("%Y-%m-%d %H:%M"), "mode": mode,
        "source": "github_actions", "cash": round(cash), "total": round(total),
        "totalReturnPct": round(ret, 2), "trades": trades, "positions": pos_rows,
        "screener": screener_info,
        "circuitBreaker": {"active": cb["active"], "streak": cb["streak"],
                           "retryAfterSec": cb["retryAfterSec"]},
        "entrySkips": entry_skips,
        "discord": {"configured": dn.is_configured(), "sent": n_sent, "not_sent": n_fail},
    }
    emit(result)


if __name__ == "__main__":
    main()
