# -*- coding: utf-8 -*-
"""
수도권 핵심 병목 구간(행신/수색 ~ 서울 ~ 용산 ~ 금천구청/시흥연 ~ 광명/수원 ~ 천안)
기준 스케줄 마스터 통합 파이프라인 (v5 - 좌·우 병렬 KTX 표 분리 및 화물 노선연계 보정)

프로젝트 폴더 구조 (pyproject.toml 기준 자동 탐색):
  - 스크립트 위치 : src/ax_data/merge_master_schedule.py
  - 원본 입력 폴더 : data/raw/
      * ktx시간표.xlsx (가로형: 좌·우 또는 상·하 배치된 하행/상행 블록 자동 분리)
      * 한국철도공사_화물열차운행 시간표_20250414.csv (세로형: 역별 상세 행)
  - 중간 입력 파일 : data/processed/ 또는 data/raw/ 자동 탐색
      * 병목구간_통합시각표_광역및일반열차_병합본.csv
  - 최종 출력 파일 : data/processed/병목구간_기준스케줄_마스터_완성본.csv
"""

import re
import datetime
from pathlib import Path
import numpy as np
import pandas as pd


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
    "요일구분", "노선군", "시트명", "상하행", "열차번호",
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


def parse_day_types(remark):
    if pd.isna(remark):
        return ["평일", "휴일"]
    r = clean_label(remark)
    if not r or r in ("nan", "00:00:00", "매일", "상시", "전일"):
        return ["평일", "휴일"]
    has_wk = any(d in r for d in ("월", "화", "수", "목", "금", "평일"))
    has_hol = any(d in r for d in ("토", "일", "휴일", "공휴", "주말"))
    if has_wk and not has_hol:
        return ["평일"]
    if has_hol and not has_wk:
        return ["휴일"]
    return ["평일", "휴일"]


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
        day_types = parse_day_types(remark_val)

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

            for dt in day_types:
                records.append({
                    "요일구분": dt,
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


def load_and_interpolate_ktx(xlsx_path: Path) -> pd.DataFrame:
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
    df_ktx = df_ktx.drop_duplicates(subset=["요일구분", "열차번호", "표준역명"], keep="first").copy()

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

    for (dt, t_no), grp in df_ktx.groupby(["요일구분", "열차번호"]):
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

            for r_a, r_b, mid_nodes in interp_rules:
                if (st_a == r_a and st_b == r_b) or (st_a == r_b and st_b == r_a):
                    d_a, d_b = DIST_KM[st_a], DIST_KM[st_b]
                    span = abs(d_b - d_a)
                    if span == 0:
                        continue
                    for mid in mid_nodes:
                        if mid in stops:
                            continue
                        ratio = abs(DIST_KM[mid] - d_a) / span
                        t_mid = nonlinear_interp_sec(t_a, t_b, ratio, penalty_sec=45)
                        interp_rows.append({
                            "요일구분": dt,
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

        day_types = parse_day_types(row["운행요일_raw"])
        for dt in day_types:
            records.append({
                "요일구분": dt,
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
    df_out = df_out.drop_duplicates(subset=["요일구분", "열차번호", "상하행", "표준역명"], keep="first")
    return df_out[COLS_ORDER]


# ==============================================================================
# 5. 최종 병합 및 SimPy용 운행순서(1, 2, 3...) 일괄 재정렬
# ==============================================================================
def reindex_train_sequences(df_all: pd.DataFrame) -> pd.DataFrame:
    df = df_all.copy()
    event_time = df["출발또는통과시각"].fillna(df["도착시각"])
    df["_sec"] = event_time.apply(time_to_sec).fillna(0)

    grp_cols = ["요일구분", "노선군", "시트명", "열차번호"]
    span = df.groupby(grp_cols)["_sec"].transform(lambda s: s.max() - s.min())
    df["_sort_sec"] = np.where((span > 43200) & (df["_sec"] < 21600), df["_sec"] + 86400, df["_sec"])

    df = df.sort_values(grp_cols + ["_sort_sec", "운행순서"]).reset_index(drop=True)
    df["운행순서"] = df.groupby(grp_cols).cumcount() + 1
    return df.drop(columns=["_sec", "_sort_sec"])[COLS_ORDER]


def main():
    print(f"프로젝트 루트 : {PROJECT_ROOT}")
    print(f"원본 폴더     : {RAW_DATA_DIR}")
    print(f"출력 폴더     : {PROCESSED_DATA_DIR}\n")

    base_csv_path = resolve_input_file(BASE_CSV_NAME, [PROCESSED_DATA_DIR, RAW_DATA_DIR])
    ktx_xlsx_path = resolve_input_file(KTX_XLSX_NAME, [RAW_DATA_DIR, PROCESSED_DATA_DIR])
    freight_csv_path = resolve_input_file(FREIGHT_CSV_NAME, [RAW_DATA_DIR, PROCESSED_DATA_DIR])

    print(f"[1/4] 광역+일반열차 병합본 로드 중... ({base_csv_path})")
    df_base = read_csv_auto(base_csv_path)[COLS_ORDER]
    print(f"  -> 완료: {len(df_base):,}행")

    print(f"[2/4] KTX 시간표 파싱 및 비선형 보간 중... ({ktx_xlsx_path})")
    df_ktx = load_and_interpolate_ktx(ktx_xlsx_path)
    print(f"  -> 완료: {len(df_ktx):,}행 (고유 열차 {df_ktx['열차번호'].nunique():,}개)")

    print(f"[3/4] 화물열차 시간표 필터링 및 병목 축 매핑 중... ({freight_csv_path})")
    df_freight = load_and_map_freight(freight_csv_path)
    print(f"  -> 완료: {len(df_freight):,}행 (고유 열차 {df_freight['열차번호'].nunique():,}개)")

    print("[4/4] 전체 4개 열차군 통합 및 운행순서(1, 2, 3...) 재정렬 중...")
    df_master = pd.concat([df_base, df_ktx, df_freight], ignore_index=True)
    df_master = reindex_train_sequences(df_master)

    df_master.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
    print(f"\n[성공] 최종 마스터 테이블 생성 완료: {OUTPUT_CSV} (총 {len(df_master):,}행)")
    print("\n=== 노선군별 집계 ===")
    print(
        df_master.groupby(["요일구분", "노선군"])
        .agg(고유열차수=("열차번호", "nunique"), 이벤트수=("열차번호", "count"))
        .to_string()
    )


if __name__ == "__main__":
    main()
