#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""디스코드 웹훅 알림 유틸 (표준 라이브러리 urllib.request 전용).

원칙
  · 웹훅 URL 은 오직 환경변수 DISCORD_WEBHOOK_URL 에서만 읽는다 (GitHub Actions Secret).
    코드·상태파일·로그 어디에도 저장/출력하지 않는다.
  · 실패하면 2회 재시도(총 3회 시도). 429(속도 제한)면 retry_after 만큼 기다린다.
  · DISCORD_WEBHOOK_URL 이 비어 있으면 경고 로그만 남기고 False 를 돌려준다.
    → 봇의 매매 진행은 절대 멈추지 않는다.
"""
import json
import os
import time
import urllib.error
import urllib.request

WEBHOOK_ENV = "DISCORD_WEBHOOK_URL"
DEFAULT_USERNAME = "타이밍 레이더 클라우드봇"
MAX_RETRIES = 2          # 최초 1회 + 재시도 2회
BACKOFF_SEC = (1.2, 3.0)
MAX_CONTENT = 1900       # 디스코드 2000자 제한 안전 마진


def webhook_url():
    return (os.environ.get(WEBHOOK_ENV) or "").strip()


def is_configured():
    return bool(webhook_url())


def _scrub(text, url):
    """오류 메시지에 웹훅 주소가 섞여 나오지 않게 지운다."""
    s = str(text)
    if url:
        s = s.replace(url, "***")
        parts = url.rsplit("/", 1)
        if len(parts) == 2 and len(parts[1]) >= 8:
            s = s.replace(parts[1], "***")
    return s[:200]


def send(content=None, embeds=None, username=DEFAULT_USERNAME, dry_run=False, label="discord"):
    """디스코드로 메시지 1건 전송. 반환: (성공여부, 사유문자열)."""
    url = webhook_url()
    if dry_run:
        preview = (content or "").replace("\n", " | ")[:160]
        print(f"[{label}] (dry-run) 전송 예정: {preview}", flush=True)
        return False, "dry_run"
    if not url:
        print(f"[{label}] 경고: {WEBHOOK_ENV} 미설정 — 알림을 건너뜁니다(봇은 계속 진행).", flush=True)
        return False, "webhook_not_set"
    looks_like_webhook = (
        url.startswith("https://")
        and ("discord.com/" in url or "discordapp.com/" in url)
        and "/api/webhooks/" in url
    )
    if not looks_like_webhook:
        print(f"[{label}] 경고: {WEBHOOK_ENV} 형식이 디스코드 웹훅 주소가 아닙니다 — 건너뜁니다.", flush=True)
        return False, "webhook_bad_format"

    payload = {"username": username}
    if content:
        payload["content"] = content[:MAX_CONTENT]
    if embeds:
        payload["embeds"] = embeds[:10]
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "TimingRadarCloudBot/1.0",
    }

    last_err = ""
    for attempt in range(MAX_RETRIES + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                status = getattr(resp, "status", 0) or resp.getcode()
                resp.read()
            if 200 <= int(status) < 300:
                print(f"[{label}] 디스코드 전송 완료 (http {status}, 시도 {attempt + 1}/{MAX_RETRIES + 1})", flush=True)
                return True, f"http_{status}"
            last_err = f"http_{status}"
        except urllib.error.HTTPError as e:
            last_err = f"http_{e.code}"
            if e.code == 429:
                wait = 1.5
                try:
                    info = json.loads(e.read().decode("utf-8", errors="replace"))
                    wait = min(10.0, float(info.get("retry_after", 1.5)) + 0.3)
                except Exception:
                    pass
                print(f"[{label}] 디스코드 속도 제한(429) — {wait:.1f}초 대기 후 재시도", flush=True)
                time.sleep(wait)
                continue
            if 500 <= int(e.code) < 600:
                last_err = f"http_{e.code}"
            else:
                # 4xx (400/401/403/404) 는 재시도해도 같으므로 즉시 종료
                print(f"[{label}] 디스코드 전송 실패: {_scrub(last_err, url)}", flush=True)
                return False, last_err
        except Exception as e:  # noqa: BLE001 - 네트워크 오류는 재시도
            last_err = _scrub(e, url)

        if attempt < MAX_RETRIES:
            wait = BACKOFF_SEC[min(attempt, len(BACKOFF_SEC) - 1)]
            print(f"[{label}] 디스코드 전송 실패({last_err}) — {wait:.1f}초 후 재시도 {attempt + 1}/{MAX_RETRIES}", flush=True)
            time.sleep(wait)

    print(f"[{label}] 디스코드 전송 최종 실패: {last_err}", flush=True)
    return False, last_err


# ─── 메시지 포맷 ─────────────────────────────────────────────────────────────
def _fmt_price(p, currency):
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


def _fmt_qty(q):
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
    return s.rstrip("0").rstrip(".") if "." in s else s


def _fmt_money(v, currency, signed=False):
    try:
        v = float(v)
    except Exception:
        return str(v)
    if currency == "USD":
        return (f"{'+' if v >= 0 else '-'}${abs(v):,.2f}") if signed else f"${v:,.2f}"
    return (f"{'+' if v >= 0 else '-'}{abs(v):,.0f}원") if signed else f"{v:,.0f}원"


def compose_trade(bot_label, side, name, symbol, qty, price, currency="KRW", stage="",
                  pnl=None, pnl_pct=None, cost=None, reason="", footer=""):
    """체결 1건을 깔끔한 한국어 디스코드 메시지로 조립한다."""
    side = str(side).upper()
    title_name = f"{name}({symbol})" if symbol and symbol not in str(name) else f"{name}"
    if side == "BUY":
        icon, action = "🔵", "매수"
    else:
        if pnl is None or pnl > 0:
            icon, action = "🟢", "익절"
        elif pnl < 0:
            icon, action = "🔴", "손절"
        else:
            icon, action = "⚪", "본전"
    lines = [f"{icon} **[{bot_label} · {action}] {title_name}**"]
    qty_txt = _fmt_qty(qty)
    unit = "주" if currency == "USD" else "개"
    if side == "BUY":
        head = f"`{qty_txt}{unit}` @ `{_fmt_price(price, currency)}`"
        if cost:
            head += f" · 주문 {_fmt_money(cost, currency)}"
        if stage:
            head += f" · {stage}"
        lines.append(head)
    else:
        head = f"`{qty_txt}{unit}` @ `{_fmt_price(price, currency)}`"
        if stage:
            head += f" · {stage}"
        if pnl is not None:
            head += f" → **`{_fmt_money(pnl, currency, signed=True)} ({float(pnl_pct or 0):+.2f}%)`**"
        lines.append(head)
    if reason:
        lines.append(f"└ {reason}")
    if footer:
        lines.append(footer)
    return "\n".join(lines)


def compose_prealert(bot_label, text):
    return f"⚡ **[{bot_label}]** {text}"


def notify_trade(*args, **kwargs):
    """compose_trade 로 조립해 즉시 전송. dry_run 은 kwargs 로 전달."""
    dry_run = kwargs.pop("dry_run", False)
    label = kwargs.pop("log_label", "discord")
    content = compose_trade(*args, **kwargs)
    ok, result = send(content, dry_run=dry_run, label=label)
    return ok, result
