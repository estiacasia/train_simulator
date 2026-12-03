# -*- coding: utf-8 -*-
"""
지도 기반 1일 비교 뷰어 생성 (CLAUDE.md §6.1, 로드맵 5)

  uv run ax-data viewer --date 2026-12-01 [--scenario example_peak_delay]

입력
  data/processed/simulation/<YYYYMMDD>_baseline/            Baseline 시뮬레이션 (train_events, kpi.json)
  data/processed/simulation/<YYYYMMDD>_<시나리오>/           비교 시나리오 (생략 시 Baseline 단독 재생)
  data/processed/track_network/track_edges.csv, osm_corridor_extract.json, stations_coords.json

출력  data/processed/viewer/<YYYYMMDD>_<시나리오>/
  index.html        MapLibre GL 뷰어 (브라우저로 바로 열기, 배경지도만 인터넷 필요)
  viewer_data.js    역·구간 선로 Polyline·열차별 역 통과 시각 (window.VIEWER_DATA)
  segment_delay_compare.csv  역 간 구간별 1일 지연 합계 Baseline vs 시나리오

열차 위치는 역 간 구간 Polyline 위를 출발~도착 시각 사이 등속으로 보간한다 (T-23).
타임스텝 위치를 미리 펼치지 않고 구간 Polyline + 역 시각만 내보내 브라우저에서 계산하므로 파일이 작다.
"""

from __future__ import annotations

import argparse
import collections
import heapq
import json
import math
from pathlib import Path

import pandas as pd

from ax_data.build_track_network import OUT_DIR as NET_DIR
from ax_data.build_track_network import xy
from ax_data.merge_master_schedule import PROCESSED_DATA_DIR
from ax_data.simulator import OUT_ROOT as SIM_ROOT
from ax_data.simulator import load_params

VIEWER_ROOT = PROCESSED_DATA_DIR / "viewer"
TEMPLATE = Path(__file__).with_name("viewer_template.html")

ANCHOR_MAX_M = 800.0        # 역 좌표 ~ 선로 노드 스냅 허용 거리
ANCHOR_SLACK_M = 120.0      # 최근접 노드보다 이만큼 먼 노드까지 출발·도착 후보로 사용
OTHER_DIR_PENALTY = 5.0     # 같은 선로코드 반대 방향 선로 (건넘선 경유 등)
UNLABELED_PENALTY = 3.0     # 본선 표기 없는 역 구내·연결 선로
OTHER_CODE_PENALTY = 8.0    # 다른 본선 (경로가 끊길 때만 우회)
SIMPLIFY_M = 4.0            # Polyline 단순화 허용 오차


# ==============================================================================
# 1. 선로 그래프 · 역 간 경로
# ==============================================================================
def load_node_coords() -> dict[int, tuple[float, float]]:
    """osm_corridor_extract.json 의 way 노드 → (lat, lon)."""
    d = json.loads((NET_DIR / "osm_corridor_extract.json").read_text(encoding="utf-8"))
    out = {}
    for el in d["elements"]:
        if el.get("type") == "way":
            for n, g in zip(el["nodes"], el["geometry"]):
                out[n] = (g["lat"], g["lon"])
    return out


class TrackGraph:
    def __init__(self, edges: pd.DataFrame, coords: dict[int, tuple[float, float]]):
        e = edges[edges["railway"].isin(["rail", "subway"])].copy()   # subway = 서울 지하 1호선(L1U)
        e = e[e["from_node"].isin(coords) & e["to_node"].isin(coords)]
        self.edges = e
        self.coords = coords
        self.xy = {n: xy(*coords[n]) for n in set(e["from_node"]) | set(e["to_node"])}
        self._adj_cache: dict = {}
        self._node_cache: dict = {}

    def _adj(self, code: str | None, direction: str | None):
        key = (code, direction)
        if key not in self._adj_cache:
            adj = collections.defaultdict(list)
            for r in self.edges.itertuples(index=False):
                if code is None:
                    w = 1.0
                elif r.track_code == code:
                    w = 1.0 if (direction is None or r.direction in (direction, None) or pd.isna(r.direction)) \
                        else OTHER_DIR_PENALTY
                elif pd.isna(r.track_code):
                    w = UNLABELED_PENALTY
                else:
                    w = OTHER_CODE_PENALTY
                adj[r.from_node].append((r.to_node, r.length_m * w))
                adj[r.to_node].append((r.from_node, r.length_m * w))
            self._adj_cache[key] = adj
        return self._adj_cache[key]

    def _nodes_of(self, code: str | None, direction: str | None) -> list[int]:
        key = (code, direction)
        if key not in self._node_cache:
            e = self.edges
            if code is not None:
                e = e[e["track_code"] == code]
                if direction is not None:
                    d = e[e["direction"] == direction]
                    e = d if len(d) else e
            self._node_cache[key] = sorted(set(e["from_node"]) | set(e["to_node"]))
        return self._node_cache[key]

    def anchors(self, latlon: tuple[float, float], code: str | None, direction: str | None) -> dict[int, float]:
        """역 좌표 주변 후보 노드 {노드: 스냅 거리 m} — 최근접 + ANCHOR_SLACK_M 이내 (평행 선로 오스냅 방지)."""
        p = xy(*latlon)
        d = [(math.dist(p, self.xy[n]), n) for n in self._nodes_of(code, direction)]
        d = [x for x in d if x[0] <= ANCHOR_MAX_M]
        if not d:
            return {}
        lim = min(d)[0] + ANCHOR_SLACK_M
        return {n: dd for dd, n in d if dd <= lim}

    def path(self, A: dict[int, float], B: dict[int, float], code: str | None, direction: str | None) -> list[int]:
        """다중 출발·도착 최단 경로 (스냅 거리 ×2 를 비용에 더함)."""
        adj = self._adj(code, direction)
        dist = {n: 2 * d for n, d in A.items()}
        prev: dict[int, int] = {}
        pq = [(c, n) for n, c in dist.items()]
        heapq.heapify(pq)
        best, best_n = 1e18, None
        while pq:
            d, u = heapq.heappop(pq)
            if d >= best:
                break
            if d > dist.get(u, 1e18):
                continue
            if u in B and d + 2 * B[u] < best:
                best, best_n = d + 2 * B[u], u
            for v, w in adj[u]:
                nd = d + w
                if nd < dist.get(v, 1e18):
                    dist[v], prev[v] = nd, u
                    heapq.heappush(pq, (nd, v))
        if best_n is None:
            return []
        out = [best_n]
        while out[-1] in prev:
            out.append(prev[out[-1]])
        return out[::-1]


def simplify(pts: list[tuple[float, float]], tol_m: float = SIMPLIFY_M) -> list[tuple[float, float]]:
    """Douglas–Peucker (lat, lon 목록, 허용 오차 m)."""
    if len(pts) < 3:
        return list(pts)
    P = [xy(*p) for p in pts]
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        (ax, ay), (bx, by) = P[i], P[j]
        dx, dy = bx - ax, by - ay
        L = math.hypot(dx, dy)
        best, idx = -1.0, None
        for k in range(i + 1, j):
            px, py = P[k]
            d = math.hypot(px - ax, py - ay) if L == 0 else abs(dy * (px - ax) - dx * (py - ay)) / L
            if d > best:
                best, idx = d, k
        if idx is not None and best > tol_m:
            keep[idx] = True
            stack += [(i, idx), (idx, j)]
    return [p for p, k in zip(pts, keep) if k]


def segment_track(ev_from: pd.Series, ev_to: pd.Series) -> str | None:
    for v in (ev_from["track_out"], ev_to["track_in"]):
        if isinstance(v, str) and v:
            return v
    return None


def _length(line) -> float:
    return sum(math.dist(xy(*u), xy(*v)) for u, v in zip(line, line[1:]))


DETOUR_OK = 1.35            # 경로 길이 / 직선거리 허용 배율 (+300m) — 넘으면 다음 후보와 비교


def route(graph: "TrackGraph", pa, pb, code, direction) -> tuple[list, str]:
    """역 좌표 pa→pb 의 선로 경로. 지정 선로·방향 → 방향 무시 → 전체 선로 순으로 찾되,
    우회(직선거리 대비 과도하게 긴 경로)면 다음 후보를 보고 가장 짧은 것을 쓴다. 모두 실패하면 직선."""
    straight = math.dist(xy(*pa), xy(*pb))
    stages = [(code, direction, "선로"), (code, None, "선로(방향무시)"), (None, None, "전체선로")]
    cands = []
    for c, d, label in stages:
        if c is None and label != "전체선로":
            continue
        A, B = graph.anchors(pa, c, d), graph.anchors(pb, c, d)
        if not A or not B or set(A) & set(B):
            continue
        p = graph.path(A, B, c, d)
        if len(p) < 2:
            continue
        line = [pa] + [graph.coords[n] for n in p] + [pb]
        L = _length(line)
        cands.append((L, line, label))
        if L <= DETOUR_OK * straight + 300:
            return line, label
    if cands:
        L, line, label = min(cands, key=lambda x: x[0])
        if L <= 2.5 * straight + 500:
            return line, label + "(우회의심)"
    return [pa, pb], "직선"


def virtual_stations(graph: "TrackGraph", st_coords: dict) -> dict:
    """좌표가 없는 가상 역: 시흥연결선(분기점) = 금천구청에 가장 가까운 SHL·GB1 공유 노드 (T-23)."""
    out = dict(st_coords)
    if "시흥연결선(분기점)" not in out and "금천구청" in out:
        e = graph.edges
        shl = set(e.loc[e["track_code"] == "SHL", "from_node"]) | set(e.loc[e["track_code"] == "SHL", "to_node"])
        gb = set(e.loc[e["track_code"] == "GB1", "from_node"]) | set(e.loc[e["track_code"] == "GB1", "to_node"])
        cand = sorted(shl & gb) or sorted(shl)
        if cand:
            g = out["금천구청"]
            p = xy(g["lat"], g["lon"])
            n = min(cand, key=lambda k: math.dist(p, graph.xy[k]))
            lat, lon = graph.coords[n]
            out["시흥연결선(분기점)"] = {"lat": lat, "lon": lon, "km": None, "virtual": True}
    return out


def build_segments(events: list[pd.DataFrame], graph: TrackGraph, st_coords: dict) -> tuple[dict, pd.DataFrame]:
    """열차 이벤트의 연속 역 쌍 → 구간 Polyline. 반환: {키: {coords, method}}, 구간 키가 붙은 (train, i) 표."""
    rows = []
    for ev in events:
        for train, g in ev.groupby("train", sort=False):
            g = g.reset_index(drop=True)
            for i in range(len(g) - 1):
                a, b = g.loc[i], g.loc[i + 1]
                rows.append({"train": train, "i": i, "from": a["역"], "to": b["역"],
                             "track": segment_track(a, b), "방향": a["방향"]})
    pairs = pd.DataFrame(rows)
    keys = pairs[["from", "to", "track", "방향"]].drop_duplicates()
    segs, stats = {}, collections.Counter()
    for r in keys.itertuples(index=False):
        key = f"{r[0]}>{r[1]}|{r[2] or '-'}|{r[3]}"
        pa, pb = st_coords.get(r[0]), st_coords.get(r[1])
        if pa is None or pb is None:
            stats["좌표없음"] += 1
            continue
        coords, method = route(graph, (pa["lat"], pa["lon"]), (pb["lat"], pb["lon"]), r[2], r[3])
        stats[method] += 1
        segs[key] = {"coords": [[round(lon, 6), round(lat, 6)] for lat, lon in simplify(coords)], "method": method}
    pairs["seg"] = [f"{f}>{t}|{k or '-'}|{d}" for f, t, k, d in
                    zip(pairs["from"], pairs["to"], pairs["track"], pairs["방향"])]
    print(f"[구간] {len(segs)}개 경로: " + ", ".join(f"{k} {v}" for k, v in stats.most_common()), flush=True)
    return segs, pairs


# ==============================================================================
# 2. 노선도(스키매틱) 배치
# ==============================================================================
# 지하철 노선도식 배치: x = 역 순번(본선 등간격), y = 행(0 = 본선, 양수 = 아래 지선).
# 경의선(행신~신촌) → 서울 → 경부선(서울~천안) 을 한 줄, 서울(지하)·경부고속선(시흥연결선~광명~천안아산)은 아래 행.
SCHEMATIC_GU = ["행신", "강매", "한국항공대", "수색", "디지털미디어시티", "가좌", "신촌"]
SCHEMATIC_TRUNK = ["서울", "남영", "용산", "노량진", "대방", "신길", "영등포", "신도림", "구로", "가산디지털단지", "독산",
                   "금천구청", "석수", "관악", "안양", "명학", "금정", "군포", "당정", "의왕", "성균관대", "화서", "수원",
                   "세류", "병점", "세마", "오산대", "오산", "진위", "송탄", "서정리", "평택지제", "평택", "성환", "직산",
                   "두정", "천안"]
SCHEMATIC_BRANCH_Y = 1.15
# 노선도에서 두 역을 바로 잇지 않고 경유점을 거쳐 그릴 구간 (분기점을 건너뛰는 구간)
SCHEMATIC_VIA = {("금천구청", "광명"): ["시흥연결선(분기점)"]}


def schematic_layout(stations: list[str], st_coords: dict) -> dict:
    """역 → [x, y, 라벨위치(1=위, -1=아래)], 순번. 정의되지 않은 역은 서울기점 km로 본선 사이에 끼워 아래 행에 둔다."""
    pos: dict[str, list] = {}
    line = SCHEMATIC_GU + SCHEMATIC_TRUNK
    for i, s in enumerate(line):
        pos[s] = [float(i), 0.0, 1]
    x = {s: v[0] for s, v in pos.items()}
    x_gc = x["금천구청"]
    pos["서울(지하)"] = [x["서울"] + 0.55, 0.62, -1]
    pos["시흥연결선(분기점)"] = [x_gc + 0.7, SCHEMATIC_BRANCH_Y, -1]
    pos["광명"] = [x_gc + 1.7, SCHEMATIC_BRANCH_Y, -1]
    pos["천안아산"] = [x["천안"] - 0.6, SCHEMATIC_BRANCH_Y, -1]
    known = [(st_coords[s]["km"], x[s]) for s in line if st_coords.get(s, {}).get("km") is not None]
    known.sort()
    for s in stations:
        if s in pos:
            continue
        km = st_coords.get(s, {}).get("km")
        xs = known[-1][1] + 1
        if km is not None:
            xs = next((xx for k, xx in known if k >= km), xs)
        pos[s] = [xs - 0.5, 2.0, -1]
        print(f"[노선도] 배치 미정의 역 '{s}' → 임시 위치", flush=True)
    order = {s: i for i, s in enumerate(sorted(pos, key=lambda k: (pos[k][0], pos[k][1])))}
    return {"st": {s: pos[s] for s in stations if s in pos}, "order": {s: order[s] for s in stations if s in pos}}


# ==============================================================================
# 3. 구간별 지연 비교 (히트맵)
# ==============================================================================
def segment_delay(ev: pd.DataFrame) -> pd.DataFrame:
    """역 간 구간(방향 무관 역 쌍)별 1일 지연 합: 구간 끝 역 도착 지연(분, 0 미만은 0)의 열차 합."""
    rows = []
    for _, g in ev.groupby("train", sort=False):
        st, dl = g["역"].tolist(), g["arr_delay_min"].clip(lower=0).tolist()
        for i in range(len(st) - 1):
            a, b = sorted((st[i], st[i + 1]))
            rows.append((a, b, dl[i + 1]))
    df = pd.DataFrame(rows, columns=["역A", "역B", "지연_min"])
    return df.groupby(["역A", "역B"], as_index=False).agg(열차=("지연_min", "size"), 지연_min=("지연_min", "sum"))


def compare_segments(base: pd.DataFrame, scen: pd.DataFrame | None) -> pd.DataFrame:
    b = segment_delay(base).rename(columns={"지연_min": "baseline_min", "열차": "열차_baseline"})
    if scen is None:
        b["scenario_min"] = b["baseline_min"]
        b["열차_scenario"] = b["열차_baseline"]
    else:
        s = segment_delay(scen).rename(columns={"지연_min": "scenario_min", "열차": "열차_scenario"})
        b = b.merge(s, on=["역A", "역B"], how="outer").fillna(0)
    b["감소_min"] = (b["baseline_min"] - b["scenario_min"]).round(2)
    b["감소율_pct"] = (b["감소_min"] / b["baseline_min"].where(b["baseline_min"] > 0) * 100).round(1)
    for c in ("baseline_min", "scenario_min"):
        b[c] = b[c].round(2)
    return b.sort_values("감소_min", ascending=False).reset_index(drop=True)


# ==============================================================================
# 4. 뷰어 데이터
# ==============================================================================
def load_sim(date: str, name: str) -> tuple[pd.DataFrame, dict, Path]:
    d = SIM_ROOT / f"{date.replace('-', '')}_{name}"
    if not (d / "train_events.parquet").exists():
        raise SystemExit(f"시뮬레이션 결과 없음: {d}  →  uv run ax-data simulate --date {date}"
                         + ("" if name == "baseline" else f" --scenario config/scenarios/{name}.toml"))
    ev = pd.read_parquet(d / "train_events.parquet")
    k = json.loads((d / "kpi.json").read_text(encoding="utf-8")) if (d / "kpi.json").exists() else {}
    return ev, k, d


def _seg_meta(key: str) -> dict:
    """구간 키 '역A>역B|선로|방향' → {from, to, track, dir}."""
    ft, track, direction = key.split("|")
    a, b = ft.split(">")
    via = SCHEMATIC_VIA.get((a, b)) or list(reversed(SCHEMATIC_VIA.get((b, a), [])))
    return {"from": a, "to": b, "track": None if track == "-" else track, "dir": direction, "via": via}


def _times(g: pd.DataFrame) -> list[list[float]]:
    return [[int(round(a)), int(round(dp)), round(float(da), 1), round(float(dd), 1)]
            for a, dp, da, dd in zip(g["sim_arr_s"], g["sim_dep_s"],
                                     g["arr_delay_min"].fillna(0), g["dep_delay_min"].fillna(0))]


def build_data(date: str, scenario: str | None) -> tuple[dict, pd.DataFrame]:
    base, kb, _ = load_sim(date, "baseline")
    scen, ks, sdir = (None, {}, None) if scenario in (None, "baseline") else load_sim(date, scenario)
    params = load_params()
    thr = params.get("kpi", {}).get("on_time_min", {})

    edges = pd.read_csv(NET_DIR / "track_edges.csv")
    graph = TrackGraph(edges, load_node_coords())
    st_coords = virtual_stations(graph, json.loads((NET_DIR / "stations_coords.json").read_text(encoding="utf-8")))
    segs, pairs = build_segments([base] + ([scen] if scen is not None else []), graph, st_coords)

    seg_ids = {k: i for i, k in enumerate(segs)}
    seg_of = {(t, i): seg_ids.get(s, -1) for t, i, s in zip(pairs["train"], pairs["i"], pairs["seg"])}
    stations = sorted(set(base["역"]) | (set(scen["역"]) if scen is not None else set()),
                      key=lambda s: st_coords.get(s, {}).get("km") or 0)
    st_idx = {s: i for i, s in enumerate(stations)}

    trains = []
    s_groups = dict(tuple(scen.groupby("train", sort=False))) if scen is not None else {}
    for train, g in base.groupby("train", sort=False):
        g = g.reset_index(drop=True)
        sg = s_groups.get(train)
        if sg is not None:
            sg = sg.reset_index(drop=True)
            if sg["역"].tolist() != g["역"].tolist():   # 경로가 달라진 열차는 시나리오 쪽 역 순서를 따름(드묾)
                sg = None
        r0 = g.iloc[0]
        trains.append({
            "id": train, "no": r0["열차번호"], "grp": r0["노선군"], "sys": r0["계통"], "dir": r0["방향"],
            "thr": thr.get(r0["계통"], thr.get("default", 5)),
            "st": [st_idx[s] for s in g["역"]],
            "seg": [seg_of.get((train, i), -1) for i in range(len(g) - 1)],
            "plan": [[int(round(a)), int(round(d))] for a, d in zip(g["plan_arr_s"], g["plan_dep_s"])],
            "b": _times(g),
            "s": _times(sg) if sg is not None else None,
        })

    seg_cmp = compare_segments(base, scen)
    # 히트맵 Polyline: 방향 무관 역 쌍마다 가장 많이 쓰인 구간 경로
    use = pairs.assign(a=[min(f, t) for f, t in zip(pairs["from"], pairs["to"])],
                       b=[max(f, t) for f, t in zip(pairs["from"], pairs["to"])])
    top = use.groupby(["a", "b"])["seg"].agg(lambda s: s.value_counts().index[0])
    heat = []
    for r in seg_cmp.itertuples(index=False):
        key = top.get((r.역A, r.역B))
        if key is None or key not in segs:
            continue
        heat.append({"a": r.역A, "b": r.역B, "seg": seg_ids[key], "base": r.baseline_min, "scen": r.scenario_min,
                     "diff": r.감소_min, "pct": None if pd.isna(r.감소율_pct) else r.감소율_pct,
                     "n": int(r.열차_baseline)})

    by_station = []
    if sdir is not None and (sdir / "compare_by_station.csv").exists():
        cs = pd.read_csv(sdir / "compare_by_station.csv", encoding="utf-8-sig")
        by_station = [{"st": r.역, "base": round(r.baseline, 1), "scen": round(r.scenario, 1), "diff": round(r.차이, 1)}
                      for r in cs.itertuples(index=False)]

    t_all = base[["sim_arr_s", "sim_dep_s"]].stack()
    data = {
        "date": date, "scenario": scenario if scen is not None else None,
        "scenario_desc": (ks.get("scenario") or {}).get("description", ""),
        "t_range": [int(t_all.min()), int(t_all.max())],
        "stations": [{"name": s, "lon": st_coords[s]["lon"], "lat": st_coords[s]["lat"], "km": st_coords[s]["km"]}
                     if s in st_coords else {"name": s, "lon": None, "lat": None, "km": None} for s in stations],
        "segments": [{"key": k, "coords": v["coords"], "method": v["method"], **_seg_meta(k)} for k, v in segs.items()],
        "schematic": schematic_layout(stations, st_coords),
        "trains": trains,
        "kpi": {"baseline": kb.get("kpi", {}), "scenario": ks.get("kpi") if scen is not None else None},
        "heat": heat,
        "by_station": by_station,
    }
    return data, seg_cmp


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="지도 기반 1일 Baseline vs 시나리오 비교 뷰어 생성")
    ap.add_argument("--date", required=True, help="운행일 YYYY-MM-DD (시뮬레이션 결과가 있어야 함)")
    ap.add_argument("--scenario", default=None,
                    help="비교 시나리오 이름 또는 TOML 경로 (simulation/<날짜>_<이름>/). 생략 시 Baseline만")
    a = ap.parse_args(argv)
    scenario = Path(a.scenario).stem if a.scenario else None
    data, seg_cmp = build_data(a.date, scenario)

    out = VIEWER_ROOT / f"{a.date.replace('-', '')}_{scenario or 'baseline'}"
    out.mkdir(parents=True, exist_ok=True)
    js = "window.VIEWER_DATA = " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ";\n"
    (out / "viewer_data.js").write_text(js, encoding="utf-8")
    (out / "index.html").write_text(TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8")
    seg_cmp.to_csv(out / "segment_delay_compare.csv", index=False, encoding="utf-8-sig")
    print(f"[뷰어] 열차 {len(data['trains']):,}편, 구간 {len(data['segments'])}개, 히트맵 {len(data['heat'])}구간, "
          f"데이터 {len(js) / 1e6:.1f}MB")
    print(f"[뷰어] {out / 'index.html'}")


if __name__ == "__main__":
    main()
