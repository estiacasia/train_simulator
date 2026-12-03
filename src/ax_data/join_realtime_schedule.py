# -*- coding: utf-8 -*-
"""
정제 실시간 데이터 ↔ 기준 스케줄 마스터 본 조인 및 역별 실측 지연량 산출 (로드맵 2단계 전반)

조인 규칙 (1단계 검증 결과 확정 사항)
  - 조인 키: (service_date, 노선군, 정규화 열차번호, 표준역명) — 마스터는 운행일별 runs_on() 으로 유효 행만 사용  ※ ITX-청춘 2001~ ↔ 경의중앙선 S2002~ 번호 충돌 방지(E)
  - 코레일 노선군 = trn_main_cat(고속/준고속→고속열차, 일반→일반열차) + trn_case
  - 지하철 1호선 '서울' → 열차의 마스터 정차역에 '서울'이 없으면 '서울(지하)'로 해석(B)
  - 마스터에 없는 코레일 열차: 타깃역 관측 이력이 있으면 '계획없음(임시)'(D), 없으면 '병목축 외'(C) → 지연 산출 제외
  - next_stn '접근' 은 clean_realtime 단계에서 다음역 없음 처리(F)
  - delay NULL 행은 지연 통계에서 제외(G, delay_valid=False)

지연량 산출
  [코레일] now_stn 이 바뀐 첫 스냅샷 = 해당 역 통과/정차 이벤트
           추정 시각 = 직전 스냅샷과의 중간 시각 (간격 ≤ 300초일 때만 'bracketed', 그 외는 상한값)
           est_delay_dep_min = 추정 시각 - 계획 출발/통과 시각
           est_delay_arr_min = 추정 시각 - 계획 도착 시각 (정차역)
           reported_delay_min = 같은 스냅샷의 코레일 공식 delay
  [지하철] recptn_dt(실제 이벤트 수신 시각)를 train_sttus 별로 계획과 비교
           0 진입·1 도착 → 계획 도착시각(없으면 출발/통과), 2 출발 → 계획 출발/통과시각(없으면 도착)

출력: data/processed/delay_events_korail.{parquet,csv}, delay_events_subway.{parquet,csv}
실행: uv run python -m ax_data.join_realtime_schedule
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ax_data.clean_realtime import (
    OUT_KORAIL,
    OUT_SUBWAY,
    SERVICE_DAY_CUTOFF_HOUR,
    normalize_train_no,
    save,
)
from ax_data.service_calendar import DAY_COLS, active_schedule, event_label
from ax_data.merge_master_schedule import (
    PROCESSED_DATA_DIR,
    TARGET_STATIONS,
    read_csv_auto,
    time_to_sec,
)

MASTER_CSV = PROCESSED_DATA_DIR / "병목구간_기준스케줄_마스터_완성본.csv"
OUT_EV_KORAIL = PROCESSED_DATA_DIR / "delay_events_korail"
OUT_EV_SUBWAY = PROCESSED_DATA_DIR / "delay_events_subway"

SUBWAY_LINES = {"1호선", "경의중앙선"}
BRACKET_MAX_GAP_SEC = 300
# 이상치 분리 (D-05, R-09) [가정]
#   오매칭의심: 15분 넘게 이른 도착(EARLY_LIMIT_MIN) 또는 같은 열차-운행일의 다른 역 지연 중앙값과 30분 넘게 동떨어짐
#              (ISOLATED_JUMP_MIN) 또는 역 순서상 관측 시각이 5분 넘게 거꾸로 감(지하철) → 지연 통계 제외(is_outlier)
#   대지연: 60분 초과(LARGE_DELAY_MIN)이지만 앞뒤 역과 일관 → 실제 대지연으로 보고 통계 포함
EARLY_LIMIT_MIN = -15
ISOLATED_JUMP_MIN = 30
LARGE_DELAY_MIN = 60
REVERSAL_LIMIT_S = 300

# 지연 단계 (분) — 시각화 색상 단계와 공유. 가정값이므로 필요 시 조정.
DELAY_BANDS = [(-np.inf, 3, "정시"), (3, 10, "경미"), (10, np.inf, "심각")]

# 지하철 역명 별칭 (B): (노선, 실시간 역명) → 마스터 후보 순서
SUBWAY_STATION_ALIASES = {("1호선", "서울"): ("서울", "서울(지하)")}

SUBWAY_STTUS = {0: "진입", 1: "도착", 2: "출발", 3: "전역출발"}

# 타깃역을 지나더라도 병목축 분석에서 제외할 종별 (C).
# ITX-청춘은 마스터에 용산 발착으로 포함(일반열차(ITX-청춘)) → 조인 대상이므로 제외하지 않음 (2026-12 결정)
OUT_OF_SCOPE_CASES: set[str] = set()


# ==============================================================================
# 마스터 로드
# ==============================================================================
def load_master() -> pd.DataFrame:
    m = read_csv_auto(MASTER_CSV)
    m["열차번호"] = m["열차번호"].astype(str)
    m["열차번호_norm"] = m["열차번호"].map(normalize_train_no)
    m["plan_arr_sec"] = m["도착시각"].map(time_to_sec)
    m["plan_dep_sec"] = m["출발또는통과시각"].map(time_to_sec)
    key = ["운행요일", "노선군", "열차번호_norm", "표준역명"]
    dup = m.duplicated(key, keep=False)
    if dup.any():
        conflict = m[dup].groupby(key)[["plan_arr_sec", "plan_dep_sec"]].nunique(dropna=False).gt(1).any(axis=1).sum()
        print(f"  [마스터] 조인 키 중복 {dup.sum():,}행 (시각 상충 키 {conflict}개) → 첫 행 유지")
    m = m.drop_duplicates(key, keep="first")
    return m[key + ["시간표유형", "공휴일운행", "운행요일_원문", "시트명", "상하행", "정차구분", "도착시각", "출발또는통과시각", "plan_arr_sec", "plan_dep_sec", "구간분류"]]


def active_master(m: pd.DataFrame, dates) -> pd.DataFrame:
    """운행일별 유효 마스터 (service_date 컬럼 포함). 같은 날 (노선군, 열차, 역) 중복은 첫 행 유지."""
    am = active_schedule(m, dates)
    key = ["service_date", "노선군", "열차번호_norm", "표준역명"]
    n_dup = am.duplicated(key).sum()
    if n_dup:
        print(f"  [마스터] 같은 운행일 조인 키 중복 {n_dup}행 → 첫 행 유지")
    return am.drop_duplicates(key, keep="first")


def classify_outliers(df: pd.DataFrame, delay_col: str, group_cols: list[str],
                      reversal: pd.Series | None = None) -> pd.Series:
    """'' / '오매칭의심' / '대지연' 라벨."""
    d = df[delay_col]
    med = df.groupby(group_cols)[delay_col].transform("median")
    suspect = (d < EARLY_LIMIT_MIN) | ((d - med).abs() > ISOLATED_JUMP_MIN)
    if reversal is not None:
        suspect |= reversal.fillna(False)
    out = pd.Series("", index=df.index, dtype="object")
    out[(d > LARGE_DELAY_MIN) & ~suspect] = "대지연"
    out[suspect & d.notna()] = "오매칭의심"
    return out


def plan_datetime(service_date: pd.Series, sec: pd.Series) -> pd.Series:
    """운행일 + 계획초 → datetime. 운행일 경계(03시) 이전 시각은 익일로 이월."""
    sec = sec.astype(float)
    sec = np.where(sec < SERVICE_DAY_CUTOFF_HOUR * 3600, sec + 86400, sec)
    return pd.to_datetime(service_date) + pd.to_timedelta(sec, unit="s")


def delay_band(v: pd.Series) -> pd.Series:
    out = pd.Series(pd.NA, index=v.index, dtype="object")
    for lo, hi, name in DELAY_BANDS:
        out[(v >= lo) & (v < hi)] = name
    return out


def minutes(a: pd.Series, b: pd.Series) -> pd.Series:
    return ((a - b).dt.total_seconds() / 60).round(2)


# ==============================================================================
# 코레일
# ==============================================================================
def korail_line_group(main_cat: pd.Series, case: pd.Series) -> pd.Series:
    prefix = np.where(main_cat.isin(["고속", "준고속"]), "고속열차", "일반열차")
    return pd.Series(prefix, index=case.index) + "(" + case.astype(str) + ")"


def build_korail_events(m: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    k = pd.read_parquet(OUT_KORAIL.with_suffix(".parquet"))
    k["노선군"] = korail_line_group(k["trn_main_cat"], k["trn_case"])

    mk = active_master(m[~m["노선군"].isin(SUBWAY_LINES)], k["service_date"].unique())
    train_keys = set(zip(mk["service_date"], mk["노선군"], mk["열차번호_norm"]))
    k["_tkey"] = list(zip(k["service_date"], k["노선군"], k["trn_no_norm"]))
    k["in_master"] = k["_tkey"].isin(train_keys)
    if "is_preparing" not in k:
        k["is_preparing"] = False

    # 제외 열차 분류 (C / D) — '운행 준비중' 행은 분류 대상에서 제외
    ex = k[~k["in_master"] & ~k["is_preparing"]]
    seen_target = ex.groupby(["service_date", "trn_no"])["now_stn_std"].agg(lambda s: s.isin(TARGET_STATIONS).any())
    excluded = (
        ex.groupby(["service_date", "trn_no", "trn_case"])
        .agg(행수=("id", "size"), 출발역=("dpt_stn_nm", "first"), 도착역=("arv_stn_nm", "first"))
        .reset_index()
    )
    excluded["사유"] = [
        "계획없음(임시)" if (seen_target.get((d, t), False) and c not in OUT_OF_SCOPE_CASES) else "병목축 외"
        for d, t, c in zip(excluded["service_date"], excluded["trn_no"], excluded["trn_case"])
    ]

    # 역 이벤트 추출 (열차-운행일 단위 시계열)
    k = k[k["in_master"]].sort_values(["service_date", "trn_no", "collected_kst"]).copy()
    g = k.groupby(["service_date", "trn_no"], sort=False)
    k["prev_stn"] = g["now_stn_std"].shift()
    k["prev_kst"] = g["collected_kst"].shift()
    k["prev_preparing"] = g["is_preparing"].shift().fillna(False).astype(bool)
    # 준비중 행은 역명이 비어 있어 이벤트가 되지 않음. 그 직후 첫 이동 관측은 직전 준비중 스냅샷이 브래킷 시작점 (R-05)
    ev = k[k["now_stn_std"].notna() & (k["now_stn_std"] != k["prev_stn"])].copy()
    ev["bracket_from_preparing"] = ev["prev_preparing"]

    gap = (ev["collected_kst"] - ev["prev_kst"]).dt.total_seconds()
    ev["snapshot_gap_sec"] = gap
    ev["obs_quality"] = np.select(
        [gap.isna(), gap > BRACKET_MAX_GAP_SEC], ["first_seen", "gap_gt_5min"], "bracketed"
    )
    ev["est_event_kst"] = np.where(
        ev["obs_quality"] == "bracketed",
        ev["collected_kst"] - pd.to_timedelta(gap / 2, unit="s"),
        ev["collected_kst"],
    )
    ev["est_event_kst"] = pd.to_datetime(ev["est_event_kst"])

    ev = ev.merge(
        mk.rename(columns={"열차번호_norm": "trn_no_norm", "표준역명": "now_stn_std"}),
        on=["service_date", "노선군", "trn_no_norm", "now_stn_std"],
        how="inner",
    )
    ev["plan_dep_kst"] = plan_datetime(ev["service_date"], ev["plan_dep_sec"])
    ev["plan_arr_kst"] = plan_datetime(ev["service_date"], ev["plan_arr_sec"])
    ev["est_delay_dep_min"] = minutes(ev["est_event_kst"], ev["plan_dep_kst"])
    ev["est_delay_arr_min"] = minutes(ev["est_event_kst"], ev["plan_arr_kst"])
    ev["reported_delay_min"] = ev["delay"]
    ev["delay_valid"] = ev["delay"].notna()
    ev["delay_band"] = delay_band(ev["reported_delay_min"])
    ev["_ref_delay"] = ev["est_delay_dep_min"].fillna(ev["est_delay_arr_min"])
    ev["outlier_type"] = classify_outliers(ev, "_ref_delay", ["service_date", "trn_no"])
    ev["is_outlier"] = ev["outlier_type"] == "오매칭의심"

    cols = [
        "service_date", "요일구분", "노선군", "trn_no", "trn_no_norm", "운행요일", "up_dn", "상하행", "시트명",
        "now_stn_std", "정차구분", "구간분류", "도착시각", "출발또는통과시각",
        "운행이벤트", "collected_kst", "prev_kst", "snapshot_gap_sec", "obs_quality", "bracket_from_preparing", "est_event_kst",
        "plan_arr_kst", "plan_dep_kst", "est_delay_arr_min", "est_delay_dep_min",
        "reported_delay_min", "unif_delay", "delay_valid", "delay_band", "outlier_type", "is_outlier",
        "lat", "lon", "bearing",
    ]
    ev = ev[cols].rename(columns={"now_stn_std": "표준역명"}).sort_values(["service_date", "trn_no", "est_event_kst"])
    return ev.reset_index(drop=True), excluded


# ==============================================================================
# 지하철
# ==============================================================================
def build_subway_events(m: pd.DataFrame) -> pd.DataFrame:
    s = pd.read_parquet(OUT_SUBWAY.with_suffix(".parquet"))
    s = s.rename(columns={"subway_nm": "노선군"})
    ms = active_master(m[m["노선군"].isin(SUBWAY_LINES)], s["service_date"].unique())
    stops = ms.groupby(["service_date", "노선군", "열차번호_norm"])["표준역명"].agg(set).to_dict()

    # (B) 역명 별칭 해석
    def resolve(row) -> str | None:
        st = row.statn_nm_std
        cands = SUBWAY_STATION_ALIASES.get((row.노선군, st))
        if not cands:
            return st
        have = stops.get((row.service_date, row.노선군, row.train_no_norm), set())
        return next((c for c in cands if c in have), st)

    s["표준역명"] = [resolve(r) for r in s[["statn_nm_std", "노선군", "service_date", "train_no_norm"]].itertuples(index=False)]
    s["event"] = pd.to_numeric(s["train_sttus"], errors="coerce").map(SUBWAY_STTUS)
    s = s[s["event"].isin(["진입", "도착", "출발"])]

    # 같은 이벤트가 여러 스냅샷에 반복 수록 → 최초 recptn_dt 1건
    key = ["service_date", "요일구분", "노선군", "train_no_norm", "표준역명", "event"]
    ev = (
        s.sort_values("recptn_dt")
        .groupby(key, as_index=False)
        .agg(train_no=("train_no", "first"), recptn_dt=("recptn_dt", "first"),
             first_collected_kst=("collected_kst", "first"), updn_line=("updn_line", "first"),
             statn_tnm=("statn_tnm", "first"), is_gwangmyeong_shuttle=("is_gwangmyeong_shuttle", "max"),
             snapshots=("id", "size"))
    )
    ev = ev.merge(
        ms.rename(columns={"열차번호_norm": "train_no_norm"}),
        on=["service_date", "노선군", "train_no_norm", "표준역명"],
        how="inner",
    )
    plan_arr = plan_datetime(ev["service_date"], ev["plan_arr_sec"])
    plan_dep = plan_datetime(ev["service_date"], ev["plan_dep_sec"])
    is_dep = ev["event"].eq("출발")
    ev["plan_ref_kst"] = np.where(is_dep, plan_dep.fillna(plan_arr), plan_arr.fillna(plan_dep))
    ev["plan_ref_kst"] = pd.to_datetime(ev["plan_ref_kst"])
    ev["delay_min"] = minutes(ev["recptn_dt"], ev["plan_ref_kst"])

    # 역 단위로 피벗: 도착(우선) / 진입 / 출발
    wide = ev.pivot_table(
        index=["service_date", "요일구분", "노선군", "train_no_norm", "표준역명"],
        columns="event", values=["recptn_dt", "delay_min"], aggfunc="first",
    )
    wide.columns = [f"{v}_{e}" for v, e in wide.columns]
    wide = wide.reset_index()
    for c in ("recptn_dt_진입", "recptn_dt_도착", "recptn_dt_출발", "delay_min_진입", "delay_min_도착", "delay_min_출발"):
        if c not in wide:
            wide[c] = np.nan
    wide["arr_delay_min"] = wide["delay_min_도착"].fillna(wide["delay_min_진입"])
    wide["dep_delay_min"] = wide["delay_min_출발"]
    wide["delay_min"] = wide["arr_delay_min"].fillna(wide["dep_delay_min"])
    wide["delay_band"] = delay_band(wide["delay_min"])

    meta = ev.drop_duplicates(["service_date", "노선군", "train_no_norm", "표준역명"])[
        ["service_date", "노선군", "train_no_norm", "표준역명", "train_no", "updn_line", "statn_tnm",
         "is_gwangmyeong_shuttle", "시트명", "상하행", "정차구분", "구간분류", "도착시각", "출발또는통과시각"]
    ]
    wide = wide.merge(meta, on=["service_date", "노선군", "train_no_norm", "표준역명"], how="left")
    # 역 순서 역행: 계획 시각 순으로 정렬했을 때 관측 시각이 직전 역보다 5분 넘게 이른 경우
    obs = wide["recptn_dt_도착"].fillna(wide["recptn_dt_진입"]).fillna(wide["recptn_dt_출발"])
    plan_s = wide["출발또는통과시각"].fillna(wide["도착시각"]).map(lambda v: time_to_sec(v) if isinstance(v, str) else None)
    order = wide.assign(_obs=obs, _plan=plan_s).sort_values(["service_date", "노선군", "train_no_norm", "_plan"])
    back = order.groupby(["service_date", "노선군", "train_no_norm"])["_obs"].diff().dt.total_seconds() < -REVERSAL_LIMIT_S
    wide["outlier_type"] = classify_outliers(wide, "delay_min", ["service_date", "노선군", "train_no_norm"],
                                             reversal=back.reindex(wide.index))
    wide["is_outlier"] = wide["outlier_type"] == "오매칭의심"
    wide["운행이벤트"] = wide["service_date"].map(lambda d: event_label(d))
    cols = [
        "service_date", "요일구분", "노선군", "train_no", "train_no_norm", "updn_line", "상하행", "시트명",
        "표준역명", "정차구분", "구간분류", "statn_tnm", "is_gwangmyeong_shuttle", "도착시각", "출발또는통과시각",
        "recptn_dt_진입", "recptn_dt_도착", "recptn_dt_출발", "arr_delay_min", "dep_delay_min",
        "delay_min", "delay_band", "outlier_type", "is_outlier", "운행이벤트",
    ]
    wide = wide[cols].sort_values(["service_date", "노선군", "train_no_norm", "recptn_dt_도착"])
    return wide.reset_index(drop=True)


# ==============================================================================
def describe(df: pd.DataFrame, by: list[str], col: str) -> pd.DataFrame:
    d = df[df[col].notna()]
    return d.groupby(by)[col].agg(
        이벤트="size", 평균="mean", 중앙값="median", p90=lambda x: x.quantile(0.9),
        정시율=lambda x: (x < DELAY_BANDS[0][1]).mean() * 100,
    ).round(1)


def main() -> None:
    pd.set_option("display.width", 220)
    print("[마스터 로드]")
    m = load_master()

    ek, excluded = build_korail_events(m)
    es = build_subway_events(m)
    save(ek, OUT_EV_KORAIL)
    save(es, OUT_EV_SUBWAY)
    excluded.to_csv(PROCESSED_DATA_DIR / "join_validation" / "korail_excluded_trains.csv", index=False, encoding="utf-8-sig")

    print("\n" + "=" * 78)
    print("[코레일] 제외 열차 (C·D)")
    print(excluded.groupby(["사유", "trn_case"]).agg(열차=("trn_no", "size"), 행=("행수", "sum")).to_string())
    print(f"\n역 이벤트 {len(ek):,}건 | 열차 {ek['trn_no'].nunique()} | "
          f"관측품질 {ek['obs_quality'].value_counts().to_dict()} | delay NULL 제외 {(~ek['delay_valid']).sum()} | "
          f"이상치 {ek['outlier_type'].value_counts().drop('', errors='ignore').to_dict()} | "
          f"준비중 브래킷 {int(ek['bracket_from_preparing'].sum())}건")
    ok = ek[ek["delay_valid"] & (ek["obs_quality"] == "bracketed") & ~ek["is_outlier"]]
    print("\n[추정 지연 vs 공식 delay 정합성 — bracketed 이벤트]")
    for c in ("est_delay_dep_min", "est_delay_arr_min"):
        d = ok[[c, "reported_delay_min"]].dropna()
        diff = d[c] - d["reported_delay_min"]
        print(f"  {c:<18} n={len(d):,} 상관={d[c].corr(d['reported_delay_min']):.3f} "
              f"차이 중앙값={diff.median():+.2f}분 MAE={diff.abs().mean():.2f}분")
    print("\n[노선군별 공식 delay (분)]")
    print(describe(ek[ek["delay_valid"] & ~ek["is_outlier"]], ["노선군"], "reported_delay_min").to_string())

    print("\n" + "=" * 78)
    print(f"[지하철] 역 이벤트 {len(es):,}건 | 열차 {es.groupby('노선군')['train_no_norm'].nunique().to_dict()} | "
          f"이상치 {es['outlier_type'].value_counts().drop('', errors='ignore').to_dict()}")
    print("\n[노선별 지연 (분, recptn_dt 기준)]")
    print(describe(es[~es["is_outlier"]], ["노선군"], "delay_min").to_string())
    print("\n[1호선 병목 코어 역별 도착 지연]")
    core = es[(es["노선군"] == "1호선") & ~es["is_outlier"] & es["구간분류"].str.startswith("1단계")]
    print(describe(core, ["표준역명"], "arr_delay_min").sort_values("평균", ascending=False).head(15).to_string())
    if es["is_outlier"].any():
        print("\n[지하철 이상치 샘플]")
        print(es[es["is_outlier"]][["service_date", "노선군", "train_no", "표준역명", "출발또는통과시각",
                                     "recptn_dt_도착", "recptn_dt_출발", "delay_min"]].head(10).to_string(index=False))

    print(f"\n-> {OUT_EV_KORAIL.name}.parquet/.csv, {OUT_EV_SUBWAY.name}.parquet/.csv")


if __name__ == "__main__":
    main()
