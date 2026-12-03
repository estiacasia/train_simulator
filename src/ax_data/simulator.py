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
RULES_CSV = PROJECT_ROOT / "config" / "track_assignment_rules.csv"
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
SPLIT_STATIONS = ["서울", "용산", "구로", "금천구청", "광명"]   # 선로 전환 경계 후보 역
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


class SpeedProfile:
    """선로코드 × 인접역 구간별 유효 최고속도 (OSM maxspeed 평균, 종별 상한 적용) — 중간역 보간 가중치 (T-08, T-04)."""

    def __init__(self, km: dict, params: dict):
        sp = params.get("speed", {})
        self.default = {k: float(v) for k, v in sp.get("track_default_kmh", {}).items()}
        self.cap = {k: float(v) for k, v in sp.get("class_cap_kmh", {}).items()}
        self.penalty = float(sp.get("accel_decel_penalty_s", 45))
        self.km = km
        self.seg_speed = self._from_osm()

    def _from_osm(self) -> dict:
        gj_path = PROCESSED_DATA_DIR / "track_network" / "railway_tracks.geojson"
        if not gj_path.exists():
            return {}
        st = pd.read_csv(STATIONS_CSV).set_index("역")
        gj = json.loads(gj_path.read_text(encoding="utf-8"))
        acc: dict = {}
        segs = {t: list(zip(c, c[1:])) for t, c in CHAINS.items()}
        def ll(n):
            n2 = "서울" if n == "서울(지하)" else n
            return (st.loc[n2, "lat"], st.loc[n2, "lon"]) if n2 in st.index else None
        for f in gj["features"]:
            pr = f["properties"]
            t, ms = pr.get("track_code"), pr.get("maxspeed")
            if t not in segs or not ms or not str(ms).isdigit() or pr.get("service"):
                continue
            cs = f["geometry"]["coordinates"]
            lo, la = cs[len(cs) // 2]
            best = (1e9, None)
            for a, b in segs[t]:
                pa, pb = ll(a), ll(b)
                if pa is None or pb is None:
                    continue
                # 구간 직선까지 근사 거리 (도 단위, 위경도 스케일 보정)
                ax, ay, bx, by = pa[1] * 0.8, pa[0], pb[1] * 0.8, pb[0]
                px, py = lo * 0.8, la
                dx, dy = bx - ax, by - ay
                L = dx * dx + dy * dy
                u = 0 if L == 0 else max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / L))
                d = math.hypot(px - ax - u * dx, py - ay - u * dy)
                if d < best[0]:
                    best = (d, (t, a, b))
            if best[1] and best[0] < 0.01:
                acc.setdefault(best[1], []).append(float(ms))
        return {k: float(np.median(v)) for k, v in acc.items()}

    def speed(self, track, cls, a, b) -> float:
        v = self.seg_speed.get((track, a, b)) or self.seg_speed.get((track, b, a)) or self.default.get(track, 100.0)
        return min(v, self.cap.get(cls, v))

    def pure_runtime(self, track, cls, names, stop_start, stop_end) -> float:
        tot = 0.0
        for a, b in zip(names, names[1:]):
            tot += max(abs(self.km[b] - self.km[a]), 0.05) / self.speed(track, cls, a, b) * 3600
        return tot + (self.penalty if stop_start else 0) + (self.penalty if stop_end else 0)

    def time_shares(self, track, cls, names, stop_start, stop_end) -> list[float]:
        """체인 역 목록 names 에 대한 누적 시간 비율 [0, ..., 1]."""
        w = []
        for i, (a, b) in enumerate(zip(names, names[1:])):
            L = max(abs(self.km[b] - self.km[a]), 0.05)
            x = L / self.speed(track, cls, a, b) * 3600
            if i == 0 and stop_start:
                x += self.penalty
            if i == len(names) - 2 and stop_end:
                x += self.penalty
            w.append(x)
        tot = sum(w) or 1.0
        out, c = [0.0], 0.0
        for x in w:
            c += x
            out.append(c / tot)
        return out


class Router:
    """계통 × 구간 → 선로코드. 규칙 원천 = config/track_assignment_rules.csv (+ 시나리오 [[route_rules]]).
    구간(a→b)을 포함하는 규칙 중 시나리오 규칙 > 열차번호 지정 규칙 > 가장 좁은 구간 순으로 선택 (T-03, T-13)."""

    def __init__(self, km: dict[str, float], params: dict, rules_csv: Path = RULES_CSV):
        self.km = km
        self.v_min = float(params["routing"].get("min_section_speed_kmh", 30))
        self.speed = SpeedProfile(km, params)
        self._cap = params.get("station_capacity", {})
        self.rules: list[dict] = []
        df = pd.read_csv(rules_csv, dtype=str).fillna("")
        for r in df.itertuples(index=False):
            self._add(r.계통코드, r.구간_시작, r.구간_끝, r.선로코드, r.열차번호, source="csv")
        self.unmatched: dict = {}

    def _add(self, cls, a, b, track, trains="", source="csv"):
        for s in (a, b):
            if s not in self.km:
                raise ValueError(f"선로 배정 규칙의 역 '{s}'가 거리표(stations.csv)에 없습니다 ({cls} {a}~{b})")
        if track not in CHAINS:
            raise ValueError(f"선로 배정 규칙의 선로코드 '{track}'가 올바르지 않습니다 ({cls} {a}~{b})")
        lo, hi = sorted((self.km[a], self.km[b]))
        nos = {x.strip() for x in str(trains).replace(";", ",").split(",") if x.strip()}
        self.rules.append({"cls": cls, "lo": lo, "hi": hi, "track": track, "trains": nos, "source": source,
                           "label": f"{cls} {a}~{b} {track}"})

    def add_rules(self, rules: list[dict]) -> None:
        """시나리오 [[route_rules]]: {계통코드|cls, from, to, track, trains?} — CSV 규칙보다 우선."""
        for r in rules:
            self._add(r.get("계통코드", r.get("cls")), r["from"], r["to"], r["track"],
                      ",".join(map(str, r.get("trains", []))), source="scenario")

    def capacity(self, name: str, track: str) -> int:
        ov = self._cap.get("overrides", {})
        return int(ov.get(f"{name}:{track}", ov.get(name, self._cap.get("default", 1))))

    def _match(self, cls, a, b, train_nos) -> str | None:
        lo, hi = sorted((self.km[a], self.km[b]))
        cands = [r for r in self.rules
                 if r["cls"] == cls and r["lo"] - 1e-6 <= lo and hi <= r["hi"] + 1e-6
                 and (not r["trains"] or r["trains"] & train_nos)]
        if not cands:
            return None
        return min(cands, key=lambda r: (r["source"] != "scenario", not r["trains"], r["hi"] - r["lo"]))["track"]

    def track_for(self, cls: str, a: str, b: str, train_nos: set[str] | None = None) -> str | None:
        tr = self._match(cls, a, b, train_nos or set())
        if tr is None:
            self.unmatched[(cls, a, b)] = self.unmatched.get((cls, a, b), 0) + 1
        return tr

    def split_point(self, cls: str, a: str, b: str, train_nos: set[str]) -> str | None:
        """a→b 를 한 규칙으로 덮을 수 없을 때 두 규칙으로 나눌 경계역 (예: 행신→용산 = 행신→서울(GU) + 서울→용산(GB1))."""
        if self._match(cls, a, b, train_nos):
            return None
        lo, hi = sorted((self.km[a], self.km[b]))
        for x in SPLIT_STATIONS:
            if lo < self.km[x] < hi and self._match(cls, a, x, train_nos) and self._match(cls, x, b, train_nos):
                return x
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


def train_priority(cls: str, group: str, prio: dict, prio_grp: dict) -> int:
    """선로 경합 등급 (작을수록 우선): 노선군(종별) 등급 → 계통 등급 → 기본 9."""
    if group in prio_grp:
        return int(prio_grp[group])
    return int(prio.get(cls, 9))


def build_trains(master_day: pd.DataFrame, km: dict, router: Router, params: dict) -> tuple[list[Train], pd.DataFrame]:
    cutoff = params["general"]["service_day_cutoff_hour"] * 3600
    prio = params["dispatch"]["priority"]
    prio_grp = params["dispatch"].get("priority_by_group", {})      # 노선군(종별) 등급이 계통 등급보다 우선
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
        # 한 규칙으로 덮이지 않는 인접 지점 사이에 경계역(통과, 거리 비례 시각)을 삽입 (예: 서울 무정차 행신발 KTX)
        tnos = {str(g["열차번호"].iloc[0])}
        i = 0
        while i < len(on_chain) - 1:
            p0, q0 = on_chain[i], on_chain[i + 1]
            x = router.split_point(cls, p0.name, q0.name, tnos)
            if x:
                fr = abs(km[x] - km[p0.name]) / (abs(km[q0.name] - km[p0.name]) or 1.0)
                tx = p0.plan_dep + (q0.plan_arr - p0.plan_dep) * fr
                on_chain.insert(i + 1, Node(x, tx, tx, False, True))
            i += 1
        nodes, sections, ok = [on_chain[0]], [], True
        for q in on_chain[1:]:
            p = nodes[-1]                          # 직전에 경로에 들어간 지점 기준
            track = router.track_for(cls, p.name, q.name, tnos)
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
            # [가정] 중간역 통과시각 = 구간별 (거리 ÷ 유효속도) + 정차역 가감속 가중치를 계획 운행시간에 맞춰 배분 (T-08)
            cum = router.speed.time_shares(track, cls, names, p.stop, q.stop)
            for nm, frac in zip(names[1:-1], cum[1:-1]):
                t = t0 + (t1 - t0) * frac
                n = Node(nm, t, t, False, True)
                sections.append(Section(track, prev.name, nm, max(t - prev.plan_dep, 5.0)))
                nodes.append(n); prev = n
            sections.append(Section(track, prev.name, q.name, max(q.plan_arr - prev.plan_dep, 5.0)))
            nodes.append(q)
        if not ok or not sections:
            skipped.append((tid, "본선 밖 경로(수서고속선 등)")); continue
        tno = str(g["열차번호"].iloc[0])
        grp = g["노선군"].iloc[0]
        trains.append(Train(tid, tno, grp, cls, direction,
                            0 if fifo else train_priority(cls, grp, prio, prio_grp), nodes, sections, {tno}))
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


def station_capacity(params: dict, name: str, track: str) -> int:
    """(역, 선로코드) 정차선 수: "역:선로" 지정 > "역" 지정(name_overrides_apply_to 선로에만) > default (T-15)."""
    cap = params.get("station_capacity", {})
    ov = cap.get("overrides", {})
    if f"{name}:{track}" in ov:
        return int(ov[f"{name}:{track}"])
    if name in ov and track in cap.get("name_overrides_apply_to", list(CHAINS)):
        return int(ov[name])
    return int(cap.get("default", 1))


class Infra:
    def __init__(self, env, km: dict, params: dict):
        self.env, self.km, self.p = env, km, params
        self.blocks: dict[tuple, list[Block]] = {}
        self.stations: dict[tuple, simpy.PriorityResource] = {}
        # 순서 유지: (역, 선로, 방향) → {train: (계획출발, 우선순위, 출발 이벤트)}
        self.waiting: dict[tuple, dict] = {}
        # 분기점: (역, 방향) → (관련 선로 집합, PriorityResource) — set_junctions 로 설정 (T-19)
        self.junctions: dict[tuple, tuple[set, simpy.PriorityResource]] = {}
        self.dep_events: dict[tuple, simpy.Event] = {}

    def dep_event(self, train_no: str, station: str):
        """열차(원본 번호)가 역을 출발할 때 발생하는 이벤트 — 시나리오 대피 지정용."""
        key = (train_no, station)
        if key not in self.dep_events:
            self.dep_events[key] = self.env.event()
        return self.dep_events[key]

    def set_junctions(self, trains) -> None:
        tracks: dict[tuple, set] = {}
        for tr in trains:
            for i in range(1, len(tr.sections)):
                a, b = tr.sections[i - 1].track, tr.sections[i].track
                if a != b:
                    tracks.setdefault((tr.nodes[i].name, tr.direction), set()).update({a, b})
        self.junctions = {k: (v, simpy.PriorityResource(self.env, capacity=1)) for k, v in tracks.items()}

    def junction_hold(self, node, direction, track_in, track_out) -> tuple | None:
        """출발 시 분기점 점유: 선로 전환이면 switch_clear_s, 관련 선로 통과면 pass_clear_s. 해당 없으면 None."""
        j = self.junctions.get((node, direction))
        jp = self.p.get("junction", {})
        if j is None or not jp.get("enabled", True):
            return None
        tracks, res = j
        if track_in is not None and track_in != track_out:
            return res, float(jp.get("switch_clear_s", 40))
        if track_out in tracks:
            return res, float(jp.get("pass_clear_s", 15))
        return None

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
            n = station_capacity(self.p, name, track)
            self.stations[key] = simpy.PriorityResource(self.env, capacity=n)
        return self.stations[key]


# ------------------------------------------------------------------------------
# 열차 프로세스
# ------------------------------------------------------------------------------
def _release_later(env, res, req, delay):
    yield env.timeout(delay)
    res.release(req)


def train_process(env, tr: Train, infra: Infra, params: dict, extra: dict, rec: list, ovt: dict | None = None):
    ovt = ovt or {}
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
        o = ovt.get(node.name, {})
        if node.stop and o.get("depart_early"):
            # 시나리오 선발 지정: 계획 대피 정차를 생략하고 최소 정차 후 출발 (계획 출발시각 제약 해제)
            ready = arr_t + min(rcv["min_dwell_s"], node.plan_dep - node.plan_arr) + hold
        elif node.stop:
            dwell = node.plan_dep - node.plan_arr
            if late > 0 and rcv["dwell_pct"] > 0:
                dwell = max(rcv["min_dwell_s"], dwell * (1 - rcv["dwell_pct"]))
            ready = max(node.plan_dep, arr_t + dwell) + hold
        else:
            ready = arr_t + hold
        if ready > env.now:
            yield env.timeout(ready - env.now)
        if o.get("wait_for"):
            # 시나리오 대피 지정: 지정 열차들이 이 역을 먼저 출발할 때까지 대기 (최대 max_wait_min)
            deadline = env.now + float(o.get("max_wait_min", 15)) * 60
            for no in o["wait_for"]:
                ev_dep = infra.dep_event(str(no), node.name)
                if not ev_dep.triggered and env.now < deadline:
                    yield simpy.AnyOf(env, [ev_dep, env.timeout(deadline - env.now)])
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
                jh = infra.junction_hold(node.name, tr.direction, tr.sections[i - 1].track if i > 0 else None, sec.track)
                if jh is not None:
                    jres, jclear = jh
                    jreq = jres.request(priority=tr.priority)
                    yield jreq
                    env.process(_release_later(env, jres, jreq, jclear))
                events[-1]["sim_dep"] = env.now
                events[-1]["track_out"] = sec.track
                infra.depart(cur_key, tr.tid)
                for no in tr.members | {tr.train_no}:
                    ev_dep = infra.dep_event(no, node.name)
                    if not ev_dep.triggered:
                        ev_dep.succeed()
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
    """시나리오 TOML 스키마 (모두 선택)
      name, description
      [[delays]]          train, ["노선군"], station, minutes              — 출발 지연 주입
      [[schedule_shifts]] train | 계통 | "노선군", minutes(±), [from_hour, to_hour]  — 계획 시각 이동 (다이아 미세 조정)
      [[overtakes]]       station, train, wait_for=[...], [max_wait_min]  — 지정 열차 먼저 보내기(대피)
                          station, train, depart_early=true             — 계획 대피 생략(선발)
      [[route_rules]]     계통코드, from, to, track, [trains]              — 선로 배정 우선 규칙
      [params_override]   sim_params.toml 과 같은 구조의 부분 덮어쓰기
    """
    if path is None:
        return {"name": "baseline", "delays": []}
    with open(path, "rb") as f:
        sc = tomllib.load(f)
    sc.setdefault("name", Path(path).stem)
    for k in ("delays", "schedule_shifts", "overtakes", "route_rules"):
        sc.setdefault(k, [])
    return sc


def deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _match_trains(trains: list[Train], spec: dict) -> list[Train]:
    want = str(spec["train"]) if "train" in spec else None
    hit = []
    for tr in trains:
        if want is not None and not (want == tr.train_no or want in tr.members):
            continue
        if "계통" in spec and tr.cls != spec["계통"]:
            continue
        if "노선군" in spec and tr.group != spec["노선군"]:
            continue
        h = tr.nodes[0].plan_arr / 3600
        if "from_hour" in spec and h < float(spec["from_hour"]):
            continue
        if "to_hour" in spec and h >= float(spec["to_hour"]):
            continue
        hit.append(tr)
    return hit


def apply_schedule_shifts(trains: list[Train], shifts: list[dict]) -> None:
    for s in shifts:
        hit = _match_trains(trains, s)
        dt = float(s["minutes"]) * 60
        for tr in hit:
            for n in tr.nodes:
                n.plan_arr += dt
                n.plan_dep += dt
        print(f"  [시나리오] 시간표 이동 {s.get('train', s.get('계통', s.get('노선군')))} {s['minutes']:+}분 → {len(hit)}편")


def run(date: str, scenario: dict, params: dict) -> tuple[pd.DataFrame, pd.DataFrame, list[Train]]:
    km = load_station_km()
    router = Router(km, params)
    if scenario.get("route_rules"):
        router.add_rules(scenario["route_rules"])
        print(f"  [시나리오] 선로 배정 규칙 {len(scenario['route_rules'])}개 우선 적용")
    trains, skipped = build_trains(load_master_day(date), km, router, params)
    if router.unmatched:
        print(f"  [경고] 배정 규칙 없는 구간 {sum(router.unmatched.values())}건: "
              + ", ".join(f"{c} {x}→{y}" for (c, x, y) in list(router.unmatched)[:6]))
    apply_schedule_shifts(trains, scenario.get("schedule_shifts", []))

    # 지연 주입: (열차번호[, 노선군], 역) → 추가 정차(초)
    extra = {tr.tid: {} for tr in trains}
    for d in scenario.get("delays", []):
        hit = _match_trains(trains, d)
        if not hit:
            print(f"  [시나리오] 열차 {d.get('train')} 없음 — 무시")
        for tr in hit:
            extra[tr.tid][d["station"]] = extra[tr.tid].get(d["station"], 0.0) + float(d["minutes"]) * 60
    # 대피·선발 지정
    ovt = {tr.tid: {} for tr in trains}
    for o in scenario.get("overtakes", []):
        hit = _match_trains(trains, o)
        if not hit:
            print(f"  [시나리오] 대피·선발 지정 열차 {o.get('train')} 없음 — 무시")
        for tr in hit:
            ovt[tr.tid][o["station"]] = {k: o[k] for k in ("wait_for", "max_wait_min", "depart_early") if k in o}

    env = simpy.Environment()
    infra = Infra(env, km, params)
    infra.set_junctions(trains)
    print(f"  분기점 {len(infra.junctions)}곳: " + ", ".join(f"{n}({d[0]}:{'/'.join(sorted(v[0]))})" for (n, d), v in list(infra.junctions.items())[:10]))
    rec: list = []
    for tr in sorted(trains, key=lambda t: t.nodes[0].plan_arr):
        env.process(train_process(env, tr, infra, params, extra[tr.tid], rec, ovt[tr.tid]))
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


# ------------------------------------------------------------------------------
# KPI
# ------------------------------------------------------------------------------
def headway_table(ev: pd.DataFrame, params: dict) -> pd.DataFrame:
    """역 × 진출 선로 × 방향별 실제 출발(블록 진입) 간격과 최소 시격 대비 여유 (시격 여유도 KPI)."""
    d = ev.dropna(subset=["track_out"])
    rows = []
    for (st, trk, dr), x in d.groupby(["역", "track_out", "방향"]):
        gaps = np.diff(np.sort(x["sim_dep_s"].to_numpy()))
        if len(gaps) == 0:
            continue
        hw = params["track"][trk]["min_headway_s"]
        p10 = float(np.percentile(gaps, 10))
        rows.append({"역": st, "선로": trk, "방향": dr, "열차": len(x), "최소간격_s": round(float(gaps.min()), 1),
                     "하위10%_s": round(p10, 1), "중앙값_s": round(float(np.median(gaps)), 1),
                     "최소시격_s": hw, "하위10%_여유_s": round(p10 - hw, 1),
                     "여유1분미만_비율": round(float((gaps < hw + 60).mean()), 3)})
    return pd.DataFrame(rows)


def delay_by_station_hour(ev: pd.DataFrame) -> pd.DataFrame:
    """열차가 각 역에 도착할 때 새로 늘어난 지연(분)을 역 × 계획 시각(시) 단위로 합산."""
    e = ev.sort_values(["train", "plan_arr_s"]).copy()
    e["증가_min"] = e.groupby("train")["arr_delay_min"].diff().clip(lower=0).fillna(0)
    e["시"] = (e["plan_arr_s"] // 3600 % 24).astype(int)
    return e.groupby(["역", "시"])["증가_min"].sum().round(2).reset_index().query("증가_min > 0")


def kpi(ev: pd.DataFrame, params: dict) -> dict:
    last = ev.sort_values("sim_arr_s").groupby("train").tail(1)
    stop = ev[ev["정차"]]
    thr = params.get("kpi", {}).get("on_time_min", {})
    default_thr = float(thr.get("default", 5))
    lim = last["계통"].map(lambda c: float(thr.get(c, default_thr)))
    on_time = last["arr_delay_min"] < lim
    hw = headway_table(ev, params)
    return {
        "trains": int(ev["train"].nunique()),
        "sum_final_delay_min": round(float(last["arr_delay_min"].clip(lower=0).sum()), 1),
        "sum_stop_arrival_delay_min": round(float(stop["arr_delay_min"].clip(lower=0).sum()), 1),
        "delayed_trains_final_ge_1min": int((last["arr_delay_min"] >= 1).sum()),
        "on_time_rate_final_pct": round(float(on_time.mean() * 100), 2),
        "on_time_rate_by_class_pct": {c: round(float(v.mean() * 100), 1) for c, v in on_time.groupby(last["계통"])},
        "max_delay_min": round(float(ev["arr_delay_min"].max()), 2),
        "headway_p10_margin_s_by_track": {trk: round(float(x["하위10%_여유_s"].median()), 1) for trk, x in hw.groupby("선로")},
        "headway_tight_share_by_track": {trk: round(float((x["여유1분미만_비율"] * x["열차"]).sum() / x["열차"].sum()), 3)
                                         for trk, x in hw.groupby("선로")},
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
    headway_table(ev, params).to_csv(out / "kpi_headway.csv", index=False, encoding="utf-8-sig")
    delay_by_station_hour(ev).to_csv(out / "kpi_delay_by_station_hour.csv", index=False, encoding="utf-8-sig")
    (out / "kpi.json").write_text(json.dumps({"kpi": k, "scenario": scenario, "params": params}, ensure_ascii=False,
                                             indent=1, default=str), encoding="utf-8")


def compare(ev: pd.DataFrame, k: dict, base_dir: Path, out: Path) -> None:
    b = pd.read_parquet(base_dir / "train_events.parquet")
    kb = json.loads((base_dir / "kpi.json").read_text(encoding="utf-8"))["kpi"]
    cmp_ = summarize(ev).merge(summarize(b)[["train", "최종지연_min"]], on="train", suffixes=("", "_baseline"))
    cmp_["추가지연_min"] = (cmp_["최종지연_min"] - cmp_["최종지연_min_baseline"]).round(2)
    cmp_ = cmp_[cmp_["추가지연_min"].abs() > 0.01].sort_values("추가지연_min", ascending=False)
    cmp_.to_csv(out / "compare_vs_baseline.csv", index=False, encoding="utf-8-sig")
    sb = delay_by_station_hour(b).groupby("역")["증가_min"].sum()
    ss = delay_by_station_hour(ev).groupby("역")["증가_min"].sum()
    st = pd.concat({"baseline": sb, "scenario": ss}, axis=1).fillna(0)
    st["차이"] = (st["scenario"] - st["baseline"]).round(2)
    st.sort_values("차이").to_csv(out / "compare_by_station.csv", encoding="utf-8-sig")
    print(f"  Baseline 대비: 영향 열차 {len(cmp_)}편 (악화 {int((cmp_['추가지연_min'] > 0).sum())} / 개선 {int((cmp_['추가지연_min'] < 0).sum())}), "
          f"최종지연 합 {k['sum_final_delay_min'] - kb['sum_final_delay_min']:+.1f}분, "
          f"정시율 {k['on_time_rate_final_pct'] - kb['on_time_rate_final_pct']:+.2f}%p")
    print(cmp_.head(12).to_string(index=False))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="운행일 YYYY-MM-DD")
    ap.add_argument("--scenario", type=Path, default=None, help="시나리오 TOML (없으면 baseline)")
    ap.add_argument("--params", type=Path, default=PARAMS_TOML)
    a = ap.parse_args()
    params = load_params(a.params)
    sc = load_scenario(a.scenario)
    if sc.get("params_override"):
        params = deep_merge(params, sc["params_override"])
        print(f"  [시나리오] 파라미터 덮어쓰기: {list(sc['params_override'])}")
    print(f"[시뮬레이션] {a.date} / 시나리오 {sc['name']}")
    ev, skipped, _ = run(a.date, sc, params)
    k = kpi(ev, params)
    out = OUT_ROOT / f"{a.date.replace('-', '')}_{sc['name']}"
    save(ev, skipped, out, k, params, sc)
    print("  KPI:", json.dumps(k, ensure_ascii=False))
    base_dir = OUT_ROOT / f"{a.date.replace('-', '')}_baseline"
    if sc["name"] != "baseline" and (base_dir / "train_events.parquet").exists():
        compare(ev, k, base_dir, out)
    print(f"  → {out}")


if __name__ == "__main__":
    main()
