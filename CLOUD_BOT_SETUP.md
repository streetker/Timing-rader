# ☁️ GitHub Actions 무중단 봇 3종 — 30초 설정 가이드

피클 크레딧이 다 차서 미니앱이 멈추거나, 집 PC가 꺼져 있어도 **업비트 · 국장 · 미장** 모의 자동매매 봇 3종이
GitHub Actions(무료 · 24시간)에서 계속 돌아갑니다. **디스코드 알림이 최우선**이라, 체결(매수/익절/손절/마감청산)이
나면 그 즉시 디스코드로 전송합니다.

> ⚠️ 이 저장소(`streetker/Timing-rader`)는 **PUBLIC** 입니다.
> 웹훅 주소·키움 앱키 같은 비밀값을 파일에 적지 마세요. 오직 아래 **Secrets** 칸에만 넣습니다.

---

## 0) 워크플로 파일 만들기 (처음 한 번, 파일 1개)

`.github/workflows/cloud-bots.yml` 파일 하나가 세 봇의 스케줄러입니다. 아직 없으면 웹에서 30초면 만듭니다.

1. GitHub에서 이 저장소 → `Add file` → `Create new file`
2. 파일 이름 칸에 **`.github/workflows/cloud-bots.yml`** 를 통째로 입력 (`.github/workflows` 폴더는 자동으로 생깁니다)
3. 아래 코드 블록을 **그대로 복사해서 붙여넣기** → 오른쪽 위 초록색 `Commit changes...` → `Commit changes`

```yaml
name: Timing Radar Cloud Bots (3종 통합)

# ☁️ 무중단 모의 자동매매 3종을 한 파일로 묶은 통합 워크플로.
#   · 업비트 : */10 * * * *      (24시간, 10분마다)
#   · 국장   : */15 0-11 * * 1-5 (평일 KST 09:00~20:45, 15분마다)
#   · 미장   : */30 14-21 * * 1-5(평일 UTC 14:00~21:30, 30분마다)
# 수동 실행(workflow_dispatch)하면 세 봇이 한 번에 한 번씩 돕니다.
on:
  schedule:
    - cron: '*/10 * * * *'
    - cron: '*/15 0-11 * * 1-5'
    - cron: '*/30 14-21 * * 1-5'
  workflow_dispatch:

permissions:
  contents: write

concurrency:
  group: cloud-bots-${{ github.event.schedule || 'manual' }}
  cancel-in-progress: false

jobs:
  upbit:
    if: github.event_name == 'workflow_dispatch' || github.event.schedule == '*/10 * * * *'
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: '3.11'
      - name: Run Upbit cloud bot
        env:
          DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}
        run: python3 cloud_bots/upbit_cloud_bot.py
      - name: Commit upbit_state.json
        if: always()
        run: |
          git config user.name "timing-radar-bot"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add upbit_state.json
          if git diff --cached --quiet; then echo "no state change"; exit 0; fi
          git commit -m "chore(upbit): cloud bot state sync [skip ci]"
          for i in 1 2 3; do
            if ! git pull --rebase --autostash origin main; then git rebase --abort 2>/dev/null || true; fi
            if git push origin HEAD:main; then echo "pushed upbit_state.json"; exit 0; fi
            sleep 4
          done
          echo "::error::state push failed after 3 attempts"
          exit 1

  kr:
    if: github.event_name == 'workflow_dispatch' || github.event.schedule == '*/15 0-11 * * 1-5'
    runs-on: ubuntu-latest
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: '3.11'
      - name: Run KR cloud bot
        env:
          DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}
          KIWOOM_MOCK_APP_KEY: ${{ secrets.KIWOOM_MOCK_APP_KEY }}
          KIWOOM_MOCK_APP_SECRET: ${{ secrets.KIWOOM_MOCK_APP_SECRET }}
        run: python3 cloud_bots/kr_cloud_bot.py
      - name: Commit kr_state.json
        if: always()
        run: |
          git config user.name "timing-radar-bot"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add kr_state.json
          if git diff --cached --quiet; then echo "no state change"; exit 0; fi
          git commit -m "chore(kr): cloud bot state sync [skip ci]"
          for i in 1 2 3; do
            if ! git pull --rebase --autostash origin main; then git rebase --abort 2>/dev/null || true; fi
            if git push origin HEAD:main; then echo "pushed kr_state.json"; exit 0; fi
            sleep 4
          done
          echo "::error::state push failed after 3 attempts"
          exit 1

  us:
    if: github.event_name == 'workflow_dispatch' || github.event.schedule == '*/30 14-21 * * 1-5'
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: '3.11'
      - name: Run US cloud bot
        env:
          DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}
          KIWOOM_MOCK_APP_KEY: ${{ secrets.KIWOOM_MOCK_APP_KEY }}
          KIWOOM_MOCK_APP_SECRET: ${{ secrets.KIWOOM_MOCK_APP_SECRET }}
        run: python3 cloud_bots/us_cloud_bot.py
      - name: Commit us_state.json
        if: always()
        run: |
          git config user.name "timing-radar-bot"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add us_state.json
          if git diff --cached --quiet; then echo "no state change"; exit 0; fi
          git commit -m "chore(us): cloud bot state sync [skip ci]"
          for i in 1 2 3; do
            if ! git pull --rebase --autostash origin main; then git rebase --abort 2>/dev/null || true; fi
            if git push origin HEAD:main; then echo "pushed us_state.json"; exit 0; fi
            sleep 4
          done
          echo "::error::state push failed after 3 attempts"
          exit 1
```

> 저장 공간을 줄이고 싶은 분은 봇별 3개 파일로 나눠도 똑같이 동작합니다: `.github/workflows/upbit-bot.yml`, `kr-bot.yml`, `us-bot.yml` (셋 중 **한 방식만** 쓰세요).

## 1) Secrets 등록 (30초)

👉 **https://github.com/streetker/Timing-rader/settings/secrets/actions**

`New repository secret` 버튼을 눌러 아래 3개를 하나씩 저장합니다.

| Secret 이름 | 필수/선택 | 무엇을 넣나 | 없으면? |
|---|---|---|---|
| `DISCORD_WEBHOOK_URL` | **필수** | 기존에 쓰던 디스코드 웹훅 주소 (`https://discord.com/api/webhooks/...`) | 알림만 안 옴. 봇 매매는 계속 돎(로그에 경고만) |
| `KIWOOM_MOCK_APP_KEY` | 선택 | 키움 모의투자 앱키 | 없어도 공개 시세 기준 **가상 체결 + 디스코드 알림** 정상 동작 |
| `KIWOOM_MOCK_APP_SECRET` | 선택 | 키움 모의투자 시크릿 | 위와 같음 (키 2개는 함께 넣어야 동작) |

* 이름은 위 표와 **한 글자도 다르면 안 됩니다** (대문자·밑줄 그대로).
* 값은 붙여넣기 후 `Add secret` 한 번. 저장한 값은 다시 볼 수 없으니, 잘못 넣었으면 `Update`로 덮어쓰면 됩니다.
* `KIWOOM_MOCK_APP_KEY/SECRET` 을 넣으면: 국장은 키움 모의계좌 `81411606` 에 **1:1 미러링 주문**, 미장은 해외 모의계좌 `61121230` 에 지정가 주문이 나갑니다(모의투자라 실제 돈 아님).

## 2) 잘 도는지 30초 확인

1. 👉 **https://github.com/streetker/Timing-rader/actions** 에 들어갑니다.
2. 왼쪽에서 `Timing Radar Cloud Bots (3종 통합)` → `Run workflow` → `Run workflow` 를 누릅니다(수동 즉시 실행 — 세 봇이 한 번씩 돕니다).
3. 1~2분 뒤 초록 체크가 뜨고, 로그에 아래가 보이면 성공:

```
[upbit-cloud] 디스코드 전송 완료 (http 204, 시도 1/3)     ← 체결이 있었을 때
{"ok": true, ... "discord": {"configured": true, ...}}   ← 마지막 줄 요약
```

* `"configured": false` 가 보이면 → `DISCORD_WEBHOOK_URL` Secret 이름/값을 다시 확인하세요.
* `"skipped": "kr_holiday:2027-01-01"` 처럼 보이면 → 정상입니다(주말·공휴일·장외 시간은 자동 스킵).

## 3) 무엇이 언제 도나

| 봇 | 실행 시각 (KST) | 크론 (UTC) | 상태 파일 |
|---|---|---|---|
| 🪙 업비트 | **10분마다 24시간** | `*/10 * * * *` | `upbit_state.json` |
| 🇰🇷 국장 | 평일 **09:00~15:30** (15분마다) | `*/15 0-11 * * 1-5` | `kr_state.json` |
| 🇺🇸 미장 | 평일 **23:30~06:00** (30분마다, 미국 동부시간 09:30~16:00 기준) | `*/30 14-21 * * 1-5` | `us_state.json` |

* 봇이 매매하면 상태 파일을 고쳐서 저장소에 자동 커밋(`[skip ci]`)합니다. 커밋이 곧 "살아있다"는 증거입니다.
* GitHub Actions 무료 크론은 **몇 분 늦게** 도는 일이 흔합니다(특히 정각·30분). 10분 크론이 12~17분 간격으로 보일 수 있지만 정상입니다.
* 3종 모두 매 실행마다 마지막 줄에 JSON 요약을 찍습니다.

## 4) 안전장치 (알아두면 좋은 것)

* **집 PC 1초 봇이 살아 있으면 클라우드 봇은 양보합니다.** `upbit_state.json` 의 `source` 가 `pc_1s_daemon` 이고
  `updatedAt` 이 2시간 이내면 아무 매매도 하지 않고 요약만 찍고 끝냅니다. PC가 꺼져 2시간 넘게 갱신이 없으면
  클라우드 봇이 그 장부를 이어받아(`source: github_actions`) 바로 매매를 시작합니다.
* **일시 정지하고 싶을 때**: `upbit_state.json` / `kr_state.json` / `us_state.json` 맨 위 `"paused": true` 로 바꾸면
  그 봇은 아무것도 하지 않고 끝냅니다(되돌리려면 `false`). GitHub 웹에서 파일 ✏️ Edit 로 30초면 됩니다.
* **비밀값은 코드에 없습니다.** 봇들은 `DISCORD_WEBHOOK_URL` 등 환경변수(Secrets)만 읽고, 값을 로그·파일에 남기지 않습니다.
* 미니앱 봇과 클라우드 봇은 **각자 자기 장부**로 도는 모의(가상) 계좌입니다. 미니앱이 아직 돌고 있으면 둘 다 매매할 수 있어
  디스코드 알림이 겹칠 수 있으니, 클라우드 봇만 쓰고 싶으면 미니앱 자동매매를 꺼 두거나 클라우드 봇을 `paused` 로 두세요.

## 5) 체결 알림 예시

```
🟢 [☁️ 업비트 클라우드봇 · 익절] 스타크넷(STRK)
`61,372.96개` @ `105.0원` · 전량 → +186,787원 (+2.94%)
└ 과열 3/4 조기 익절 (+2.94%)
현금 93,394원 · 총자산 12,883,322원 (+28.83%) · ☁️ GitHub Actions
```

사고팔기 직전에는 `⚡ 예비 손절 / 예비 익절 / 예비 조기익절` 알림도 먼저 보내줍니다(같은 종목 30분 중복 방지).
