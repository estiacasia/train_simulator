"""시각 처리·자정 넘김·세로형 시간표 파서·열차번호 정규화 (merge_master_schedule, clean_realtime)."""

import numpy as np
import pandas as pd
import pytest

from ax_data.clean_realtime import normalize_train_no
from ax_data.merge_master_schedule import (
    COLS_ORDER,
    _parse_line1_vertical_sheet,
    nonlinear_interp_sec,
    normalize_station_name,
    normalize_time_str,
    reindex_train_sequences,
    sec_to_time,
    time_to_sec,
)


@pytest.mark.parametrize("raw,expected", [("K1906", "1906"), ("S2002", "2002"), ("0458", "458"), ("7021", "7021"),
                                          ("101.0", "101"), (None, None)])
def test_normalize_train_no(raw, expected):
    assert normalize_train_no(raw) == expected


def test_time_helpers():
    assert normalize_time_str("7:05") == "07:05:00"
    assert normalize_time_str("00:00:00") is None                       # 빈 칸 표기
    assert normalize_time_str("00:00:00", treat_midnight_as_none=False) == "00:00:00"
    assert normalize_time_str("충북선 경유") is None
    assert time_to_sec("01:02:03") == 3723 and sec_to_time(3723) == "01:02:03"
    assert normalize_station_name("서울역") == "서울" and normalize_station_name("서울(지하)") == "서울(지하)"


def test_nonlinear_interp_monotonic():
    ts = [nonlinear_interp_sec(1000, 2000, r) for r in np.linspace(0, 1, 11)]
    assert ts == sorted(ts) and ts[0] >= 1000 and ts[-1] <= 2000


def test_reindex_midnight_wrap():
    """자정을 넘는 열차는 06시 이전 시각을 +24h로 보고 운행순서를 다시 매김 (S-19)."""
    rows = []
    for seq, (st, t) in enumerate([("수원", "00:10:00"), ("서울", "23:20:00"), ("영등포", "23:30:00")], 1):
        r = {c: None for c in COLS_ORDER}
        r.update({"운행요일": "월화수목금토일", "노선군": "X", "시트명": "s", "열차번호": "1", "운행순서": seq,
                  "표준역명": st, "출발또는통과시각": t})
        rows.append(r)
    out = reindex_train_sequences(pd.DataFrame(rows))
    assert out.sort_values("운행순서")["표준역명"].tolist() == ["서울", "영등포", "수원"]


def _sheet():
    """세로형 시트: 역 행=도착, 다음 무라벨 행=출발. 역 순서 천안→수원→서울(상행 순).
    K1: 정방향(천안→서울), 수원 무정차통과. K2: 반대 방향(서울→천안), 시각이 위에서부터 운행 순서로 채워짐."""
    lab = ["조정안", "시발역", "종착역", "열차번호", "천안", None, "수원", None, "서울", None]
    k1 = [None, "천안", "서울", "K1", None, "09:00:00", None, "09:30:00", "10:00:00", None]
    k2 = [None, "서울", "천안", "K2", None, "10:00:00", "10:30:00", "10:31:00", "11:00:00", None]
    return pd.DataFrame({0: lab, 1: k1, 2: k2})


def test_vertical_parser_forward_and_reversed():
    recs = pd.DataFrame(_parse_line1_vertical_sheet(_sheet(), "평일", "테스트_상"))
    k1 = recs[recs["열차번호"] == "K1"].set_index("표준역명")
    assert k1.loc["천안", "정차구분"] == "시발/기점출발" and k1.loc["천안", "출발또는통과시각"] == "09:00:00"
    assert k1.loc["수원", "정차구분"] == "무정차통과" and k1.loc["수원", "출발또는통과시각"] == "09:30:00"
    assert k1.loc["서울", "정차구분"] == "종착" and k1["상하행"].iloc[0] == "상행"
    k2 = recs[recs["열차번호"] == "K2"].set_index("표준역명")           # S-24: 역 순서 반전 대응
    assert k2["상하행"].iloc[0] == "하행"
    assert k2.loc["서울", "출발또는통과시각"] == "10:00:00" and k2.loc["서울", "정차구분"] == "시발/기점출발"
    assert (k2.loc["수원", "도착시각"], k2.loc["수원", "출발또는통과시각"]) == ("10:30:00", "10:31:00")
    assert k2.loc["천안", "정차구분"] == "종착" and k2.loc["천안", "도착시각"] == "11:00:00"
    assert recs["운행요일"].unique().tolist() == ["월화수목금"]
