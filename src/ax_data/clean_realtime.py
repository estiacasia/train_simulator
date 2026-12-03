# -*- coding: utf-8 -*-
"""
실시간 수집 DB(korail_gis_cloud.db) 정제 파이프라인 (로드맵 1단계)

- 원본 DB는 SQLite URI `mode=ro`로만 연결 (UPDATE/DELETE 불가)
- subway_positions : (collected_kst, subway_nm, train_no) 기준 최신 recptn_dt 1건만 유지
                     → 중복 제거 후 in_target_corridor = 1 필터
- train_positions  : now_stn = '운행 준비중' 제외 → in_target_corridor = 1 필터
- 조인 보조 컬럼 추가
    * service_date / 요일 / 공휴일 / 요일구분(평일·토요일·휴일) : 03:00 KST 이전 수집분은 전일 운행일로 귀속
    * trn_no_norm / train_no_norm : 마스터 스케줄 열차번호와 동일 정규화 키
    * now_stn_std / next_stn_std / statn_nm_std : merge_master_schedule.normalize_station_name 적용
- 출력: data/processed/realtime_korail_corridor_clean.{parquet,csv}
        data/processed/realtime_subway_corridor_clean.{parquet,csv}

실행: uv run python -m ax_data.clean_realtime
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pandas as pd

from ax_data.service_calendar import day_label, event_label, is_holiday, weekday_char
from ax_data.merge_master_schedule import (
    PROCESSED_DATA_DIR,
    REALTIME_DATA_DIR,
    normalize_station_name,
)

DB_PATH = REALTIME_DATA_DIR / "korail_gis_cloud.db"
OUT_KORAIL = PROCESSED_DATA_DIR / "realtime_korail_corridor_clean"
OUT_SUBWAY = PROCESSED_DATA_DIR / "realtime_subway_corridor_clean"

# 운행일 경계: 이 시각(KST) 이전 수집분은 전일 운행일로 본다 (심야 열차가 자정을 넘기는 경우 대응)
SERVICE_DAY_CUTOFF_HOUR = 3

# 공휴일 목록은 service_calendar.KR_HOLIDAYS 에서 관리


# ==============================================================================
# 공통 유틸
# ==============================================================================
def connect_readonly(db_path: Path = DB_PATH) -> sqlite3.Connection:
    if not db_path.exists():
        raise FileNotFoundError(f"DB 파일이 없습니다: {db_path}")
    uri = f"file:{db_path.as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def normalize_train_no(val) -> str | None:
    """수집기 normalize_subway_train_no 와 동일 규칙: 선행 K/S 제거 + 앞자리 0 제거."""
    if val is None or pd.isna(val):
        return None
    s = str(val).strip().upper()
    if s.endswith(".0"):
        s = s[:-2]
    if not s:
        return None
    if s.startswith(("K", "S")):
        s = s[1:]
    return s.lstrip("0") or "0"


def clean_next_stn(val) -> str | None:
    """코레일 next_stn '> 평택' → '평택', 상태값('도착', '접근') → None."""
    if val is None or pd.isna(val):
        return None
    s = str(val).replace(">", "").strip()
    if not s or s in ("도착", "접근"):
        return None
    return normalize_station_name(s) or None


def add_service_day(df: pd.DataFrame, ts_col: str = "collected_kst") -> pd.DataFrame:
    ts = pd.to_datetime(df[ts_col])
    df[ts_col] = ts
    svc = (ts - pd.Timedelta(hours=SERVICE_DAY_CUTOFF_HOUR)).dt.normalize()
    df["service_date"] = svc.dt.strftime("%Y-%m-%d")
    days = df["service_date"].drop_duplicates()
    df["요일"] = df["service_date"].map({d: weekday_char(d) for d in days})
    df["공휴일"] = df["service_date"].map({d: is_holiday(d) for d in days})
    df["요일구분"] = df["service_date"].map({d: day_label(d) for d in days})  # 평일/토요일/휴일 (참고용)
    df["운행이벤트"] = df["service_date"].map({d: event_label(d) for d in days})  # config/calendar_events.toml (R-09)
    return df


def save(df: pd.DataFrame, base: Path) -> None:
    df.to_parquet(base.with_suffix(".parquet"), index=False)
    df.to_csv(base.with_suffix(".csv"), index=False, encoding="utf-8-sig")


# ==============================================================================
# 코레일 train_positions
# ==============================================================================
KORAIL_SQL = """
SELECT *
FROM train_positions
WHERE in_target_corridor = 1
ORDER BY collected_kst, trn_no
"""


def clean_korail(conn: sqlite3.Connection) -> tuple[pd.DataFrame, dict]:
    total = conn.execute("SELECT COUNT(*) FROM train_positions").fetchone()[0]
    corridor = conn.execute(
        "SELECT COUNT(*) FROM train_positions WHERE in_target_corridor = 1"
    ).fetchone()[0]

    df = pd.read_sql(KORAIL_SQL, conn, dtype={"trn_no": str, "trn_clsf_cd": str, "trn_opr_cd": str})
    df = add_service_day(df)
    for c in ("dpt_pln_dttm", "arv_pln_dttm"):
        df[c] = pd.to_datetime(df[c], format="%Y%m%d%H%M%S", errors="coerce")
    for c in ("delay", "unif_delay"):
        df[c] = pd.to_numeric(df[c], errors="coerce")

    df["trn_no_norm"] = df["trn_no"].map(normalize_train_no)
    # '운행 준비중' 행은 보존하되 역명은 비움 → 지연 통계·역 이벤트에서 제외, 시발역 출발 시각 브래킷에만 사용 (R-05)
    df["is_preparing"] = df["now_stn"].fillna("").str.strip().eq("운행 준비중")
    df["now_stn_std"] = df["now_stn"].map(lambda v: normalize_station_name(v) or None)
    df.loc[df["is_preparing"], "now_stn_std"] = None
    df["next_stn_std"] = df["next_stn"].map(clean_next_stn)

    stats = {
        "전체 행": total,
        "타깃구간 행": corridor,
        "운행 준비중(보존·플래그)": int(df["is_preparing"].sum()),
        "운행 중 행": int((~df["is_preparing"]).sum()),
        "운행 중 delay NULL": int((~df["is_preparing"] & df["delay"].isna()).sum()),
        "고유 열차": df["trn_no"].nunique(),
    }
    return df, stats


# ==============================================================================
# 서울 지하철 subway_positions
# ==============================================================================
SUBWAY_SQL = """
WITH ranked AS (
    SELECT *,
           ROW_NUMBER() OVER (
               PARTITION BY collected_kst, subway_nm, train_no
               ORDER BY recptn_dt DESC, id DESC
           ) AS rn
    FROM subway_positions
)
SELECT * FROM ranked
WHERE rn = 1 AND in_target_corridor = 1
ORDER BY collected_kst, subway_nm, train_no
"""


def clean_subway(conn: sqlite3.Connection) -> tuple[pd.DataFrame, dict]:
    total = conn.execute("SELECT COUNT(*) FROM subway_positions").fetchone()[0]
    dedup_total = conn.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM subway_positions GROUP BY collected_kst, subway_nm, train_no)"
    ).fetchone()[0]

    df = pd.read_sql(SUBWAY_SQL, conn, dtype={"train_no": str, "train_no_norm": str, "statn_id": str})
    df = df.drop(columns=["rn"])
    df = add_service_day(df)
    df["recptn_dt"] = pd.to_datetime(df["recptn_dt"], errors="coerce")
    # 수집기 정규화 결과를 동일 규칙으로 재계산하여 일관성 보장
    df["train_no_norm"] = df["train_no"].map(normalize_train_no)
    df["statn_nm_std"] = df["statn_nm"].map(lambda v: normalize_station_name(v) or None)
    df["statn_tnm_std"] = df["statn_tnm"].map(lambda v: normalize_station_name(v) or None)

    stats = {
        "전체 행": total,
        "중복 제거 후 (전체)": dedup_total,
        "제거된 중복 행": total - dedup_total,
        "중복 제거 + 타깃구간": len(df),
        "고유 열차(정규화)": df["train_no_norm"].nunique(),
    }
    return df, stats


# ==============================================================================
def main() -> None:
    print(f"원본 DB (읽기 전용): {DB_PATH}")
    with connect_readonly() as conn:
        df_k, st_k = clean_korail(conn)
        df_s, st_s = clean_subway(conn)

    save(df_k, OUT_KORAIL)
    save(df_s, OUT_SUBWAY)

    print("\n[코레일 train_positions]")
    for k, v in st_k.items():
        print(f"  {k:<20}: {v:,}")
    print(f"  -> {OUT_KORAIL.with_suffix('.parquet').name} / .csv")

    print("\n[지하철 subway_positions]")
    for k, v in st_s.items():
        print(f"  {k:<20}: {v:,}")
    print(f"  -> {OUT_SUBWAY.with_suffix('.parquet').name} / .csv")

    print("\n[운행일별 행 수]")
    print(
        pd.concat(
            {
                "korail": df_k.groupby(["service_date", "요일구분"]).size(),
                "subway": df_s.groupby(["service_date", "요일구분"]).size(),
            },
            axis=1,
        ).fillna(0).astype(int).to_string()
    )


if __name__ == "__main__":
    main()
