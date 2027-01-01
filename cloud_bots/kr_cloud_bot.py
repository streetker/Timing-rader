#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""국장 모의 자동매매 — GitHub Actions 클라우드 봇 (Python 표준 라이브러리만 사용).

피클 크레딧 소진/집 PC 꺼짐과 무관하게 평일 한국 장 시간에 도는 백업 봇.
실제 주문은 하지 않는다(키움 모의투자 Secret 이 있으면 1:1 모의 주문만 미러링).

규칙 (미니앱 work/kr-stock-radar/paper_bot.py 이식):
  · 최대 2종목 · 슬롯 50% 풀매수(지수 120일선 국면에 따라 0/25/35/50% 자동 변속)
  · 손절 -1.0% · 1차 익절 +2.5%(50%) · 2차 +5.0%(트레일링 활성) · 고점 대비 -1.0% 트레일링 · 1차 후 본전 +0.2%
  · 과열 3/4 & +2.5%↑ 전량 익절 · 오후 15:05~ 당일 청산(스캘핑 모드) · 하루 신규 진입 5회 제한
  · 진입: 네이버 공개 시세 스크리너 + 리노 점수 7.2/10 이상만 · 단가 5,500원↑ · NXT 거래가능 우선
  · 종가베팅 다음 날 09:00~09:20 시초 게이트

안전장치:
  · 주말 · 한국 공휴일(2027-01-01 신정 포함) · 장외 시간은 자동 스킵
  · KIWOOM_MOCK_APP_KEY/SECRET 이 없어도 공개 시세 기준 가상 체결 + 디스코드 알림으로 동작
  · 디스코드 알림(DISCORD_WEBHOOK_URL)은 체결 즉시 최우선 발송

실행:
  python3 cloud_bots/kr_cloud_bot.py            # 실제 상태 갱신(+알림)
  python3 cloud_bots/kr_cloud_bot.py --dry-run  # 상태 저장·알림 없이 시뮬레이션
"""
import json
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from cloud_common import (  # noqa: E402
    emit, fmt_money, http_json, http_text, load_json, now_kst, save_json_atomic,
)
import discord_notify as dn  # noqa: E402
import kiwoom_mock_lite as kw  # noqa: E402

NAVER = "https://m.stock.naver.com/api"
STATE_PATH = os.environ.get("KR_STATE_FILE") or os.path.join(os.path.dirname(HERE), "kr_state.json")
BOT_LABEL = "☁️ 국장 클라우드봇"

SEED_CASH = 10_000_000
MAX_POSITIONS = 2
SLOT_PCT = 0.50
TRANCHE_RATIOS = (1.0, 0.0)
MIN_PRICE = 5500                 # 단가 5,500원 미만 저가주 제외
ENTRY_SCORE_MIN = 7.2            # 10점 만점 매수 근거 점수 컷
MAX_DAILY_ENTRIES = 5            # 하루 신규 진입 최대 5회
SLIPPAGE_MAX_FRAC = 0.30         # 주문금액 ≤ 1~3호가 매도 소화 가능 금액의 30%
OPEN_GATE_START = 900            # 종가베팅 다음 날 시초 게이트 09:00~09:20
OPEN_GATE_END = 920
OPEN_GATE_VOL_FRAC = 0.10
KIWOOM_MIRROR_MULT = 1
MIN_STOCK_PRICE = 5500

TP1_PCT = 2.5
TP2_PCT = 5.0
TP3_PCT = 7.5
TRAIL_DROP_PCT = 1.0
SL_PCT = -1.0
OVERHEAT_MIN_PCT = 2.5

REGIME_ORDER = {"crash": 0, "bear": 1, "recover": 2, "bull": 3}
REGIME_SLOT = {"crash": 0.0, "bear": 0.25, "recover": 0.35, "bull": 0.50}
REGIME_LABEL = {"crash": "폭락장", "bear": "하락장", "recover": "전환기", "bull": "상승장"}

# 2027년 한국 공휴일 (KRX 휴장, 2027년 월력요항 기준 — 주말 포함). 네이버 지수 거래일 체크가 2차 방어.
KR_HOLIDAYS = {
    "2027-01-01",
    "2027-02-06", "2027-02-07", "2027-02-08", "2027-02-09",
    "2027-03-01",
    "2027-05-01", "2027-05-03", "2027-05-05", "2027-05-13",
    "2027-06-06",
    "2027-07-17", "2027-07-19",
    "2027-08-15", "2027-08-16",
    "2027-09-14", "2027-09-15", "2027-09-16",
    "2027-10-03", "2027-10-04", "2027-10-09", "2027-10-11",
    "2027-12-25", "2027-12-27",
}

_EXCLUDE_RE = re.compile(
    r"(KODEX|TIGER|KBSTAR|RISE|ACE|SOL|HANARO|PLUS|TIMEFOLIO|KOSEF|ARIRANG|KIWOOM|ETF|ETN|스팩|\d+호|우B?$|우선주)"
)


# ─── 유틸 / 지표 ─────────────────────────────────────────────────────────────
def _to_num(s, default=0.0):
    if s is None:
        return default
    if isinstance(s, (int, float)):
        return float(s)
    txt = str(s).replace(",", "").replace("%", "").replace("+", "").strip()
    if not txt or txt == "-":
        return default
    try:
        return float(txt)
    except ValueError:
        return default


def _clamp(v, lo=0.0, hi=100.0):
    return max(lo, min(hi, float(v)))


def _fetch_fchart(symbol, timeframe="day", count=120):
    url = (f"https://fchart.stock.naver.com/sise.nhn?symbol={symbol}"
           f"&timeframe={timeframe}&count={count}&requestType=0")
    text = http_text(url, timeout=8, encoding="euc-kr")
    text = re.sub(r'encoding="[^"]+"', "", text)
    root = ET.fromstring(text)
    cd = root.find("chartdata")
    name = cd.attrib.get("name", symbol) if cd is not None else symbol
    rows = []
    for item in root.findall(".//item"):
        parts = str(item.attrib.get("data", "")).split("|")
        if len(parts) < 6:
            continue
        dt, o, h, l, c, v = parts[:6]
        cf = _to_num(c)
        if cf <= 0:
            continue
        rows.append({
            "date": f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}" if len(dt) == 8 else dt,
            "open": _to_num(o, cf),
            "high": _to_num(h, cf),
            "low": _to_num(l, cf),
            "close": cf,
            "volume": int(_to_num(v, 0)),
        })
    return name, rows


def calc_sma(values, n):
    out = [None] * len(values)
    if n <= 0 or len(values) < n:
        return out
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= n:
            s -= values[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def calc_bollinger(closes, n=20, k=2.0):
    upper = [None] * len(closes)
    mid = [None] * len(closes)
    lower = [None] * len(closes)
    pct_b = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        win = closes[i - n + 1:i + 1]
        m = sum(win) / n
        var = sum((x - m) ** 2 for x in win) / n
        sd = math.sqrt(var)
        u = m + k * sd
        lo = m - k * sd
        mid[i] = m
        upper[i] = u
        lower[i] = lo
        pct_b[i] = (closes[i] - lo) / (u - lo) * 100.0 if u > lo else 50.0
    return upper, mid, lower, pct_b


def calc_rsi(closes, n=14):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains, losses = [], []
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains) / n
    avg_l = sum(losses) / n
    out[n] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (n - 1) + max(d, 0.0)) / n
        avg_l = (avg_l * (n - 1) + max(-d, 0.0)) / n
        out[i] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def calc_stoch(highs, lows, closes, k_len=14, smooth_k=3):
    raw_k = [None] * len(closes)
    for i in range(k_len - 1, len(closes)):
        hh = max(highs[i - k_len + 1:i + 1])
        ll = min(lows[i - k_len + 1:i + 1])
        raw_k[i] = (closes[i] - ll) / (hh - ll) * 100.0 if hh > ll else 50.0
    slow_k = [None] * len(closes)
    for i in range(len(closes)):
        if i >= k_len - 1 + smooth_k - 1:
            win = [x for x in raw_k[i - smooth_k + 1:i + 1] if x is not None]
            if len(win) == smooth_k:
                slow_k[i] = sum(win) / smooth_k
    return slow_k


def calc_cci(highs, lows, closes, n=20):
    tp = [(h + l + c) / 3.0 for h, l, c in zip(highs, lows, closes)]
    out = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        win = tp[i - n + 1:i + 1]
        m = sum(win) / n
        md = sum(abs(x - m) for x in win) / n
        out[i] = (tp[i] - m) / (0.015 * md) if md > 0 else 0.0
    return out


# ─── 시장 국면 (코스피/코스닥 120일선) ───────────────────────────────────────
def _index_snapshot(symbol):
    name, rows = _fetch_fchart(symbol, "day", 160)
    if len(rows) < 30:
        raise ValueError("지수 일봉 데이터가 충분하지 않습니다.")
    closes = [r["close"] for r in rows]
    last, prev = closes[-1], closes[-2]
    ratio = ((last / prev) - 1.0) * 100.0 if prev > 0 else 0.0
    ma20 = sum(closes[-20:]) / 20.0
    ma120 = (sum(closes[-120:]) / 120.0) if len(closes) >= 120 else (sum(closes) / len(closes))
    ma120_prev = (sum(closes[-125:-5]) / 120.0) if len(closes) >= 125 else ma120
    ma20_prev = (sum(closes[-25:-5]) / 20.0) if len(closes) >= 25 else ma20
    slope120 = ((ma120 / ma120_prev) - 1.0) * 100.0 if ma120_prev > 0 else 0.0
    slope20 = ((ma20 / ma20_prev) - 1.0) * 100.0 if ma20_prev > 0 else 0.0
    above120 = last >= ma120
    above20 = last >= ma20
    if ratio <= -2.0:
        grade = "crash"
    elif (not above120) and slope120 < 0:
        grade = "bear"
    elif above120 and slope120 > 0:
        grade = "bull"
    else:
        grade = "recover"
    return {
        "symbol": symbol, "name": name, "date": rows[-1]["date"], "close": round(last, 2),
        "ratio": round(ratio, 2), "ma20": round(ma20, 2), "ma120": round(ma120, 2),
        "slope20": round(slope20, 2), "slope120": round(slope120, 2),
        "above20": bool(above20), "above120": bool(above120), "grade": grade,
    }


def get_market_regime():
    out = {
        "ok": False, "regime": "recover", "label": "전환기", "slot_pct": 0.35,
        "note": "지수 API 실패 → 기본값 0.35 (보수적)", "primary_ratio": 0.0,
        "kospi": None, "kosdaq": None,
    }
    try:
        ks = _index_snapshot("KOSPI")
        kd = _index_snapshot("KOSDAQ")
        worst = min((ks["grade"], kd["grade"]), key=lambda g: REGIME_ORDER[g])
        out.update({
            "ok": True, "regime": worst, "label": REGIME_LABEL[worst], "slot_pct": REGIME_SLOT[worst],
            "note": f"코스피 {REGIME_LABEL[ks['grade']]} · 코스닥 {REGIME_LABEL[kd['grade']]} → {REGIME_LABEL[worst]} 적용",
            "primary_ratio": ks["ratio"], "kospi": ks, "kosdaq": kd,
        })
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)[:120]
    return out


# ─── 스크리너 (미니앱 _run_screener 이식) ────────────────────────────────────
def _weekly_closes(rows):
    out = []
    cur_key = None
    for r in rows:
        d = str(r.get("date", ""))
        try:
            from datetime import datetime as _dt
            key = _dt.strptime(d[:10], "%Y-%m-%d").isocalendar()[:2]
        except Exception:
            key = d[:7]
        if key != cur_key:
            out.append(r["close"])
            cur_key = key
        else:
            out[-1] = r["close"]
    return out


def _prepared_hits(rows, vols, last_c, ma20, gap20):
    n = len(rows)
    if n < 25:
        return 0, "데이터 부족"
    score = 0
    notes = []
    bi = -1
    chg = 0.0
    for i in range(n - 1, max(19, n - 31), -1):
        o = rows[i].get("open") or 0
        c = rows[i].get("close") or 0
        if o <= 0:
            continue
        chg = ((c / o) - 1.0) * 100.0
        prior = vols[max(0, i - 20):i]
        prior_avg = sum(prior) / max(1, len(prior))
        if chg >= 5.0 and prior_avg > 0 and vols[i] >= prior_avg * 2.0:
            bi = i
            break
    if bi >= 0:
        score += 1
        notes.append(f"큰양봉 {str(rows[bi]['date'])[5:]} +{chg:.0f}%")
        if bi < n - 1:
            v5 = sum(vols[-5:]) / 5.0
            if vols[bi] > 0 and v5 <= vols[bi] * 0.60:
                score += 1
                notes.append(f"거래량 수축 {v5 / vols[bi] * 100:.0f}%")
    if last_c >= ma20 and -2.0 <= gap20 <= 5.0:
        score += 1
        notes.append(f"20일선 지지·수렴({gap20:+.1f}%)")
    if n >= 20:
        lo_recent = min(r["low"] for r in rows[-10:])
        lo_prev = min(r["low"] for r in rows[-20:-10])
        if lo_recent >= lo_prev:
            score += 1
            notes.append("저점 상승")
    return score, " · ".join(notes) if notes else "-"


def _fetch_screener_pool():
    def get_list(kind, mkt, size=18):
        try:
            d = http_json(f"{NAVER}/stocks/{kind}/{mkt}?page=1&pageSize={size}", timeout=8)
            return d.get("stocks", []) or []
        except Exception:
            return []

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [
            ex.submit(get_list, "up", "KOSPI", 15), ex.submit(get_list, "up", "KOSDAQ", 15),
            ex.submit(get_list, "down", "KOSPI", 15), ex.submit(get_list, "down", "KOSDAQ", 15),
            ex.submit(get_list, "marketValue", "KOSPI", 18), ex.submit(get_list, "marketValue", "KOSDAQ", 18),
        ]
        raw = []
        for f in futs:
            raw.extend(f.result() or [])

    seen = {}
    for it in raw:
        code = it.get("itemCode", "")
        name = it.get("stockName", "")
        if not code or len(code) != 6 or not code.isdigit():
            continue
        if _EXCLUDE_RE.search(name):
            continue
        if it.get("stockEndType") != "stock":
            continue
        if code in seen:
            continue
        over = it.get("overMarketPriceInfo") or {}
        seen[code] = {
            "code": code, "name": name, "market": it.get("stockExchangeName", ""),
            "price": round(_to_num(it.get("closePrice"))),
            "ratio": round(_to_num(it.get("fluctuationsRatio")), 2),
            "cpCode": (it.get("compareToPreviousPrice") or {}).get("code", "3"),
            "vol": int(_to_num(it.get("accumulatedTradingVolume"))),
            "tradeValue": _to_num(it.get("accumulatedTradingValueRaw") or it.get("accumulatedTradingValue")),
            "nxt": over.get("tradableStatus") == "tradable",
        }
        if seen[code]["cpCode"] in ("4", "5") and seen[code]["ratio"] > 0:
            seen[code]["ratio"] = -seen[code]["ratio"]
    items = list(seen.values())
    items.sort(key=lambda x: (abs(x["ratio"]) * 2.0 + math.log10(max(1, x["vol"]))), reverse=True)
    return items[:34]


def _scan_one(item):
    code = item["code"]
    try:
        _, rows = _fetch_fchart(code, "day", 120)
        if len(rows) < 65:
            return None
        closes = [r["close"] for r in rows]
        highs = [r["high"] for r in rows]
        lows = [r["low"] for r in rows]
        vols = [r["volume"] for r in rows]
        last_c = closes[-1]
        ma20_arr = calc_sma(closes, 20)
        ma20 = ma20_arr[-1] or last_c
        ma60 = calc_sma(closes, 60)[-1] or last_c
        ma120 = (sum(closes[-120:]) / 120.0) if len(closes) >= 120 else (sum(closes) / len(closes))
        ma120_prev = (sum(closes[-125:-5]) / 120.0) if len(closes) >= 125 else ma120
        ma120_slope = ((ma120 / ma120_prev) - 1.0) * 100.0 if ma120_prev > 0 else 0.0
        ma20_prev5 = ma20_arr[-6] if len(ma20_arr) >= 6 and ma20_arr[-6] else ma20
        ma20_slope = ((ma20 / ma20_prev5) - 1.0) * 100.0 if ma20_prev5 > 0 else 0.0
        above120 = last_c >= ma120
        w_closes = _weekly_closes(rows)
        w20 = (sum(w_closes[-20:]) / 20.0) if len(w_closes) >= 20 else None
        w20_prev = (sum(w_closes[-24:-4]) / 20.0) if len(w_closes) >= 24 else w20
        w20_slope = ((w20 / w20_prev) - 1.0) * 100.0 if (w20 and w20_prev) else 0.0
        above_w20 = (last_c >= w20) if w20 else True
        pb_arr = calc_bollinger(closes, 20, 2.0)[3]
        rsi_arr = calc_rsi(closes, 14)
        sk_arr = calc_stoch(highs, lows, closes, 14, 3)
        cci_arr = calc_cci(highs, lows, closes, 20)
        pb = pb_arr[-1] if pb_arr[-1] is not None else 50.0
        rsi = rsi_arr[-1] if rsi_arr[-1] is not None else 50.0
        sk = sk_arr[-1] if sk_arr[-1] is not None else 50.0
        cci = cci_arr[-1] if cci_arr[-1] is not None else 0.0
        vol_avg20 = sum(vols[-21:-1]) / 20.0 if len(vols) >= 21 else (sum(vols) / max(1, len(vols)))
        vol_ratio = (vols[-1] / vol_avg20) if vol_avg20 > 0 else 1.0
        hi20 = max(highs[-20:])
        lo20 = min(lows[-20:])
        pos20 = ((last_c - lo20) / (hi20 - lo20) * 100.0) if hi20 > lo20 else 50.0
        gap20 = (last_c / ma20 - 1.0) * 100.0
        tv_eok = round((last_c * vols[-1]) / 1e8)

        prepared_hits, prepared_note = _prepared_hits(rows, vols, last_c, ma20, gap20)

        foreign_net = None
        organ_net = None
        try:
            tr = http_json(f"{NAVER}/stock/{code}/trend", timeout=5)
            t0 = tr[0] if isinstance(tr, list) and tr else None
            if t0:
                foreign_net = _to_num(t0.get("foreignerPureBuyQuant"))
                organ_net = _to_num(t0.get("organPureBuyQuant"))
        except Exception:
            pass

        panic_hits = sum([pb <= 15, sk <= 22, cci <= -100, rsi <= 36])
        panic_score = round(_clamp((40 - min(40, rsi)) * 1.6 + (30 - min(30, pb)) * 1.0 + panic_hits * 12))
        pullback_ok = (last_c >= ma60) and (ma20 >= ma60 * 0.98) and (35 <= rsi <= 65) and (-5 <= gap20 <= 8)
        pullback_hits = sum([last_c >= ma60, ma20 >= ma60, 35 <= rsi <= 60, -4 <= gap20 <= 6])
        pullback_score = round(_clamp(pullback_hits * 18 + (18 if pullback_ok else 0) + (10 - abs(gap20))))
        bo_hits = sum([item["ratio"] >= 3.0, vol_ratio >= 1.5, pos20 >= 75, tv_eok >= 100])
        bo_score = round(_clamp(bo_hits * 16 + min(24, max(0, item["ratio"]) * 1.3) + min(18, vol_ratio * 3.0)))

        return {
            "code": code, "name": item["name"], "market": item["market"] or "KRX",
            "price": round(last_c), "ratio": item["ratio"], "nxt": item["nxt"],
            "rsi": round(rsi, 1), "pctB": round(pb, 1), "stochK": round(sk, 1), "cci": round(cci, 0),
            "volRatio": round(vol_ratio, 1), "gap20": round(gap20, 1), "pos20": round(pos20, 0),
            "tvEok": tv_eok, "above60": last_c >= ma60, "aligned": last_c >= ma20 >= ma60,
            "above20": last_c >= ma20, "above120": bool(above120),
            "ma120": round(ma120), "ma120Slope": round(ma120_slope, 2), "ma20Slope": round(ma20_slope, 2),
            "w20": round(w20) if w20 else None, "aboveW20": bool(above_w20), "w20Slope": round(w20_slope, 2),
            "preparedHits": prepared_hits, "prepared": prepared_hits >= 3, "preparedNote": prepared_note,
            "foreignNet": foreign_net, "organNet": organ_net,
            "panicHits": panic_hits, "panicScore": panic_score,
            "pullbackHits": pullback_hits, "pullbackScore": pullback_score,
            "boHits": bo_hits, "boScore": bo_score,
        }
    except Exception:  # noqa: BLE001
        return None


def _run_screener():
    pool = _fetch_screener_pool()
    with ThreadPoolExecutor(max_workers=8) as ex:
        rows = [r for r in ex.map(_scan_one, pool) if r is not None]

    rows = [r for r in rows if r.get("price", 0) >= MIN_STOCK_PRICE and r.get("aboveW20", True)]
    for idx, r in enumerate(sorted(rows, key=lambda x: x.get("tvEok", 0), reverse=True)):
        r["leader"] = idx < 5

    panic = sorted(
        [r for r in rows if (r["rsi"] <= 48 or r["panicHits"] >= 1) and r["tvEok"] >= 50],
        key=lambda x: (x["panicHits"], x["panicScore"], -x["rsi"]), reverse=True,
    )[:8]
    pullback = sorted(
        [r for r in rows if r["above60"] and r["pullbackHits"] >= 2 and r["tvEok"] >= 50],
        key=lambda x: (x["pullbackHits"], x["pullbackScore"], x["tvEok"]), reverse=True,
    )[:8]
    breakout = sorted(
        [r for r in rows if r["ratio"] >= 2.0 and r["volRatio"] >= 1.2 and r["tvEok"] >= 100],
        key=lambda x: (x["boHits"], x["boScore"], x["tvEok"]), reverse=True,
    )[:8]

    for r in rows:
        c1 = 1 if (2.0 <= r["ratio"] <= 15.0) else 0
        c2 = 1 if (r["volRatio"] >= 1.3) else 0
        c3 = 1 if (r.get("pos20", 0) >= 75) else 0
        c4 = 1 if r.get("above60") else 0
        r["closingHits"] = c1 + c2 + c3 + c4
        r["closingScore"] = (c1 * 30) + (c2 * 25) + (c3 * 25) + (c4 * 20) + min(20.0, r.get("tvEok", 0) / 500.0)

    closing = sorted(
        [r for r in rows if r["closingHits"] >= 2 and r["ratio"] >= 1.5 and r["tvEok"] >= 100],
        key=lambda x: (x["closingHits"], x["closingScore"], x["tvEok"]), reverse=True,
    )[:8]

    def pad(lst, key_fn):
        if len(lst) >= 5:
            return lst
        used = {x["code"] for x in lst}
        extra = [r for r in sorted(rows, key=key_fn, reverse=True) if r["code"] not in used and r["tvEok"] >= 50]
        return (lst + extra)[:5]

    panic = pad(panic, lambda x: (x["panicScore"], -x["rsi"]))
    pullback = pad(pullback, lambda x: (x["pullbackScore"], x["tvEok"]))
    breakout = pad(breakout, lambda x: (x["boScore"], x["ratio"]))
    closing = pad(closing, lambda x: (x["closingHits"], x["closingScore"]))

    finalists = {}
    for lst in (panic, pullback, breakout, closing):
        for r in lst:
            finalists[r["code"]] = r

    def check_nxt(code):
        try:
            b = http_json(f"{NAVER}/stock/{code}/basic", timeout=5)
            over = b.get("overMarketPriceInfo") or {}
            return code, (over.get("tradableStatus") == "tradable")
        except Exception:
            return code, False

    with ThreadPoolExecutor(max_workers=8) as ex:
        for code, is_nxt in ex.map(check_nxt, list(finalists.keys())):
            finalists[code]["nxt"] = is_nxt

    closing = sorted(closing, key=lambda x: (1 if x.get("nxt") else 0, x["closingHits"], x["closingScore"]), reverse=True)

    return {
        "scanned": len(rows),
        "modes": {
            "closing": {"title": "🌙 종가베팅 (NXT 우선)", "items": closing},
            "panic": {"title": "패닉 과매도 (역추세)", "items": panic},
            "pullback": {"title": "정배열 눌림 (추세매매)", "items": pullback},
            "breakout": {"title": "수급·거래 돌파 (모멘텀)", "items": breakout},
        },
    }


# ─── 매수 근거 점수 (score_candidate 이식) ───────────────────────────────────
def score_candidate(item, regime=None, ob=None):
    regime = regime or {}
    ob = ob or {"ok": False}
    parts = []

    def add(key, label, pts, mx, note):
        parts.append({"key": key, "label": label, "pts": round(pts, 2), "max": mx, "note": note})

    price = float(item.get("price", 0) or 0)
    tv = float(item.get("tvEok", 0) or 0)
    vr = float(item.get("volRatio", 0) or 0)
    ratio = float(item.get("ratio", 0) or 0)
    pos20 = float(item.get("pos20", 50) or 0)
    gap20 = float(item.get("gap20", 0) or 0)
    above20 = item.get("above20")
    if above20 is None:
        above20 = gap20 >= 0
    above60 = bool(item.get("above60"))
    above120 = item.get("above120")
    if above120 is None:
        above120 = above60
    ma20_slope = item.get("ma20Slope")
    if ma20_slope is None:
        ma20_slope = 0.0
    aligned = bool(item.get("aligned"))

    p1 = 0.0
    n1 = []
    if above20:
        p1 += 0.5
        n1.append("20일선 위")
    else:
        n1.append("20일선 아래")
    if pos20 >= 60:
        p1 += 0.5
        n1.append(f"20봉 위치 {pos20:.0f}%")
    elif pos20 >= 40:
        p1 += 0.25
        n1.append(f"20봉 위치 {pos20:.0f}%")
    else:
        n1.append(f"20봉 위치 {pos20:.0f}% 약")
    add("support", "①일봉 지지선", p1, 1.0, "·".join(n1))

    p2 = 0.0
    n2 = []
    if tv >= 500:
        p2 += 1.0
        n2.append(f"대금 {tv:,.0f}억(500억↑)")
    elif tv >= 100:
        p2 += 0.5
        n2.append(f"대금 {tv:,.0f}억(100억↑)")
    else:
        n2.append(f"대금 {tv:,.0f}억(100억↓)")
    if vr >= 2.5:
        p2 += 1.0
        n2.append(f"거래량 {vr:.1f}배(폭발)")
    elif vr >= 1.5:
        p2 += 0.5
        n2.append(f"거래량 {vr:.1f}배(1.5배↑)")
    else:
        n2.append(f"거래량 {vr:.1f}배")
    add("volume", "②거래대금·거래량", p2, 2.0, "·".join(n2))

    p3 = 0.0
    n3 = []
    if ma20_slope > 1.0:
        p3 += 1.0
        n3.append(f"20일선 기울기 +{ma20_slope:.2f}%")
    elif ma20_slope > 0:
        p3 += 0.75
        n3.append(f"20일선 기울기 +{ma20_slope:.2f}%")
    else:
        n3.append(f"20일선 기울기 {ma20_slope:+.2f}%")
    if above120:
        p3 += 1.0
        n3.append("120선 위")
    else:
        n3.append("120선 아래")
    add("trend", "③20일선 기울기·120선", p3, 2.0, "·".join(n3))

    fn = item.get("foreignNet")
    on = item.get("organNet")
    if fn is None and on is None:
        add("flow", "④수급·정배열", 0.75, 1.5, "수급 데이터 없음 → 중립 0.75")
    else:
        p4 = 0.0
        n4 = []
        if fn is None:
            p4 += 0.25
            n4.append("외인 데이터 없음(중립 0.25)")
        elif fn > 0:
            p4 += 0.5
            n4.append("외인 순매수")
        else:
            n4.append("외인 순매도")
        if on is None:
            p4 += 0.25
            n4.append("기관 데이터 없음(중립 0.25)")
        elif on > 0:
            p4 += 0.5
            n4.append("기관 순매수")
        else:
            n4.append("기관 순매도")
        if aligned:
            p4 += 0.5
            n4.append("정배열")
        add("flow", "④수급·정배열", p4, 1.5, "·".join(n4))

    p5 = 0.0
    n5 = []
    if item.get("leader") or tv >= 300:
        p5 += 0.5
        n5.append("거래대금 상위(대장주)")
    bench = float(regime.get("primary_ratio", 0) or 0)
    rel = ratio - bench
    if rel >= 3.0 or (ratio > 0 and bench < 0):
        p5 += 0.5
        n5.append(f"지수 대비 {rel:+.1f}%p 강세")
    elif ratio > bench:
        p5 += 0.25
        n5.append(f"지수 대비 {rel:+.1f}%p")
    else:
        n5.append(f"지수 대비 {rel:+.1f}%p")
    add("leader", "⑤대장주·상대강도", p5, 1.0, "·".join(n5))

    if not ob.get("ok"):
        why = ob.get("reason") or ob.get("error") or ob.get("ob_error") or "offline"
        add("tape", "⑥호가·체결강도", 0.75, 1.5, f"호가/체결 API 미응답({str(why)[:40]}) → 중립 0.75")
    else:
        p6 = 0.0
        n6 = []
        t3 = float(ob.get("top3_ratio", 0) or 0)
        if 1.5 <= t3 <= 6.0:
            p6 += 0.75
            n6.append(f"호가 1~3비율 {t3:.2f}:1(상승 호가창)")
        else:
            n6.append(f"호가 1~3비율 {t3:.2f}:1(범위 밖 1.5~6.0)")
        cs = float(ob.get("cntr_str", 0) or 0)
        s5 = float(ob.get("str_5m", 0) or 0)
        s20 = float(ob.get("str_20m", 0) or 0)
        if cs >= 110 and s5 >= s20:
            p6 += 0.75
            n6.append(f"체결강도 {cs:.1f}(110↑)·5분 {s5:.1f}≥20분 {s20:.1f}")
        elif cs >= 110:
            n6.append(f"체결강도 {cs:.1f}(110↑)이나 5분 {s5:.1f}<20분 {s20:.1f}")
        else:
            n6.append(f"체결강도 {cs:.1f}(110↓)")
        add("tape", "⑥호가·체결강도", p6, 1.5, "·".join(n6))

    p7 = 0.0
    n7 = []
    if price >= MIN_PRICE:
        p7 += 0.5
        n7.append(f"단가 {price:,.0f}원(5,500↑)")
    else:
        n7.append(f"단가 {price:,.0f}원(5,500↓)")
    if ratio < 25.0:
        p7 += 0.5
        n7.append("급등 과열·악재 이벤트 없음")
    else:
        n7.append(f"당일 {ratio:+.1f}% 과열 추격 경계")
    add("price", "⑦단가·악재", p7, 1.0, "·".join(n7))

    base = sum(p["pts"] for p in parts)
    prep_hits = int(item.get("preparedHits", 0) or 0)
    bonus = min(0.5, 0.125 * prep_hits)
    total = min(10.0, base + bonus)
    return {
        "total": round(total, 2), "base": round(base, 2), "bonus": round(bonus, 2),
        "passed": total >= ENTRY_SCORE_MIN - 1e-9, "min": ENTRY_SCORE_MIN, "parts": parts,
        "preparedHits": prep_hits, "preparedNote": item.get("preparedNote", ""),
        "summary": " · ".join(f"{p['label']} {p['pts']:.2f}/{p['max']:g}" for p in parts)
                   + (f" · 준비된종목 +{bonus:.2f}" if bonus > 0 else ""),
    }


def _score_line(score, regime, ob):
    if ob and ob.get("ok"):
        ob_txt = (
            f"호가 1~3 {float(ob.get('top3_ratio', 0) or 0):.2f}:1 · "
            f"체결강도 {float(ob.get('cntr_str', 0) or 0):.1f}"
            f"(5m {float(ob.get('str_5m', 0) or 0):.1f}/20m {float(ob.get('str_20m', 0) or 0):.1f})"
        )
    else:
        ob_txt = "호가/체결 API 미응답(중립)"
    return (
        f"리노점수 {score['total']:.1f}/10 ({score['summary']}) · {ob_txt} · "
        f"시장 국면 {regime.get('label', '전환기')}(슬롯 {int(round(float(regime.get('slot_pct', 0.35)) * 100))}%)"
    )


def _build_entry_reason(mode, c, hits_key):
    hits = c.get(hits_key, 0)
    nxt_txt = " · NXT" if c.get("nxt") else ""
    if mode == "golden":
        r = c.get("ratio", 0)
        vr = c.get("volRatio", 0)
        tv = c.get("tvEok", 0)
        a60 = bool(c.get("above60"))
        parts = [
            f"①60일선위({'OK' if a60 else '미달'})",
            f"②등락 {r:+.1f}%({'OK' if -4.5 <= r <= 3.5 else '미달'}:-4.5~+3.5%)",
            f"③거래량 {vr:.1f}배({'OK' if vr <= 1.25 else '미달'}:1.25배↓)",
            f"④거래대금 {tv:,}억({'OK' if tv >= 50 else '미달'}:50억↑)",
        ]
        return "황금눌림 1/5차 | " + " · ".join(parts) + f" | 5회 분할 · 손절 -3% / 익절 +5~10%{nxt_txt}"
    if mode == "closing":
        r = c.get("ratio", 0)
        vr = c.get("volRatio", 0)
        p20 = c.get("pos20", 0)
        tv = c.get("tvEok", 0)
        trend = "정배열" if c.get("aligned") else ("60일선위" if c.get("above60") else "60일선아래")
        parts = [
            f"①등락 {r:+.1f}%({'OK' if r >= 3 else '미달'}:+3%↑)",
            f"②거래량 {vr:.1f}배({'OK' if vr >= 1.5 else '미달'}:1.5배↑)",
            f"③20봉위치 {p20:.0f}%({'OK' if p20 >= 75 else '미달'}:75%↑)",
            f"④거래대금 {tv:,}억({'OK' if tv >= 100 else '미달'}:100억↑)",
        ]
        return f"종가베팅 진입 · {hits}/4 | " + " · ".join(parts) + f" | RSI {c.get('rsi', '-')}, {trend}, 오버나이트{nxt_txt}"
    if mode in ("breakout", "scalping"):
        r = c.get("ratio", 0)
        vr = c.get("volRatio", 0)
        p20 = c.get("pos20", 0)
        tv = c.get("tvEok", 0)
        parts = [
            f"①등락 {r:+.1f}%({'OK' if r >= 3.0 else '미달'}:+3%↑)",
            f"②거래량 {vr:.1f}배({'OK' if vr >= 1.5 else '미달'}:1.5배↑)",
            f"③20봉위치 {p20:.0f}%({'OK' if p20 >= 75 else '미달'}:75%↑)",
            f"④거래대금 {tv:,}억({'OK' if tv >= 100 else '미달'}:100억↑)",
        ]
        trend = "정배열" if c.get("aligned") else ("60일선위" if c.get("above60") else "60일선아래")
        lbl = "스캘핑" if mode == "scalping" else "돌파"
        return f"1차 진입 · {lbl} {hits}/4 | " + " · ".join(parts) + f" | RSI {c.get('rsi', '-')}, {trend}{nxt_txt}"
    if mode == "pullback":
        a60 = bool(c.get("above60"))
        al = bool(c.get("aligned"))
        rsi = c.get("rsi", 50)
        g20 = c.get("gap20", 0)
        parts = [
            f"①60일선위({'OK' if a60 else '미달'})",
            f"②20·60정배열({'OK' if al else '미달'})",
            f"③RSI {rsi:.1f}({'OK' if 35 <= rsi <= 60 else '미달'}:35~60)",
            f"④20일선이격 {g20:+.1f}%({'OK' if -4 <= g20 <= 6 else '미달'}:-4~+6%)",
        ]
        return f"1차 진입 · 눌림 {hits}/4 | " + " · ".join(parts) + f" | 거래대금 {c.get('tvEok', 0):,}억{nxt_txt}"
    rsi = c.get("rsi", 50)
    pb = c.get("pctB", 50)
    sk = c.get("stochK", 50)
    cci = c.get("cci", 0)
    parts = [
        f"①RSI {rsi:.1f}({'OK' if rsi <= 36 else '미달'}:≤36)",
        f"②볼린저%B {pb:.1f}({'OK' if pb <= 15 else '미달'}:≤15)",
        f"③스토캐스틱 {sk:.1f}({'OK' if sk <= 22 else '미달'}:≤22)",
        f"④CCI {cci:.0f}({'OK' if cci <= -100 else '미달'}:≤-100)",
    ]
    return f"1차 진입 · 과매도 {hits}/4 | " + " · ".join(parts) + f" | 반등 노림{nxt_txt}"


def _collect_candidates(modes_dict, auto_mode, is_golden):
    if auto_mode == "all":
        cands_pool = []
        for m_tag in ("golden", "breakout", "scalping", "closing"):
            s_key = "pullback" if m_tag == "golden" else ("breakout" if m_tag == "scalping" else m_tag)
            items = (modes_dict.get(s_key) or {}).get("items") or []
            if m_tag == "golden":
                items = [c for c in items if c.get("above60") and -4.5 <= c.get("ratio", 0) <= 3.5 and c.get("tvEok", 0) >= 50]
            for it in items:
                cands_pool.append((m_tag, it))
        return cands_pool
    scr_key = "pullback" if auto_mode == "golden" else ("breakout" if auto_mode == "scalping" else auto_mode)
    items = (modes_dict.get(scr_key) or {}).get("items") or []
    if is_golden:
        items = [c for c in items if c.get("above60") and -4.5 <= c.get("ratio", 0) <= 3.5 and c.get("tvEok", 0) >= 50]
        items.sort(key=lambda c: (c.get("volRatio", 99) <= 1.25, c.get("tvEok", 0)), reverse=True)
    return [(auto_mode, it) for it in items]


def _five_day_return_pct(code):
    try:
        _, rows = _fetch_fchart(code, "day", 6)
        closes = [r["close"] for r in rows]
        if len(closes) >= 2 and closes[0] > 0:
            return (closes[-1] / closes[0] - 1.0) * 100.0
    except Exception:
        pass
    return 0.0


# ─── 보유 종목 분석 / 시초 게이트 / 키움 미러링 ──────────────────────────────
def analyze_for_bot(code):
    """보유 종목 현재가 + 과열 4지표(미니앱 _analyze_stock 과 같은 기준)."""
    basic = http_json(f"{NAVER}/stock/{code}/basic", timeout=6)
    _, rows = _fetch_fchart(code, "day", 120)
    if len(rows) < 25:
        raise ValueError("차트 데이터가 충분하지 않습니다.")
    closes = [r["close"] for r in rows]
    highs = [r["high"] for r in rows]
    lows = [r["low"] for r in rows]
    pb = calc_bollinger(closes, 20, 2.0)[3][-1]
    rsi = calc_rsi(closes, 14)[-1]
    sk = calc_stoch(highs, lows, closes, 14, 3)[-1]
    cci = calc_cci(highs, lows, closes, 20)[-1]
    pb = 50.0 if pb is None else pb
    rsi = 50.0 if rsi is None else rsi
    sk = 50.0 if sk is None else sk
    cci = 0.0 if cci is None else cci
    sell_hits = int(pb >= 96) + int(sk >= 88) + int(cci >= 140) + int(rsi >= 75)

    cp_code = (basic.get("compareToPreviousPrice") or {}).get("code", "3")
    price_val = _to_num(basic.get("closePrice"), closes[-1])
    ratio_val = _to_num(basic.get("fluctuationsRatio"))
    change_val = _to_num(basic.get("compareToPreviousClosePrice"))
    if cp_code in ("4", "5") and change_val > 0:
        change_val = -change_val
        ratio_val = -abs(ratio_val)
    return {
        "code": code, "name": basic.get("stockName", code),
        "price": int(round(price_val)), "ratio": round(ratio_val, 2),
        "sellHits": sell_hits, "rsi": round(rsi, 1), "pctB": round(pb, 1), "stochK": round(sk, 1), "cci": round(cci, 0),
        "open": int(round(rows[-1]["open"])), "volume": int(rows[-1]["volume"]),
        "prevVol": int(rows[-2]["volume"]) if len(rows) >= 2 else 0,
        "tradeDate": rows[-1]["date"],
    }


def evaluate_open_gate(pos, info, today, hm, price):
    entry_mode = str(pos.get("entryMode", "") or "")
    buy_date = pos.get("buyDate")
    if not (entry_mode == "closing" and buy_date and str(buy_date) < today
            and OPEN_GATE_START <= hm <= OPEN_GATE_END):
        return None
    trade_date = str(info.get("tradeDate", ""))[:10]
    open_px = int(round(float(info.get("open", 0) or 0)))
    cur_vol = int(float(info.get("volume", 0) or 0))
    prev_vol = int(info.get("prevVol", 0) or 0)
    vol_frac = (cur_vol / prev_vol) if prev_vol > 0 else None
    hit_price = open_px > 0 and price < open_px
    hit_vol = vol_frac is not None and vol_frac < OPEN_GATE_VOL_FRAC
    hit = bool(hit_price or hit_vol) and trade_date == today
    reason = None
    if hit:
        vtxt = f"{vol_frac * 100.0:.1f}%(<{OPEN_GATE_VOL_FRAC * 100.0:.0f}%)" if vol_frac is not None else "측정불가"
        reason = (
            f"리노 종베 시초 게이트 이탈 (현재가 {price:,} {'<' if hit_price else '≥'} 시초 {open_px:,} · "
            f"시초 거래량 {vtxt} of 전일)"
        )
    return {"open": open_px, "price": price, "volPct": round(vol_frac * 100.0, 1) if vol_frac is not None else None,
            "hitPrice": bool(hit_price), "hitVol": bool(hit_vol), "hit": hit, "tradeDate": trade_date, "reason": reason}


_KW_CLIENT = None


def _kw_client():
    global _KW_CLIENT
    if _KW_CLIENT is None:
        _KW_CLIENT = kw.KiwoomLite()
    return _KW_CLIENT


def _mirror_kiwoom(side, code, qty, now, dry_run=False):
    if dry_run or not kw.has_keys():
        return None
    if now.weekday() >= 5:
        return None
    hm = now.hour * 100 + now.minute
    if not (900 <= hm <= 1525):
        return None
    scaled_qty = max(1, int(qty) * KIWOOM_MIRROR_MULT)
    try:
        cli = _kw_client()
        res = cli.buy_kr(code, scaled_qty) if side == "BUY" else cli.sell_kr(code, scaled_qty)
        return {
            "ok": str(res.get("return_code")) == "0", "ord_no": res.get("ord_no"),
            "scaled_qty": scaled_qty, "return_code": res.get("return_code"),
            "return_msg": kw.clean_msg(res.get("return_msg"), 80),
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "scaled_qty": scaled_qty, "error": kw.clean_msg(e, 120)}


# ─── 개장일 판정 ─────────────────────────────────────────────────────────────
def is_trading_day(now):
    if now.weekday() >= 5:
        return False, "weekend"
    today = now.strftime("%Y-%m-%d")
    if today in KR_HOLIDAYS:
        return False, f"kr_holiday:{today}"
    hm = now.hour * 100 + now.minute
    if hm >= 930:
        try:
            k = http_json(f"{NAVER}/index/KOSPI/basic", timeout=6)
            traded = str(k.get("localTradedAt", ""))[:10]
            if traded and traded != today:
                return False, f"market_closed:naver_traded={traded}"
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 네이버 지수 거래일 확인 실패(공휴일 목록으로 판단): {str(e)[:90]}", flush=True)
    return True, "open"


# ─── 상태 ────────────────────────────────────────────────────────────────────
def load_state():
    st = load_json(STATE_PATH)
    if not isinstance(st, dict):
        st = {}
    st.setdefault("seedCash", SEED_CASH)
    st.setdefault("cash", SEED_CASH)
    st.setdefault("positions", {})
    st.setdefault("logs", [])
    st.setdefault("autoMode", "all")
    st.setdefault("nxtOnly", True)
    st.setdefault("entryDay", {})
    return st


def _count_new_entries(logs, now):
    day_prefix = f"{now.month}/{now.day} "
    c = 0
    for l in logs:
        if (l.get("side") == "BUY" and str(l.get("time", "")).startswith(day_prefix)
                and "분할 매수" not in str(l.get("reason", ""))):
            c += 1
    return c


def main():
    dry_run = "--dry-run" in sys.argv
    now = now_kst()
    today = now.strftime("%Y-%m-%d")
    time_lbl = f"{now.month}/{now.day} {now.strftime('%H:%M')}"
    hm = now.hour * 100 + now.minute
    state = load_state()

    seed_cash = int(state.get("seedCash") or SEED_CASH)
    cash = int(round(float(state.get("cash", SEED_CASH))))
    positions = dict(state.get("positions") or {})
    logs = list(state.get("logs") or [])
    entry_day = dict(state.get("entryDay") or {})
    auto_mode = str(state.get("autoMode") or "all")
    if auto_mode not in ("panic", "pullback", "breakout", "closing", "golden", "scalping", "all"):
        auto_mode = "all"
    nxt_only = bool(state.get("nxtOnly", True))
    is_golden = auto_mode == "golden"
    is_eod = (now.hour == 15 and now.minute >= 5) if auto_mode not in ("closing", "golden", "all") else False
    eff_sl = -3.0 if is_golden else SL_PCT
    eff_tp1 = 5.0 if is_golden else TP1_PCT
    eff_tp2 = 10.0 if is_golden else TP2_PCT
    eff_tp3 = 10.0 if is_golden else TP3_PCT
    eff_max_buy = 5 if is_golden else 2

    trades = []
    notice_results = []
    price_map = {}
    state_dirty = False

    def evaluate_total():
        ev = 0
        for cd, p in positions.items():
            px = int(round(price_map.get(cd, p.get("avg", 0)) or 0))
            ev += px * int(p.get("qty", 0))
        total = cash + ev
        ret = ((total / seed_cash) - 1.0) * 100.0 if seed_cash else 0.0
        return total, ret

    def save_state():
        dedup, sigs = [], set()
        for lg in logs:
            sig = (lg.get("side"), lg.get("code"), lg.get("time"),
                   round(float(lg.get("pnl", 0) or 0)), lg.get("qty"))
            if sig in sigs:
                continue
            sigs.add(sig)
            dedup.append(lg)
        state["seedCash"] = seed_cash
        state["cash"] = cash
        state["positions"] = positions
        state["logs"] = dedup[:400]
        state["entryDay"] = entry_day
        state["autoMode"] = auto_mode
        state["nxtOnly"] = nxt_only
        state["updatedAt"] = now.strftime("%Y-%m-%d %H:%M:%S")
        state["source"] = "github_actions"
        state["engine"] = "cloud_bots/kr_cloud_bot.py"
        save_json_atomic(STATE_PATH, state)

    def send_alerts(batch):
        if not batch:
            return
        total, ret = evaluate_total()
        footer = (f"현금 `{fmt_money(cash)}` · 총자산 `{fmt_money(total)}` ({ret:+.2f}%) · ☁️ GitHub Actions")
        for t in batch:
            ok, res = dn.notify_trade(
                BOT_LABEL, t["side"], t.get("name", ""), t.get("code", ""), t.get("qty", 0), t.get("price", 0),
                currency="KRW", stage=t.get("stage", ""), pnl=t.get("pnl"), pnl_pct=t.get("pnlPct"),
                cost=t.get("cost"), reason=t.get("reason", ""), footer=footer, dry_run=dry_run, log_label="kr-cloud",
            )
            notice_results.append({"ok": ok, "result": res, "side": t["side"], "code": t.get("code")})

    # ── 0) 개장일·장 시간 확인 ───────────────────────────────────────────
    opened, why = is_trading_day(now)
    if not opened and not dry_run:
        emit({"ok": True, "skipped": why, "time": now.strftime("%Y-%m-%d %H:%M"), "today": today, "trades": []})
        return
    if not dry_run and not (900 <= hm <= 1530):
        emit({"ok": True, "skipped": f"outside_krx_hours:{hm:04d}", "time": now.strftime("%Y-%m-%d %H:%M"), "trades": []})
        return
    if state.get("paused") is True:
        emit({"ok": True, "skipped": "paused", "time": now.strftime("%Y-%m-%d %H:%M"), "trades": []})
        return
    if state.get("autoOn", True) is False and not dry_run:
        emit({"ok": True, "skipped": "auto_off", "time": now.strftime("%Y-%m-%d %H:%M"),
              "cash": cash, "positions": len(positions), "trades": []})
        return

    # ── 1) 시장 국면 (코스피/코스닥 120일선) ──────────────────────────────
    regime = get_market_regime()
    slot_pct = float(regime.get("slot_pct", 0.35))

    day_ctr_n = int(entry_day.get("count", 0)) if entry_day.get("date") == today else 0
    daily_entries = max(day_ctr_n, _count_new_entries(logs, now))
    day_ctr_orig = day_ctr_n
    open_gate_notes = []
    skipped_new = []

    # ── 2) 보유 종목 관리 ────────────────────────────────────────────────
    phase1_trades = []
    for code, pos in list(positions.items()):
        try:
            info = analyze_for_bot(code)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 종목 분석 실패 {code}: {str(e)[:90]}", flush=True)
            continue
        price = int(info["price"])
        price_map[code] = price
        avg = float(pos.get("avg") or 0)
        qty = int(pos.get("qty") or 0)
        b_stage = int(pos.get("buyStage", 1))
        s_stage = int(pos.get("sellStage", 0))
        pnl_pct = ((price / avg) - 1.0) * 100.0 if avg > 0 else 0.0
        sell_hits = int(info.get("sellHits", 0))

        if is_eod:
            proceed = qty * price
            pnl_won = round((price - avg) * qty)
            cash += proceed
            reason = f"당일매수매도 마감 청산 ({pnl_pct:+.2f}%)"
            tr = {"side": "SELL", "stage": "당일청산", "code": code, "name": pos.get("name", code),
                  "qty": qty, "price": price, "pnl": pnl_won, "pnlPct": round(pnl_pct, 2), "reason": reason}
            trades.append(tr)
            phase1_trades.append(tr)
            logs.insert(0, {"side": "SELL", "code": code, "name": pos.get("name", code), "qty": qty, "price": price,
                            "avg": round(avg), "pnl": pnl_won, "pnlPct": round(pnl_pct, 2), "tag": "당일청산",
                            "reason": reason, "time": time_lbl, "auto": True})
            del positions[code]
            state_dirty = True
            continue

        gate = evaluate_open_gate(pos, info, today, hm, price)
        if gate is not None:
            gate_note = {"code": code, "name": pos.get("name", code)}
            gate_note.update({k: v for k, v in gate.items() if k != "reason"})
            open_gate_notes.append(gate_note)
            if gate["hit"]:
                proceed = qty * price
                pnl_won = round((price - avg) * qty)
                cash += proceed
                reason = gate["reason"]
                tr = {"side": "SELL", "stage": "전량", "code": code, "name": pos.get("name", code),
                      "qty": qty, "price": price, "pnl": pnl_won, "pnlPct": round(pnl_pct, 2), "reason": reason}
                trades.append(tr)
                phase1_trades.append(tr)
                logs.insert(0, {"side": "SELL", "code": code, "name": pos.get("name", code), "qty": qty, "price": price,
                                "avg": round(avg), "pnl": pnl_won, "pnlPct": round(pnl_pct, 2), "tag": "게이트",
                                "reason": reason, "time": time_lbl, "auto": True})
                del positions[code]
                state_dirty = True
                continue

        sell_qty = 0
        sell_reason = None
        new_s_stage = s_stage
        close_all = False

        peak = max(float(pos.get("peakPrice", 0) or 0), price)
        if peak != float(pos.get("peakPrice", 0) or 0):
            pos["peakPrice"] = peak
            state_dirty = True
        trail_dd = ((price / peak) - 1.0) * 100.0 if peak > 0 else 0.0

        if s_stage >= 1 and pnl_pct <= 0.2:
            sell_qty, close_all = qty, True
            sell_reason = f"1차 익절 후 본전 사수 ({pnl_pct:+.2f}%)"
        elif s_stage >= 2 and trail_dd <= -TRAIL_DROP_PCT:
            sell_qty, close_all, new_s_stage = qty, True, 3
            sell_reason = f"트레일링 스탑 익절 ({pnl_pct:+.2f}%, 고점 {peak:,.0f} 대비 {trail_dd:+.2f}%)"
        elif pnl_pct <= eff_sl:
            sell_qty, close_all = qty, True
            sell_reason = f"원칙 칼손절 ({pnl_pct:+.2f}%)"
        elif is_golden and pnl_pct >= eff_tp3:
            sell_qty, close_all, new_s_stage = qty, True, 3
            sell_reason = f"황금눌림 목표 전량 익절 ({pnl_pct:+.2f}%)"
        elif (not is_golden) and sell_hits >= 3 and pnl_pct > OVERHEAT_MIN_PCT and s_stage < 2:
            sell_qty, close_all, new_s_stage = qty, True, 3
            sell_reason = f"과열 {sell_hits}/4 전량 익절 ({pnl_pct:+.2f}%)"
        elif (not is_golden) and s_stage == 1 and pnl_pct >= eff_tp2:
            pos["sellStage"] = 2
            pos["peakPrice"] = price
            positions[code] = pos
            state_dirty = True
            continue
        elif s_stage == 0 and pnl_pct >= eff_tp1:
            sell_qty, new_s_stage = max(1, qty // 2), 1
            sell_reason = f"1차 분할 익절 50% ({pnl_pct:+.2f}% · 본전사수 활성)"

        if sell_qty > 0:
            sell_qty = min(sell_qty, qty)
            proceed = sell_qty * price
            pnl_won = round((price - avg) * sell_qty)
            cash += proceed
            tr = {"side": "SELL", "stage": f"{new_s_stage}차" if not close_all else "전량",
                  "code": code, "name": pos.get("name", code), "qty": sell_qty, "price": price,
                  "pnl": pnl_won, "pnlPct": round(pnl_pct, 2), "reason": sell_reason}
            trades.append(tr)
            phase1_trades.append(tr)
            sell_tag = "익절" if pnl_won > 0 else ("손절" if pnl_won < 0 else "본전")
            logs.insert(0, {"side": "SELL", "code": code, "name": pos.get("name", code), "qty": sell_qty,
                            "price": price, "avg": round(avg), "pnl": pnl_won, "pnlPct": round(pnl_pct, 2),
                            "tag": sell_tag, "reason": sell_reason, "time": time_lbl, "auto": True})
            if close_all or qty - sell_qty <= 0:
                del positions[code]
            else:
                pos["qty"] = qty - sell_qty
                pos["sellStage"] = new_s_stage
                positions[code] = pos
            state_dirty = True
            continue

        # 황금눌림 모드 분할 매수(다른 모드는 1회 풀매수라 추가 매수 없음)
        if is_golden and s_stage == 0 and b_stage < eff_max_buy and cash >= price:
            if pnl_pct <= (-1.2 * b_stage):
                est_total = cash + sum(int(p.get("qty", 0)) * float(p.get("avg", 0)) for p in positions.values())
                tranche_amt = round(max(100_000, est_total * slot_pct) / 5)
                budget = min(cash, tranche_amt)
                add_qty = budget // price
                if add_qty >= 1:
                    cost = add_qty * price
                    new_qty = qty + add_qty
                    new_avg = round(((qty * avg) + cost) / new_qty)
                    cash -= cost
                    pos["qty"] = new_qty
                    pos["avg"] = new_avg
                    pos["buyStage"] = b_stage + 1
                    positions[code] = pos
                    buy_reason = (f"{b_stage + 1}차 분할 매수 ({pnl_pct:+.2f}% 눌림) | "
                                  f"평단 {round(avg):,}원 → {new_avg:,}원으로 낮춤")
                    tr = {"side": "BUY", "stage": f"{b_stage + 1}차", "code": code, "name": pos.get("name", code),
                          "qty": add_qty, "price": price, "cost": cost, "reason": buy_reason}
                    trades.append(tr)
                    phase1_trades.append(tr)
                    logs.insert(0, {"side": "BUY", "code": code, "name": pos.get("name", code), "qty": add_qty,
                                    "price": price, "tag": f"{b_stage + 1}차", "reason": buy_reason,
                                    "time": time_lbl, "auto": True})
                    state_dirty = True
        positions[code] = pos

    # 매도 체결 → 저장 → 디스코드 즉시 발송 (느린 스크리너보다 먼저!)
    if phase1_trades and not dry_run:
        save_state()
    send_alerts(phase1_trades)

    # ── 3) 신규 진입 ─────────────────────────────────────────────────────
    phase2_trades = []
    screener_info = {}
    if not is_eod and len(positions) < MAX_POSITIONS and cash >= 10_000:
        if slot_pct <= 0.0:
            skipped_new.append(f"리노 지수 폭락장({regime.get('label')} · 코스피 {regime.get('primary_ratio')}%) → 신규 매수 중지")
        elif daily_entries >= MAX_DAILY_ENTRIES:
            skipped_new.append(f"하루 신규 진입 {daily_entries}/{MAX_DAILY_ENTRIES}회 도달 → 신규 매수 차단")
        else:
            scr = None
            try:
                scr = _run_screener()
            except Exception as e:  # noqa: BLE001
                print(f"[warn] 스크리너 실패: {str(e)[:120]}", flush=True)
            if scr:
                modes_dict = scr.get("modes") or {}
                cands_pool = _collect_candidates(modes_dict, auto_mode, is_golden)
                hits_map = {"panic": "panicHits", "pullback": "pullbackHits", "breakout": "boHits",
                            "scalping": "boHits", "closing": "boHits", "golden": "pullbackHits"}
                est_total = cash + sum(int(p.get("qty", 0)) * float(p.get("avg", 0)) for p in positions.values())
                slot_budget = max(100_000, round(est_total * slot_pct))

                evaluated = []
                seen_codes = set()
                scoreboard = []
                for m_tag, c in cands_pool:
                    code = c["code"]
                    if code in positions or code in seen_codes:
                        continue
                    if nxt_only and not c.get("nxt"):
                        continue
                    if m_tag == "golden" and _five_day_return_pct(code) >= 50.0:
                        continue
                    price = int(round(c["price"]))
                    if price < MIN_PRICE:
                        continue
                    seen_codes.add(code)
                    if m_tag == "golden":
                        budget = min(cash, round(slot_budget / 5))
                    else:
                        budget = min(cash, round(slot_budget * TRANCHE_RATIOS[0]))
                    if price <= 0 or price > budget:
                        continue
                    ob = kw.orderbook_snapshot(code) if kw.has_keys() else {"ok": False, "reason": "no_keys"}
                    score = score_candidate(c, regime, ob)
                    scoreboard.append({"code": code, "name": c["name"], "mode": m_tag,
                                       "total": score["total"], "passed": score["passed"]})
                    if not score["passed"]:
                        continue
                    evaluated.append({"m_tag": m_tag, "c": c, "score": score, "ob": ob, "budget": budget,
                                      "hits_key": hits_map.get(m_tag, "boHits")})

                evaluated.sort(key=lambda e: e["score"]["total"], reverse=True)
                screener_info = {"scanned": scr.get("scanned"), "mode": auto_mode,
                                 "scoreboard": scoreboard[:10], "passed": len(evaluated)}
                for e in evaluated:
                    if len(positions) >= MAX_POSITIONS:
                        break
                    if daily_entries >= MAX_DAILY_ENTRIES:
                        skipped_new.append(f"하루 신규 진입 {daily_entries}/{MAX_DAILY_ENTRIES}회 도달 → 나머지 후보 보류")
                        break
                    m_tag = e["m_tag"]
                    c = e["c"]
                    code = c["code"]
                    if code in positions:
                        continue
                    score = e["score"]
                    ob = e["ob"]
                    price = int(round(c["price"]))
                    budget = min(e["budget"], cash)
                    if budget < price:
                        continue
                    slip_note = ""
                    if ob.get("ok") and int(ob.get("top3_sel_krw", 0) or 0) > 0:
                        cap = int(ob["top3_sel_krw"] * SLIPPAGE_MAX_FRAC)
                        if budget > cap:
                            orig_budget = budget
                            budget = cap
                            slip_note = (f"슬리피지 방어 주문 {orig_budget:,}→{budget:,}원 "
                                         f"(1~3호가 매도 소화액 {int(ob['top3_sel_krw']):,}원의 30%)")
                    qty = budget // price
                    if qty < 1:
                        if slip_note:
                            skipped_new.append(f"{c['name']} 진입 보류 — {slip_note}로 1주 미만")
                        continue
                    cost = qty * price
                    cash -= cost
                    buy_reason = (_build_entry_reason(m_tag, c, e["hits_key"]) + " | "
                                  + _score_line(score, regime, ob) + (f" | {slip_note}" if slip_note else ""))
                    pos_obj = {
                        "code": code, "name": c["name"], "qty": qty, "avg": price, "buyStage": 1, "sellStage": 0,
                        "entryMode": m_tag, "entryReason": buy_reason, "buyDate": today,
                        "entryScore": score["total"], "entryScoreDetail": score["summary"],
                        "peakPrice": price,
                    }
                    positions[code] = pos_obj
                    price_map[code] = price
                    tr = {"side": "BUY", "stage": "1차" if m_tag != "golden" else "1/5차", "code": code,
                          "name": c["name"], "qty": qty, "price": price, "cost": cost, "mode": m_tag,
                          "score": score["total"], "reason": buy_reason}
                    trades.append(tr)
                    phase2_trades.append(tr)
                    logs.insert(0, {"side": "BUY", "code": code, "name": c["name"], "qty": qty, "price": price,
                                    "tag": "1차", "reason": buy_reason, "time": time_lbl, "auto": True})
                    daily_entries += 1
                    state_dirty = True

    if phase2_trades and not dry_run:
        save_state()
    send_alerts(phase2_trades)

    # ── 4) 상태 저장 (로그 중복 제거 · entryDay · peakPrice 등) ────────────
    if daily_entries != day_ctr_orig and not dry_run:
        entry_day = {"date": today, "count": daily_entries}
        state["entryDay"] = entry_day
        state_dirty = True
    if state_dirty and not dry_run:
        save_state()

    # ── 5) 키움 모의 미러링 (Secret 이 있을 때만, 알림 뒤에) ────────────────
    kiwoom_note = None
    if trades and not dry_run:
        if kw.has_keys():
            mirrored = 0
            for i, t in enumerate(trades):
                if i > 0:
                    time.sleep(1.3)
                res = _mirror_kiwoom(t.get("side"), t.get("code"), t.get("qty"), now, dry_run=dry_run)
                if res is not None:
                    t["kiwoom"] = res
                    if res.get("ok"):
                        mirrored += 1
            kiwoom_note = f"mirrored {mirrored}/{len(trades)}"
            state["lastTrades"] = trades[:10]
            save_state()
        else:
            kiwoom_note = "kiwoom_keys_not_set (가상 체결만)"

    # ── 6) 결과 요약 ─────────────────────────────────────────────────────
    total, ret = evaluate_total()
    pos_summary = []
    for code, p in positions.items():
        cur = int(price_map.get(code, p.get("avg", 0)) or 0)
        avg = float(p.get("avg", 0) or 0)
        qty = int(p.get("qty", 0))
        pos_summary.append({
            "code": code, "name": p.get("name", code), "qty": qty, "avg": round(avg), "price": cur,
            "buyStage": p.get("buyStage", 1), "sellStage": p.get("sellStage", 0),
            "pnl": round((cur - avg) * qty), "pnlPct": round(((cur / avg) - 1.0) * 100.0, 2) if avg > 0 else 0.0,
        })
    n_sent = sum(1 for r in notice_results if r.get("ok"))
    n_fail = sum(1 for r in notice_results if not r.get("ok"))
    result = {
        "ok": True, "dry_run": dry_run, "eod_close": is_eod, "time": now.strftime("%Y-%m-%d %H:%M"),
        "today": today, "market_day": opened, "market_note": why, "mode": auto_mode,
        "source": "github_actions", "cash": cash, "total": total, "totalReturnPct": round(ret, 2),
        "trades": trades, "positions": pos_summary,
        "lino": {
            "regime": regime.get("label"), "slotPct": slot_pct, "regimeNote": regime.get("note"),
            "dailyEntries": daily_entries, "maxDailyEntries": MAX_DAILY_ENTRIES,
            "openGate": open_gate_notes, "skippedNew": skipped_new, "screener": screener_info,
        },
        "kiwoom": kiwoom_note,
        "discord": {"configured": dn.is_configured(), "sent": n_sent, "not_sent": n_fail},
    }
    emit(result)


if __name__ == "__main__":
    main()
