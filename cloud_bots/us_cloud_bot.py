#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""미장 모의 자동매매 — GitHub Actions 클라우드 봇 (Python 표준 라이브러리만 사용).

미국 장 시간(ET 09:30~16:00)에 도는 모의 자동매매. 실제 주문 없음.
KIWOOM_MOCK_APP_KEY/SECRET 이 있으면 키움 모의투자 해외계좌(61121230) 주문 연동(지정가),
없어도 Yahoo Finance 공개 시세로 가상 체결 + 디스코드 알림이 동작한다.

규칙 (미니앱 work/us-stock-radar/us_bot.py 와 동일):
  · 기준 시드 $170,000 · 최대 2종목 · 슬롯 50% 풀매수(총자산 복리)
  · 손절 -1.0% · 1차 익절 +1.5%(1/3) · 2차 +3.0%(절반 → 3차 트레일링) · 고점 대비 -1.0% 트레일링 · 1차 후 본전 +0.2%
  · 장 마감 15:35~15:59 ET 전량 청산 · 모멘텀 상위 종목 1차 진입 (유니버스 8종목)
  · 주말 · 미국 공휴일 · 장외 시간은 자동 스킵

실행:
  python3 cloud_bots/us_cloud_bot.py            # 실제 상태 갱신(+알림)
  python3 cloud_bots/us_cloud_bot.py --dry-run  # 상태 저장·알림 없이 시뮬레이션
"""
import json
import os
import sys
import time
from datetime import timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from cloud_common import (  # noqa: E402
    UTC, emit, fmt_money, http_json, load_json, now_kst, now_utc, save_json_atomic,
)
import discord_notify as dn  # noqa: E402
import kiwoom_mock_lite as kw  # noqa: E402

STATE_PATH = os.environ.get("US_STATE_FILE") or os.path.join(os.path.dirname(HERE), "us_state.json")
BOT_LABEL = "☁️ 미장 클라우드봇"

SEED_USD = 170000.0
MAX_POSITIONS = 2
SLOT_PCT = 0.50
TRANCHE_RATIOS = (1.0, 0.0)

BUY2_PCT = -0.5
TP1_PCT = 1.5
TP2_PCT = 3.0
TP3_PCT = 4.5
TRAIL_DROP_PCT = 1.0
SL_PCT = -1.0
BREAKEVEN_PCT = 0.2

UNIVERSE = [
    ("NVDA", "ND", "엔비디아"),
    ("TSLA", "ND", "테슬라"),
    ("TQQQ", "ND", "나스닥3배"),
    ("PLTR", "ND", "팔란티어"),
    ("AMD", "ND", "AMD"),
    ("SOXL", "NA", "반도체3배"),
    ("META", "ND", "메타"),
    ("COIN", "ND", "코인베이스"),
]

# 2027년 미국 증시 휴장일 (NYSE/Nasdaq). 주말은 별도 판정.
US_HOLIDAYS = {
    "2027-01-01",   # New Year's Day
    "2027-01-18",   # Martin Luther King Jr. Day
    "2027-02-15",   # Presidents' Day
    "2027-03-26",   # Good Friday
    "2027-05-31",   # Memorial Day
    "2027-06-18",   # Juneteenth (observed)
    "2027-07-05",   # Independence Day (observed)
    "2027-09-06",   # Labor Day
    "2027-11-25",   # Thanksgiving Day
    "2027-12-24",   # Christmas Day (observed)
}

try:
    from zoneinfo import ZoneInfo
    ET_TZ = ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001
    ET_TZ = None


def _et_now(now_utc):
    if ET_TZ is not None:
        return now_utc.astimezone(ET_TZ)
    # tzdata 없을 때: 표준시(EST, UTC-5) 기준 근사 (여름에는 1시간 어긋남)
    return now_utc - timedelta(hours=5)


def us_market_state(now_utc):
    """(개장 여부, 마감청산 창 여부) — ET 09:30~16:00, 마감 15:35~15:59."""
    et = _et_now(now_utc)
    if et.weekday() >= 5:
        return False, False, f"weekend:{et.strftime('%Y-%m-%d')}"
    day = et.strftime("%Y-%m-%d")
    if day in US_HOLIDAYS:
        return False, False, f"us_holiday:{day}"
    hm = et.hour * 100 + et.minute
    eod = 1535 <= hm <= 1559
    opened = 930 <= hm <= 1600
    if not opened:
        return False, False, f"outside_us_session:{hm:04d} ET"
    return True, eod, f"open:{hm:04d} ET"


# ─── 시세 ────────────────────────────────────────────────────────────────────
def _parse_price(raw):
    if raw is None or raw == "":
        return 0.0
    try:
        return abs(float(str(raw).replace(",", "").strip()))
    except Exception:
        return 0.0


def _yahoo_quote(code):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}?interval=1d&range=5d"
    d = http_json(url, timeout=8)
    res = ((d.get("chart") or {}).get("result") or [None])[0]
    if not res:
        raise ValueError("yahoo empty")
    meta = res.get("meta") or {}
    price = float(meta.get("regularMarketPrice") or 0)
    closes = []
    try:
        q = (res.get("indicators") or {}).get("quote") or [{}]
        closes = [float(c) for c in (q[0].get("close") or []) if c is not None]
    except Exception:
        closes = []
    if price <= 0 and closes:
        price = closes[-1]
    prev = closes[-2] if len(closes) >= 2 else float(meta.get("chartPreviousClose") or 0)
    flu = ((price / prev) - 1.0) * 100.0 if prev > 0 else 0.0
    return price, round(flu, 2)


def get_quote(code, stex, label="", cli=None):
    """키움(있으면) → Yahoo Finance 공개 시세 순서로 현재가 조회."""
    if cli is not None:
        try:
            d = cli.us_quote(code, stex)
            cur = _parse_price(d.get("cur_prc"))
            if cur > 0:
                rt_raw = str(d.get("prdy_ctrt") or d.get("flu_rt") or "0").replace("+", "").replace("%", "").strip()
                try:
                    flu = float(rt_raw)
                except Exception:
                    flu = 0.0
                return {"code": code, "stex": stex, "name": label or d.get("stk_nm") or code,
                        "price": cur, "flu_rt": flu, "src": "kiwoom"}
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 키움 시세 실패 {code}: {kw.clean_msg(e, 70)} — Yahoo 로 대체", flush=True)
    price, flu = _yahoo_quote(code)
    return {"code": code, "stex": stex, "name": label or code, "price": price, "flu_rt": flu, "src": "yahoo"}


def _calc_slot(cash, positions):
    est_total = cash + sum(int(p["qty"]) * float(p["avg"]) for p in positions.values())
    return max(50.0, est_total * SLOT_PCT)


def _place_limit(cli, side, stex, code, qty, price, dry_run=False):
    """키움 모의 주문(지정가 trde_tp=00). 키 없음/dry-run 이면 가상 체결."""
    uv = f"{price:.2f}"
    if cli is None or dry_run:
        return {"ok": True, "virtual": True, "ord_uv": uv}
    try:
        res = cli.us_order(side, stex, code, qty, price)
        time.sleep(1.3)
        return {
            "ok": str(res.get("return_code")) == "0", "ord_no": res.get("ord_no"), "ord_uv": uv,
            "return_code": res.get("return_code"), "return_msg": kw.clean_msg(res.get("return_msg"), 80),
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "ord_uv": uv, "error": kw.clean_msg(e, 120)}


def load_state():
    st = load_json(STATE_PATH)
    if not isinstance(st, dict):
        st = {}
    st.setdefault("seedUsd", SEED_USD)
    st.setdefault("cash", SEED_USD)
    st.setdefault("positions", {})
    st.setdefault("logs", [])
    return st


def main():
    dry_run = "--dry-run" in sys.argv
    now = now_kst()
    now_utc_dt = now_utc()
    time_lbl = f"{now.month}/{now.day} {now.strftime('%H:%M')}"

    opened, is_eod, market_note = us_market_state(now_utc_dt)
    if not opened and not dry_run:
        emit({"ok": True, "skipped": market_note, "time": now.strftime("%Y-%m-%d %H:%M"), "trades": []})
        return

    st = load_state()
    if st.get("paused") is True:
        emit({"ok": True, "skipped": "paused", "time": now.strftime("%Y-%m-%d %H:%M"), "trades": []})
        return
    if st.get("autoOn", True) is False and not dry_run:
        emit({"ok": True, "skipped": "auto_off", "time": now.strftime("%Y-%m-%d %H:%M"), "trades": []})
        return

    seed_usd = float(st.get("seedUsd") or SEED_USD)
    cash = float(st.get("cash", SEED_USD))
    positions = dict(st.get("positions") or {})
    logs = list(st.get("logs") or [])
    trades = []
    notice_results = []
    price_map = {}
    state_dirty = False

    cli = None
    if kw.has_keys():
        try:
            cli = kw.KiwoomLite()
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 키움 클라이언트 초기화 실패: {str(e)[:80]}", flush=True)
            cli = None

    def evaluate_total():
        ev = 0.0
        for cd, p in positions.items():
            px = float(price_map.get(cd, p.get("avg", 0)) or 0)
            ev += px * int(p.get("qty", 0))
        total = cash + ev
        ret = ((total / seed_usd) - 1.0) * 100.0 if seed_usd else 0.0
        return total, ret

    def save_state():
        st["seedUsd"] = seed_usd
        st["cash"] = round(cash, 2)
        st["positions"] = positions
        st["logs"] = logs[:80]
        st["updatedAt"] = now.strftime("%Y-%m-%d %H:%M:%S")
        st["source"] = "github_actions"
        st["engine"] = "cloud_bots/us_cloud_bot.py"
        save_json_atomic(STATE_PATH, st)

    def send_alerts(batch):
        if not batch:
            return
        total, ret = evaluate_total()
        footer = (f"현금 `{fmt_money(cash, 'USD')}` · 총자산 `{fmt_money(total, 'USD')}` "
                  f"({ret:+.2f}%) · ☁️ GitHub Actions")
        for t in batch:
            ok, res = dn.notify_trade(
                BOT_LABEL, t["side"], t.get("name", t.get("code", "")), t.get("code", ""),
                t.get("qty", 0), t.get("price", 0), currency="USD", stage=t.get("stage", ""),
                pnl=t.get("pnl"), pnl_pct=t.get("pnlPct"), cost=t.get("cost"),
                reason=t.get("reason", ""), footer=footer, dry_run=dry_run, log_label="us-cloud",
            )
            notice_results.append({"ok": ok, "result": res, "side": t["side"], "code": t.get("code")})

    # ── 1) 보유 종목 관리 ────────────────────────────────────────────────
    phase1_trades = []
    for code, pos in list(positions.items()):
        try:
            q = get_quote(code, pos.get("stex", "ND"), pos.get("name", code), cli)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 시세 실패 {code}: {str(e)[:90]}", flush=True)
            continue
        price = float(q["price"])
        if price <= 0:
            continue
        price_map[code] = price
        avg = float(pos.get("avg") or 0)
        qty = int(pos.get("qty") or 0)
        b_stage = int(pos.get("buyStage", 1))
        s_stage = int(pos.get("sellStage", 0))
        pnl_pct = ((price / avg) - 1.0) * 100.0 if avg > 0 else 0.0

        if is_eod:
            limit_px = round(price * 0.9985, 2)
            placed = _place_limit(cli, "SELL", pos.get("stex", "ND"), code, qty, limit_px, dry_run=dry_run)
            pnl_usd = round((price - avg) * qty, 2)
            cash += price * qty
            reason = f"미국장 마감 청산 ({pnl_pct:+.2f}%)"
            tr = {"side": "SELL", "stage": "마감청산", "code": code, "name": pos.get("name", code), "qty": qty,
                  "price": price, "pnl": pnl_usd, "pnlPct": round(pnl_pct, 2), "reason": reason, "kiwoom": placed}
            trades.append(tr)
            phase1_trades.append(tr)
            logs.insert(0, {"side": "SELL", "code": code, "qty": qty, "price": price, "pnl": pnl_usd,
                            "pnlPct": round(pnl_pct, 2), "tag": "마감청산", "reason": reason,
                            "time": time_lbl, "kiwoom": placed})
            del positions[code]
            state_dirty = True
            continue

        sell_qty = 0
        sell_reason = None
        new_s = s_stage
        close_all = False
        peak = max(float(pos.get("peakPrice", 0) or 0), price)
        if peak != float(pos.get("peakPrice", 0) or 0):
            pos["peakPrice"] = peak
            state_dirty = True
        trail_dd = ((price / peak) - 1.0) * 100.0 if peak > 0 else 0.0
        if s_stage >= 2 and trail_dd <= -TRAIL_DROP_PCT:
            sell_qty, close_all, new_s = qty, True, 3
            sell_reason = f"트레일링 스탑 익절 ({pnl_pct:+.2f}%, 고점 ${peak:.2f} 대비 {trail_dd:+.2f}%)"
        elif s_stage >= 1 and pnl_pct <= BREAKEVEN_PCT:
            sell_qty, close_all = qty, True
            sell_reason = f"1차 익절 후 본전 사수 ({pnl_pct:+.2f}%)"
        elif pnl_pct <= SL_PCT:
            sell_qty, close_all = qty, True
            sell_reason = f"원칙 칼손절 ({pnl_pct:+.2f}%)"
        elif s_stage == 1 and pnl_pct >= TP2_PCT:
            sell_qty, new_s = max(1, qty // 2), 2
            pos["peakPrice"] = price
            sell_reason = f"2차 분할 익절 ({pnl_pct:+.2f}% · 3차 트레일링 활성)"
        elif s_stage == 0 and pnl_pct >= TP1_PCT:
            sell_qty, new_s = max(1, qty // 3), 1
            sell_reason = f"1차 분할 익절 ({pnl_pct:+.2f}%)"

        if sell_qty > 0:
            sell_qty = min(sell_qty, qty)
            limit_px = round(price * 0.9985, 2)
            placed = _place_limit(cli, "SELL", pos.get("stex", "ND"), code, sell_qty, limit_px, dry_run=dry_run)
            pnl_usd = round((price - avg) * sell_qty, 2)
            cash += price * sell_qty
            tr = {"side": "SELL", "stage": "전량" if close_all else f"{new_s}차", "code": code,
                  "name": pos.get("name", code), "qty": sell_qty, "price": price, "pnl": pnl_usd,
                  "pnlPct": round(pnl_pct, 2), "reason": sell_reason, "kiwoom": placed}
            trades.append(tr)
            phase1_trades.append(tr)
            logs.insert(0, {"side": "SELL", "code": code, "qty": sell_qty, "price": price, "pnl": pnl_usd,
                            "pnlPct": round(pnl_pct, 2), "reason": sell_reason, "time": time_lbl, "kiwoom": placed})
            if close_all or qty - sell_qty <= 0:
                del positions[code]
            else:
                pos["qty"] = qty - sell_qty
                pos["sellStage"] = new_s
                positions[code] = pos
            state_dirty = True
            continue

        # 2차 분할 매수는 비활성(TRANCHE_RATIOS=(1.0, 0.0)) — 원본 us_bot 과 동일하게 1회 풀매수만
        if s_stage == 0 and b_stage < 1 and cash >= price:
            want_add = (b_stage == 1 and pnl_pct <= BUY2_PCT)
            if want_add:
                budget = min(cash, _calc_slot(cash, positions))
                add_qty = int(budget // price)
                if add_qty >= 1:
                    limit_px = round(price * 1.0015, 2)
                    placed = _place_limit(cli, "BUY", pos.get("stex", "ND"), code, add_qty, limit_px, dry_run=dry_run)
                    cost = price * add_qty
                    new_qty = qty + add_qty
                    new_avg = round(((qty * avg) + cost) / new_qty, 4)
                    cash -= cost
                    pos["qty"] = new_qty
                    pos["avg"] = new_avg
                    pos["buyStage"] = b_stage + 1
                    reason = f"{b_stage + 1}차 분할 매수 ({pnl_pct:+.2f}% 눌림)"
                    tr = {"side": "BUY", "stage": f"{b_stage + 1}차", "code": code, "name": pos.get("name", code),
                          "qty": add_qty, "price": price, "cost": round(cost, 2), "reason": reason, "kiwoom": placed}
                    trades.append(tr)
                    phase1_trades.append(tr)
                    logs.insert(0, {"side": "BUY", "code": code, "qty": add_qty, "price": price, "reason": reason,
                                    "time": time_lbl, "kiwoom": placed})
                    state_dirty = True
        positions[code] = pos

    if phase1_trades and not dry_run:
        save_state()
    send_alerts(phase1_trades)

    # ── 2) 신규 진입 (모멘텀 상위) ──────────────────────────────────────
    phase2_trades = []
    if not is_eod and len(positions) < MAX_POSITIONS and cash >= 100.0:
        quotes = []
        for code, stex, label in UNIVERSE:
            if code in positions:
                continue
            try:
                q = get_quote(code, stex, label, cli)
                if q["price"] > 0:
                    quotes.append(q)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] 시세 실패 {code}: {str(e)[:80]}", flush=True)
        quotes.sort(key=lambda x: x["flu_rt"], reverse=True)
        for q in quotes:
            if len(positions) >= MAX_POSITIONS:
                break
            code = q["code"]
            price = float(q["price"])
            budget = min(cash, _calc_slot(cash, positions))
            qty = int(budget // price)
            if qty < 1:
                continue
            limit_px = round(price * 1.0015, 2)
            placed = _place_limit(cli, "BUY", q["stex"], code, qty, limit_px, dry_run=dry_run)
            cost = price * qty
            cash -= cost
            reason = f"1차 진입 · 미국 모멘텀 ({q['flu_rt']:+.2f}%) · 지정가 ${limit_px:.2f}"
            pos_obj = {"code": code, "stex": q["stex"], "name": q["name"], "qty": qty, "avg": price,
                       "peakPrice": price, "buyStage": 1, "sellStage": 0, "entryReason": reason}
            positions[code] = pos_obj
            price_map[code] = price
            tr = {"side": "BUY", "stage": "1차", "code": code, "name": q["name"], "qty": qty, "price": price,
                  "cost": round(cost, 2), "reason": reason, "kiwoom": placed}
            trades.append(tr)
            phase2_trades.append(tr)
            logs.insert(0, {"side": "BUY", "code": code, "qty": qty, "price": price, "reason": reason,
                            "time": time_lbl, "kiwoom": placed})
            state_dirty = True

    if phase2_trades and not dry_run:
        save_state()
    send_alerts(phase2_trades)

    if state_dirty and not dry_run and not (phase1_trades or phase2_trades):
        save_state()

    # ── 3) 결과 요약 ─────────────────────────────────────────────────────
    total, ret = evaluate_total()
    pos_out = []
    for code, p in positions.items():
        cur = float(price_map.get(code, p.get("avg", 0)) or 0)
        avg = float(p.get("avg", 0) or 0)
        pos_out.append({
            "code": code, "name": p.get("name", code), "qty": p.get("qty", 0), "avg": round(avg, 2),
            "price": round(cur, 2), "buyStage": p.get("buyStage", 1), "sellStage": p.get("sellStage", 0),
            "pnlPct": round(((cur / avg) - 1.0) * 100.0, 2) if avg > 0 else 0.0,
        })
    n_sent = sum(1 for r in notice_results if r.get("ok"))
    n_fail = sum(1 for r in notice_results if not r.get("ok"))
    result = {
        "ok": True, "dry_run": dry_run, "eod_close": is_eod, "time": now.strftime("%Y-%m-%d %H:%M"),
        "market": market_note, "source": "github_actions", "cash": round(cash, 2), "total": round(total, 2),
        "totalReturnPct": round(ret, 2), "trades": trades, "positions": pos_out,
        "quote_src": "kiwoom+yahoo" if cli is not None else "yahoo",
        "discord": {"configured": dn.is_configured(), "sent": n_sent, "not_sent": n_fail},
    }
    emit(result)


if __name__ == "__main__":
    main()
