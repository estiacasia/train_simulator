"""처리 산출물 기반 회귀 테스트 — data/processed 가 있을 때만 실행 (없으면 건너뜀)."""

import pandas as pd
import pytest

from ax_data.merge_master_schedule import PROCESSED_DATA_DIR

MASTER = PROCESSED_DATA_DIR / "병목구간_기준스케줄_마스터_완성본.csv"
STATIONS = PROCESSED_DATA_DIR / "track_network" / "stations.csv"
needs_data = pytest.mark.skipif(not (MASTER.exists() and STATIONS.exists()), reason="data/processed 산출물 없음")

# 2026-12-03 기준값 (docs/ASSUMPTIONS_AND_LIMITATIONS.md §7.5·§7.6). 모델·가정을 바꿔 값이 의도적으로 바뀌면 함께 갱신할 것
# 2026-12-03 일반열차 우선순위 세분화(T-18): 1,633.4 → 1,630.5
BASELINE_DATE = "2026-12-01"
EXPECTED_TRAINS = 1205
EXPECTED_FINAL_DELAY_MIN = 1630.5


@pytest.mark.data
@needs_data
def test_master_unique_per_day():
    from ax_data.service_calendar import check_daily_uniqueness
    m = pd.read_csv(MASTER, dtype=str)
    assert check_daily_uniqueness(m, ["노선군", "열차번호", "표준역명"])["중복행"].sum() == 0
    assert {"시간표유형", "운행요일", "공휴일운행"} <= set(m.columns) and "요일구분" not in m.columns


@pytest.mark.data
@pytest.mark.slow
@needs_data
def test_baseline_kpi_regression():
    from ax_data import simulator as sim
    params = sim.load_params()
    ev, skipped, trains = sim.run(BASELINE_DATE, {"name": "baseline", "delays": []}, params)
    k = sim.kpi(ev, params)
    assert k["trains"] == EXPECTED_TRAINS
    assert k["sum_final_delay_min"] == pytest.approx(EXPECTED_FINAL_DELAY_MIN, rel=0.01)
    one_l = ev[ev["계통"] == "L1_GB_LOC"].sort_values("sim_arr_s").groupby("train").tail(1)
    assert (one_l["arr_delay_min"] < 2).mean() > 0.95                 # 1호선 경부 완행은 거의 완전 재현
