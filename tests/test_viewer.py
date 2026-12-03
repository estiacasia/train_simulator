"""지도 비교 뷰어 (build_viewer): 역 간 경로·단순화·구간 지연 집계."""

import pandas as pd
import pytest

from ax_data import build_viewer as bv


def _graph():
    # 위도 방향 직선 선로 A(하행) 0~4 + 평행 반대 방향 선로 B(상행, 약 100m 동쪽), 끝에서만 연결
    coords, rows = {}, []
    for i in range(5):
        coords[i] = (37.50 + 0.005 * i, 126.900)
        coords[10 + i] = (37.50 + 0.005 * i, 126.901)
    for i in range(4):
        rows.append((i, i + 1, 556.0, "GB1", "하행", "rail"))
        rows.append((10 + i, 11 + i, 556.0, "GB1", "상행", "rail"))
    rows.append((0, 10, 90.0, None, None, "rail"))
    e = pd.DataFrame(rows, columns=["from_node", "to_node", "length_m", "track_code", "direction", "railway"])
    return bv.TrackGraph(e, coords)


def test_route_follows_requested_direction():
    g = _graph()
    pa, pb = (37.5051, 126.9005), (37.5149, 126.9005)        # 두 선로 사이 역 좌표
    line, method = bv.route(g, pa, pb, "GB1", "하행")
    assert method == "선로"
    assert all(abs(lon - 126.900) < 1e-9 for lat, lon in line[1:-1])   # 하행 선로(A) 위
    line, _ = bv.route(g, pa, pb, "GB1", "상행")
    assert all(abs(lon - 126.901) < 1e-9 for lat, lon in line[1:-1])   # 상행 선로(B) 위


def test_route_falls_back_to_straight_line():
    g = _graph()
    line, method = bv.route(g, (36.0, 127.5), (36.1, 127.5), "GB1", "하행")   # 선로에서 먼 좌표
    assert method == "직선" and len(line) == 2


def test_simplify_keeps_corner():
    pts = [(37.5, 126.9), (37.5005, 126.9), (37.501, 126.9), (37.501, 126.901)]
    s = bv.simplify(pts, tol_m=2)
    assert s[0] == pts[0] and s[-1] == pts[-1] and (37.501, 126.9) in s and (37.5005, 126.9) not in s


def test_segment_delay_compare():
    def ev(delays):
        rows = []
        for tr, d in delays.items():
            for st, x in zip(["가", "나", "다"], d):
                rows.append({"train": tr, "역": st, "arr_delay_min": x})
        return pd.DataFrame(rows)
    base = ev({"t1": [0, 2, 4], "t2": [0, -1, 1]})
    scen = ev({"t1": [0, 1, 1], "t2": [0, 0, 1]})
    c = bv.compare_segments(base, scen).set_index(["역A", "역B"])
    assert c.loc[("가", "나"), "baseline_min"] == 2.0           # 음수 지연은 0 처리
    assert c.loc[("나", "다"), "baseline_min"] == 5.0
    assert c.loc[("나", "다"), "감소_min"] == 3.0
    assert c.loc[("나", "다"), "감소율_pct"] == 60.0
    assert c.loc[("가", "나"), "열차_baseline"] == 2


@pytest.mark.data
@pytest.mark.slow
@pytest.mark.skipif(not (bv.SIM_ROOT / "20261201_baseline" / "train_events.parquet").exists()
                    or not (bv.NET_DIR / "osm_corridor_extract.json").exists(), reason="시뮬레이션·선로 산출물 없음")
def test_build_viewer_baseline():
    data, seg = bv.build_data("2026-12-01", None)
    assert data["scenario"] is None and len(data["trains"]) == 1205
    assert sum(-1 in t["seg"] for t in data["trains"]) == 0             # 모든 역 간 구간에 경로 있음
    assert all(s["method"] != "직선" for s in data["segments"])
    tr = data["trains"][0]
    assert len(tr["st"]) == len(tr["b"]) == len(tr["plan"]) == len(tr["seg"]) + 1


def test_schematic_layout_and_seg_meta():
    st = ["행신", "서울", "남영", "금천구청", "시흥연결선(분기점)", "광명", "천안아산", "천안", "서울(지하)"]
    lay = bv.schematic_layout(st, {})
    assert set(lay["st"]) == set(st)
    assert lay["st"]["행신"][0] < lay["st"]["서울"][0] < lay["st"]["천안"][0]          # 경의선 → 서울 → 경부선 한 줄
    assert lay["st"]["광명"][1] > 0 and lay["st"]["천안"][1] == 0                         # 고속선은 아래 행
    assert lay["order"]["서울(지하)"] < lay["order"]["남영"]
    m = bv._seg_meta("광명>금천구청|SHL|상행")
    assert m == {"from": "광명", "to": "금천구청", "track": "SHL", "dir": "상행", "via": ["시흥연결선(분기점)"]}
    assert bv._seg_meta("서울>남영|-|하행")["track"] is None
