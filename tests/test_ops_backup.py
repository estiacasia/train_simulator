"""OCI 백업 스크립트: 공백 탐지·교체 안전장치 (ops_backup). 서버 접속 없이 임시 DB로 검증."""

import sqlite3

import pandas as pd
import pytest

from ax_data import ops_backup as ob


def test_gap_detection():
    ts = pd.Series(["2026-12-01 00:10:00", "2026-12-01 00:40:00",           # 00시대 30분 공백 → 경고
                    "2026-12-01 02:40:00", "2026-12-01 04:45:00",           # 새벽 정상 공백 → 제외
                    "2026-12-01 10:00:00", "2026-12-01 10:02:00", "2026-12-01 10:30:00"])  # 낮 28분 공백 → 경고
    g = ob._gaps(ts, allowed=ob.EXPECTED_KORAIL_NIGHT_GAP)
    assert sorted(g["gap_min"].round().tolist()) == [28.0, 30.0, 120.0, 315.0]   # 02:40→04:45 만 제외
    assert not ((g["from"].dt.strftime("%H:%M") == "02:40") & (g["to"].dt.strftime("%H:%M") == "04:45")).any()
    s = ob._gaps(pd.Series(["2026-12-01 22:58:00", "2026-12-02 07:00:00", "2026-12-02 07:02:00", "2026-12-02 07:20:00"]),
                 hours=ob.SUBWAY_HOURS)
    assert s["gap_min"].round().tolist() == [18.0]                         # 비수집 야간은 제외, 07시대 18분만


def _make_db(path, n):
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE train_positions (id INTEGER PRIMARY KEY, collected_kst TEXT, in_target_corridor INT)")
    con.execute("CREATE TABLE subway_positions (id INTEGER PRIMARY KEY, collected_kst TEXT, subway_nm TEXT)")
    con.executemany("INSERT INTO train_positions (collected_kst, in_target_corridor) VALUES (?, 1)",
                    [(f"2026-12-01 10:{i:02d}:00",) for i in range(n)])
    con.commit()
    con.close()


def test_verify_and_replace(tmp_path, monkeypatch):
    local = tmp_path / "korail_gis_cloud.db"
    monkeypatch.setattr(ob, "LOCAL_DB", local)
    _make_db(local, 5)
    small = tmp_path / "small.incoming"
    _make_db(small, 3)
    with pytest.raises(SystemExit):                                        # 행 수 감소 → 교체 중단
        ob.verify_and_replace(small)
    assert ob.db_counts(local)[1]["train_positions"] == 5
    big = tmp_path / "big.incoming"
    _make_db(big, 8)
    ob.verify_and_replace(big)
    assert ob.db_counts(local)[1]["train_positions"] == 8
    assert ob.db_counts(tmp_path / "korail_gis_cloud.prev.db")[1]["train_positions"] == 5   # 이전 세대 보관
    assert not list(tmp_path.glob("big.incoming*"))                     # 교체 성공 시 받은 파일·WAL·SHM 잔여물 없음
    assert small.exists()                                                  # 중단된 수신본은 점검용으로 보존
