# -*- coding: utf-8 -*-
"""
정제 실시간 데이터 ↔ 기준 스케줄 마스터 조인 키 매칭률 사전 검증 (본 조인 전 단계)

검증 항목
  1) 열차번호 매칭 : 코레일 trn_no_norm / 지하철 train_no_norm ↔ 마스터 열차번호(동일 정규화), 운행일(runs_on) 유효 시간표 기준
  2) 역명 매칭     : 코레일 now_stn_std·next_stn_std / 지하철 statn_nm_std ↔ 마스터 표준역명
  3) (열차, 역) 쌍 : 실제 지연량 산출 조인 키 — 해당 열차의 마스터 정차/통과 역 목록에 현재역이 있는지

출력: 콘솔 요약 + data/processed/join_validation/*.csv
실행: uv run python -m ax_data.validate_join_keys
"""

from __future__ import annotations

import pandas as pd

from ax_data.clean_realtime import OUT_KORAIL, OUT_SUBWAY, normalize_train_no
from ax_data.service_calendar import active_schedule
from ax_data.merge_master_schedule import PROCESSED_DATA_DIR, TARGET_STATIONS, read_csv_auto

MASTER_CSV = PROCESSED_DATA_DIR / "병목구간_기준스케줄_마스터_완성본.csv"
OUT_DIR = PROCESSED_DATA_DIR / "join_validation"
SUBWAY_LINES = {"1호선", "경의중앙선"}


def load_master() -> pd.DataFrame:
    m = read_csv_auto(MASTER_CSV)
    m["열차번호"] = m["열차번호"].astype(str)
    m["열차번호_norm"] = m["열차번호"].map(normalize_train_no)
    m["is_subway"] = m["노선군"].isin(SUBWAY_LINES)
    return m


def pct(a: int, b: int) -> str:
    return f"{a / b * 100:5.1f}%" if b else "  n/a"


def alias_candidates(name: str, master_stations: set[str]) -> str:
    """역명 표기 불일치 후보: 괄호/접미 제거 후 포함관계로 탐색 (예: '서울역' ↔ '서울')."""
    if not name:
        return ""
    base = name.split("(")[0]
    cands = sorted(
        s for s in master_stations
        if s != name and (base == s.split("(")[0] or (len(base) >= 2 and (base in s or s in base)))
    )
    return ", ".join(cands)


def station_report(names: pd.Series, master_stations: set[str], label: str) -> pd.DataFrame:
    vc = names.dropna().value_counts()
    rows = []
    for nm, n in vc.items():
        if nm in master_stations:
            continue
        cand = alias_candidates(nm, master_stations)
        if cand:
            kind = "표기불일치 의심"
        elif nm in TARGET_STATIONS:
            kind = "타깃역이나 마스터 미존재"
        else:
            kind = "병목축 외 역(bbox 내 타노선)"
        rows.append({"출처": label, "실시간_역명": nm, "행수": n, "분류": kind, "마스터_후보": cand})
    return pd.DataFrame(rows)


# ==============================================================================
def validate_korail(m: pd.DataFrame, k: pd.DataFrame, m_full: pd.DataFrame) -> dict[str, pd.DataFrame]:
    mk = m[~m["is_subway"]]
    keys_same_day = set(zip(mk["service_date"], mk["열차번호_norm"]))
    keys_any_day = set(m_full.loc[~m_full["is_subway"], "열차번호_norm"])
    keys_subway = set(m_full.loc[m_full["is_subway"], "열차번호_norm"])
    stops = mk.groupby(["service_date", "열차번호_norm"])["표준역명"].agg(set).to_dict()
    grp_of = mk.drop_duplicates(["service_date", "열차번호_norm"]).set_index(["service_date", "열차번호_norm"])["노선군"].to_dict()

    k = k.copy()
    k["key"] = list(zip(k["service_date"], k["trn_no_norm"]))
    k["tn_match"] = k["key"].isin(keys_same_day)
    k["now_in_master"] = k["now_stn_std"].isin(set(m["표준역명"]))
    k["pair_match"] = [
        (st in stops.get(key, ())) for key, st in zip(k["key"], k["now_stn_std"])
    ]

    print("\n" + "=" * 78)
    print("[코레일 train_positions ↔ 마스터(KTX·일반·화물)]")
    n, nt = len(k), k["trn_no_norm"].nunique()
    mt = k.loc[k["tn_match"], "trn_no_norm"].nunique()
    print(f"  열차번호 매칭 (운행일 유효)   : 행 {k['tn_match'].sum():,}/{n:,} {pct(k['tn_match'].sum(), n)}"
          f" | 열차 {mt}/{nt} {pct(mt, nt)}")
    print(f"  현재역(now_stn) 마스터 존재  : 행 {k['now_in_master'].sum():,}/{n:,} {pct(k['now_in_master'].sum(), n)}")
    sub = k[k["tn_match"]]
    print(f"  (열차,현재역) 쌍 매칭        : 행 {sub['pair_match'].sum():,}/{len(sub):,} {pct(sub['pair_match'].sum(), len(sub))}"
          "  (열차번호 매칭 행 기준)")

    by_case = (
        k.groupby("trn_case")
        .agg(행수=("tn_match", "size"), 행매칭=("tn_match", "mean"), 쌍매칭=("pair_match", "mean"),
             열차수=("trn_no_norm", "nunique"))
    )
    by_case["매칭열차수"] = k[k["tn_match"]].groupby("trn_case")["trn_no_norm"].nunique()
    by_case = by_case.fillna(0)
    by_case["행매칭"] = (by_case["행매칭"] * 100).round(1)
    by_case["쌍매칭"] = (by_case["쌍매칭"] * 100).round(1)
    print("\n  [종별 매칭률 %]\n" + by_case.to_string())

    # 종별 일치 여부 (매칭된 열차)
    km = k[k["tn_match"]].drop_duplicates(["key"])
    km = km.assign(마스터_노선군=km["key"].map(grp_of))
    type_tbl = km.groupby(["trn_case", "마스터_노선군"]).size().rename("열차수").reset_index()

    # 미매칭 열차번호
    um = k[~k["tn_match"]]
    unmatched = (
        um.groupby(["trn_no", "trn_no_norm", "trn_case", "service_date"])
        .agg(행수=("id", "size"), 출발역=("dpt_stn_nm", "first"), 도착역=("arv_stn_nm", "first"),
             관측역=("now_stn_std", lambda s: ",".join(s.dropna().value_counts().index[:4])))
        .reset_index()
    )
    def reason(r):
        if r["trn_no_norm"] in keys_any_day:
            return "운행요일 외(다른 날에만 운행)"
        if r["trn_no_norm"] in keys_subway:
            return "지하철 노선군 번호와만 일치"
        if r["trn_case"] == "ITX-청춘":
            return "경춘선 계통(마스터 범위 밖)"
        return "마스터 미존재"
    unmatched["사유"] = unmatched.apply(reason, axis=1)
    unmatched = unmatched.sort_values(["사유", "trn_case", "행수"], ascending=[True, True, False])

    stn = pd.concat([
        station_report(k["now_stn_std"], set(m["표준역명"]), "korail.now_stn"),
        station_report(k["next_stn_std"], set(m["표준역명"]), "korail.next_stn"),
    ], ignore_index=True)

    return {"korail_by_case": by_case.reset_index(), "korail_type_cross": type_tbl,
            "korail_unmatched_trains": unmatched, "korail_station_mismatch": stn}


def validate_subway(m: pd.DataFrame, s: pd.DataFrame, m_full: pd.DataFrame) -> dict[str, pd.DataFrame]:
    ms = m[m["is_subway"]]
    keys_same_day = set(zip(ms["service_date"], ms["노선군"], ms["열차번호_norm"]))
    mf = m_full[m_full["is_subway"]]
    keys_any_day = set(zip(mf["노선군"], mf["열차번호_norm"]))
    keys_other_line = set(mf["열차번호_norm"])
    stops = ms.groupby(["service_date", "노선군", "열차번호_norm"])["표준역명"].agg(set).to_dict()

    s = s.copy()
    s["key"] = list(zip(s["service_date"], s["subway_nm"], s["train_no_norm"]))
    s["tn_match"] = s["key"].isin(keys_same_day)
    s["stn_in_master"] = s["statn_nm_std"].isin(set(m["표준역명"]))
    s["pair_match"] = [(st in stops.get(key, ())) for key, st in zip(s["key"], s["statn_nm_std"])]

    print("\n" + "=" * 78)
    print("[지하철 subway_positions ↔ 마스터(1호선·경의중앙선)]")
    for line, g in [("전체", s), *s.groupby("subway_nm")]:
        n, nt = len(g), g["train_no_norm"].nunique()
        mt = g.loc[g["tn_match"], "train_no_norm"].nunique()
        sub = g[g["tn_match"]]
        print(f"  {line:<6} 열차번호 행 {g['tn_match'].sum():,}/{n:,} {pct(g['tn_match'].sum(), n)}"
              f" | 열차 {mt}/{nt} {pct(mt, nt)}"
              f" | 역명 {pct(g['stn_in_master'].sum(), n)}"
              f" | (열차,역) 쌍 {pct(sub['pair_match'].sum(), len(sub))}")

    sh = s[s["is_gwangmyeong_shuttle"] == 1]
    print(f"  광명셔틀 플래그 행 {len(sh):,} 중 열차번호 매칭 {pct(sh['tn_match'].sum(), len(sh))}")

    um = s[~s["tn_match"]]
    unmatched = (
        um.groupby(["subway_nm", "train_no", "train_no_norm", "service_date"])
        .agg(행수=("id", "size"), 셔틀=("is_gwangmyeong_shuttle", "max"),
             종착역=("statn_tnm", "first"),
             관측역=("statn_nm_std", lambda x: ",".join(x.dropna().value_counts().index[:4])))
        .reset_index()
    )
    def reason(r):
        if (r["subway_nm"], r["train_no_norm"]) in keys_any_day:
            return "운행요일 외(다른 날에만 운행)"
        if r["train_no_norm"] in keys_other_line:
            return "타 노선 번호와 일치"
        if r["셔틀"]:
            return "광명셔틀(마스터 미포함 가능)"
        return "마스터 미존재"
    unmatched["사유"] = unmatched.apply(reason, axis=1)
    unmatched = unmatched.sort_values(["subway_nm", "사유", "행수"], ascending=[True, True, False])

    stn = station_report(s["statn_nm_std"], set(m["표준역명"]), "subway.statn_nm")
    return {"subway_unmatched_trains": unmatched, "subway_station_mismatch": stn}


def main() -> None:
    m = load_master()
    k = pd.read_parquet(OUT_KORAIL.with_suffix(".parquet"))
    if "is_preparing" in k:
        k = k[~k["is_preparing"]]                     # '운행 준비중' 행은 매칭률 검증에서 제외 (R-05)
    s = pd.read_parquet(OUT_SUBWAY.with_suffix(".parquet"))

    print(f"마스터: {len(m):,}행 | 코레일 정제본: {len(k):,}행 | 지하철 정제본: {len(s):,}행")
    print(f"실시간 운행일/요일구분(참고): {sorted(set(zip(k['service_date'], k['요일구분'])))}")

    m_full = m
    m = active_schedule(m_full, set(k["service_date"]) | set(s["service_date"]))
    out = {**validate_korail(m, k, m_full), **validate_subway(m, s, m_full)}
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, df in out.items():
        df.to_csv(OUT_DIR / f"{name}.csv", index=False, encoding="utf-8-sig")

    pd.set_option("display.width", 220)
    pd.set_option("display.max_rows", 200)
    pd.set_option("display.max_colwidth", 40)
    print("\n" + "=" * 78)
    print("[역명 불일치 — 코레일]\n" + out["korail_station_mismatch"].to_string(index=False))
    print("\n[역명 불일치 — 지하철]\n" + out["subway_station_mismatch"].to_string(index=False))
    print("\n[코레일 종별 ↔ 마스터 노선군 교차]\n" + out["korail_type_cross"].to_string(index=False))
    ku = out["korail_unmatched_trains"]
    print(f"\n[코레일 미매칭 열차 {len(ku)}건 — 사유별]\n" + ku.groupby(["사유", "trn_case"]).agg(열차=("trn_no", "size"), 행=("행수", "sum")).to_string())
    print("\n" + ku.to_string(index=False))
    su = out["subway_unmatched_trains"]
    print(f"\n[지하철 미매칭 열차 {len(su)}건 — 사유별]\n" + su.groupby(["subway_nm", "사유"]).agg(열차=("train_no", "size"), 행=("행수", "sum")).to_string())
    print("\n" + su.head(40).to_string(index=False))
    print(f"\n상세 CSV: {OUT_DIR}")


if __name__ == "__main__":
    main()
