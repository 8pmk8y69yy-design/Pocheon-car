# -*- coding: utf-8 -*-
"""1분 주식 RSI 계산 · 고점 대비 하락 계단식 디스코드 알림 루프.

· 표에는 RSI 숫자와 색상(기준선 T, T-2, T-4)을 그대로 표시한다.
· RSI 34 이하 디스코드 알림은 보내지 않는다 (화면 표시 전용).
· 디스코드 알림은 고점 대비 하락률(-10% 시작, 5% 단위 계단식)만 보낸다.
  - dd_start(기본 10) 미만 하락은 알림 없음.
  - drop = -dd_raw(정밀 %) 로 계산해 level = dd_start + int((drop - dd_start) // dd_step) * dd_step.
  - rsi_state.json 의 종목별 dd_last_step(정수, 영구) 보다 level 이 클 때만 1번 전송 후 저장.
  - 날짜가 바뀌어도 같은 단계는 다시 알리지 않는다.
  - 5% 자동 회복 규칙: 알린 단계(last)보다 drop 이 RECOVER_GAP(5.0%p) 이상 반등하면
    (drop <= last - 5.0) dd_last_step 을 dd_level(drop) 으로 낮춘다. 알림은 보내지 않고
    기록만 낮춰서, 다시 그 단계까지 하락하면 또 알림이 가게 한다.
    예) last=10 → drop 5.0 이하로 회복 → 0 으로 리셋 → 다시 -10% 하락 시 알림.
        last=15 → drop 10.0 이하로 회복 → 10 → 다시 -15% 하락 시 알림.
"""
import json
import os
import time
from datetime import datetime
from pathlib import Path

import check

BASE_DIR = Path(__file__).resolve().parent
WEBHOOK_FILE = BASE_DIR / "rsi_webhook.txt"
LATEST_FILE = BASE_DIR / "rsi_latest.json"
STATE_FILE = BASE_DIR / "rsi_state.json"
RELOAD_FILE = BASE_DIR / "rsi_reload.flag"
CYCLE_SECONDS = 60
RECOVER_GAP = 5.0  # 알린 단계보다 이만큼(%p) 이상 반등하면 단계를 낮춰 다시 알림받게 한다


def _write_latest(payload: dict) -> None:
    tmp = LATEST_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, LATEST_FILE)


def dd_level(drop: float, dd_start: float, dd_step: float) -> int:
    """도달한 고점 대비 하락 단계(정수 %). dd_start 미만이면 0."""
    if drop < dd_start or dd_start <= 0 or dd_step <= 0:
        return 0
    return int(dd_start + int((drop - dd_start) // dd_step) * dd_step)


def update_dd_steps(steps: dict, by_sym: dict, dd_start: float, dd_step: float):
    """종목별 dd_last_step 을 갱신하고 새로 알릴 hits 목록과 변경 여부를 돌려준다.

    · level > last  → 새 단계 알림 대상. steps[sym] = level
    · last > 0 이고 drop <= last - RECOVER_GAP(5.0) → 회복. steps[sym] = dd_level(drop)
      (알림은 보내지 않고 기록만 낮춘다. 다시 그 단계까지 하락하면 level > last 가 되어 재알림)
    반환: (hits, changed)
    """
    hits = []
    changed = False
    if dd_start <= 0 or dd_step <= 0:
        return hits, changed
    for row in by_sym.values():
        dd_raw = row.get("dd_raw")
        if dd_raw is None:
            continue
        sym = row["symbol"]
        drop = -float(dd_raw)  # 예: -12.4% → drop = 12.4
        level = dd_level(drop, dd_start, dd_step)
        last = int(steps.get(sym, 0) or 0)
        if level > last:
            hits.append({
                "symbol": sym,
                "price": row["price"],
                "peak": row["peak"],
                "dd_raw": dd_raw,
                "dd_pct": row["dd_pct"],
                "level": level,
            })
            steps[sym] = level
            changed = True
        elif last > 0 and drop <= last - RECOVER_GAP:
            new_level = dd_level(drop, dd_start, dd_step)
            if new_level != last:
                steps[sym] = new_level
                changed = True
    return hits, changed


def run_once() -> None:
    """매 주기: rsi_config.json(기준선·종목·고점대비)을 읽어 계산하고 알림을 보낸다."""
    now_kst = datetime.now(check.KST)
    cfg = check.load_config()
    threshold = float(cfg["threshold"])
    symbols = list(cfg["symbols"])
    dd_start = float(cfg.get("dd_start") or 0.0)
    dd_step = float(cfg.get("dd_step") or 5.0)
    names = cfg.get("names") if isinstance(cfg.get("names"), dict) else {}

    snaps = check.collect_snapshot(symbols)

    by_sym: dict[str, dict] = {}
    for s in snaps:
        sym = s["symbol"]
        if sym not in by_sym:
            by_sym[sym] = {
                "symbol": sym,
                "name": names.get(sym) or sym,
                "price": s["price"],
                "chg_pct": s.get("chg_pct"),
                "dd_pct": s.get("dd_pct"),
                "dd_raw": s.get("dd_raw"),
                "peak": s.get("peak"),
                "tfs": {},
                "tfs_diff": {},
            }
        by_sym[sym]["tfs"][s["tf_code"]] = round(s["rsi"], 2)
        if s.get("rsi_diff") is not None:
            by_sym[sym]["tfs_diff"][s["tf_code"]] = int(s["rsi_diff"])

    # 직전 rsi_latest.json 의 정상 데이터 (야후 일시 조회 실패 종목 유지용)
    prev_rows: dict[str, dict] = {}
    try:
        if LATEST_FILE.exists():
            prev_data = json.loads(LATEST_FILE.read_text(encoding="utf-8"))
            for r in (prev_data.get("rows") or []):
                if isinstance(r, dict) and r.get("symbol") and r.get("tfs"):
                    prev_rows[r["symbol"]] = r
    except (OSError, ValueError, json.JSONDecodeError):
        prev_rows = {}

    # 이번 주기에 실제로 새로 받은 종목 (tfs 가 있는 행)
    fresh: dict[str, dict] = {sym: row for sym, row in by_sym.items() if row.get("tfs")}

    # 조회가 전부 실패해 tfs 가 빈 종목은 직전 정상 데이터(price·chg_pct·dd_pct·dd_raw·peak·tfs·tfs_diff)로
    # 덮어쓰지 않고 유지한다. 신규 추가 직후 한 번도 성공 못한 종목만 그대로 '-' 로 둔다.
    for sym in symbols:
        row = by_sym.get(sym)
        if row is not None and row.get("tfs"):
            continue
        old = prev_rows.get(sym)
        if not old:
            continue
        kept = dict(old)
        kept["symbol"] = sym
        kept["name"] = names.get(sym) or kept.get("name") or sym
        # 직전 정상값의 tfs_diff 를 함께 유지한다 (예전 버전 rsi_latest 에 없던 종목은 빈 맵)
        if not isinstance(kept.get("tfs_diff"), dict):
            kept["tfs_diff"] = {}
        kept["stale"] = True
        by_sym[sym] = kept

    payload = {
        "updated_at": now_kst.strftime("%m/%d %H:%M:%S"),
        "threshold": threshold,
        "dd_start": dd_start,
        "dd_step": dd_step,
        "names": names,
        "stale_symbols": [sym for sym, row in by_sym.items() if row.get("stale")],
        "rows": list(by_sym.values()),
    }
    _write_latest(payload)

    webhook_url = ""
    if WEBHOOK_FILE.exists():
        webhook_url = WEBHOOK_FILE.read_text(encoding="utf-8", errors="replace").strip()

    if not webhook_url:
        print(f"[{payload['updated_at']}] 수치 갱신 완료 (웹훅 미설정)")
        return

    # 고점 대비 하락 계단식 알림 + 5% 자동 회복 (종목별 dd_last_step 영구 저장)
    # 조회 실패로 직전 값을 유지한 stale 종목은 알림 계산에서 제외한다 (새로 받은 종목만)
    steps = check.load_dd_state(STATE_FILE)
    hits, steps_changed = update_dd_steps(steps, fresh, dd_start, dd_step)

    if hits:
        hits.sort(key=lambda h: h["level"], reverse=True)
        msg = check.build_dd_alert_payload(hits, now_kst.strftime("%Y-%m-%d"), dd_start, dd_step)
        check.post_discord(webhook_url, msg)
        check.save_dd_state(steps, STATE_FILE, extra={
            "last_run_kst": now_kst.isoformat(timespec="seconds"),
            "last_alert_kst": now_kst.isoformat(timespec="seconds"),
        })
        print(f"[{payload['updated_at']}] 고점 대비 하락 알림 {len(hits)}건 전송!")
    elif steps_changed:
        # 알림 없이 회복만 반영된 경우에도 dd_last_step 을 저장한다
        check.save_dd_state(steps, STATE_FILE, extra={
            "last_run_kst": now_kst.isoformat(timespec="seconds"),
        })
        print(f"[{payload['updated_at']}] 수치 갱신 완료 (고점대비 회복 반영 · 알림 없음)")
    else:
        print(f"[{payload['updated_at']}] 수치 갱신 완료 (고점대비 새 구간 없음)")


def _wait_next_cycle(max_seconds: int = CYCLE_SECONDS) -> bool:
    """CYCLE_SECONDS 만큼 기다리되, rsi_reload.flag 가 생기면 즉시 깨어난다."""
    deadline = time.time() + max_seconds
    while True:
        if RELOAD_FILE.exists():
            try:
                RELOAD_FILE.unlink()
            except OSError:
                pass
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.5)


if __name__ == "__main__":
    print("[RSI] 1분 단위 감시 시작!")
    while True:
        try:
            run_once()
        except Exception as exc:
            print(f"[RSI 오류] {exc}")
        _wait_next_cycle(CYCLE_SECONDS)
