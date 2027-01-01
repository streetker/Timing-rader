#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""공용 유틸 — GitHub Actions 클라우드 봇 3종이 함께 쓰는 표준 라이브러리 전용 모듈.

· 외부 패키지(pip) 0개, 피클(mini-app) CLI 의존 0%
· 비밀값은 환경변수에서만 읽는다. 파일/로그에 절대 쓰지 않는다.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta

KST = timezone(timedelta(hours=9))
UTC = timezone.utc

# 저장소 루트 (cloud_bots/ 의 한 단계 위)
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USER_AGENT = "TimingRadarCloudBot/1.0 (+https://github.com/streetker/Timing-rader)"


def now_kst():
    return datetime.now(KST)


def now_utc():
    return datetime.now(UTC)


def now_str_kst():
    return now_kst().strftime("%Y-%m-%d %H:%M:%S")


def today_kst():
    return now_kst().strftime("%Y-%m-%d")


def parse_kst(text):
    """'2027-01-01 09:50:00' (또는 'YYYY-MM-DD HH:MM') → aware datetime(KST). 실패 시 None."""
    if not text:
        return None
    s = str(text).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s[:19], fmt).replace(tzinfo=KST)
        except Exception:
            continue
    return None


def _request(url, timeout=8, headers=None):
    hdr = {"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*"}
    if headers:
        hdr.update(headers)
    req = urllib.request.Request(url, headers=hdr)
    return urllib.request.urlopen(req, timeout=timeout)


def http_json(url, timeout=8, headers=None, retries=2, pause=0.7):
    """GET JSON with a couple of retries. Raises RuntimeError on final failure."""
    last = None
    for attempt in range(retries + 1):
        try:
            with _request(url, timeout=timeout, headers=headers) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < retries:
                time.sleep(pause * (attempt + 1))
    raise RuntimeError(f"GET failed ({url[:90]}): {str(last)[:140]}")


def http_text(url, timeout=8, encoding="utf-8", headers=None, retries=2, pause=0.7):
    last = None
    for attempt in range(retries + 1):
        try:
            with _request(url, timeout=timeout, headers=headers) as r:
                raw = r.read()
            try:
                return raw.decode(encoding, errors="replace")
            except LookupError:
                return raw.decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < retries:
                time.sleep(pause * (attempt + 1))
    raise RuntimeError(f"GET failed ({url[:90]}): {str(last)[:140]}")


def load_json(path, default=None):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 상태 파일 읽기 실패 {os.path.basename(path)}: {str(e)[:120]}", flush=True)
        return default


def save_json_atomic(path, data):
    """임시 파일에 쓰고 os.replace — 중간에 죽어도 원본이 깨지지 않는다."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def emit(payload):
    """마지막 줄에 기계가 읽는 JSON 요약 한 줄을 출력."""
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def env_flag(name, default=False):
    v = os.environ.get(name)
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on", "y")


def has_kiwoom_keys():
    return bool((os.environ.get("KIWOOM_MOCK_APP_KEY") or "").strip()
                and (os.environ.get("KIWOOM_MOCK_APP_SECRET") or "").strip())


def fmt_qty(q):
    """수량을 읽기 좋게: 61,372.96 / 0.095605 / 3.5"""
    try:
        q = float(q)
    except Exception:
        return str(q)
    if q >= 1000:
        s = f"{q:,.2f}"
    elif q >= 1:
        s = f"{q:,.4f}"
    else:
        s = f"{q:,.6f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def fmt_price(p, currency="KRW"):
    try:
        p = float(p)
    except Exception:
        return str(p)
    if currency == "USD":
        return f"${p:,.2f}"
    if p >= 1000:
        return f"{p:,.0f}원"
    if p >= 10:
        return f"{p:,.1f}원"
    return f"{p:,.2f}원"


def fmt_money(v, currency="KRW"):
    try:
        v = float(v)
    except Exception:
        return str(v)
    if currency == "USD":
        return f"${v:,.2f}"
    return f"{v:,.0f}원"


def fmt_money_signed(v, currency="KRW"):
    try:
        v = float(v)
    except Exception:
        return str(v)
    sign = "+" if v >= 0 else "-"
    if currency == "USD":
        return f"{sign}${abs(v):,.2f}"
    return f"{sign}{abs(v):,.0f}원"
