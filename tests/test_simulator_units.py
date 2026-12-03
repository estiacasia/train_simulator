"""시뮬레이터 구성 요소: 중련 병합·선로 배정 규칙·시나리오 설정 (simulator)."""

import pandas as pd
import pytest

from ax_data import simulator as sim
from ax_data.simulator import Node, Router, Section, Train, deep_merge, merge_coupled, _match_trains, apply_schedule_shifts


def _train(tid, no, t0=1000.0, cls="KTX_HSL", prio=0):
    nodes = [Node("서울", t0, t0, True), Node("광명", t0 + 900, t0 + 960, True)]
    return Train(tid, no, "고속열차(KTX)", cls, "하행", prio, nodes, [Section("GB1", "서울", "광명", 900)], {no})


def test_merge_coupled():
    a, b, c = _train("a", "221"), _train("b", "275", prio=1), _train("c", "301", t0=2000)
    out, merged = merge_coupled([a, b, c])
    assert len(out) == 2 and len(merged) == 1
    head = next(t for t in out if t.tid == "a")
    assert head.train_no == "221+275" and head.members == {"221", "275"} and head.priority == 0
    assert _match_trains(out, {"train": "275"})[0].tid == "a"           # 개별 번호로도 시나리오 매칭 (T-16)


KM = {"행신": -15.0, "서울": 0.0, "서울(지하)": 0.0, "용산": 2.8, "구로": 11.4, "가산디지털단지": 13.9,
      "금천구청": 16.9, "시흥연결선(분기점)": 17.3, "광명": 21.6, "안양": 23.5, "군포": 29.5, "천안": 95.8, "천안아산": 97.1}
PARAMS = {"routing": {"min_section_speed_kmh": 30}, "speed": {}, "station_capacity": {"default": 1}}


@pytest.fixture
def router(tmp_path, monkeypatch):
    monkeypatch.setattr(sim.SpeedProfile, "_from_osm", lambda self: {})
    rules = pd.DataFrame([
        ("L1_GB_EXP", "서울(지하)", "천안", "GB1", ""),
        ("L1_GB_EXP", "서울(지하)", "구로", "GB2", ""),
        ("L1_GB_EXP", "구로", "금천구청", "GB2", ""),
        ("KTX_HSL", "행신", "서울", "GU", ""),
        ("KTX_HSL", "서울", "금천구청", "GB1", ""),
        ("KTX_HSL", "서울", "용산", "GB3", "18"),                       # 열차번호 지정 규칙
        ("KTX_HSL", "금천구청", "광명", "SHL", ""),
    ], columns=["계통코드", "구간_시작", "구간_끝", "선로코드", "열차번호"])
    p = tmp_path / "rules.csv"
    rules.to_csv(p, index=False, encoding="utf-8-sig")
    return Router(KM, PARAMS, p)


def test_router_most_specific(router):
    assert router.track_for("L1_GB_EXP", "구로", "가산디지털단지") == "GB2"   # 좁은 구간 규칙 우선
    assert router.track_for("L1_GB_EXP", "안양", "군포") == "GB1"             # 기본 규칙
    assert router.track_for("KTX_HSL", "서울", "용산", {"18"}) == "GB3"      # 열차번호 지정 규칙
    assert router.track_for("KTX_HSL", "서울", "용산", {"20"}) == "GB1"
    router.add_rules([{"계통코드": "L1_GB_EXP", "from": "안양", "to": "군포", "track": "GB2"}])
    assert router.track_for("L1_GB_EXP", "안양", "군포") == "GB2"             # 시나리오 규칙 최우선


def test_router_split_and_unmatched(router):
    assert router.split_point("KTX_HSL", "행신", "용산", set()) == "서울"     # GU + GB1 경계 분할
    assert router.track_for("GEN", "서울", "용산") is None and router.unmatched


def test_router_rejects_unknown_station(tmp_path, monkeypatch):
    monkeypatch.setattr(sim.SpeedProfile, "_from_osm", lambda self: {})
    p = tmp_path / "bad.csv"
    pd.DataFrame([("GEN", "서울", "없는역", "GB1", "")],
                 columns=["계통코드", "구간_시작", "구간_끝", "선로코드", "열차번호"]).to_csv(p, index=False)
    with pytest.raises(ValueError):
        Router(KM, PARAMS, p)


def test_deep_merge_and_shift():
    base = {"recovery": {"runtime_pct": 0.0, "dwell_pct": 0.0}, "dispatch": {"mode": "priority"}}
    out = deep_merge(base, {"recovery": {"runtime_pct": 0.03}})
    assert out["recovery"] == {"runtime_pct": 0.03, "dwell_pct": 0.0} and base["recovery"]["runtime_pct"] == 0.0
    trs = [_train("a", "17"), _train("b", "15")]
    apply_schedule_shifts(trs, [{"train": "17", "minutes": 3}])
    assert trs[0].nodes[0].plan_arr == 1180 and trs[1].nodes[0].plan_arr == 1000


def test_train_priority_by_group():
    from ax_data.simulator import load_params, train_priority
    d = load_params()["dispatch"]
    p = lambda cls, grp: train_priority(cls, grp, d["priority"], d.get("priority_by_group", {}))
    ktx, itx, itx_m = p("KTX_HSL", "고속열차(KTX)"), p("GEN", "일반열차(ITX-새마을)"), p("GEN", "일반열차(ITX-마음)")
    mugung, saemaul = p("GEN", "일반열차(무궁화)"), p("GEN", "일반열차(새마을)")
    l1_exp, l1_loc, frt = p("L1_GB_EXP", "1호선"), p("L1_GB_LOC", "1호선"), p("FRT", "화물열차")
    assert ktx < itx == itx_m < mugung == saemaul < l1_exp < l1_loc < frt      # KTX > ITX > 새마을·무궁화 > 1호선 급행 > 완행 > 화물
    assert train_priority("GEN", "일반열차(신규종별)", {"GEN": 1}, {}) == 1      # 종별 표에 없으면 계통 등급
