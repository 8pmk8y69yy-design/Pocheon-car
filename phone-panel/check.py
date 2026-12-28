#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""공기계 1분 RSI · 고점 대비 하락 알림 엔진 (Yahoo Finance 정식 차트 데이터).

기존 Pickle 예약 작업 `scheduled-actions/📉-soxx-qqq-rsi-34-이하-알림/check.sh` 와
같은 Yahoo Finance 정식 차트 데이터(query1.finance.yahoo.com/v8/finance/chart)와
같은 RSI(14, Wilder) 계산식을 쓴다.

  · 종목: rsi_config.json 의 symbols (기본 QQQ · VOO · DIA · SOXX · EWY, 웹에서 추가/삭제 가능)
  · 봉:   60분봉 · 120분봉 · 240분봉 · 일봉 · 주봉 · 월봉
  · 60분봉 계열은 프리·애프터마켓 봉 포함 (Yahoo Chart API includePrePost=true)
  · RSI 기준선: rsi_config.json 의 threshold (기본 34.0) — 화면 숫자색 구분에 사용
  · 고점 대비 하락 알림: dd_start(기본 10%)부터 dd_step(기본 5%) 계단식
    (예: -10% 도달 → 알림, 다음은 -15% 도달 시 → 알림 ... 종목별 dd_last_step 영구 저장)
  · RSI 30 이하 터치 알림(rsi_loop.py): 봉별 RSI 가 30 이하로 처음 내려오면 1번 알림,
    35 이상 회복하면 다시 알림 가능하도록 rsi_hit_state(종목:봉 별 True/False) 영구 저장
  · RSI 70 이상 과매수(익절) 알림(rsi_loop.py): 봉별 RSI 가 70 이상으로 처음 올라가면 1번 알림,
    65 이하 회복하면 다시 알림 가능하도록 rsi_high_state(종목:봉 별 True/False) 영구 저장
  · 비밀값: 웹훅 주소는 환경변수 DISCORD_WEBHOOK_URL 또는 rsi_webhook.txt 에서만 읽는다.

사용법:
  DISCORD_WEBHOOK_URL=... python3 check.py         확인 후 새로 걸린 게 있으면 디스코드로 알림
  DISCORD_WEBHOOK_URL=... python3 check.py --test  현재 종목 RSI 스냅샷으로 연결 테스트 메시지 1건 전송
  python3 check.py --dry-run                       네트워크 조회 + 콘솔 출력만 (전송·상태 저장 안 함)
"""

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_SYMBOLS = ["QQQ", "VOO", "DIA", "SOXX", "EWY"]
LABELS = {
    "QQQ": "QQQ (나스닥100)",
    "VOO": "VOO (S&P500)",
    "DIA": "DIA (다우존스)",
    "SOXX": "SOXX (반도체 ETF)",
    "EWY": "EWY (한국 지수 ETF)",
}
SYMBOLS = [(sym, LABELS[sym]) for sym in DEFAULT_SYMBOLS]

# (key, 라벨, Yahoo interval, Yahoo range, 60분봉에서 n개씩 묶어 만들지)
TFS = [
    ("60m", "60분봉", "60m", "3mo", 0),
    ("120m", "120분봉", "60m", "3mo", 2),
    ("240m", "240분봉", "60m", "3mo", 4),
    ("1d", "일봉", "1d", "6mo", 0),
    ("1wk", "주봉", "1wk", "2y", 0),
    ("1mo", "월봉", "1mo", "5y", 0),
]

THRESHOLD = 34.0
RSI_PERIOD = 14
RSI_MA_PERIOD = 14  # RSI(14) 의 이동평균 기간 (트레이딩뷰·토스 RSI (14, 14) 의 파란 선)
UA = "Mozilla/5.0"
KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
DEFAULT_STATE = ROOT / "state" / "rsi_state.json"
CONFIG_FILE = ROOT / "rsi_config.json"
DISCORD_HOSTS = {"discord.com", "discordapp.com", "canary.discord.com", "ptb.discord.com"}
# v12부터 주식 알림에는 username/avatar_url 을 넣지 않는다 (디스코드 웹훅 자체에 설정된 이름·프로필 사진 사용).
# 예전 코드 호환용으로 값만 남겨 둔다.
WEBHOOK_USERNAME = "🇺🇸"
WEBHOOK_AVATAR_URL = "https://8pmk8y69yy-design.github.io/Pocheon-car/assets/avatar-us.png"


# ---------------------------------------------------------------- 설정 (rsi_config.json)

def _clean_symbol(value):
    """티커 문자열을 정리한다 (대문자, 허용 문자만)."""
    s = str(value or "").strip().upper().replace(" ", "")
    if not s or len(s) > 15:
        return ""
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-^=")
    if any(ch not in allowed for ch in s):
        return ""
    return s


def load_config():
    """rsi_config.json 을 읽는다. 없거나 깨져 있으면 기본값.

    · threshold : RSI 기준선 (기본 34) — 화면 숫자색(노랑/주황/빨강) 기준
    · symbols   : 감시 종목 (기본 QQQ·VOO·DIA·SOXX·EWY)
    · dd_start  : 고점 대비 하락 알림 시작 % (기본 10, 0 이면 끔)
    · dd_step   : 추가 하락 알림 간격 % (기본 5)
    """
    cfg = {"threshold": THRESHOLD, "symbols": list(DEFAULT_SYMBOLS),
           "dd_start": 10.0, "dd_step": 5.0, "names": {}}
    try:
        if CONFIG_FILE.exists():
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                # 종목 표시 이름 맵 (한글 종목명으로 추가한 경우: {"005930.KS": "삼성전자"})
                nm = raw.get("names")
                if isinstance(nm, dict):
                    clean_nm = {}
                    for k, v in nm.items():
                        k2 = _clean_symbol(k)
                        if k2 and isinstance(v, str) and v.strip():
                            clean_nm[k2] = v.strip()[:24]
                    cfg["names"] = clean_nm
                # RSI 기준선
                try:
                    t = float(raw.get("threshold", THRESHOLD))
                    if math.isfinite(t) and 0 < t < 100:
                        cfg["threshold"] = t
                except (TypeError, ValueError):
                    pass
                # 감시 종목
                syms = raw.get("symbols")
                if isinstance(syms, list):
                    clean = []
                    for s in syms:
                        s2 = _clean_symbol(s)
                        if s2 and s2 not in clean:
                            clean.append(s2)
                    if clean:
                        cfg["symbols"] = clean
                # 고점 대비 하락 알림 시작 % (음수로 넣어도 abs 로 정규화, 0/빈칸이면 끔)
                try:
                    d = raw.get("dd_start")
                    if d is not None and str(d).strip() != "":
                        dv = abs(float(d))
                        if math.isfinite(dv) and dv < 100:
                            cfg["dd_start"] = dv
                except (TypeError, ValueError):
                    pass
                # 추가 하락 간격 %
                try:
                    stp = float(raw.get("dd_step", 5.0))
                    if math.isfinite(stp) and 0 < stp < 100:
                        cfg["dd_step"] = stp
                except (TypeError, ValueError):
                    pass
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        pass
    return cfg


def save_config(cfg):
    """rsi_config.json 에 원자적으로 저장한다."""
    out = {
        "threshold": float(cfg.get("threshold", THRESHOLD)),
        "symbols": list(cfg.get("symbols") or DEFAULT_SYMBOLS),
        "dd_start": abs(float(cfg.get("dd_start") or 0.0)),
        "dd_step": float(cfg.get("dd_step") or 5.0),
        "names": {str(k): str(v) for k, v in (cfg.get("names") or {}).items() if str(v).strip()},
    }
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_FILE)
    return out


# ---------------------------------------------------------------- 고점 대비 하락 단계 상태 (rsi_state.json)

PHONE_STATE_FILE = ROOT / "rsi_state.json"


def load_dd_state(state_path=None):
    """rsi_state.json 의 dd_last_step(종목별 마지막 알림 단계, 영구 보관)을 읽는다."""
    path = Path(state_path) if state_path else PHONE_STATE_FILE
    state = load_state(path)
    raw = state.get("dd_last_step")
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                iv = int(v)
            except (TypeError, ValueError):
                continue
            if iv > 0:
                out[str(k)] = iv
    return out


def save_dd_state(steps, state_path=None, extra=None):
    """dd_last_step 을 rsi_state.json 에 저장한다 (다른 필드는 유지)."""
    path = Path(state_path) if state_path else PHONE_STATE_FILE
    state = load_state(path)
    state["dd_last_step"] = {str(k): int(v) for k, v in steps.items() if int(v) > 0}
    if extra:
        state.update(extra)
    save_state(path, state)
    return state


def clear_symbol_dd_step(symbol, state_path=None):
    """종목을 표에서 삭제할 때 dd_last_step 에서도 그 종목 기록을 지운다."""
    steps = load_dd_state(state_path)
    if symbol in steps:
        steps.pop(symbol, None)
        save_dd_state(steps, state_path)
        return True
    return False


# ---------------------------------------------------------------- RSI 30 이하 터치 알림 상태 (rsi_hit_state)

def load_rsi_hit_state(state_path=None):
    """rsi_state.json 의 rsi_hit_state({종목:봉: True/False})를 읽는다."""
    path = Path(state_path) if state_path else PHONE_STATE_FILE
    state = load_state(path)
    raw = state.get("rsi_hit_state")
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, bool):
                out[str(k)] = v
    return out


def save_rsi_hit_state(hit_state, state_path=None, extra=None):
    """rsi_hit_state 를 rsi_state.json 에 저장한다 (다른 필드는 유지)."""
    path = Path(state_path) if state_path else PHONE_STATE_FILE
    state = load_state(path)
    state["rsi_hit_state"] = {str(k): bool(v) for k, v in hit_state.items()}
    if extra:
        state.update(extra)
    save_state(path, state)
    return state


def clear_symbol_rsi_hits(symbol, state_path=None):
    """종목을 표에서 삭제할 때 rsi_hit_state 에서 그 종목('SYM:봉') 기록을 지운다."""
    hits = load_rsi_hit_state(state_path)
    prefix = f"{symbol}:"
    removed = [k for k in hits if k.startswith(prefix)]
    if not removed:
        return False
    for k in removed:
        hits.pop(k, None)
    save_rsi_hit_state(hits, state_path)
    return True


# ---------------------------------------------------------------- RSI 70 이상 과매수(익절) 알림 상태 (rsi_high_state)

RSI_HIGH_TRIGGER = 70.0  # 이 값 이상으로 처음 올라가면 과매수(익절) 알림 1회
RSI_HIGH_RECOVER = 65.0  # 이 값 이하로 회복하면 상태를 꺼서 다음 돌파에 다시 알림


def load_rsi_high_state(state_path=None):
    """rsi_state.json 의 rsi_high_state({종목:봉: True/False})를 읽는다."""
    path = Path(state_path) if state_path else PHONE_STATE_FILE
    state = load_state(path)
    raw = state.get("rsi_high_state")
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, bool):
                out[str(k)] = v
    return out


def save_rsi_high_state(high_state, state_path=None, extra=None):
    """rsi_high_state 를 rsi_state.json 에 저장한다 (다른 필드는 유지)."""
    path = Path(state_path) if state_path else PHONE_STATE_FILE
    state = load_state(path)
    state["rsi_high_state"] = {str(k): bool(v) for k, v in high_state.items()}
    if extra:
        state.update(extra)
    save_state(path, state)
    return state


def clear_symbol_rsi_high_hits(symbol, state_path=None):
    """종목을 표에서 삭제할 때 rsi_high_state 에서 그 종목('SYM:봉') 기록을 지운다."""
    hits = load_rsi_high_state(state_path)
    prefix = f"{symbol}:"
    removed = [k for k in hits if k.startswith(prefix)]
    if not removed:
        return False
    for k in removed:
        hits.pop(k, None)
    save_rsi_high_state(hits, state_path)
    return True


# ---------------------------------------------------------------- 당일 -3% 하락 알림 상태 (drop3_alert_date)

DROP3_TRIGGER = -3.0  # 당일 등락률(%)이 이 값 이하이면 하루 1회 알림


def load_drop3_alert_date(state_path=None):
    """rsi_state.json 의 drop3_alert_date({종목: 'YYYY-MM-DD'})를 읽는다."""
    path = Path(state_path) if state_path else PHONE_STATE_FILE
    state = load_state(path)
    raw = state.get("drop3_alert_date")
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, str) and v.strip():
                out[str(k)] = v.strip()
    return out


def save_drop3_alert_date(alerted, state_path=None, extra=None):
    """drop3_alert_date 를 rsi_state.json 에 저장한다 (다른 필드는 유지)."""
    path = Path(state_path) if state_path else PHONE_STATE_FILE
    state = load_state(path)
    state["drop3_alert_date"] = {str(k): str(v) for k, v in alerted.items() if str(v).strip()}
    if extra:
        state.update(extra)
    save_state(path, state)
    return state


def clear_symbol_drop3_alert(symbol, state_path=None):
    """종목을 표에서 삭제할 때 drop3_alert_date 에서도 그 종목 기록을 지운다."""
    alerted = load_drop3_alert_date(state_path)
    if symbol in alerted:
        alerted.pop(symbol, None)
        save_drop3_alert_date(alerted, state_path)
        return True
    return False


def prune_drop3_alert(alerted, symbols) -> bool:
    """설정 종목 목록에 없는 종목의 drop3_alert_date 기록을 지운다."""
    sym_set = set(symbols)
    removed = False
    for k in list(alerted.keys()):
        if k not in sym_set:
            alerted.pop(k, None)
            removed = True
    return removed


def update_drop3_alerts(alerted, by_sym, today_kst, trigger=DROP3_TRIGGER):
    """fresh 종목 중 당일 등락률 chg_pct <= trigger 인 종목에 하루 1회만 알림.

    · alerted: {'SYM': 'YYYY-MM-DD'} — 마지막으로 알림 보낸 KST 날짜 (영구 저장)
    · stale 행(조회 실패로 직전 값 유지)은 건너뛴다.
    · chg_pct 가 None 인 종목은 건너뛴다.
    · alerted.get(sym) == today 이면 이미 오늘 알림을 보냈으므로 재알림 없음.
    · 날짜가 바뀌면(어제 날짜) 다시 알림 대상이 된다. 지난 날짜 기록은 정리한다.
    반환: (hits, changed)
    """
    hits = []
    changed = False
    today = today_kst if isinstance(today_kst, str) else today_kst.strftime("%Y-%m-%d")
    # 날짜가 바뀌면 이전 날짜 기록은 자동 초기화
    for sym in list(alerted.keys()):
        if alerted.get(sym) != today:
            alerted.pop(sym, None)
            changed = True
    for row in by_sym.values():
        if row.get("stale"):
            continue
        chg = row.get("chg_pct")
        if chg is None or isinstance(chg, bool):
            continue
        try:
            chg_f = float(chg)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(chg_f) or chg_f > trigger:
            continue
        sym = row["symbol"]
        if alerted.get(sym) == today:
            continue
        alerted[sym] = today
        changed = True
        hits.append({
            "symbol": sym,
            "name": row.get("name") or sym,
            "chg_pct": round(chg_f, 2),
            "price": row.get("price"),
            "dd_pct": row.get("dd_pct"),
        })
    return hits, changed


# ---------------------------------------------------------------- Yahoo Finance

def fetch_chart(symbol, interval, rng, retries=2):
    """Yahoo Finance 차트 API에서 봉 데이터와 meta 를 가져온다.

    반환: {"bars": [(timestamp, close), ...], "highs": [high, ...], "meta": {...}}
    includePrePost=true 를 붙여 60분봉에 프리·애프터마켓 봉까지 받는다
    (120분·240분봉은 이 60분봉을 묶어 계산하므로 함께 반영된다. 일·주·월봉은 영향 없음).
    """
    qsym = urllib.parse.quote(symbol, safe="")
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{qsym}"
           f"?interval={interval}&range={rng}&includePrePost=true")
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            })
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.headers.get("Content-Encoding", "identity") != "identity":
                    raise ValueError("compressed response")
                raw = resp.read(1_048_577)
            if len(raw) > 1_048_576:
                raise ValueError("response too large")
            data = json.loads(raw)
            res = (data.get("chart") or {}).get("result") or []
            if not res:
                raise ValueError(f"empty chart result for {symbol} {interval}")
            r0 = res[0]
            meta = r0.get("meta") or {}
            ts = r0.get("timestamp") or []
            q = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
            cs = q.get("close") or []
            hs = q.get("high") or []
            bars = []
            for t, c in zip(ts, cs):
                if c is not None and math.isfinite(c):
                    bars.append((t, float(c)))
            highs = []
            for h in hs:
                if h is not None and math.isfinite(h):
                    highs.append(float(h))
            if not bars:
                raise ValueError(f"no closes for {symbol} {interval}")
            return {"bars": bars, "highs": highs, "meta": meta}
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, TypeError, json.JSONDecodeError) as err:
            last_err = err
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise ValueError(f"fetch failed for {symbol} {interval}/{rng}: {last_err}")


def fetch_closes(symbol, interval, rng, retries=2):
    """Yahoo Finance 차트 API에서 (타임스탬프, 종가) 목록만 가져온다."""
    return fetch_chart(symbol, interval, rng, retries=retries)["bars"]


def probe_symbol(symbol):
    """티커가 실제로 시세를 조회할 수 있는지 가볍게 확인한다."""
    try:
        data = fetch_chart(symbol, "1d", "5d", retries=0)
        return bool(data["bars"])
    except Exception:
        return False


# ---------------------------------------------------------------- 한글 종목명 → 티커 (삼성전자 → 005930.KS)

def has_hangul(text):
    """한글(가~힣, ㄱ~ㅎ, ㅏ~ㅣ)이 하나라도 있으면 True."""
    for ch in str(text or ""):
        if "\uac00" <= ch <= "\ud7a3" or "\u3131" <= ch <= "\u318e":
            return True
    return False


def _market_suffix(market):
    """시장 이름 → 야후 접미사 (KOSDAQ/KONEX → .KQ, KOSPI → .KS)."""
    m = str(market or "").upper()
    if ("KOSDAQ" in m or "KONEX" in m or "코스닥" in m or "코넥스" in m or m == "KOE"):
        return ".KQ"
    if "KOSPI" in m or "코스피" in m or m == "KSC":
        return ".KS"
    return ""


def _http_json(url, timeout=6.0):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json",
        "Referer": "https://m.stock.naver.com/",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(200_000).decode("utf-8", errors="replace"))


def _naver_search(query):
    """네이버 금융 자동완성(모바일 front-api → 실패 시 ac.finance)에서 후보 {code,name,market,is_etf} 수집."""
    out = []
    q = urllib.parse.quote(query)
    try:
        data = _http_json(f"https://m.stock.naver.com/front-api/search?q={q}&target=stock&page=1&size=10")
        items = ((data or {}).get("result") or {}).get("items") or []
        for it in items:
            if not isinstance(it, dict):
                continue
            code = str(it.get("code") or "").strip().upper()
            name = str(it.get("name") or "").strip()
            market = str(it.get("typeCode") or it.get("typeName") or "")
            if not code or not name:
                continue
            end_type = it.get("stockEndType")
            out.append({"code": code, "name": name, "market": market,
                        "is_etf": bool(it.get("isEtf")) or (end_type not in (None, "stock"))})
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        pass
    if out:
        return out
    try:
        data = _http_json(f"https://ac.finance.naver.com/ac?q={q}&target=stock")
        for group in (data or {}).get("items") or []:
            if not isinstance(group, list):
                continue
            for it in group:
                if isinstance(it, list) and len(it) >= 3:
                    code, name, market = str(it[0]).strip().upper(), str(it[1]).strip(), str(it[2])
                    if code and name:
                        out.append({"code": code, "name": name, "market": market, "is_etf": False})
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        pass
    return out


def _yahoo_search(query):
    """Yahoo Finance 검색 API 후보 (한국 종목 exchange: KSC=코스피, KOE=코스닥)."""
    out = []
    q = urllib.parse.quote(query)
    try:
        data = _http_json(
            f"https://query2.finance.yahoo.com/v1/finance/search?q={q}&quotesCount=10&newsCount=0")
        for it in (data or {}).get("quotes") or []:
            sym = str(it.get("symbol") or "").strip().upper()
            name = str(it.get("shortname") or it.get("longname") or it.get("shortName") or "").strip()
            if not sym or not name:
                continue
            out.append({"code": sym.split(".")[0], "name": name,
                        "market": str(it.get("exchange") or ""),
                        "is_etf": str(it.get("quoteType") or "") != "EQUITY", "symbol": sym})
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        pass
    return out


def lookup_korean_symbol(query):
    """한글 종목명(예: 삼성전자, 에코프로비엠) → (티커, 이름) 예: ('005930.KS', '삼성전자').

    네이버 금융 자동완성 → Yahoo Search 순서로 후보를 모으고, Yahoo chart 조회(probe_symbol)를
    통과한 첫 후보만 돌려준다. 못 찾으면 ('', '').
    """
    q = str(query or "").strip()
    if not q:
        return "", ""
    cands = _naver_search(q) + _yahoo_search(q)
    norm_q = q.replace(" ", "").lower()

    def score(c):
        name = str(c.get("name") or "").replace(" ", "").lower()
        exact = 0 if name == norm_q else (1 if name.startswith(norm_q) else 2)
        return (1 if c.get("is_etf") else 0, exact)

    cands.sort(key=score)
    seen = set()
    for c in cands:
        code = str(c.get("code") or "").upper()
        if not code or not code.isalnum() or len(code) > 10:
            continue
        if c.get("symbol") and c["symbol"].endswith((".KS", ".KQ")):
            sym = c["symbol"]
        else:
            suffix = _market_suffix(c.get("market"))
            if not suffix or len(code) != 6:
                continue
            sym = code + suffix
        if sym in seen:
            continue
        seen.add(sym)
        if probe_symbol(sym):
            return sym, str(c.get("name") or "").strip()
    return "", ""


def resolve_symbol(query):
    """한글이면 종목명으로 티커를 찾고('삼성전자' → '005930.KS'), 아니면 티커 형식만 정리한다."""
    q = str(query or "").strip()
    if not q:
        return ""
    if has_hangul(q):
        return lookup_korean_symbol(q)[0]
    return _clean_symbol(q)


def resample_n(bars, n):
    """60분봉을 n개씩 묶어 (120분/240분봉) 종가로 만든다."""
    out = []
    for i in range(0, len(bars), n):
        chunk = bars[i:i + n]
        if chunk:
            out.append((chunk[-1][0], chunk[-1][1]))
    return out


def calc_rsi(closes, period=RSI_PERIOD):
    """Wilder RSI(14). 기존 check.sh와 같은 계산."""
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains) / period
    avg_l = sum(losses) / period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0.0)) / period
        avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / period
    if avg_l == 0:
        return 100.0
    rs = avg_g / avg_l
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def _rsi_from_avgs(avg_g, avg_l):
    """평균 상승폭·하락폭 → RSI 값 (하락폭이 0이면 100)."""
    if avg_l == 0:
        return 100.0
    rs = avg_g / avg_l
    return 100.0 - (100.0 / (1.0 + rs))


def calc_rsi_series(closes, period=RSI_PERIOD):
    """Wilder RSI(14) 전체 시계열 (closes[period] 봉부터 한 봉에 하나씩, 반올림 없음).

    calc_rsi() 와 같은 Wilder 평활을 쓰며, 마지막 값이 현재 RSI(14) 다.
    봉이 period+1 개보다 적으면 빈 목록.
    """
    if len(closes) < period + 1:
        return []
    gains, losses = [], []
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains) / period
    avg_l = sum(losses) / period
    series = [_rsi_from_avgs(avg_g, avg_l)]
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0.0)) / period
        avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / period
        series.append(_rsi_from_avgs(avg_g, avg_l))
    return series


def calc_rsi_ma(closes, period=RSI_PERIOD, ma_period=RSI_MA_PERIOD):
    """RSI(14) 의 14기간 단순이동평균 (트레이딩뷰·토스 RSI (14, 14) 의 파란 선).

    마지막 14개 RSI 값의 평균: sum(rsi_series[-14:]) / len(rsi_series[-14:]).
    RSI 값이 하나도 없으면 None.
    """
    series = calc_rsi_series(closes, period)
    if not series:
        return None
    window = series[-ma_period:]
    return sum(window) / len(window)


def round_half_away(value):
    """0.5는 0에서 먼 쪽으로 반올림한 정수 (표시용 하락률 정수)."""
    return int(math.copysign(math.floor(abs(value) + 0.5), value))


# ---------------------------------------------------------------- 스냅샷 계산

def collect_snapshot(symbols=None):
    """종목별 시세 지표(chg_pct · dd_pct · peak)와 6개 봉 RSI 스냅샷을 만든다.

    한 종목이 실패하면 그 종목만 건너뛰고 나머지는 계속 계산한다.
    전부 실패하면 ValueError.
    """
    cfg = load_config()
    if not symbols:
        symbols = cfg["symbols"]
    name_map = cfg.get("names") if isinstance(cfg.get("names"), dict) else {}
    snapshots = []
    ok_symbols = 0
    for sym in symbols:
        label = name_map.get(sym) or LABELS.get(sym, sym)
        try:
            chart60 = fetch_chart(sym, "60m", "3mo")
            daily = fetch_chart(sym, "1d", "1y")
            bars_60m = chart60["bars"]
            daily_closes = daily["bars"]
            if not bars_60m or not daily_closes:
                raise ValueError("no bars")

            price = float(bars_60m[-1][1])  # 현재가 (프리·애프터마켓 포함 최신 봉 종가)
            meta = daily.get("meta") or {}
            meta60 = chart60.get("meta") or {}

            # 52주 최고점: 일봉 1y high 최대값 + chart meta fiftyTwoWeekHigh 중 더 큰 값
            peak_candidates = []
            if daily.get("highs"):
                peak_candidates.append(max(daily["highs"]))
            for m in (meta, meta60):
                v = m.get("fiftyTwoWeekHigh")
                if isinstance(v, (int, float)) and v > 0:
                    peak_candidates.append(float(v))
            peak = max(peak_candidates) if peak_candidates else None
            dd_raw = round((price / peak - 1.0) * 100.0, 2) if peak else None
            dd_pct = round_half_away((price / peak - 1.0) * 100.0) if peak else None

            # 직전 정규장 종가(prev_close):
            #   60분봉 최신 봉 날짜가 일봉 마지막 봉보다 뒤(프리마켓) → 일봉 마지막 종가
            #   같은 날(정규장·애프터마켓·주말) → 일봉 직전 종가
            prev_close = None
            tzoff = int(meta.get("gmtoffset") or meta60.get("gmtoffset") or -18000)
            tz = timezone(timedelta(seconds=tzoff))
            d60 = datetime.fromtimestamp(bars_60m[-1][0], tz).date()
            dlast = datetime.fromtimestamp(daily_closes[-1][0], tz).date()
            if len(daily_closes) >= 2:
                if d60 > dlast:
                    prev_close = float(daily_closes[-1][1])
                else:
                    prev_close = float(daily_closes[-2][1])
            if prev_close is None:
                v = meta60.get("previousClose") or meta.get("previousClose") or meta.get("chartPreviousClose")
                if isinstance(v, (int, float)) and v > 0:
                    prev_close = float(v)
            chg_pct = round((price / prev_close - 1.0) * 100.0, 2) if prev_close else None
        except Exception as err:  # noqa: BLE001 - 한 종목 오류가 전체를 막지 않게
            print(f"[{sym}] 데이터 오류: {err}", file=sys.stderr)
            continue

        ok_symbols += 1
        for tf_code, tf_label, api_iv, rng, group_n in TFS:
            try:
                if group_n:
                    bars = resample_n(bars_60m, group_n)
                elif tf_code == "60m":
                    bars = bars_60m[-220:]
                elif tf_code == "1d":
                    bars = daily_closes
                else:
                    bars = fetch_closes(sym, api_iv, rng)
                closes = [b[1] for b in bars]
                rsi = calc_rsi(closes, RSI_PERIOD)
                if rsi is None:
                    raise ValueError("insufficient bars")
                rsi_ma = calc_rsi_ma(closes, RSI_PERIOD, RSI_MA_PERIOD)
                # 파란 선(RSI 14일선) 대비 비율 차이 % (34 / 37 → -8)
                rsi_diff = (int(round((rsi / rsi_ma - 1.0) * 100.0))
                            if rsi_ma is not None and rsi_ma > 0 else None)
            except Exception as err:  # noqa: BLE001
                print(f"[{sym} {tf_code}] 계산 오류: {err}", file=sys.stderr)
                continue
            snapshots.append({
                "symbol": sym,
                "label": label,
                "tf_code": tf_code,
                "tf": tf_label,
                "rsi": rsi,
                "rsi_ma": round(rsi_ma, 2) if rsi_ma is not None else None,
                "rsi_diff": rsi_diff,
                "price": round(price, 2),
                "chg_pct": chg_pct,
                "dd_pct": dd_pct,
                "dd_raw": dd_raw,
                "peak": round(peak, 2) if peak else None,
                "prev_close": round(prev_close, 2) if prev_close else None,
            })
    if ok_symbols == 0:
        raise ValueError("모든 종목 데이터 조회 실패")
    return snapshots


# ---------------------------------------------------------------- 디스코드 메시지


def _is_kr_symbol(sym):
    """한국 주식 티커(.KS 코스피 · .KQ 코스닥)면 True."""
    return str(sym or "").strip().upper().endswith((".KS", ".KQ"))


def fmt_price(sym, price):
    """가격 표기: 한국 주식(.KS/.KQ)은 원화 '3,885원', 그 외(미국)는 '$210.50'."""
    if price is None or isinstance(price, bool) or not isinstance(price, (int, float)):
        return ""
    try:
        p = float(price)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(p):
        return ""
    if _is_kr_symbol(sym):
        return f"{int(round(p)):,}원"
    return f"${p:,.2f}"


_KR_NAME_CACHE = {}   # '018880.KS' → '한온시스템' (찾은 한글명만 영구 캐시)
_KR_NAME_MISS_AT = {}  # 한글명을 못 찾은 시각 (10분 뒤에 다시 시도)
KR_NAME_RETRY_SECONDS = 600


def resolve_kr_name(sym):
    """한국 종목(.KS/.KQ) 티커 → 한글 종목명 (예: '018880.KS' → '한온시스템').

    names 맵에 없는 한국 종목을 위해 네이버 금융 자동완성(코드 검색)에서 한글명을 찾고,
    없으면 야후 메타데이터(shortName / longName) 중 한글이 있는 이름을 쓴다.
    못 찾으면 빈 문자열. 한국 종목이 아니어도 빈 문자열.
    """
    s = str(sym or "").strip().upper()
    if not _is_kr_symbol(s):
        return ""
    if s in _KR_NAME_CACHE:
        return _KR_NAME_CACHE[s]
    now = time.time()
    if now - _KR_NAME_MISS_AT.get(s, 0) < KR_NAME_RETRY_SECONDS:
        return ""
    code = s.split(".", 1)[0]
    name = ""
    try:
        cands = _naver_search(code)
        for c in cands:  # 코드가 정확히 같은 후보의 한글명 우선
            if str(c.get("code") or "").upper() != code:
                continue
            c_name = str(c.get("name") or "").strip()
            if c_name and has_hangul(c_name):
                name = c_name
                break
        if not name:  # 차선: 후보 중 한글이 든 이름
            for c in cands:
                c_name = str(c.get("name") or "").strip()
                if c_name and has_hangul(c_name):
                    name = c_name
                    break
    except Exception:  # noqa: BLE001 - 이름 조회 실패가 알림을 막지 않게
        pass
    if not name:
        try:
            meta = fetch_chart(s, "1d", "5d", retries=0).get("meta") or {}
            for key in ("shortName", "longName"):
                v = str(meta.get(key) or "").strip()
                if v and has_hangul(v):
                    name = v
                    break
        except Exception:  # noqa: BLE001
            pass
    name = name[:24]
    if name:
        _KR_NAME_CACHE[s] = name
    else:
        _KR_NAME_MISS_AT[s] = now
    return name


def display_name(row):
    """알림에 찍을 종목명: 한글 종목명(label·name)이 있으면 그대로, 없으면 한글명 조회 → 티커(symbol).

    한국 종목(.KS/.KQ)인데 label·name 이 비어 있거나 티커 그대로면 resolve_kr_name 으로
    한글명(예: 018880.KS → 한온시스템)을 찾아 쓴다. 못 찾으면 기존처럼 티커(symbol).
    """
    if isinstance(row, dict):
        symbol = str(row.get("symbol") or "").strip()
        for key in ("label", "name"):
            v = row.get(key)
            if isinstance(v, str) and v.strip():
                text = v.strip()
                if text.upper() == symbol.upper() or not has_hangul(text):
                    kr = resolve_kr_name(symbol)
                    if kr:
                        return kr
                return text
        kr = resolve_kr_name(symbol)
        if kr:
            return kr
        return symbol
    text = str(row or "").strip()
    kr = resolve_kr_name(text)
    if kr:
        return kr
    return text


def _dd_pct_value(h):
    """고점 대비 하락률 % (정밀값 dd_raw 우선, 없으면 반올림 정수 dd_pct). 없으면 None."""
    for key in ("dd_raw", "dd_pct"):
        v = h.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
            return float(v)
    return None


def _simple_footer():
    """모든 주식 알림 공통 짧은 footer."""
    return {"text": "1분마다 확인"}


def _short_tf(tf_label):
    return (tf_label.replace("분봉", "분")
                    .replace("일봉", "일")
                    .replace("주봉", "주")
                    .replace("월봉", "월"))


def build_alert_payload(hits, today_kst=None, threshold=None):
    """RSI 기준선 이하 감지 알림 메시지 (초심플 · 날짜 없음).

    1종목)  📉 한온시스템 RSI 34 이하
            일봉 RSI 25.50 · 현재 3,885원
    여러 종목)  📉 RSI 34 이하 알림
                • **한온시스템** 일봉 RSI 25.50 · 현재 3,885원
    """
    t = THRESHOLD if threshold is None else float(threshold)

    def _desc(h):
        cur = fmt_price(h.get("symbol"), h.get("price"))
        return f"{h['tf']} RSI {h['rsi']:.2f}" + (f" · 현재 {cur}" if cur else "")

    if len(hits) == 1:
        embed = {
            "title": f"📉 {display_name(hits[0])} RSI {t:g} 이하",
            "description": _desc(hits[0]),
            "color": 0xE74C3C,
            "footer": _simple_footer(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    else:
        lines = [f"• **{display_name(h)}** {_desc(h)}" for h in hits]
        embed = {
            "title": f"📉 RSI {t:g} 이하 알림",
            "description": "\n".join(lines),
            "color": 0xE74C3C,
            "footer": _simple_footer(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    return {
        "allowed_mentions": {"parse": []},
        "embeds": [embed],
    }


def build_dd_alert_payload(hits, today_kst=None, dd_start=10.0, dd_step=5.0):
    """고점(52주 최고) 대비 하락률 계단식 알림 메시지 (초심플 2줄 · 날짜·긴 안내 없음).

    hits 각 항목: symbol, price, peak, dd_raw(음수 %), level(예: 10/15/20)
    1종목)  📉 한온시스템 하락알림
            고점대비 -45.8% · 현재 11,770원 / 최고 21,725원
    여러 종목)  📉 고점대비 하락알림
                • **한온시스템** · -45.8% · 현재 11,770원 / 최고 21,725원
    """
    def _dd_txt(h):
        dd = _dd_pct_value(h)
        return f"{dd:.1f}%" if dd is not None else "-"

    if len(hits) == 1:
        h = hits[0]
        sym = h.get("symbol")
        embed = {
            "title": f"📉 {display_name(h)} 하락알림",
            "description": (
                f"고점대비 {_dd_txt(h)} · 현재 {fmt_price(sym, h.get('price'))} / "
                f"최고 {fmt_price(sym, h.get('peak'))}"
            ),
            "color": 0xE74C3C,
            "footer": _simple_footer(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    else:
        lines = []
        for h in hits:
            sym = h.get("symbol")
            lines.append(
                f"• **{display_name(h)}** · {_dd_txt(h)} · 현재 {fmt_price(sym, h.get('price'))} / "
                f"최고 {fmt_price(sym, h.get('peak'))}"
            )
        embed = {
            "title": "📉 고점대비 하락알림",
            "description": "\n".join(lines),
            "color": 0xE74C3C,
            "footer": _simple_footer(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    return {
        "allowed_mentions": {"parse": []},
        "embeds": [embed],
    }


def build_rsi_touch_payload(hits, today_kst=None, trigger=30.0, recover=35.0):
    """RSI 30 이하 터치 알림 메시지 (초심플 · 날짜 없음).

    hits 각 항목: symbol, tf(라벨 예: 60분봉), tf_code, rsi, price
    1종목)  📉 한온시스템 RSI 30 이하
            60분봉 RSI 29.5 · 현재 3,885원
    여러 종목)  📉 RSI 30 이하 알림
                • **한온시스템** 60분봉 RSI 29.5 · 현재 3,885원
    """
    def _desc(h):
        cur = fmt_price(h.get("symbol"), h.get("price"))
        return f"{h['tf']} RSI {h['rsi']:.1f}" + (f" · 현재 {cur}" if cur else "")

    if len(hits) == 1:
        embed = {
            "title": f"📉 {display_name(hits[0])} RSI {trigger:g} 이하",
            "description": _desc(hits[0]),
            "color": 0xE74C3C,
            "footer": _simple_footer(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    else:
        lines = [f"• **{display_name(h)}** {_desc(h)}" for h in hits]
        embed = {
            "title": f"📉 RSI {trigger:g} 이하 알림",
            "description": "\n".join(lines),
            "color": 0xE74C3C,
            "footer": _simple_footer(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    return {
        "allowed_mentions": {"parse": []},
        "embeds": [embed],
    }


def build_rsi_high_payload(hits, today_kst=None, trigger=RSI_HIGH_TRIGGER, recover=RSI_HIGH_RECOVER):
    """RSI 70 이상 과매수(익절) 알림 메시지 (초심플 · 날짜 없음).

    hits 각 항목: symbol, tf(라벨 예: 60분봉), tf_code, rsi, price
    1종목)  🔥 한온시스템 RSI 70 이상
            60분봉 RSI 72.3 · 현재 3,885원
    여러 종목)  🔥 RSI 70 이상 알림
                • **한온시스템** 60분봉 RSI 72.3 · 현재 3,885원
    """
    def _desc(h):
        cur = fmt_price(h.get("symbol"), h.get("price"))
        return f"{h['tf']} RSI {h['rsi']:.1f}" + (f" · 현재 {cur}" if cur else "")

    if len(hits) == 1:
        embed = {
            "title": f"🔥 {display_name(hits[0])} RSI {trigger:g} 이상",
            "description": _desc(hits[0]),
            "color": 0x2ECC71,
            "footer": _simple_footer(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    else:
        lines = [f"• **{display_name(h)}** {_desc(h)}" for h in hits]
        embed = {
            "title": f"🔥 RSI {trigger:g} 이상 알림",
            "description": "\n".join(lines),
            "color": 0x2ECC71,
            "footer": _simple_footer(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    return {
        "allowed_mentions": {"parse": []},
        "embeds": [embed],
    }


def build_drop3_payload(hits, today_kst=None, trigger=DROP3_TRIGGER):
    """당일 -3% 이하 하락 알림 메시지 (초심플 · 날짜 없음).

    hits 각 항목: symbol, name, chg_pct(당일 등락률 %, <= -3.0), price, dd_pct(고점대비 %, 없으면 생략)
    1종목)  🔻 한온시스템 -3% 하락알림
            당일 -4.2% · 현재 3,885원 (고점대비 -35%)
    여러 종목)  🔻 당일 -3% 하락알림
                • **한온시스템** -4.2% · 현재 3,885원 (고점대비 -35%)
    """
    pct = abs(float(trigger))

    def _parts(h):
        sym = h["symbol"]
        chg = float(h["chg_pct"])
        cur = fmt_price(sym, h.get("price"))
        dd = h.get("dd_pct")
        dd_txt = ""
        if isinstance(dd, (int, float)) and not isinstance(dd, bool) and math.isfinite(float(dd)):
            dd_txt = f" (고점대비 {dd:.0f}%)"
        return chg, cur, dd_txt

    if len(hits) == 1:
        h = hits[0]
        chg, cur, dd_txt = _parts(h)
        embed = {
            "title": f"🔻 {display_name(h)} -{pct:g}% 하락알림",
            "description": f"당일 {chg:.1f}% · 현재 {cur}{dd_txt}",
            "color": 0xE74C3C,
            "footer": _simple_footer(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    else:
        lines = []
        for h in hits:
            chg, cur, dd_txt = _parts(h)
            lines.append(f"• **{display_name(h)}** {chg:.1f}% · 현재 {cur}{dd_txt}")
        embed = {
            "title": f"🔻 당일 -{pct:g}% 하락알림",
            "description": "\n".join(lines),
            "color": 0xE74C3C,
            "footer": _simple_footer(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    return {
        "allowed_mentions": {"parse": []},
        "embeds": [embed],
    }


def build_test_payload(snapshots, now_kst, threshold=None):
    t = THRESHOLD if threshold is None else float(threshold)
    fields = []
    seen = []
    for s in snapshots:
        if s["symbol"] not in seen:
            seen.append(s["symbol"])
    for sym in seen:
        rows = [s for s in snapshots if s["symbol"] == sym]
        if not rows:
            continue
        parts = []
        for r in rows:
            mark = "**" if r["rsi"] <= t else ""
            parts.append(f"{_short_tf(r['tf'])} {mark}{r['rsi']:.2f}{mark}")
        fields.append({
            "name": f"{display_name(rows[0])} · {fmt_price(rows[0].get('symbol'), rows[0]['price'])}",
            "value": " · ".join(parts),
            "inline": False,
        })
    low = [s for s in snapshots if s["rsi"] <= t]
    embed = {
        "title": "✅ 디스코드 RSI 알림 봇 연결 완료",
        "description": (
            "60분봉 · 120분봉 · 240분봉 · 일봉 · 주봉 · 월봉 RSI(14)를 "
            f"확인해서 **{t:g} 이하**가 되면 이 채널로 알려드려요.\n"
            "같은 날(한국 날짜) 같은 종목·봉은 1번만 알리고, 날짜가 바뀌면 다시 알려드려요.\n\n"
            f"**{now_kst:%Y-%m-%d %H:%M} KST 현재 RSI**"
        ),
        "fields": fields,
        "color": 0xE74C3C if low else 0x2ECC71,
        "footer": {"text": f"RSI(14) ≤ {t:g} · 디스코드 웹후크 연결 테스트"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return {
        "allowed_mentions": {"parse": []},
        "embeds": [embed],
    }


def post_discord(webhook_url, payload):
    """디스코드 웹후크로 메시지 1건을 보낸다. 성공하면 HTTP 상태 코드를 돌려준다."""
    parsed = urllib.parse.urlparse(webhook_url)
    if (parsed.scheme != "https" or parsed.hostname not in DISCORD_HOSTS
            or not parsed.path.startswith("/api/webhooks/")):
        raise ValueError("DISCORD_WEBHOOK_URL 형식이 올바르지 않습니다")
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(webhook_url, data=data, method="POST", headers={
                "Content-Type": "application/json",
                "User-Agent": "rsi-discord-alert/1.0",
            })
            with urllib.request.urlopen(req, timeout=20) as resp:
                status = resp.status
                if status not in (200, 204):
                    raise ValueError(f"discord webhook returned HTTP {status}")
                return status
        except urllib.error.HTTPError as err:
            last_err = f"HTTP {err.code}: {err.reason}"
            if err.code in (400, 401, 403, 404):
                break  # 재시도해도 같을 오류
        except (urllib.error.URLError, TimeoutError) as err:
            last_err = err
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    raise ValueError(f"discord webhook send failed: {last_err}")


# ---------------------------------------------------------------- 상태 저장 / 요약

def load_state(path):
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
    return {}


def save_state(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def print_snapshot(snapshots, now_kst, threshold=None):
    t = THRESHOLD if threshold is None else float(threshold)
    print(f"RSI snapshot @ {now_kst:%Y-%m-%d %H:%M} KST (threshold <= {t:g})")
    seen = []
    for s in snapshots:
        if s["symbol"] not in seen:
            seen.append(s["symbol"])
    for sym in seen:
        rows = [s for s in snapshots if s["symbol"] == sym]
        if not rows:
            continue
        vals = "  ".join(f"{_short_tf(r['tf'])}={r['rsi']:.2f}" for r in rows)
        flag = "  <-- LOW" if any(r["rsi"] <= t for r in rows) else ""
        r0 = rows[0]
        chg = f"{r0['chg_pct']:+.2f}%" if r0.get("chg_pct") is not None else "-"
        dd = f"{r0['dd_raw']:.2f}%" if r0.get("dd_raw") is not None else "-"
        print(f"  {sym:<8} {fmt_price(sym, r0['price']):>11}  chg={chg}  dd(vs peak)={dd}  "
              f"dd_int={r0.get('dd_pct')}  {vals}{flag}")


def write_step_summary(snapshots, new_hits, now_kst, threshold=None):
    t = THRESHOLD if threshold is None else float(threshold)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    try:
        lines = [
            f"### RSI 스냅샷 · {now_kst:%Y-%m-%d %H:%M} KST",
            "",
            "| 종목 | 현재가 | 60분 | 120분 | 240분 | 일 | 주 | 월 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        seen = []
        for s in snapshots:
            if s["symbol"] not in seen:
                seen.append(s["symbol"])
        for sym in seen:
            rows = {r["tf_code"]: r for r in snapshots if r["symbol"] == sym}
            if not rows:
                continue

            def cell(code):
                r = rows.get(code)
                if not r:
                    return "-"
                v = f"{r['rsi']:.2f}"
                return f"**{v}** 🔴" if r["rsi"] <= t else v
            lines.append(
                f"| {display_name(rows['60m'])} | {fmt_price(sym, rows['60m']['price'])} | {cell('60m')} | "
                f"{cell('120m')} | {cell('240m')} | {cell('1d')} | {cell('1wk')} | {cell('1mo')} |"
            )
        if new_hits:
            lines.append("")
            lines.append("**이번 실행에서 새로 감지된 항목**")
            for h in new_hits:
                lines.append(f"- {display_name(h)} · {h['tf']} — RSI {h['rsi']:.2f} · "
                             f"{fmt_price(h.get('symbol'), h['price'])}")
        else:
            lines.append("")
            lines.append("새로 감지된 항목 없음 — 디스코드 알림 없음")
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError as err:
        print(f"step summary write skipped: {err}", file=sys.stderr)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="RSI 기준선 이하 + 고점 대비 하락 디스코드 알림 봇")
    ap.add_argument("--test", action="store_true",
                    help="현재 종목 RSI 스냅샷으로 연결 테스트 메시지 1건 전송 (상태 변경 없음)")
    ap.add_argument("--dry-run", action="store_true",
                    help="디스코드로 보내거나 상태를 저장하지 않고 현재 스냅샷만 출력")
    ap.add_argument("--state", default=str(DEFAULT_STATE),
                    help="상태 파일 경로 (기본: state/rsi_state.json)")
    args = ap.parse_args()

    state_path = Path(args.state)
    now_kst = datetime.now(KST)
    today_kst = now_kst.strftime("%Y-%m-%d")

    cfg = load_config()
    threshold = float(cfg["threshold"])
    dd_start = float(cfg.get("dd_start") or 0.0)
    dd_step = float(cfg.get("dd_step") or 5.0)
    symbols = list(cfg["symbols"])

    state = load_state(state_path)
    alerted = state.get("alerted_dates") if isinstance(state.get("alerted_dates"), dict) else {}
    # 날짜가 바뀌면 자동 초기화 (한국 날짜 기준)
    alerted = {k: v for k, v in alerted.items() if v == today_kst}
    dd_steps = load_dd_state(state_path)

    snapshots = collect_snapshot(symbols)

    new_hits = []
    for snap in snapshots:
        key = f"{snap['symbol']}:{snap['tf_code']}"
        if snap["rsi"] <= threshold and alerted.get(key) != today_kst:
            alerted[key] = today_kst
            new_hits.append({
                "symbol": snap["symbol"],
                "label": snap["label"],
                "tf": snap["tf"],
                "rsi": snap["rsi"],
                "price": snap["price"],
                "threshold": threshold,
                "date_kst": today_kst,
                "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })

    # 고점 대비 하락 계단식 (dd_start 부터 dd_step 마다, 종목별 dd_last_step 영구 저장)
    dd_hits = []
    new_dd_steps = dict(dd_steps)
    if dd_start > 0 and dd_step > 0:
        seen_dd = set()
        for snap in snapshots:
            sym = snap["symbol"]
            if sym in seen_dd or snap.get("dd_raw") is None:
                continue
            seen_dd.add(sym)
            drop = -float(snap["dd_raw"])
            if drop < dd_start:
                continue
            level = int(dd_start + int((drop - dd_start) // dd_step) * dd_step)
            if level > int(dd_steps.get(sym, 0)):
                new_dd_steps[sym] = level
                dd_hits.append({
                    "symbol": sym,
                    "price": snap["price"],
                    "peak": snap["peak"],
                    "dd_raw": snap["dd_raw"],
                    "dd_pct": snap["dd_pct"],
                    "level": level,
                    "date_kst": today_kst,
                })

    if args.dry_run:
        print_snapshot(snapshots, now_kst, threshold)
        print(json.dumps({
            "as_of_kst": now_kst.isoformat(timespec="seconds"),
            "threshold": threshold,
            "dd_start": dd_start,
            "dd_step": dd_step,
            "new_hits": new_hits,
            "dd_hits": dd_hits,
            "snapshots": snapshots,
        }, ensure_ascii=False, indent=2))
        return 0

    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook:
        print("DISCORD_WEBHOOK_URL secret/environment variable is not set.", file=sys.stderr)
        return 2

    if args.test:
        status = post_discord(webhook, build_test_payload(snapshots, now_kst, threshold))
        print_snapshot(snapshots, now_kst, threshold)
        print(f"test message sent to Discord (HTTP {status})")
        write_step_summary(snapshots, [], now_kst, threshold)
        return 0

    if new_hits:
        status = post_discord(webhook, build_alert_payload(new_hits, today_kst, threshold))
        print(f"alert sent: {len(new_hits)} new hit(s) (HTTP {status})")
    if dd_hits:
        status = post_discord(webhook, build_dd_alert_payload(dd_hits, today_kst, dd_start, dd_step))
        print(f"dd alert sent: {len(dd_hits)} hit(s) (HTTP {status})")
    if not new_hits and not dd_hits:
        print(f"no new RSI <= {threshold:g} / drawdown step hits; nothing sent")

    print_snapshot(snapshots, now_kst, threshold)

    new_state = {
        "alerted_dates": {k: v for k, v in alerted.items() if v == today_kst},
        "dd_last_step": {str(k): int(v) for k, v in new_dd_steps.items() if int(v) > 0},
        "last_snapshots": [
            {k: s[k] for k in ("symbol", "label", "tf", "rsi", "price", "chg_pct", "dd_pct")}
            for s in snapshots
        ],
        "last_run_kst": now_kst.isoformat(timespec="seconds"),
        "last_alert_kst": (now_kst.isoformat(timespec="seconds")
                           if (new_hits or dd_hits) else state.get("last_alert_kst")),
    }
    save_state(state_path, new_state)
    write_step_summary(snapshots, new_hits, now_kst, threshold)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as err:
        print(f"RSI check failed: {err}", file=sys.stderr)
        sys.exit(2)
