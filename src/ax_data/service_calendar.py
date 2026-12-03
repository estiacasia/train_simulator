# -*- coding: utf-8 -*-
"""
운행일(달력) ↔ 시간표 운행요일 판정 공통 모듈

마스터 스케줄의 운행요일 컬럼 설계
  - 시간표유형   : '매일' | '평일' | '토요일' | '휴일' | '요일지정'
                   (지하철은 시간표 파일 단위 평일/토요일/휴일, 고속·일반·화물은 열차별 비고/운행요일)
  - 운행요일     : 운행하는 요일 문자열, 항상 '월화수목금토일' 순서 (예: '월화수목', '금토일', '월화수목금토일')
  - 공휴일운행   : 'Y'(공휴일에 운행) | 'N'(공휴일 미운행) | '요일준용'(공휴일 규정 없음 → 달력 요일로 판단)
  - 운행요일_원문: 원본 표기 (예: '금토일', '화목토', '평일시간표')

판정 규칙 (runs_on)
  - 공휴일이 아닌 날: 운행요일에 그 날 요일이 포함되면 운행
  - 공휴일: 공휴일운행='Y' 운행 / 'N' 미운행 / '요일준용'이면 HOLIDAY_FALLBACK 규칙 적용
  - 지하철 휴일 시간표 = 토·일·공휴일 (1호선·경의중앙선은 토요일과 일요일 시간표가 동일함을 확인, 2026-12)
    같은 노선군에 별도 '토요일' 시간표가 추가되는 경우에만 휴일 시간표에서 '토'를 자동 제거
"""

from __future__ import annotations

import datetime as dt
import functools
import tomllib
from pathlib import Path

import holidays
import pandas as pd

WEEKDAYS = "월화수목금토일"
ALL_DAYS = WEEKDAYS

# 법정 공휴일·대체공휴일은 holidays 패키지(KR)로 자동 판정 (S-09).
# 아래는 패키지에 없는 임시공휴일 등 수기 보충용 (config/calendar_events.toml 의 kind="holiday" 도 반영)
KR_HOLIDAYS: set[str] = set()

CALENDAR_EVENTS_TOML = Path(__file__).resolve().parents[2] / "config" / "calendar_events.toml"
EVENT_LABELS = {"strike": "파업", "weather": "기상특보", "temporary_timetable": "임시다이아", "holiday": "임시공휴일"}


@functools.lru_cache(maxsize=None)
def _kr_holidays(year: int):
    return holidays.country_holidays("KR", years=year)


@functools.lru_cache(maxsize=1)
def load_calendar_events() -> tuple:
    """config/calendar_events.toml 의 [[events]] 목록 (없으면 빈 튜플)."""
    if not CALENDAR_EVENTS_TOML.exists():
        return ()
    with open(CALENDAR_EVENTS_TOML, "rb") as f:
        ev = tomllib.load(f).get("events", [])
    for e in ev:
        if e.get("kind") not in EVENT_LABELS:
            raise ValueError(f"calendar_events.toml: 알 수 없는 kind '{e.get('kind')}'")
    return tuple(ev)


def events_on(date) -> list[str]:
    """해당 운행일에 걸친 이벤트 kind 목록."""
    d = pd.Timestamp(date).strftime("%Y-%m-%d")
    return [e["kind"] for e in load_calendar_events() if str(e["start"]) <= d <= str(e["end"])]


def event_label(date) -> str:
    """운행이벤트 라벨(예: '파업', '파업,기상특보'). 등록된 이벤트가 없으면 빈 문자열."""
    return ",".join(dict.fromkeys(EVENT_LABELS[k] for k in events_on(date)))

# '요일준용' 열차의 공휴일 판정: 'weekday' = 달력 요일 그대로, 'sunday' = 일요일로 간주
HOLIDAY_FALLBACK = "weekday"

DAY_COLS = ["시간표유형", "운행요일", "공휴일운행", "운행요일_원문"]

_EVERYDAY_TOKENS = ("", "nan", "none", "00:00:00", "매일", "상시", "전일")


def _clean(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    return "".join(str(v).split())


def parse_operating_days(remark) -> dict:
    """열차별 비고/운행요일 표기 → 운행요일 컬럼 dict."""
    raw = _clean(remark)
    r = raw.lower()
    if r in _EVERYDAY_TOKENS:
        return {"시간표유형": "매일", "운행요일": ALL_DAYS, "공휴일운행": "Y", "운행요일_원문": raw or "매일"}
    if r in ("평일",):
        return subway_day_fields("평일", raw)
    if r in ("휴일", "주말", "토·휴일", "토휴일"):
        return subway_day_fields("휴일", raw)
    if r in ("토요일",):
        return subway_day_fields("토요일", raw)

    holiday = "Y" if "공휴" in r else "요일준용"
    r = r.replace("공휴일", "").replace("요일", "")
    days = "".join(d for d in WEEKDAYS if d in r)
    if not days:
        # 해석 불가 표기는 매일로 두되 원문을 남겨 추적
        return {"시간표유형": "매일", "운행요일": ALL_DAYS, "공휴일운행": "Y", "운행요일_원문": raw}
    if days == ALL_DAYS:
        return {"시간표유형": "매일", "운행요일": ALL_DAYS, "공휴일운행": "Y", "운행요일_원문": raw}
    return {"시간표유형": "요일지정", "운행요일": days, "공휴일운행": holiday, "운행요일_원문": raw}


def subway_day_fields(day_type: str, raw: str | None = None) -> dict:
    """지하철·광역 시간표 파일 단위 구분(평일/토요일/휴일) → 운행요일 컬럼 dict."""
    table = {
        "평일": ("월화수목금", "N"),
        "토요일": ("토", "N"),
        "휴일": ("토일", "Y"),
    }
    days, hol = table[day_type]
    return {"시간표유형": day_type, "운행요일": days, "공휴일운행": hol, "운행요일_원문": raw or f"{day_type}시간표"}


def merge_day_sets(days_list) -> str:
    s = set("".join(days_list))
    return "".join(d for d in WEEKDAYS if d in s)


def apply_saturday_override(df: pd.DataFrame) -> pd.DataFrame:
    """노선군에 토요일 시간표가 존재하면 같은 노선군 휴일 시간표의 운행요일에서 '토' 제거."""
    df = df.copy()
    sat_lines = set(df.loc[df["시간표유형"] == "토요일", "노선군"])
    if sat_lines:
        mask = df["노선군"].isin(sat_lines) & (df["시간표유형"] == "휴일")
        df.loc[mask, "운행요일"] = df.loc[mask, "운행요일"].str.replace("토", "", regex=False)
    return df


# ==============================================================================
# 달력 판정
# ==============================================================================
def is_holiday(date) -> bool:
    ts = pd.Timestamp(date)
    d = ts.strftime("%Y-%m-%d")
    return ts.date() in _kr_holidays(ts.year) or d in KR_HOLIDAYS or "holiday" in events_on(d)


def weekday_char(date) -> str:
    return WEEKDAYS[pd.Timestamp(date).weekday()]


def day_label(date) -> str:
    """운행일 요약 라벨: '평일' | '토요일' | '휴일'(일요일·공휴일)."""
    ts = pd.Timestamp(date)
    if is_holiday(ts) or ts.weekday() == 6:
        return "휴일"
    if ts.weekday() == 5:
        return "토요일"
    return "평일"


def runs_on(master: pd.DataFrame, date) -> pd.Series:
    """마스터 행이 해당 운행일에 유효한지 boolean mask."""
    wd = weekday_char(date)
    on_weekday = master["운행요일"].str.contains(wd, regex=False)
    if not is_holiday(date):
        return on_weekday
    fb = on_weekday if HOLIDAY_FALLBACK == "weekday" else master["운행요일"].str.contains("일", regex=False)
    hol = master["공휴일운행"]
    return (hol == "Y") | ((hol == "요일준용") & fb)


def active_schedule(master: pd.DataFrame, dates) -> pd.DataFrame:
    """운행일 목록별 유효 마스터 행을 service_date 컬럼과 함께 반환."""
    parts = []
    for d in sorted(set(pd.to_datetime(list(dates)).strftime("%Y-%m-%d"))):
        sub = master[runs_on(master, d)].copy()
        sub.insert(0, "service_date", d)
        parts.append(sub)
    return pd.concat(parts, ignore_index=True) if parts else master.iloc[0:0].assign(service_date=None)


def check_daily_uniqueness(master: pd.DataFrame, key: list[str]) -> pd.DataFrame:
    """7개 요일 + 공휴일 각각에서 key 중복(같은 날 같은 열차·역이 2행 이상) 집계."""
    rows = []
    # 2026-11-30(월) ~ 2026-12-06(일) + 공휴일 대표일
    probes = [dt.date(2026, 11, 30) + dt.timedelta(days=i) for i in range(7)] + [dt.date(2026, 12, 25)]
    for d in probes:
        act = master[runs_on(master, d)]
        n_dup = int(act.duplicated(key, keep=False).sum())
        label = "공휴일" if is_holiday(d) else weekday_char(d)
        rows.append({"판정일": label, "유효행": len(act), "중복행": n_dup})
    return pd.DataFrame(rows)
