# -*- coding: utf-8 -*-
"""
수도권 핵심 병목 구간(행신/수색 ~ 서울 ~ 용산 ~ 금천구청/시흥연 ~ 광명/수원 ~ 천안)
기준 스케줄 마스터 통합 파이프라인 (v5 - 좌·우 병렬 KTX 표 분리 및 화물 노선연계 보정)

프로젝트 폴더 구조 (pyproject.toml 기준 자동 탐색):
  - 스크립트 위치 : src/ax_data/merge_master_schedule.py
  - 원본 입력 폴더 : data/raw/timetable/
      * ktx시간표.xlsx (가로형: 좌·우 또는 상·하 배치된 하행/상행 블록 자동 분리)
      * 한국철도공사_화물열차운행 시간표_20250414.csv (세로형: 역별 상세 행)
  - 중간 산출물   : data/processed/병목구간_통합시각표_광역및일반열차_병합본.csv (원본 직접 파싱 결과)
      * 병목구간_통합시각표_광역및일반열차_병합본.csv
  - 최종 출력 파일 : data/processed/병목구간_기준스케줄_마스터_완성본.csv
"""

import re
import datetime
from pathlib import Path
import numpy as np
import pandas as pd

from ax_data.service_calendar import (
    DAY_COLS,
    apply_saturday_override,
    check_daily_uniqueness,
    merge_day_sets,
    parse_operating_days,
    subway_day_fields,
)


# ==============================================================================
# 1. 프로젝트 경로 자동 설정
# ==============================================================================
def find_project_root(start_path: Path) -> Path:
    for parent in [start_path, *start_path.parents]:
        if (parent / "pyproject.toml").exists():
            return parent
    return start_path.parents[1] if len(start_path.parents) > 1 else start_path.parent


def resolve_input_file(filename: str, search_dirs: list[Path]) -> Path:
    for d in search_dirs:
        candidate = d / filename
        if candidate.exists():
            return candidate
    tried = "\n  - ".join(str(d / filename) for d in search_dirs)
    raise FileNotFoundError(f"입력 파일을 찾을 수 없습니다: {filename}\n확인한 경로:\n  - {tried}")


PROJECT_ROOT = find_project_root(Path(__file__).resolve())
RAW_DATA_DIR = PROJECT_ROOT / "data" / "raw"
# data/raw 하위 성격별 폴더 (2026-12-03 정리)
TIMETABLE_DIR = RAW_DATA_DIR / "timetable"        # 정적 시간표 원본 (xlsx·csv)
REALTIME_DATA_DIR = RAW_DATA_DIR / "realtime"     # 실시간 수집 DB·로그
OSM_RAW_DIR = RAW_DATA_DIR / "osm"                # OpenStreetMap 추출본
REFERENCE_DIR = RAW_DATA_DIR / "reference"        # 참고 자료 (외부 LLM 도식 등, 1차 자료 아님)
PROCESSED_DATA_DIR = PROJECT_ROOT / "data" / "processed"
PROCESSED_DATA_DIR.mkdir(parents=True, exist_ok=True)

BASE_CSV_NAME = "병목구간_통합시각표_광역및일반열차_병합본.csv"
KTX_XLSX_NAME = "ktx시간표.xlsx"
FREIGHT_CSV_NAME = "한국철도공사_화물열차운행 시간표_20250414.csv"
OUTPUT_CSV = PROCESSED_DATA_DIR / "병목구간_기준스케줄_마스터_완성본.csv"


# ==============================================================================
# 2. 공통 상수 및 유틸리티 함수
# ==============================================================================
COLS_ORDER = [
    "시간표유형", "운행요일", "공휴일운행", "운행요일_원문",
    "노선군", "시트명", "상하행", "열차번호",
    "시발역_표준", "종착역_표준", "운행순서", "표준역명", "역명_원본",
    "정차구분", "도착시각", "출발또는통과시각", "정차시간_초", "구간분류"
]

CORE_STATIONS = {
    "행신", "강매", "한국항공대", "수색", "디지털미디어시티", "가좌", "신촌",
    "서울", "서울(지하)", "홍대입구", "서강대", "공덕", "효창공원앞", "용산", "남영",
    "노량진", "대방", "신길", "영등포", "신도림", "구로", "가산디지털단지", "독산",
    "금천구청", "시흥연결선(분기점)", "광명", "석수", "관악", "안양", "명학",
    "금정", "군포", "당정", "의왕", "오봉", "성균관대", "화서", "수원"
}

EXT_STATIONS = {
    "세류", "병점", "서동탄", "세마", "오산대", "오산", "진위", "송탄",
    "서정리", "평택지제", "평택", "성환", "직산", "두정", "천안", "천안아산",
    "아산", "온양온천", "신창"
}

TARGET_STATIONS = CORE_STATIONS | EXT_STATIONS

DIST_KM = {
    "문산": -46.3,
    "행신": -14.9,
    "수색": -7.7,
    "가좌": -5.8,
    "서울": 0.0,
    "용산": 3.2,
    "영등포": 9.1,
    "구로": 11.7,
    "금천구청": 18.2,
    "시흥연결선(분기점)": 18.6,
    "광명": 22.0,
    "안양": 25.3,
    "의왕": 33.4,
    "오봉": 35.0,
    "수원": 41.5,
    "오산": 56.5,
    "평택": 75.0,
    "천안아산": 96.0,
    "천안": 96.6,
    "조치원": 129.3,
    "대전조차장": 162.3,
    "대전": 166.3,
    "동대구": 323.1,
    "부산진": 437.3,
    "부산": 441.7,
}


# KTX 고속선 경유 병목 축 경로 (서울 → 시흥연결선 → 광명 → 천안아산)
HSL_CORRIDOR_PATH = ["서울", "용산", "영등포", "금천구청", "시흥연결선(분기점)", "광명", "천안아산"]
# [가정] 천안아산 너머 고속선 정차역의 서울기점 근사 거리(km, 고속선 경유). 무정차 KTX의 병목 축 통과시각 보간용 (S-23)
#   천안아산(96.0)에서 역간 거리 근사치를 누적. 오차 ±수 km → 병목 구간 통과시각 오차 약 1분 이내
HSL_BEYOND_KM = {
    "오송": 124.8, "대전": 160.7, "김천(구미)": 234.7, "김천구미": 234.7, "서대구": 287.0, "동대구": 293.0,
    "공주": 169.1, "익산": 213.0, "정읍": 256.0, "광주송정": 304.0,
}


def apply_osm_distances() -> None:
    """DIST_KM 병목 축 값을 선로 네트워크(OSM) 서울기점 km로 교체해 시뮬레이터와 거리 기준을 통일 (S-02, T-10).
    data/processed/track_network/stations.csv 가 없으면 기존 근사값 유지."""
    path = PROCESSED_DATA_DIR / "track_network" / "stations.csv"
    if not path.exists():
        print("  -> [거리] stations.csv 없음 — DIST_KM 근사값 사용 (build_track_network 먼저 실행 권장)")
        return
    st = pd.read_csv(path).dropna(subset=["서울기점_km"])
    st = st[~st["좌표경고"].astype(bool)] if "좌표경고" in st else st
    osm = dict(zip(st["역"], st["서울기점_km"]))
    osm["서울"] = 0.0
    changed = []
    for name in list(DIST_KM):
        if name in osm:
            changed.append(f"{name} {DIST_KM[name]:.1f}→{osm[name]:.2f}")
            DIST_KM[name] = float(osm[name])
    DIST_KM["시흥연결선(분기점)"] = DIST_KM["금천구청"] + 0.4      # [가정] 분기점 = 금천구청 남측 0.4km (T-10)
    if "천안아산" in osm:                                          # 고속선 너머 근사 거리도 천안아산 기준으로 평행 이동
        shift = float(osm["천안아산"]) - 96.0
        for k in HSL_BEYOND_KM:                                   # 기준값에서 계산 → 여러 번 호출해도 동일 (멱등)
            HSL_BEYOND_KM[k] = round(_HSL_BEYOND_BASE[k] + shift, 2)
    print(f"  -> [거리] OSM 서울기점 km 적용 {len(changed)}개 역: " + ", ".join(changed[:8]) + (" ..." if len(changed) > 8 else ""))


_HSL_BEYOND_BASE = dict(HSL_BEYOND_KM)


def _hsl_km(st: str) -> float:
    return DIST_KM[st] if st in DIST_KM and st not in HSL_BEYOND_KM else HSL_BEYOND_KM[st]


def clean_label(val) -> str:
    if pd.isna(val):
        return ""
    return re.sub(r"\s+", "", str(val))


def normalize_station_name(val) -> str:
    s = clean_label(val)
    if not s or s.lower() == "nan":
        return ""
    s = re.sub(r"\((출발|도착|고속|일반|경부|호남)\)", "", s)
    if len(s) >= 2 and s.endswith("역") and s not in ("서울(지하)",):
        s = s[:-1]
    return s


def normalize_ktx_type(raw_val) -> str:
    s = clean_label(raw_val)
    if not s or s.lower() == "nan":
        return "KTX"
    if "산천" in s:
        return "KTX-산천"
    if "청룡" in s:
        return "KTX-청룡"
    if "이음" in s:
        return "KTX-이음"
    return "KTX"


def normalize_time_str(val, treat_midnight_as_none: bool = True):
    if pd.isna(val):
        return None
    if isinstance(val, (datetime.time, datetime.datetime, pd.Timestamp)):
        s = val.strftime("%H:%M:%S")
        return None if (treat_midnight_as_none and s == "00:00:00") else s

    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "-", "null", "↓", "│", "|"):
        return None
    if any(k in s for k in ("경유", "통과", "운행", "정차", "미정")):
        return None

    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if m:
        h, mi, se = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
        if treat_midnight_as_none and h == 0 and mi == 0 and se == 0:
            return None
        if 0 <= h <= 29 and 0 <= mi <= 59 and 0 <= se <= 59:
            return f"{h:02d}:{mi:02d}:{se:02d}"
        return None

    s_num = s[:-2] if s.endswith(".0") else s
    if s_num.isdigit() and len(s_num) in (3, 4, 5, 6):
        if len(s_num) <= 4:
            s_num = s_num.zfill(4)
            h, mi, se = int(s_num[:2]), int(s_num[2:4]), 0
        else:
            s_num = s_num.zfill(6)
            h, mi, se = int(s_num[:2]), int(s_num[2:4]), int(s_num[4:6])
        if treat_midnight_as_none and h == 0 and mi == 0 and se == 0:
            return None
        if 0 <= h <= 29 and 0 <= mi <= 59 and 0 <= se <= 59:
            return f"{h:02d}:{mi:02d}:{se:02d}"
    return None


def time_to_sec(t_str):
    if pd.isna(t_str) or not str(t_str).strip():
        return None
    parts = str(t_str).strip().split(":")
    if len(parts) < 2:
        return None
    h = int(parts[0])
    m = int(parts[1])
    s = int(float(parts[2])) if len(parts) >= 3 else 0
    return h * 3600 + m * 60 + s


def sec_to_time(sec):
    sec = int(round(sec)) % 86400
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


# (구) parse_day_types: '금토일' 등을 평일·휴일 양쪽으로 넣는 문제가 있어
#      service_calendar.parse_operating_days(요일 단위 운행요일)로 대체됨


def nonlinear_interp_sec(t_start, t_end, ratio, penalty_sec=45):
    diff = t_end - t_start
    if diff < -43200:
        diff += 86400
    if diff <= 0:
        return t_start
    p = min(penalty_sec, diff * 0.15)
    cruise_time = diff - 2 * p
    return t_start + p + cruise_time * ratio


def classify_corridor(st_name):
    if st_name in CORE_STATIONS:
        return "1단계_코어병목구간(행신~광명/수원)"
    if st_name in EXT_STATIONS:
        return "2단계_확장구간(수원~천안)"
    return "기타외곽구간"


def read_csv_auto(filepath: Path | str) -> pd.DataFrame:
    for enc in ("utf-8-sig", "cp949", "euc-kr", "utf-8"):
        try:
            return pd.read_csv(filepath, encoding=enc)
        except Exception:
            continue
    raise UnicodeDecodeError("csv", b"", 0, 1, f"인코딩 판별 실패: {filepath}")


# ==============================================================================
# 3. KTX 시간표 파싱 (좌·우 병렬 및 상·하 분할 블록 모두 정확히 분리)
# ==============================================================================
NON_STATION_HEADERS = {
    "열차번호", "편성", "열차종별", "종별", "차종", "열차구분", "구분",
    "비고", "운행요일", "요일", "운행일", "운행구분", "시발역", "종착역",
    "소요시간", "특실", "일반실", "좌석", "노선", "열차명", ""
}


def _find_all_ktx_blocks(df: pd.DataFrame) -> list[tuple[int, int, int, int]]:
    """
    시트 전체에서 '열차번호' 셀의 모든 (row, col) 위치를 찾아
    각 테이블 블록의 (header_row, end_row, start_col, end_col) 경계를 반환.
    - 같은 행에 하행(왼쪽)과 상행(오른쪽) 표가 나란히 있는 좌·우 병렬 레이아웃 완벽 지원.
    - 같은 열에 위·아래로 블록이 나뉜 상·하 레이아웃도 동시 지원.
    """
    hits = []
    for r in range(len(df)):
        for c in range(df.shape[1]):
            if clean_label(df.iloc[r, c]) == "열차번호":
                hits.append((r, c))

    blocks = []
    for h_row, start_col in hits:
        # 같은 행(또는 ±2행 이내)에서 현재 start_col보다 오른쪽에 있는 다음 '열차번호' 열을 end_col로 지정
        right_cols = [c for r, c in hits if abs(r - h_row) <= 2 and c > start_col]
        end_col = min(right_cols) if right_cols else df.shape[1]

        # 같은 열(또는 ±2열 이내)에서 현재 h_row보다 아래에 있는 다음 '열차번호' 행을 end_row로 지정
        below_rows = [r for r, c in hits if abs(c - start_col) <= 2 and r > h_row]
        end_row = max(h_row + 1, min(below_rows) - 1) if below_rows else len(df)

        blocks.append((h_row, end_row, start_col, end_col))
    return blocks


def _detect_block_direction(
    df: pd.DataFrame, header_row: int, start_col: int, end_col: int, sheet_name: str, block_idx: int
) -> str:
    start_r = max(0, header_row - 3)
    title_slice = df.iloc[start_r:header_row, start_col:min(end_col, start_col + 10)]
    title_text = " ".join(str(v) for v in title_slice.values.flatten() if pd.notna(v))
    if "하행" in title_text:
        return "하행"
    if "상행" in title_text:
        return "상행"
    if "상행" in sheet_name:
        return "상행"
    return "하행" if block_idx == 0 else "상행"


def _parse_horizontal_ktx_block(
    df: pd.DataFrame,
    header_row: int,
    end_row: int,
    tno_col: int,
    end_col: int,
    sheet_name: str,
    default_dir: str,
) -> list[dict]:
    header_vals = df.iloc[header_row, :end_col].tolist()

    type_col = None
    remark_col = None
    station_cols = []

    for c_idx in range(tno_col + 1, end_col):
        raw_h = header_vals[c_idx]
        lbl = clean_label(raw_h)
        if not lbl or lbl.lower() == "nan":
            continue
        if lbl in ("편성", "열차종별", "종별", "차종", "열차구분"):
            type_col = c_idx
            continue
        if any(k in lbl for k in ("비고", "요일", "운행일", "운행구분")):
            remark_col = c_idx
            continue
        if lbl in NON_STATION_HEADERS:
            continue
        st_name = normalize_station_name(raw_h)
        if st_name:
            station_cols.append((c_idx, st_name, str(raw_h).strip()))

    st_set = {st for _, st, _ in station_cols}
    if not st_set.intersection({"행신", "서울", "용산", "영등포", "광명", "수원"}):
        return []

    records = []
    for r_idx in range(header_row + 1, end_row):
        raw_tno = df.iloc[r_idx, tno_col]
        if pd.isna(raw_tno):
            continue
        tno_str = str(raw_tno).strip()
        if not tno_str or tno_str.lower() == "nan":
            continue
        if tno_str.endswith(".0"):
            tno_str = tno_str[:-2]
        if not any(ch.isdigit() for ch in tno_str) or len(tno_str) > 10:
            continue
        if any(k in tno_str for k in ("하행", "상행", "열차", "※", "참고", "부터")):
            continue

        t_type = normalize_ktx_type(df.iloc[r_idx, type_col]) if type_col is not None else "KTX"
        remark_val = df.iloc[r_idx, remark_col] if remark_col is not None else None
        day_fields = parse_operating_days(remark_val)

        valid_stops = []
        for c_idx, st_name, raw_h in station_cols:
            t_clean = normalize_time_str(df.iloc[r_idx, c_idx], treat_midnight_as_none=True)
            if not t_clean:
                continue
            if valid_stops and valid_stops[-1][0] == st_name:
                valid_stops[-1][3] = t_clean
            else:
                valid_stops.append([st_name, raw_h, t_clean, t_clean])

        if not valid_stops:
            continue

        orig = valid_stops[0][0]
        dest = valid_stops[-1][0]

        direction = default_dir
        north_idx = next((i for i, item in enumerate(valid_stops) if item[0] in ("행신", "서울", "용산")), None)
        south_idx = next((i for i, item in enumerate(valid_stops) if item[0] in ("광명", "수원", "천안아산", "오송", "대전")), None)
        if north_idx is not None and south_idx is not None:
            direction = "하행" if north_idx < south_idx else "상행"

        for s_i, (st_name, raw_h, t_first, t_last) in enumerate(valid_stops):
            if s_i == 0:
                stop_type, arr_t, dep_t, dwell = "시발/기점출발", None, t_last, 0
            elif s_i == len(valid_stops) - 1:
                stop_type, arr_t, dep_t, dwell = "종착", t_first, None, 0
            else:
                if t_first != t_last:
                    t_a, t_d = time_to_sec(t_first), time_to_sec(t_last)
                    dwell = int((t_d - t_a) % 86400) if (t_a is not None and t_d is not None) else 120
                    arr_t, dep_t = t_first, t_last
                else:
                    dep_sec = time_to_sec(t_last)
                    arr_t = sec_to_time(dep_sec - 120) if dep_sec is not None else t_last
                    dep_t = t_last
                    dwell = 120
                stop_type = "정차"

            records.append({
                **day_fields,
                "노선군": f"고속열차({t_type})",
                "시트명": f"KTX_{sheet_name}_{direction}",
                "상하행": direction,
                "열차번호": tno_str,
                "시발역_표준": orig,
                "종착역_표준": dest,
                "운행순서": s_i + 1,
                "표준역명": st_name,
                "역명_원본": st_name,
                "정차구분": stop_type,
                "도착시각": arr_t,
                "출발또는통과시각": dep_t,
                "정차시간_초": dwell,
            })
    return records


def _reference_runtimes(df_ktx: pd.DataFrame) -> dict:
    """광명 정차 KTX의 서울·용산↔광명 순수 운행시간 중앙값(초). 무정차 KTX 광명 통과시각 추정 기준 (S-23)."""
    out = {}
    for a in ("서울", "용산"):
        for d in ("하행", "상행"):
            runs = []
            for _, g in df_ktx[df_ktx["상하행"] == d].groupby(["운행요일", "열차번호"]):
                s = {r["표준역명"]: r for _, r in g.iterrows()}
                if a in s and "광명" in s:
                    if d == "하행":
                        t0 = time_to_sec(s[a]["출발또는통과시각"] or s[a]["도착시각"]); t1 = time_to_sec(s["광명"]["도착시각"])
                    else:
                        t0 = time_to_sec(s["광명"]["출발또는통과시각"]); t1 = time_to_sec(s[a]["도착시각"] or s[a]["출발또는통과시각"])
                    if t0 is not None and t1 is not None and 0 < t1 - t0 < 3600:
                        runs.append(t1 - t0)
            if runs:
                out[(a, d)] = float(np.median(runs))
    return out


def _interp_hsl_nonstop(st_a, st_b, t_a, t_b, stops, ref_run) -> list[tuple[str, float]]:
    """병목 축 끝(서울·용산 등) ↔ 천안아산 너머 고속선 역 무정차 구간의 통과시각.
    서울·용산 출발/도착이면 광명 통과시각을 기준 운행시간으로 먼저 정하고(도심 저속 구간 반영),
    도심 구간 역은 비선형 보간, 천안아산은 광명~고속선 역 사이 거리 비례로 보간."""
    down = st_a in HSL_CORRIDOR_PATH            # 열차 진행: 병목 축 → 남쪽 (하행)
    end, far = (st_a, st_b) if down else (st_b, st_a)
    t_end, t_far = (t_a, t_b) if down else (t_b, t_a)
    k_end, k_far = DIST_KM[end], HSL_BEYOND_KM[far]
    out = []
    key = (end, "하행" if down else "상행")
    gm_free = "광명" not in stops and DIST_KM[end] < DIST_KM["광명"]
    if gm_free and key in ref_run:
        t_gm = t_end + ref_run[key] if down else t_end - ref_run[key]
        if (t_gm < t_far) if down else (t_gm > t_far):
            k_gm = DIST_KM["광명"]
            for mid in HSL_CORRIDOR_PATH:
                km = DIST_KM[mid]
                if mid in stops or not (k_end < km <= k_far):
                    continue
                if km < k_gm:          # 도심 구간: 끝역 ↔ 광명 비선형 보간
                    r = (km - k_end) / (k_gm - k_end)
                    t = nonlinear_interp_sec(t_end, t_gm, r) if down else nonlinear_interp_sec(t_gm, t_end, 1 - r)
                elif km == k_gm:
                    t = t_gm
                else:                  # 고속선 구간: 광명 ↔ 먼 역 거리 비례
                    r = (km - k_gm) / (k_far - k_gm)
                    t = t_gm + (t_far - t_gm) * r
                out.append((mid, t))
            return out
    # 기준 운행시간이 없거나 끝역이 광명·천안아산이면 전 구간 거리 비례 비선형 보간
    for mid in HSL_CORRIDOR_PATH:
        km = DIST_KM[mid]
        if mid in stops or not (min(k_end, k_far) < km < max(k_end, k_far)):
            continue
        r = abs(km - _hsl_km(st_a)) / abs(_hsl_km(st_b) - _hsl_km(st_a))
        out.append((mid, nonlinear_interp_sec(t_a, t_b, r, penalty_sec=45)))
    return out


def _interp_row(sample, t_no, mid, t_mid) -> dict:
    return {
        **{c: sample[c] for c in DAY_COLS},
        "노선군": sample["노선군"], "시트명": sample["시트명"], "상하행": sample["상하행"], "열차번호": t_no,
        "시발역_표준": sample["시발역_표준"], "종착역_표준": sample["종착역_표준"], "운행순서": 0,
        "표준역명": mid, "역명_원본": f"{mid}(비선형보간)", "정차구분": "무정차통과(보간)",
        "도착시각": None, "출발또는통과시각": sec_to_time(t_mid), "정차시간_초": 0,
    }


def load_and_interpolate_ktx(xlsx_path: Path) -> pd.DataFrame:
    apply_osm_distances()
    xls = pd.ExcelFile(xlsx_path)
    all_recs = []

    for s in xls.sheet_names:
        if any(k in s for k in ("보는방법", "안내", "목차")):
            continue
        df = pd.read_excel(xlsx_path, sheet_name=s, header=None)
        if df.empty:
            continue

        blocks = _find_all_ktx_blocks(df)
        for b_idx, (h_row, end_row, start_col, end_col) in enumerate(blocks):
            default_dir = _detect_block_direction(df, h_row, start_col, end_col, s, b_idx)
            all_recs.extend(
                _parse_horizontal_ktx_block(df, h_row, end_row, start_col, end_col, s, default_dir)
            )

    if not all_recs:
        return pd.DataFrame(columns=COLS_ORDER)

    df_ktx = pd.DataFrame(all_recs)
    # 시트 간 중복 열차 제거
    df_ktx = df_ktx.drop_duplicates(subset=["운행요일", "열차번호", "표준역명"], keep="first").copy()

    # 구간별 비선형 보간 (가감속 페널티 45초 반영)
    interp_rows = []
    interp_rules = [
        ("행신", "서울", ["수색", "가좌"]),
        ("서울", "광명", ["용산", "영등포", "금천구청", "시흥연결선(분기점)"]),
        ("용산", "광명", ["영등포", "금천구청", "시흥연결선(분기점)"]),
        ("서울", "영등포", ["용산"]),
        ("영등포", "수원", ["금천구청", "안양"]),
        ("서울", "천안아산", ["용산", "영등포", "금천구청", "시흥연결선(분기점)", "광명"]),
        ("용산", "천안아산", ["영등포", "금천구청", "시흥연결선(분기점)", "광명"]),
    ]

    ref_run = _reference_runtimes(df_ktx)
    print(f"  -> 서울·용산↔광명 기준 운행시간(분, 광명 정차 KTX 중앙값): "
          + ", ".join(f"{a}{d} {v/60:.1f}" for (a, d), v in ref_run.items()))
    for (_days, t_no), grp in df_ktx.groupby(["운행요일", "열차번호"]):
        grp_sorted = grp.sort_values("운행순서")
        stops = grp_sorted["표준역명"].tolist()
        sample = grp_sorted.iloc[0]

        for i in range(len(stops) - 1):
            row_a = grp_sorted.iloc[i]
            row_b = grp_sorted.iloc[i + 1]
            st_a, st_b = row_a["표준역명"], row_b["표준역명"]

            t_a_str = row_a["출발또는통과시각"] if pd.notna(row_a["출발또는통과시각"]) else row_a["도착시각"]
            t_b_str = row_b["도착시각"] if pd.notna(row_b["도착시각"]) else row_b["출발또는통과시각"]
            t_a, t_b = time_to_sec(t_a_str), time_to_sec(t_b_str)
            if t_a is None or t_b is None:
                continue

            matched = [(r_a, r_b, mids) for r_a, r_b, mids in interp_rules
                       if (st_a == r_a and st_b == r_b) or (st_a == r_b and st_b == r_a)]
            # 일반화 규칙: 병목 축 고속선 경로 역 ↔ 천안아산 너머 고속선 역(오송·대전·익산 등) 무정차 구간 (S-01, S-23)
            if not matched and ((st_a in HSL_CORRIDOR_PATH and st_b in HSL_BEYOND_KM)
                                or (st_b in HSL_CORRIDOR_PATH and st_a in HSL_BEYOND_KM)):
                for mid, t_mid in _interp_hsl_nonstop(st_a, st_b, t_a, t_b, stops, ref_run):
                    interp_rows.append(_interp_row(sample, t_no, mid, t_mid))
                continue
            for r_a, r_b, mid_nodes in matched:
                    d_a, d_b = _hsl_km(st_a), _hsl_km(st_b)
                    span = abs(d_b - d_a)
                    if span == 0:
                        continue
                    for mid in mid_nodes:
                        if mid in stops:
                            continue
                        ratio = abs(DIST_KM[mid] - d_a) / span
                        t_mid = nonlinear_interp_sec(t_a, t_b, ratio, penalty_sec=45)
                        interp_rows.append({
                            **{c: sample[c] for c in DAY_COLS},
                            "노선군": sample["노선군"],
                            "시트명": sample["시트명"],
                            "상하행": sample["상하행"],
                            "열차번호": t_no,
                            "시발역_표준": sample["시발역_표준"],
                            "종착역_표준": sample["종착역_표준"],
                            "운행순서": 0,
                            "표준역명": mid,
                            "역명_원본": f"{mid}(비선형보간)",
                            "정차구분": "무정차통과(보간)",
                            "도착시각": None,
                            "출발또는통과시각": sec_to_time(t_mid),
                            "정차시간_초": 0,
                        })

    df_ktx_corridor = df_ktx[df_ktx["표준역명"].isin(TARGET_STATIONS)].copy()
    if interp_rows:
        df_ktx_corridor = pd.concat([df_ktx_corridor, pd.DataFrame(interp_rows)], ignore_index=True)

    df_ktx_corridor["구간분류"] = df_ktx_corridor["표준역명"].apply(classify_corridor)
    return df_ktx_corridor[COLS_ORDER]


# ==============================================================================
# 4. 화물열차 시간표 파싱 (노선 경계 분절 방지: 시트명을 화물_{상하행}으로 통일)
# ==============================================================================
def load_and_map_freight(csv_path: Path) -> pd.DataFrame:
    df_f = read_csv_auto(csv_path)
    df_f.columns = [clean_label(c) for c in df_f.columns]

    required = {"열차번호", "역명"}
    if not required.issubset(set(df_f.columns)):
        raise ValueError(f"화물 CSV 필수 컬럼({required})이 없습니다. 현재 컬럼: {df_f.columns.tolist()}")

    df_f = df_f.copy()
    df_f["열차번호_clean"] = df_f["열차번호"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    df_f["표준역명"] = df_f["역명"].apply(normalize_station_name)
    df_f["순서_num"] = pd.to_numeric(df_f["순서"], errors="coerce").fillna(0) if "순서" in df_f.columns else 0

    if "상하" in df_f.columns:
        df_f["상하행_clean"] = df_f["상하"].astype(str).str.strip().map(
            lambda x: "상행" if "상" in x else ("하행" if "하" in x else x)
        )
    else:
        df_f["상하행_clean"] = "미상"

    df_f["운행요일_raw"] = df_f["운행요일"].fillna("매일") if "운행요일" in df_f.columns else "매일"
    df_f["정차사유_raw"] = df_f["정차사유"].fillna("").astype(str).str.strip() if "정차사유" in df_f.columns else ""

    grp_key = ["열차번호_clean", "상하행_clean", "운행요일_raw"]
    df_f = df_f.sort_values(grp_key + ["순서_num"]).reset_index(drop=True)
    df_f["시발역_표준"] = df_f.groupby(grp_key)["표준역명"].transform("first")
    df_f["종착역_표준"] = df_f.groupby(grp_key)["표준역명"].transform("last")

    df_sub = df_f[df_f["표준역명"].isin(TARGET_STATIONS)].copy()
    if df_sub.empty:
        return pd.DataFrame(columns=COLS_ORDER)

    records = []
    for _, row in df_sub.iterrows():
        arr_t = normalize_time_str(row.get("도착시각"), treat_midnight_as_none=False) if "도착시각" in df_sub.columns else None
        dep_t = normalize_time_str(row.get("출발시각"), treat_midnight_as_none=False) if "출발시각" in df_sub.columns else None
        if arr_t is None and dep_t is None:
            continue

        reason = row["정차사유_raw"]
        if arr_t is None and dep_t is not None:
            stop_type, dwell = "시발/기점출발", 0
        elif arr_t is not None and dep_t is None:
            stop_type, dwell = "종착", 0
        else:
            t_a, t_d = time_to_sec(arr_t), time_to_sec(dep_t)
            diff = (t_d - t_a) % 86400 if (t_a is not None and t_d is not None) else 0
            if "통과" in reason or diff == 0:
                stop_type, dwell = "무정차통과", 0
            else:
                stop_type, dwell = "정차", int(diff)

        records.append({
            **parse_operating_days(row["운행요일_raw"]),
            "노선군": "화물열차",
            # 노선(경부선->경의선) 전환 시에도 하나의 열차 시퀀스로 유지되도록 상하행 기준으로 통일
            "시트명": f"화물_{row['상하행_clean']}",
            "상하행": row["상하행_clean"],
            "열차번호": row["열차번호_clean"],
            "시발역_표준": row["시발역_표준"],
            "종착역_표준": row["종착역_표준"],
            "운행순서": int(row["순서_num"]),
            "표준역명": row["표준역명"],
            "역명_원본": str(row["역명"]).strip(),
            "정차구분": stop_type,
            "도착시각": arr_t,
            "출발또는통과시각": dep_t,
            "정차시간_초": dwell,
            "구간분류": classify_corridor(row["표준역명"]),
        })

    if not records:
        return pd.DataFrame(columns=COLS_ORDER)

    df_out = pd.DataFrame(records)
    df_out = df_out.drop_duplicates(subset=["운행요일", "열차번호", "상하행", "표준역명"], keep="first")
    return df_out[COLS_ORDER]


# ==============================================================================
# 4-1. 1호선 경인/경인급행 시트 보강 (병합본에서 누락된 계통)
#   - 세로형: 역 라벨 행 = 도착시각, 바로 아래 무라벨 행 = 출발시각
#   - 도착 공란 + 출발만 존재 → 무정차통과, 첫 정차 → 시발/기점출발, 마지막 → 종착
#   - 병합본(base)에 이미 존재하는 시트명은 건너뛰어 중복 방지
# ==============================================================================
# 1호선 시간표 파일: data/raw/1호선{평일|토요일|휴일}_*.xlsx 자동 탐색 (토요일 파일은 추가 시 자동 반영)
LINE1_DAY_TYPES = ("평일", "토요일", "휴일")

# 1호선 시간표 약칭 → 표준역명 (기존 병합본의 역명_원본↔표준역명 매핑과 동일)
LINE1_ABBR = {
    "지하서": "서울(지하)", "1지청": "청량리(지하)", "평지제": "평택지제", "성균관": "성균관대",
    "금천구": "금천구청", "가산디": "가산디지털단지", "시흥연": "시흥연결선(분기점)",
    "온양온": "온양온천", "동두중": "동두천중앙", "1동대": "동대문", "종로5": "종로5가",
    "1종로": "종로3가",
}


# 경의중앙선 시간표 약칭 → 표준역명
GYEONGUI_ABBR = {"디엠시": "디지털미디어시티", "항공대": "한국항공대", "효창공": "효창공원앞", "홍대입": "홍대입구"}


def line1_station_name(val, abbr: dict | None = None) -> str:
    s = clean_label(val)
    return (abbr or LINE1_ABBR).get(s, normalize_station_name(s))


def _parse_line1_vertical_sheet(df: pd.DataFrame, day_type: str, sheet_name: str,
                                line_group: str = "1호선", abbr: dict | None = None) -> list[dict]:
    """세로형 광역전철 시간표(역 행=도착, 다음 무라벨 행=출발) 파서 — 1호선·경의중앙선 공용."""
    abbr = abbr or LINE1_ABBR
    label_col = df.iloc[:, 0].map(clean_label)
    hdr = {lbl: i for i, lbl in label_col.items() if lbl in ("시발역", "종착역", "열차번호")}
    if "열차번호" not in hdr:
        return []
    direction = "하행" if (sheet_name.endswith("_하") or "하행" in sheet_name) else "상행"

    # (역명, 도착행, 출발행) 시퀀스
    st_rows = []
    for r in range(hdr["열차번호"] + 1, len(df)):
        lbl = label_col.iloc[r]
        if lbl:
            dep_r = r + 1 if (r + 1 < len(df) and not label_col.iloc[r + 1]) else None
            st_rows.append((line1_station_name(lbl, abbr), clean_label(lbl), r, dep_r))

    records = []
    for c in range(1, df.shape[1]):
        tno = clean_label(df.iloc[hdr["열차번호"], c])
        if not tno or tno.lower() == "nan":
            continue
        orig = line1_station_name(df.iloc[hdr["시발역"], c], abbr) if "시발역" in hdr else ""
        dest = line1_station_name(df.iloc[hdr["종착역"], c], abbr) if "종착역" in hdr else ""

        # 시트 역 순서와 반대 방향 열차(예: 상행 순서 '서울급행' 시트의 하행 K1945)는 시각이 위에서부터 운행 순서로
        # 채워져 있으므로 역을 뒤집어 대응 (S-24)
        names = [s for s, _, _, _ in st_rows]
        rev = orig in names and dest in names and names.index(orig) > names.index(dest)
        col_dir = direction if not rev else ("상행" if direction == "하행" else "하행")
        n_st = len(st_rows)
        stops = []
        for idx, (_, _, ar, dr) in enumerate(st_rows):
            seq = idx + 1
            st, raw = (st_rows[n_st - 1 - idx][0], st_rows[n_st - 1 - idx][1]) if rev else (st_rows[idx][0], st_rows[idx][1])
            arr = normalize_time_str(df.iloc[ar, c], treat_midnight_as_none=False)
            dep = normalize_time_str(df.iloc[dr, c], treat_midnight_as_none=False) if dr is not None else None
            if arr or dep:
                stops.append((seq, st, raw, arr, dep))
        for i, (seq, st, raw, arr, dep) in enumerate(stops):
            if st not in TARGET_STATIONS:
                continue
            if i == 0:
                stop_type, arr_t, dep_t, dwell = "시발/기점출발", None, dep or arr, 0
            elif i == len(stops) - 1:
                stop_type, arr_t, dep_t, dwell = "종착", arr or dep, None, 0
            elif arr is None:
                stop_type, arr_t, dep_t, dwell = "무정차통과", None, dep, 0
            else:
                t_a, t_d = time_to_sec(arr), time_to_sec(dep) if dep else None
                dwell = int((t_d - t_a) % 86400) if t_d is not None else 0
                stop_type, arr_t, dep_t = "정차", arr, dep or arr
            records.append({
                **subway_day_fields(day_type), "노선군": line_group, "시트명": sheet_name, "상하행": col_dir,
                "열차번호": tno, "시발역_표준": orig, "종착역_표준": dest, "운행순서": seq,
                "표준역명": st, "역명_원본": raw, "정차구분": stop_type,
                "도착시각": arr_t, "출발또는통과시각": dep_t, "정차시간_초": dwell,
                "구간분류": classify_corridor(st),
            })
    return records


def load_line1_extra_sheets(existing_sheets: set[str]) -> pd.DataFrame:
    """병합본에 없는 1호선 시트만 직접 파싱 (현재: 경인/경인급행, 토요일 파일 추가 시 전 시트)."""
    recs = []
    for day_type in LINE1_DAY_TYPES:
        for path in sorted(TIMETABLE_DIR.glob(f"1호선{day_type}_*.xlsx")):
            xls = pd.ExcelFile(path)
            for sh in xls.sheet_names:
                if day_type != "토요일" and sh in existing_sheets:  # 병합본에는 토요일 시트가 없음
                    continue
                df = pd.read_excel(path, sheet_name=sh, header=None)
                recs.extend(_parse_line1_vertical_sheet(df, day_type, sh))
    if not recs:
        return pd.DataFrame(columns=COLS_ORDER)
    return pd.DataFrame(recs)[COLS_ORDER]


# ==============================================================================
# 4-2. 병합본(요일구분 평일/휴일) → 운행요일 컬럼 변환
#   - 1호선·경의중앙선: 시간표 파일 단위 평일/휴일 → subway_day_fields
#   - 일반열차: 원본 일반열차시간표.xlsx '비 고' 행의 열차별 운행요일 사용 (빈칸 = 매일)
#               → 평일·휴일로 중복 수록된 동일 행은 1행으로 축약
# ==============================================================================
GENERAL_XLSX_NAME = "일반열차시간표.xlsx"


# 일반열차 병목 축 통과역 보간 대상과 경로 순서 (S-14)
GEN_PATH = ["서울", "용산", "영등포", "금천구청", "안양", "수원", "오산", "평택", "천안"]
GEN_INTERP_MIDS = {"용산", "금천구청", "안양"}
# 병목 축을 지나지 않는 계통 시트 (서해선 ITX-마음: 홍성↔서화성, 실측상 합덕·인주·안중·향남 경유) — 구 병합본과 동일하게 제외
GENERAL_EXCLUDE_SHEETS = {"서해선"}


def parse_general_sheet(df: pd.DataFrame, sheet: str) -> list[dict]:
    """일반열차 세로형 블록(시발역·열차종별·열차번호·역별 단일 시각·비 고·종착역) 파서.
    단일 시각은 출발(통과)시각으로 보고, 정차역 정차시간은 60초 가정(S-15, 도착시각은 fix_zero_dwell_stops 에서 보정).
    병목 축 통과역(용산·금천구청·안양)은 인접 정차역 사이 비선형 보간(S-14)."""
    labels = df.iloc[:, 0].map(clean_label)
    titles = [(i, v) for i, v in labels.items() if v.endswith(("하행", "상행")) and len(v) <= 12]
    tno_rows = [i for i, v in labels.items() if v == "열차번호"]
    records = []
    for tr_row in tno_rows:
        title = max((x for x in titles if x[0] < tr_row), default=(None, ""), key=lambda x: x[0])[1]
        direction = "하행" if title.endswith("하행") else "상행"
        line = title[:-2] or sheet
        siba = max((i for i, v in labels.items() if v == "시발역" and i < tr_row), default=None)
        jong = tr_row - 1 if labels.iloc[tr_row - 1] == "열차종별" else None
        bigo = min((i for i, v in labels.items() if v == "비고" and i > tr_row), default=None)
        if bigo is None:
            continue
        dest_row = min((i for i, v in labels.items() if v == "종착역" and i > bigo), default=None)
        st_rows = [(i, normalize_station_name(labels.iloc[i])) for i in range(tr_row + 1, bigo) if labels.iloc[i]]
        for c in range(1, df.shape[1]):
            tno = clean_label(df.iat[tr_row, c]).removesuffix(".0")
            if not tno.isdigit():
                continue
            kind = clean_label(df.iat[jong, c]) if jong is not None else ""
            orig = normalize_station_name(df.iat[siba, c]) if siba is not None else ""
            dest = normalize_station_name(df.iat[dest_row, c]) if dest_row is not None else ""
            remark = df.iat[bigo, c]
            stops = []
            for r, st in st_rows:
                tt = normalize_time_str(df.iat[r, c], treat_midnight_as_none=True)
                if tt:
                    stops.append((st, tt))
            if not any(st in TARGET_STATIONS for st, _ in stops):
                continue
            day = parse_operating_days(remark)
            base = {**day, "노선군": f"일반열차({kind})", "시트명": f"{line}_{direction}", "상하행": direction,
                    "열차번호": tno, "시발역_표준": orig, "종착역_표준": dest}
            names = [s for s, _ in stops]
            for k, (st, tt) in enumerate(stops):
                if st in TARGET_STATIONS:
                    if k == 0 and st == orig:
                        typ, arr, dep = "시발/기점출발", None, tt
                    elif k == len(stops) - 1 and st == dest:
                        typ, arr, dep = "종착", tt, None
                    else:
                        typ, arr, dep = "정차", tt, tt
                    records.append({**base, "운행순서": k + 1, "표준역명": st, "역명_원본": st, "정차구분": typ,
                                    "도착시각": arr, "출발또는통과시각": dep, "정차시간_초": 60 if typ == "정차" else 0,
                                    "구간분류": classify_corridor(st)})
                if k + 1 < len(stops):                    # 다음 정차역 사이 통과역 보간
                    a, b = st, stops[k + 1][0]
                    if a in GEN_PATH and b in GEN_PATH and a in DIST_KM and b in DIST_KM:
                        ka, kb = DIST_KM[a], DIST_KM[b]
                        ta, tb = time_to_sec(tt), time_to_sec(stops[k + 1][1])
                        for mid in GEN_INTERP_MIDS:
                            if mid in names or not (min(ka, kb) < DIST_KM[mid] < max(ka, kb)):
                                continue
                            tm = nonlinear_interp_sec(ta, tb, abs(DIST_KM[mid] - ka) / abs(kb - ka), penalty_sec=45)
                            records.append({**base, "운행순서": k + 1, "표준역명": mid, "역명_원본": f"{mid}(보간)",
                                            "정차구분": "무정차통과(보간)", "도착시각": None,
                                            "출발또는통과시각": sec_to_time(tm), "정차시간_초": 0,
                                            "구간분류": classify_corridor(mid)})
    return records


def build_base_from_raw() -> pd.DataFrame:
    """1호선·경의중앙선·일반열차 원본 엑셀을 직접 파싱해 광역+일반열차 기준 시간표(구 병합본)를 생성 (S-06 해소).
    결과는 data/processed/병목구간_통합시각표_광역및일반열차_병합본.csv 로도 저장(재현 가능한 중간 산출물)."""
    apply_osm_distances()
    recs = []
    for day_type in LINE1_DAY_TYPES:
        for path in sorted(TIMETABLE_DIR.glob(f"1호선{day_type}_*.xlsx")):
            xls = pd.ExcelFile(path)
            for sh in xls.sheet_names:
                recs.extend(_parse_line1_vertical_sheet(pd.read_excel(path, sheet_name=sh, header=None), day_type, sh))
        for path in sorted(TIMETABLE_DIR.glob(f"경의중앙선{day_type}_*.xlsx")):
            xls = pd.ExcelFile(path)
            for sh in xls.sheet_names:
                if sh.startswith(("경의중앙선", "경의선", "ITX청춘")):
                    recs.extend(_parse_line1_vertical_sheet(pd.read_excel(path, sheet_name=sh, header=None), day_type, sh,
                                                            line_group="경의중앙선", abbr=GYEONGUI_ABBR))
    n_subway = len(recs)
    gen_path = resolve_input_file(GENERAL_XLSX_NAME, [TIMETABLE_DIR, RAW_DATA_DIR])
    gx = pd.ExcelFile(gen_path)
    for sh in gx.sheet_names:
        if any(k in sh for k in ("보는방법", "안내", "목차")) or sh in GENERAL_EXCLUDE_SHEETS:
            continue
        recs.extend(parse_general_sheet(pd.read_excel(gen_path, sheet_name=sh, header=None), sh))
    df = pd.DataFrame(recs)[COLS_ORDER]
    df = df.drop_duplicates(subset=["운행요일", "노선군", "열차번호", "표준역명"], keep="first")
    df = fix_zero_dwell_stops(reclassify_base_lines(df))
    df.to_csv(PROCESSED_DATA_DIR / BASE_CSV_NAME, index=False, encoding="utf-8-sig")
    print(f"  -> 광역전철 {n_subway:,}행 + 일반열차 {len(recs) - n_subway:,}행 → 중복 제거 후 {len(df):,}행 "
          f"(저장: {BASE_CSV_NAME})")
    return df


GENERAL_XLSX_NAME = "일반열차시간표.xlsx"


def fix_zero_dwell_stops(df: pd.DataFrame) -> pd.DataFrame:
    """일반열차 정차 행이 도착=출발로 기록돼 정차시간이 0초가 되는 문제 보정 (S-15).
    원본 시간표의 단일 시각을 출발시각으로 보고 도착시각 = 출발 − 정차시간_초 로 설정."""
    df = df.copy()
    dwell = pd.to_numeric(df["정차시간_초"], errors="coerce").fillna(0)
    mask = (df["노선군"].astype(str).str.startswith("일반열차") & (df["정차구분"] == "정차")
            & (df["도착시각"] == df["출발또는통과시각"]) & (dwell > 0))
    df.loc[mask, "도착시각"] = [sec_to_time(time_to_sec(d) - w) for d, w in zip(df.loc[mask, "출발또는통과시각"], dwell[mask])]
    print(f"  -> 일반열차 정차시간 보정 {int(mask.sum())}행 (도착 = 출발 − 정차시간)")
    return df


# 병합본에서 지하철 노선군으로 들어간 코레일 일반열차 계통 재분류: (노선군, 시트명 접두) → 노선군
#  - 경의중앙선 엑셀의 'ITX청춘 상/하행' 시트 = 용산 발착 ITX-청춘 → 코레일 GIS(trn_case='ITX-청춘')와 조인
BASE_LINE_RECLASSIFY = {
    ("경의중앙선", "ITX청춘"): "일반열차(ITX-청춘)",
}


def reclassify_base_lines(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    for (line, sheet_prefix), new_line in BASE_LINE_RECLASSIFY.items():
        mask = (df["노선군"] == line) & df["시트명"].astype(str).str.startswith(sheet_prefix)
        df.loc[mask, "노선군"] = new_line
    return df


# ==============================================================================
# 5. 최종 병합 및 SimPy용 운행순서(1, 2, 3...) 일괄 재정렬
# ==============================================================================
def reindex_train_sequences(df_all: pd.DataFrame) -> pd.DataFrame:
    df = df_all.copy()
    event_time = df["출발또는통과시각"].fillna(df["도착시각"])
    df["_sec"] = event_time.apply(time_to_sec).fillna(0)

    grp_cols = ["운행요일", "노선군", "시트명", "열차번호"]
    span = df.groupby(grp_cols)["_sec"].transform(lambda s: s.max() - s.min())
    df["_sort_sec"] = np.where((span > 43200) & (df["_sec"] < 21600), df["_sec"] + 86400, df["_sec"])

    df = df.sort_values(grp_cols + ["_sort_sec", "운행순서"]).reset_index(drop=True)
    df["운행순서"] = df.groupby(grp_cols).cumcount() + 1
    return df.drop(columns=["_sec", "_sort_sec"])[COLS_ORDER]


def main():
    print(f"프로젝트 루트 : {PROJECT_ROOT}")
    print(f"원본 폴더     : {TIMETABLE_DIR}")
    print(f"출력 폴더     : {PROCESSED_DATA_DIR}\n")

    ktx_xlsx_path = resolve_input_file(KTX_XLSX_NAME, [TIMETABLE_DIR, RAW_DATA_DIR])
    freight_csv_path = resolve_input_file(FREIGHT_CSV_NAME, [TIMETABLE_DIR, RAW_DATA_DIR])

    print("[1/4] 1호선·경의중앙선·일반열차 원본 엑셀 직접 파싱 중...")
    df_base = build_base_from_raw()

    print(f"[2/4] KTX 시간표 파싱 및 비선형 보간 중... ({ktx_xlsx_path})")
    df_ktx = load_and_interpolate_ktx(ktx_xlsx_path)
    print(f"  -> 완료: {len(df_ktx):,}행 (고유 열차 {df_ktx['열차번호'].nunique():,}개)")

    print(f"[3/4] 화물열차 시간표 필터링 및 병목 축 매핑 중... ({freight_csv_path})")
    df_freight = load_and_map_freight(freight_csv_path)
    print(f"  -> 완료: {len(df_freight):,}행 (고유 열차 {df_freight['열차번호'].nunique():,}개)")

    print("[4/4] 전체 4개 열차군 통합 및 운행순서(1, 2, 3...) 재정렬 중...")
    df_master = pd.concat([df_base, df_ktx, df_freight], ignore_index=True)
    df_master = apply_saturday_override(df_master)
    df_master = reindex_train_sequences(df_master)

    df_master.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
    print(f"\n[성공] 최종 마스터 테이블 생성 완료: {OUTPUT_CSV} (총 {len(df_master):,}행)")
    print("\n=== 노선군 × 시간표유형 집계 ===")
    print(
        df_master.groupby(["노선군", "시간표유형"])
        .agg(고유열차수=("열차번호", "nunique"), 이벤트수=("열차번호", "count"))
        .to_string()
    )
    print("\n=== 운행일 유형별 유효 열차 수 / 같은 날 (노선군,열차번호,표준역명) 중복 점검 ===")
    uniq = check_daily_uniqueness(df_master, ["노선군", "열차번호", "표준역명"])
    from ax_data.service_calendar import runs_on
    import datetime as _dt
    probes = [_dt.date(2026, 11, 30) + _dt.timedelta(days=i) for i in range(7)] + [_dt.date(2026, 12, 25)]
    uniq["유효열차"] = [df_master[runs_on(df_master, d)].drop_duplicates(["노선군", "열차번호"]).shape[0] for d in probes]
    print(uniq.to_string(index=False))


if __name__ == "__main__":
    main()
