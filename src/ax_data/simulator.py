# -*- coding: utf-8 -*-
"""
병목 축 DES(이산사건) 시뮬레이터 골격 — SimPy

모델
  - 선로: 선로코드(GB1/GB2/GB3/GU/SHL/HSL) × 방향 × 인접역 구간. 구간은 길이/block_km 개의 블록으로 분할
      * 블록 용량 1 (한 블록에 열차 1편), 블록 진입 간격 ≥ min_headway_s
  - 역: (역, 선로코드, 방향) 정차선 1개 (용량 1). 통과 열차도 진입·해제
  - 열차: 운행일의 유효 마스터 시간표 → 계통 분류 → 선로 배정 규칙으로 경로 구성
      * 계획보다 일찍 출발하지 않음, 정차시간·운전시분은 계획값 (지연 시 회복률 적용)
      * 경합 시 우선순위(PriorityResource)
  - 시나리오: 특정 열차·역 출발 지연 주입 → Baseline 대비 지연 전파 비교

출력: data/processed/simulation/<YYYYMMDD>_<scenario>/
  train_events.{parquet,csv}  열차×역 계획/모의 도착·출발, 지연
  train_summary.csv           열차별 최종·최대 지연
  kpi.json                    총 지연·정시율 등
  (비교 시) compare_vs_baseline.csv

실행:
  uv run python -m ax_data.simulator --date 2026-12-01
  uv run python -m ax_data.simulator --date 2026-12-01 --scenario config/scenarios/example_delay.toml
"""

from __future__ import annotations

import argparse
import json
import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
import simpy

from ax_data.merge_master_schedule import PROCESSED_DATA_DIR, PROJECT_ROOT, read_csv_auto, time_to_sec
from ax_data.service_calendar import runs_on

MASTER_CSV = PROCESSED_DATA_DIR / "병목구간_기준스케줄_마스터_완성본.csv"
STATIONS_CSV = PROCESSED_DATA_DIR / "track_network" / "stations.csv"
PARAMS_TOML = PROJECT_ROOT / "config" / "sim_params.toml"
OUT_ROOT = PROCESSED_DATA_DIR / "simulation"

# ------------------------------------------------------------------------------
# 선로 체인 (선로코드별 역 순서, 서울기점 km 증가 방향 = 하행)
# ------------------------------------------------------------------------------
_GB_SOUTH = ["남영", "용산", "노량진", "대방", "신길", "영등포", "신도림", "구로", "가산디지털단지", "독산", "금천구청",
             "석수", "관악", "안양", "명학", "금정", "군포", "당정", "의왕", "성균관대", "화서", "수원", "세류", "병점",
             "세마", "오산대", "오산", "진위", "송탄", "서정리", "평택지제", "평택", "성환", "직산", "두정", "천안"]
CHAINS = {
    "GU": ["행신", "강매", "한국항공대", "수색", "디지털미디어시티", "가좌", "신촌", "서울"],
    "GB1": ["서울"] + _GB_SOUTH,
    "GB2": ["서울(지하)"] + _GB_SOUTH,
    "GB3": ["서울", "남영", "용산", "노량진", "대방", "신길", "영등포", "신도림", "구로"],
    "SHL": ["금천구청", "시흥연결선(분기점)", "광명"],
    "HSL": ["광명", "천안아산"],
}
CHAIN_POS = {t: {s: i for i, s in enumerate(c)} for t, c in CHAINS.items()}
STOP_TYPES = {"정차", "시발/기점출발", "종착"}


def load_params(path: Path = PARAMS_TOML) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def load_station_km() -> dict[str, float]:
    st = pd.read_csv(STATIONS_CSV)
    km = dict(zip(st["역"], st["서울기점_km"]))
    km["서울"] = 0.0                      # 기준선 기점 (T-10)
    km["서울(지하)"] = 0.0
    km["시흥연결선(분기점)"] = km["금천구청"] + 0.4   # [가정] 분기점 위치 (DIST_KM 18.2→18.6 차이 준용)
    return km


# ------------------------------------------------------------------------------
# 계통 분류·선로 배정 (config/track_assignment_rules.csv 의 코드화, T-03·T-13)
# ------------------------------------------------------------------------------
def classify(g: pd.DataFrame) -> str | None:
    grp, sheet = g["노선군"].iloc[0], str(g["시트명"].iloc[0])
    stations = set(g["표준역명"])
    if grp == "1호선":
        if sheet.startswith("경인급행"):
            return "L1_GI_EXP"
        if sheet.startswith("경인"):
            return "L1_GI_LOC"
        if sheet == "서울급행":
            return "L1_SEOUL_EXP"
        if sheet.startswith("광명셔틀"):
            return "L1_GM_SHUTTLE"
        if (g["정차구분"] == "무정차통과").any():
            return "L1_GB_EXP"
        return "L1_GB_LOC"
    if grp.startswith("고속열차"):
        return "KTX_HSL" if stations & {"광명", "시흥연결선(분기점)", "천안아산"} else "KTX_GB1"
    if grp.startswith("일반열차") and grp != "일반열차(ITX-청춘)":
        return "GEN"
    if grp == "화물열차":
        return "FRT"
    return None   # 경의중앙선·ITX-청춘: 경부 본선 밖 (T-14)


class Router:
    def __init__(self, km: dict[str, float], params: dict):
        self.km = km
        self.gb2_ranges = [(min(km[a], km[b]), max(km[a], km[b])) for a, b in params["routing"]["express_gb2_ranges"]]
        self.kguro = km["구로"]
        self.v_min = float(params["routing"].get("min_section_speed_kmh", 30))

    def track_for(self, cls: str, a: str, b: str) -> str | None:
        ka, kb = self.km[a], self.km[b]
        lo, hi = min(ka, kb), max(ka, kb)
        if hi <= 0 and a != "서울(지하)" and b != "서울(지하)":
            return "GU"                                   # 행신~서울 (경의선)
        if cls in ("KTX_HSL",):
            if {a, b} <= {"광명", "천안아산"}:
                return "HSL"
            if {a, b} <= {"금천구청", "시흥연결선(분기점)", "광명"}:
                return "SHL"
            return "GB1"
        if cls in ("KTX_GB1", "GEN", "FRT", "L1_SEOUL_EXP"):
            return "GB1"
        if cls == "L1_GM_SHUTTLE" and {a, b} <= {"금천구청", "시흥연결선(분기점)", "광명"}:
            return "SHL"                                  # [가정] 광명셔틀이 KTX 시흥연결선 공유 (T-20)
        if cls in ("L1_GB_LOC", "L1_GI_LOC", "L1_GM_SHUTTLE"):
            return "GB2"
        if cls == "L1_GI_EXP":
            return "GB3"
        if cls == "L1_GB_EXP":
            if hi <= self.kguro + 1e-6:
                return "GB2"
            if any(r0 - 1e-6 <= lo and hi <= r1 + 1e-6 for r0, r1 in self.gb2_ranges):
                return "GB2"
            return "GB1"
        return None


# ------------------------------------------------------------------------------
# 열차 경로 구성
# ------------------------------------------------------------------------------
@dataclass
class Node:
    name: str
    plan_arr: float
    plan_dep: float
    stop: bool
    interpolated: bool = False
    refuge: bool = False


@dataclass
class Section:
    track: str
    a: str
    b: str
    runtime: float


@dataclass
class Train:
    tid: str
    train_no: str
    group: str
    cls: str
    direction: str
    priority: int
    nodes: list[Node] = field(default_factory=list)
    sections: list[Section] = field(default_factory=list)
    members: set[str] = field(default_factory=set)     # 원본 열차번호 (중련 병합 시 전체)


def _sec(v, cutoff: float) -> float | None:
    if v is None or (isinstance(v, float) and math.isnan(v)) or v == "":
        return None
    s = time_to_sec(v)
    if s is None:
        return None
    return s + 86400 if s < cutoff else s


def build_trains(master_day: pd.DataFrame, km: dict, router: Router, params: dict) -> tuple[list[Train], pd.DataFrame]:
    cutoff = params["general"]["service_day_cutoff_hour"] * 3600
    prio = params["dispatch"]["priority"]
    fifo = params["dispatch"]["mode"] == "fifo"
    trains, skipped = [], []
    keys = ["노선군", "시트명", "운행요일", "열차번호"]
    for key, g in master_day.groupby(keys, sort=False):
        g = g.sort_values("운행순서")
        tid = "|".join(map(str, key))
        cls = classify(g)
        if cls is None:
            skipped.append((tid, "경부 본선 밖 계통")); continue
        pts = []
        for r in g.itertuples(index=False):
            if r.표준역명 not in km:
                continue
            arr, dep = _sec(r.도착시각, cutoff), _sec(r.출발또는통과시각, cutoff)
            if arr is None and dep is None:
                continue
            arr = dep if arr is None else arr
            dep = arr if dep is None else dep
            pts.append(Node(r.표준역명, arr, dep, r.정차구분 in STOP_TYPES))
        # 자정 넘김 보정
        for i in range(1, len(pts)):
            while pts[i].plan_arr < pts[i - 1].plan_dep - 43200:
                pts[i].plan_arr += 86400; pts[i].plan_dep += 86400
        if len(pts) < 2:
            skipped.append((tid, "병목 축 역 1개 이하")); continue
        direction = "하행" if km[pts[-1].name] > km[pts[0].name] else "상행"

        # 구간별 선로 배정 → 체인 중간역 보간 확장
        # 첫 지점이 어떤 체인에도 없으면(본선 밖) 체인 위 첫 지점부터 시작
        on_chain = [p for p in pts if any(p.name in pos for pos in CHAIN_POS.values())]
        if len(on_chain) < 2:
            skipped.append((tid, "병목 축 본선 역 1개 이하")); continue
        nodes, sections, ok = [on_chain[0]], [], True
        for q in on_chain[1:]:
            p = nodes[-1]                          # 직전에 경로에 들어간 지점 기준
            track = router.track_for(cls, p.name, q.name)
            pos = CHAIN_POS.get(track, {})
            if not sections and p.name not in pos and q.name in pos:
                nodes = [q]                        # 시작 지점이 이 선로 체인 밖(예: 광명셔틀 광명) → 다음 지점부터
                continue
            if p.name not in pos or q.name not in pos or p.name == q.name:
                continue                           # 이 선로 체인 밖 지점(본선 밖 경유) — 생략
            i, j = pos[p.name], pos[q.name]
            step = 1 if j > i else -1
            names = CHAINS[track][i:j + step:step]
            span = abs(km[q.name] - km[p.name]) or 1.0
            # 계획 운전시분이 최저 속도 환산보다 길면 초과분을 출발 지점 대피 대기로 전환 (본선 밖 기지·측선 대기, T-17)
            max_rt = span / router.v_min * 3600
            if q.plan_arr - p.plan_dep > max_rt + 60:
                p.plan_dep = q.plan_arr - max_rt
                p.stop, p.refuge = True, True
            t0, t1 = p.plan_dep, q.plan_arr
            prev = nodes[-1]
            for nm in names[1:-1]:
                frac = abs(km[nm] - km[p.name]) / span
                t = t0 + (t1 - t0) * frac               # [가정] 거리 비례 통과시각 (T-08)
                n = Node(nm, t, t, False, True)
                sections.append(Section(track, prev.name, nm, max(t - prev.plan_dep, 5.0)))
                nodes.append(n); prev = n
            sections.append(Section(track, prev.name, q.name, max(q.plan_arr - prev.plan_dep, 5.0)))
            nodes.append(q)
        if not ok or not sections:
            skipped.append((tid, "본선 밖 경로(수서고속선 등)")); continue
        tno = str(g["열차번호"].iloc[0])
        trains.append(Train(tid, tno, g["노선군"].iloc[0], cls, direction,
                            0 if fifo else int(prio.get(cls, 5)), nodes, sections, {tno}))
    trains, merged = merge_coupled(trains)
    skipped += merged
    return trains, pd.DataFrame(skipped, columns=["train", "사유"])


def merge_coupled(trains: list[Train]) -> tuple[list[Train], list]:
    """병목 구간 내 모든 지점의 계획 시각이 같은 열차 = 중련(한 편성) → 1편으로 병합 (S-13, T-16)."""
    groups: dict[tuple, list[Train]] = {}
    for tr in trains:
        sig = (tr.direction, tuple((n.name, round(n.plan_arr), round(n.plan_dep)) for n in tr.nodes))
        groups.setdefault(sig, []).append(tr)
    out, merged = [], []
    for grp in groups.values():
        head = grp[0]
        if len(grp) > 1:
            head.train_no = "+".join(t.train_no for t in grp)
            head.members = set().union(*(t.members for t in grp))
            head.priority = min(t.priority for t in grp)
            merged += [(t.tid, f"중련 병합 → {head.tid}") for t in grp[1:]]
        out.append(head)
    return out, merged


# ------------------------------------------------------------------------------
# 인프라 자원
# ------------------------------------------------------------------------------
class Block:
    __slots__ = ("res", "last_entry")

    def __init__(self, env):
        self.res = simpy.PriorityResource(env, capacity=1)
        self.last_entry = -1e18


class Infra:
    def __init__(self, env, km: dict, params: dict):
        self.env, self.km, self.p = env, km, params
        self.blocks: dict[tuple, list[Block]] = {}
        self.stations: dict[tuple, simpy.PriorityResource] = {}
        # 순서 유지: (역, 선로, 방향) → {train: (계획출발, 우선순위, 출발 이벤트)}
        self.waiting: dict[tuple, dict] = {}

    def register(self, key, tid, plan_dep, prio):
        ev = self.env.event()
        self.waiting.setdefault(key, {})[tid] = (plan_dep, prio, ev)
        return ev

    def must_wait_for(self, key, tid, plan_dep, prio, mode: str):
        """같은 역·선로·방향에 있는 열차 중 계획 출발이 더 이른 열차의 출발 이벤트 (T-18).
        mode: same_priority = 같은 등급만 순서 유지 / higher_or_same = 상위·같은 등급 추월 금지"""
        same = mode == "same_priority"
        return [ev for t2, (pd2, pr2, ev) in self.waiting.get(key, {}).items()
                if t2 != tid and pd2 < plan_dep and not ev.triggered and (pr2 == prio if same else pr2 <= prio)]

    def depart(self, key, tid):
        ent = self.waiting.get(key, {}).pop(tid, None)
        if ent and not ent[2].triggered:
            ent[2].succeed()

    def section_blocks(self, track, direction, a, b) -> list[Block]:
        key = (track, direction, a, b)
        if key not in self.blocks:
            length = max(abs(self.km[b] - self.km[a]), 0.2)
            n = max(1, math.ceil(length / self.p["track"][track]["block_km"]))
            self.blocks[key] = [Block(self.env) for _ in range(n)]
        return self.blocks[key]

    def station(self, name, track, direction) -> simpy.PriorityResource:
        key = (name, track, direction)
        if key not in self.stations:
            cap = self.p.get("station_capacity", {})
            n = int(cap.get("overrides", {}).get(name, cap.get("default", 1)))
            self.stations[key] = simpy.PriorityResource(self.env, capacity=n)
        return self.stations[key]


# ------------------------------------------------------------------------------
# 열차 프로세스
# ------------------------------------------------------------------------------
def _release_later(env, res, req, delay):
    yield env.timeout(delay)
    res.release(req)


def train_process(env, tr: Train, infra: Infra, params: dict, extra: dict, rec: list):
    clear = params["general"]["clearance_s"]
    rcv = params["recovery"]
    hold_res = hold_req = None

    def release(res, req):
        if res is not None:
            env.process(_release_later(env, res, req, clear))

    n0 = tr.nodes[0]
    yield env.timeout(max(0.0, n0.plan_arr - env.now))
    first_track = tr.sections[0].track
    st = infra.station(n0.name, first_track, tr.direction)
    req = st.request(priority=tr.priority)
    yield req
    hold_res, hold_req = st, req
    arr_t = env.now
    events = [{"node": n0.name, "sim_arr": arr_t}]
    cur_key = (n0.name, first_track, tr.direction)
    infra.register(cur_key, tr.tid, n0.plan_dep, tr.priority)

    for i, sec in enumerate(tr.sections):
        node = tr.nodes[i]
        late = arr_t - node.plan_arr
        hold = extra.get(node.name, 0.0)
        if node.stop:
            dwell = node.plan_dep - node.plan_arr
            if late > 0 and rcv["dwell_pct"] > 0:
                dwell = max(rcv["min_dwell_s"], dwell * (1 - rcv["dwell_pct"]))
            ready = max(node.plan_dep, arr_t + dwell) + hold
        else:
            ready = arr_t + hold
        if ready > env.now:
            yield env.timeout(ready - env.now)
        order_mode = params["dispatch"].get("keep_order", "same_priority")
        if order_mode in ("same_priority", "higher_or_same"):
            while True:
                pend = infra.must_wait_for(cur_key, tr.tid, node.plan_dep, tr.priority, order_mode)
                if not pend:
                    break
                yield simpy.AnyOf(env, pend)

        blocks = infra.section_blocks(sec.track, tr.direction, sec.a, sec.b)
        hw = params["track"][sec.track]["min_headway_s"]
        runtime = sec.runtime
        if late > 0 and rcv["runtime_pct"] > 0:
            runtime *= (1 - rcv["runtime_pct"])
        for j, blk in enumerate(blocks):
            breq = blk.res.request(priority=tr.priority)
            yield breq
            wait = blk.last_entry + hw - env.now
            if wait > 0:
                yield env.timeout(wait)
            blk.last_entry = env.now
            if j == 0:
                events[-1]["sim_dep"] = env.now
                events[-1]["track_out"] = sec.track
                infra.depart(cur_key, tr.tid)
            release(hold_res, hold_req)
            hold_res, hold_req = blk.res, breq
            yield env.timeout(runtime / len(blocks))

        nxt = tr.nodes[i + 1]
        st = infra.station(nxt.name, sec.track, tr.direction)
        sreq = st.request(priority=tr.priority)
        yield sreq
        release(hold_res, hold_req)
        hold_res, hold_req = st, sreq
        arr_t = env.now
        events.append({"node": nxt.name, "sim_arr": arr_t, "track_in": sec.track})
        if i + 1 < len(tr.sections):
            # 순서 유지 키는 다음 구간(진출) 선로 기준 — 선로 전환 역에서 같은 선로로 나가는 열차끼리 비교 (T-18)
            cur_key = (nxt.name, tr.sections[i + 1].track, tr.direction)
            infra.register(cur_key, tr.tid, nxt.plan_dep, tr.priority)

    events[-1]["sim_dep"] = env.now
    release(hold_res, hold_req)
    for n, e in zip(tr.nodes, events):
        rec.append({
            "train": tr.tid, "열차번호": tr.train_no, "노선군": tr.group, "계통": tr.cls, "방향": tr.direction,
            "역": n.name, "정차": n.stop, "보간": n.interpolated, "대피전환": n.refuge,
            "track_in": e.get("track_in"), "track_out": e.get("track_out"),
            "plan_arr_s": n.plan_arr, "plan_dep_s": n.plan_dep,
            "sim_arr_s": e["sim_arr"], "sim_dep_s": e.get("sim_dep", e["sim_arr"]),
        })


# ------------------------------------------------------------------------------
# 실행·KPI
# ------------------------------------------------------------------------------
def load_master_day(date: str) -> pd.DataFrame:
    m = read_csv_auto(MASTER_CSV)
    m["열차번호"] = m["열차번호"].astype(str)
    return m[runs_on(m, date)].copy()


def load_scenario(path: Path | None) -> dict:
    if path is None:
        return {"name": "baseline", "delays": []}
    with open(path, "rb") as f:
        sc = tomllib.load(f)
    sc.setdefault("name", Path(path).stem)
    sc.setdefault("delays", [])
    return sc


def run(date: str, scenario: dict, params: dict) -> tuple[pd.DataFrame, pd.DataFrame, list[Train]]:
    km = load_station_km()
    router = Router(km, params)
    trains, skipped = build_trains(load_master_day(date), km, router, params)

    # 지연 주입: (열차번호[, 노선군], 역) → 추가 정차(초)
    extra = {tr.tid: {} for tr in trains}
    for d in scenario["delays"]:
        want = str(d["train"])
        hit = [tr for tr in trains
               if (want == tr.train_no or want in tr.members) and d.get("노선군", tr.group) == tr.group]
        if not hit:
            print(f"  [시나리오] 열차 {d['train']} 없음 — 무시")
        for tr in hit:
            extra[tr.tid][d["station"]] = extra[tr.tid].get(d["station"], 0.0) + float(d["minutes"]) * 60

    env = simpy.Environment()
    infra = Infra(env, km, params)
    rec: list = []
    for tr in sorted(trains, key=lambda t: t.nodes[0].plan_arr):
        env.process(train_process(env, tr, infra, params, extra[tr.tid], rec))
    env.run()

    ev = pd.DataFrame(rec)
    ev["arr_delay_min"] = ((ev["sim_arr_s"] - ev["plan_arr_s"]) / 60).round(2)
    ev["dep_delay_min"] = ((ev["sim_dep_s"] - ev["plan_dep_s"]) / 60).round(2)
    fmt = lambda s: pd.to_datetime(date) + pd.to_timedelta(s, unit="s")
    for c in ("plan_arr", "plan_dep", "sim_arr", "sim_dep"):
        ev[c] = fmt(ev[f"{c}_s"])
    reasons = skipped["사유"].str.split(" →").str[0].value_counts().to_dict()
    print(f"  열차 {len(trains):,}편 시뮬레이션 (제외 {len(skipped)}: {reasons})")
    return ev, skipped, trains


def kpi(ev: pd.DataFrame, on_time_min: float = 3.0) -> dict:
    last = ev.sort_values("sim_arr_s").groupby("train").tail(1)
    stop = ev[ev["정차"]]
    return {
        "trains": int(ev["train"].nunique()),
        "sum_final_delay_min": round(float(last["arr_delay_min"].clip(lower=0).sum()), 1),
        "sum_stop_arrival_delay_min": round(float(stop["arr_delay_min"].clip(lower=0).sum()), 1),
        "delayed_trains_final_ge_1min": int((last["arr_delay_min"] >= 1).sum()),
        "on_time_rate_final_pct": round(float((last["arr_delay_min"] < on_time_min).mean() * 100), 2),
        "max_delay_min": round(float(ev["arr_delay_min"].max()), 2),
    }


def summarize(ev: pd.DataFrame) -> pd.DataFrame:
    g = ev.sort_values("sim_arr_s").groupby("train")
    return pd.DataFrame({
        "열차번호": g["열차번호"].first(), "노선군": g["노선군"].first(), "계통": g["계통"].first(),
        "방향": g["방향"].first(), "시작역": g["역"].first(), "종료역": g["역"].last(),
        "최종지연_min": g["arr_delay_min"].last(), "최대지연_min": g["arr_delay_min"].max(),
    }).reset_index()


def save(ev, skipped, out: Path, k: dict, params: dict, scenario: dict):
    out.mkdir(parents=True, exist_ok=True)
    ev.to_parquet(out / "train_events.parquet", index=False)
    ev.drop(columns=[c for c in ev.columns if c.endswith("_s")]).to_csv(out / "train_events.csv", index=False, encoding="utf-8-sig")
    summarize(ev).to_csv(out / "train_summary.csv", index=False, encoding="utf-8-sig")
    skipped.to_csv(out / "skipped_trains.csv", index=False, encoding="utf-8-sig")
    (out / "kpi.json").write_text(json.dumps({"kpi": k, "scenario": scenario, "params": params}, ensure_ascii=False,
                                             indent=1, default=str), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="운행일 YYYY-MM-DD")
    ap.add_argument("--scenario", type=Path, default=None, help="시나리오 TOML (없으면 baseline)")
    ap.add_argument("--params", type=Path, default=PARAMS_TOML)
    a = ap.parse_args()
    params = load_params(a.params)
    sc = load_scenario(a.scenario)
    print(f"[시뮬레이션] {a.date} / 시나리오 {sc['name']}")
    ev, skipped, _ = run(a.date, sc, params)
    k = kpi(ev)
    out = OUT_ROOT / f"{a.date.replace('-', '')}_{sc['name']}"
    save(ev, skipped, out, k, params, sc)
    print("  KPI:", json.dumps(k, ensure_ascii=False))

    base_dir = OUT_ROOT / f"{a.date.replace('-', '')}_baseline"
    if sc["name"] != "baseline" and (base_dir / "train_events.parquet").exists():
        b = pd.read_parquet(base_dir / "train_events.parquet")
        cmp_ = summarize(ev).merge(summarize(b)[["train", "최종지연_min"]], on="train", suffixes=("", "_baseline"))
        cmp_["추가지연_min"] = (cmp_["최종지연_min"] - cmp_["최종지연_min_baseline"]).round(2)
        cmp_ = cmp_[cmp_["추가지연_min"].abs() > 0.01].sort_values("추가지연_min", ascending=False)
        cmp_.to_csv(out / "compare_vs_baseline.csv", index=False, encoding="utf-8-sig")
        kb = json.loads((base_dir / "kpi.json").read_text(encoding="utf-8"))["kpi"]
        print(f"  Baseline 대비: 영향 열차 {len(cmp_)}편, 최종지연 합 {k['sum_final_delay_min'] - kb['sum_final_delay_min']:+.1f}분, "
              f"정시율 {k['on_time_rate_final_pct'] - kb['on_time_rate_final_pct']:+.2f}%p")
        print(cmp_.head(15).to_string(index=False))
    print(f"  → {out}")


if __name__ == "__main__":
    main()
