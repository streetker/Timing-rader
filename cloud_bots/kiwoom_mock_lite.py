#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""키움 모의투자 REST 클라이언트 (경량 · 표준 라이브러리 전용) — 선택 기능.

KIWOOM_MOCK_APP_KEY / KIWOOM_MOCK_APP_SECRET 환경변수(GitHub Secrets)가 있을 때만 동작한다.
키·토큰은 절대 출력·저장하지 않는다. 키가 없으면 has_keys() 가 False 이고 봇은 공개 시세
가상 체결만으로 계속 돈다.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request

MOCK_BASE = "https://mockapi.kiwoom.com"
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def has_keys():
    return bool((os.environ.get("KIWOOM_MOCK_APP_KEY") or "").strip()
                and (os.environ.get("KIWOOM_MOCK_APP_SECRET") or "").strip())


def clean_msg(v, limit=110):
    """키움 응답 메시지를 로그 한 줄로 정리 (HTML·줄바꿈 제거)."""
    s = str(v or "").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"<[^>]*>", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


class KiwoomLite:
    def __init__(self):
        self.app_key = (os.environ.get("KIWOOM_MOCK_APP_KEY") or "").strip()
        self.secret_key = (os.environ.get("KIWOOM_MOCK_APP_SECRET") or "").strip()
        self._token = None
        self._token_exp = 0.0

    def _post(self, path, body, api_id=None):
        headers = {
            "Content-Type": "application/json;charset=UTF-8",
            "User-Agent": UA,
            "Accept": "application/json",
        }
        if api_id:
            headers["api-id"] = api_id
            headers["authorization"] = f"Bearer {self.get_token()}"
        req = urllib.request.Request(
            f"{MOCK_BASE}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                return json.loads(raw)
            except Exception:
                return {"return_code": e.code, "return_msg": clean_msg(raw)}

    def get_token(self):
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        res = self._post(
            "/oauth2/token",
            {
                "grant_type": "client_credentials",
                "appkey": self.app_key,
                "secretkey": self.secret_key,
            },
        )
        tok = res.get("token")
        if not tok:
            raise RuntimeError(f"Kiwoom token failed: {res.get('return_code')} {clean_msg(res.get('return_msg'), 60)}")
        self._token = tok
        self._token_exp = time.time() + 20 * 3600
        return tok

    # ── 국내 주식 ─────────────────────────────────────────────────────────
    def buy_kr(self, code, qty, price="", trde_tp="3", dmst_stex_tp="KRX"):
        return self._post(
            "/api/dostk/ordr",
            {
                "dmst_stex_tp": dmst_stex_tp,
                "stk_cd": str(code).strip(),
                "ord_qty": str(int(qty)),
                "ord_uv": str(price) if price != "" else "",
                "trde_tp": str(trde_tp),
                "cond_uv": "",
            },
            api_id="kt10000",
        )

    def sell_kr(self, code, qty, price="", trde_tp="3", dmst_stex_tp="KRX"):
        return self._post(
            "/api/dostk/ordr",
            {
                "dmst_stex_tp": dmst_stex_tp,
                "stk_cd": str(code).strip(),
                "ord_qty": str(int(qty)),
                "ord_uv": str(price) if price != "" else "",
                "trde_tp": str(trde_tp),
                "cond_uv": "",
            },
            api_id="kt10001",
        )

    def get_orderbook(self, code):
        """ka10004 주식호가요청."""
        return self._post("/api/dostk/mrkcond", {"stk_cd": str(code).strip()}, api_id="ka10004")

    def get_strength_trend(self, code):
        """ka10046 체결강도추이시간별."""
        return self._post("/api/dostk/mrkcond", {"stk_cd": str(code).strip()}, api_id="ka10046")

    # ── 미국 주식 (모의투자 해외계좌) ──────────────────────────────────────
    def us_quote(self, code, stex):
        """usa20100 해외주식 현재가."""
        return self._post("/api/us/mrkcond", {"stk_cd": code, "stex_tp": stex}, api_id="usa20100")

    def us_order(self, side, stex, code, qty, price_limit):
        """ust20000 매수 / ust20001 매도 — 모의투자 미국주식은 지정가(trde_tp=00)만."""
        api_id = "ust20000" if str(side).upper() == "BUY" else "ust20001"
        return self._post(
            "/api/us/ordr",
            {
                "stex_tp": stex,
                "stk_cd": code,
                "ord_qty": str(int(qty)),
                "trde_tp": "00",
                "ord_uv": f"{float(price_limit):.2f}",
            },
            api_id=api_id,
        )


# ─── 호가·체결강도 스냅샷 (리노TV ⑥ 항목용) ──────────────────────────────────
def _num(v, default=0.0):
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(",", "").replace("+", "").replace("%", "").strip()
    if not s or s == "-":
        return default
    try:
        return float(s)
    except ValueError:
        return default


def _abs_num(v, default=0.0):
    return abs(_num(v, default))


_ASK_KEYS = (
    ("sel_fpr_bid", "sel_fpr_req"),
    ("sel_2th_pre_bid", "sel_2th_pre_req"),
    ("sel_3th_pre_bid", "sel_3th_pre_req"),
)
_BID_KEYS = (
    ("buy_fpr_bid", "buy_fpr_req"),
    ("buy_2th_pre_bid", "buy_2th_pre_req"),
    ("buy_3th_pre_bid", "buy_3th_pre_req"),
)


def orderbook_snapshot(code, client=None):
    """호가·체결강도 스냅샷. 실패·키 없음 → 예외 없이 {"ok": False, ...}."""
    out = {"ok": False, "code": str(code).strip()}
    code = str(code).strip()
    try:
        if client is None:
            if not has_keys():
                out["reason"] = "no_keys"
                return out
            client = KiwoomLite()
        ob = None
        st = None
        try:
            ob = client.get_orderbook(code)
        except Exception as e:  # noqa: BLE001
            out["ob_error"] = str(e)[:100]
        try:
            st = client.get_strength_trend(code)
        except Exception as e:  # noqa: BLE001
            out["st_error"] = str(e)[:100]

        if isinstance(ob, dict) and str(ob.get("return_code")) == "0":
            tot_sel = _num(ob.get("tot_sel_req"))
            tot_buy = _num(ob.get("tot_buy_req"))
            out["tot_sel_req"] = int(round(tot_sel))
            out["tot_buy_req"] = int(round(tot_buy))
            out["tot_ratio"] = round(tot_sel / max(1.0, tot_buy), 2)
            sel_qty = sel_krw = buy_qty = buy_krw = 0.0
            for pk, qk in _ASK_KEYS:
                p = _abs_num(ob.get(pk))
                q = _abs_num(ob.get(qk))
                sel_qty += q
                sel_krw += p * q
            for pk, qk in _BID_KEYS:
                p = _abs_num(ob.get(pk))
                q = _abs_num(ob.get(qk))
                buy_qty += q
                buy_krw += p * q
            out["top3_sel_qty"] = int(round(sel_qty))
            out["top3_buy_qty"] = int(round(buy_qty))
            out["top3_ratio"] = round(sel_qty / max(1.0, buy_qty), 2)
            out["top3_sel_krw"] = int(round(sel_krw))
            out["top3_buy_krw"] = int(round(buy_krw))
            out["ok"] = True
        else:
            if isinstance(ob, dict):
                out["reason"] = clean_msg(ob.get("return_msg") or ob.get("return_code") or "orderbook_failed", 60)
            elif "ob_error" not in out:
                out["reason"] = "orderbook_failed"

        if isinstance(st, dict) and (str(st.get("return_code")) == "0" or st.get("cntr_str_tm")):
            rows = st.get("cntr_str_tm") or []
            latest = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
            out["cntr_str"] = round(_num(latest.get("cntr_str", st.get("cntr_str"))), 2)
            out["str_5m"] = round(_num(latest.get("cntr_str_5min", st.get("cntr_str_5min"))), 2)
            out["str_20m"] = round(_num(latest.get("cntr_str_20min", st.get("cntr_str_20min"))), 2)
            out["str_60m"] = round(_num(latest.get("cntr_str_60min", st.get("cntr_str_60min"))), 2)
        return out
    except Exception as e:  # noqa: BLE001
        out["ok"] = False
        out["error"] = clean_msg(e, 120)
        return out
