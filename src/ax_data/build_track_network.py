# -*- coding: utf-8 -*-
"""
병목 축 선로 네트워크 구축 (OpenStreetMap 기반)

입력 : (기본) Geofabrik 대한민국 PBF 추출본 data/raw/osm/south-korea-<YYYYMMDD>.osm.pbf
        (대안) Overpass API — 구역별 응답을 data/raw/osm/tiles/ 에 캐시
출력 : data/processed/track_network/
  - railway_tracks.geojson      : 선로 way 단위 LineString (선로코드·방향·최고속도·길이)
  - track_edges.csv             : 시뮬레이터용 그래프 간선 (OSM 노드 간, 길이·선로코드·방향)
  - stations.csv / stations_coords.json : 대상 역 좌표·서울 기점 거리(km)·선로별 정차 가능 여부
  - station_platforms.csv       : 역 × 선로코드 × 방향 승강장 인접 여부
  - crossovers.csv              : 본선 간·방향 간 건넘선 위치와 연결 관계
  - build_report.txt            : 생성 요약 및 검증 결과

주요 가정 (docs/ASSUMPTIONS_AND_LIMITATIONS.md T-01·T-02·T-06·T-07·T-09·T-10 참고)
  - 본선 계통 = OSM alt_name(경부제1·2·3본선) + 끝점 연결 전파
  - 복선 쌍의 하행/상행 = 좌측통행 기준 (하행 진행 방향 왼쪽 선로 = 하행선)
  - 서울 기점 거리 = OSM 선로 그래프 최단거리 (공식 철도거리표 아님)

실행: uv run python -m ax_data.build_track_network [--source auto|pbf|overpass] [--refresh]
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import heapq
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pandas as pd

from ax_data.merge_master_schedule import PROCESSED_DATA_DIR, RAW_DATA_DIR, TARGET_STATIONS

OSM_DIR = RAW_DATA_DIR / "osm"
OUT_DIR = PROCESSED_DATA_DIR / "track_network"

# 행신 ~ 천안/천안아산 병목 축 전체 범위 (남, 서, 북, 동) — 수집은 TILES 단위
BBOX = (36.78, 126.80, 37.65, 127.20)
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
USER_AGENT = "rail-corridor-research/0.1"

# 선로 라벨 → 선로코드
TRACK_CODES = {
    "경부제1본선": "GB1",   # 경부1선: KTX·일반·화물 (+ 구로 이남 급행 전동차)
    "경부제2본선": "GB2",   # 경부2선: 1호선 완행 (서울 지하 직결)
    "경부제3본선": "GB3",   # 경부3선: 서울~구로 (용산~구로 경인 급행)
    "경부고속선": "HSL",
    "시흥연결선": "SHL",
    "경의선": "GU",
    "서울 지하철 1호선": "L1U",
}
MAINLINE_CODES = {"GB1", "GB2", "GB3", "HSL", "SHL", "GU", "L1U"}

# 방향 판정·거리 기준 역 순서 (행신 → 서울 → 천안, 서울→천안 방향 = 경부 하행)
CORRIDOR_ORDER = [
    "행신", "강매", "한국항공대", "수색", "디지털미디어시티", "가좌", "서울", "남영", "용산", "노량진", "대방",
    "신길", "영등포", "신도림", "구로", "가산디지털단지", "독산", "금천구청", "석수", "관악", "안양", "명학",
    "금정", "군포", "당정", "의왕", "성균관대", "화서", "수원", "세류", "병점", "세마", "오산대", "오산", "진위",
    "송탄", "서정리", "평택지제", "평택", "성환", "직산", "두정", "천안",
]
PLATFORM_TOUCH_M = 3.5   # 승강장 경계점 ~ 선로 중심선 거리 기준
PAIR_SEARCH_M = 45.0     # 같은 본선 짝 탐색 반경 (구로 이남 방향별 배치: 짝 사이에 GB1 2가닥이 끼어 약 20~30m)

LAT0 = 37.2


def xy(lat: float, lon: float) -> tuple[float, float]:
    return (lon * 111320 * math.cos(math.radians(LAT0)), lat * 110540)


def seg_dist(p, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def poly_dist(p, pts) -> float:
    return min(seg_dist(p, a, b) for a, b in zip(pts, pts[1:])) if len(pts) > 1 else math.dist(p, pts[0])


class TrackIndex:
    """선로 polyline 경계상자 기반 근접 후보 필터."""

    def __init__(self, polys: dict):
        self.polys = polys
        self.bbox = {k: (min(x for x, _ in v), max(x for x, _ in v), min(y for _, y in v), max(y for _, y in v))
                     for k, v in polys.items()}

    def within(self, p, r, keys=None):
        out = []
        for k in (keys if keys is not None else self.polys):
            x0, x1, y0, y1 = self.bbox[k]
            if x0 - r <= p[0] <= x1 + r and y0 - r <= p[1] <= y1 + r:
                d = poly_dist(p, self.polys[k])
                if d <= r:
                    out.append((d, k))
        return out


# ==============================================================================
# 1. Overpass 수집 (캐시 + 지수 백오프)
# ==============================================================================
# 넓은 범위를 한 번에 요청하면 공개 Overpass 서버가 시간 초과되므로 구역을 나눠 받은 뒤 병합
TILES = [
    (37.45, 126.80, 37.65, 127.02),   # 행신 ~ 서울 ~ 구로 ~ 가산
    (37.36, 126.85, 37.47, 127.02),   # 가산 ~ 석수 ~ 안양 ~ 명학
    (37.22, 126.88, 37.37, 127.05),   # 금정 ~ 의왕 ~ 수원
    (36.78, 126.90, 37.24, 127.20),   # 수원 ~ 천안·천안아산
]


def overpass_query(bbox) -> str:
    s, w, n, e = bbox
    bb = f"{s},{w},{n},{e}"
    return (
        "[out:json][timeout:180];"
        f'(way["railway"="rail"]({bb});way["railway"="subway"]["name"~"1호선"]({bb});)'
        "->.w;"
        'node(w.w)["railway"~"^(switch|buffer_stop|railway_crossing)$"]->.sw;'
        f'way["railway"="platform"]({bb})->.pl;'
        f'node["railway"~"^(station|halt)$"]({bb})->.st;'
        ".w out body geom;.sw out body;.pl out body geom;.st out body;"
    )


def _fetch_one(bbox, label: str) -> dict:
    data = urllib.parse.urlencode({"data": overpass_query(bbox)}).encode()
    wait = 15
    for attempt in range(1, 9):
        url = OVERPASS_URLS[(attempt - 1) % len(OVERPASS_URLS)]
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=200) as r:
                body = r.read().decode("utf-8")
            if body.lstrip().startswith("{"):
                print(f"[OSM] {label} 수집 완료 ({attempt}회차)", flush=True)
                return json.loads(body)
            print(f"[OSM] {label} {attempt}회차 서버 혼잡 응답 — {wait}초 후 재시도", flush=True)
        except (urllib.error.URLError, TimeoutError) as ex:
            print(f"[OSM] {label} {attempt}회차 실패: {ex} — {wait}초 후 재시도", flush=True)
        time.sleep(wait)
        wait = min(wait * 2, 120)
    raise RuntimeError(f"Overpass 수집 실패({label}): 서버 혼잡. 잠시 후 다시 실행하세요.")


def fetch_osm(refresh: bool = False) -> tuple[dict, Path]:
    OSM_DIR.mkdir(parents=True, exist_ok=True)
    cached = sorted(OSM_DIR.glob("overpass_corridor_*.json"))
    if cached and not refresh:
        path = cached[-1]
        print(f"[OSM] 캐시 사용: {path.name}", flush=True)
        return json.loads(path.read_text(encoding="utf-8")), path

    # 구역별 결과를 즉시 저장 → 재실행 시 받은 구역은 건너뜀 (같은 날짜 기준)
    tile_dir = OSM_DIR / "tiles"
    tile_dir.mkdir(parents=True, exist_ok=True)
    today = f"{dt.date.today():%Y%m%d}"
    merged, base = {}, None
    for i, bbox in enumerate(TILES, 1):
        tag = "_".join(f"{v:g}" for v in bbox)
        tpath = tile_dir / f"{today}_tile{i}_{tag}.json"
        if tpath.exists():
            part = json.loads(tpath.read_text(encoding="utf-8"))
            print(f"[OSM] 구역{i}/{len(TILES)} 저장본 사용: {tpath.name}", flush=True)
        else:
            part = _fetch_one(bbox, f"구역{i}/{len(TILES)}")
            tpath.write_text(json.dumps(part, ensure_ascii=False), encoding="utf-8")
        base = base or part.get("osm3s")
        for e in part["elements"]:
            merged[(e["type"], e["id"])] = e  # 구역 경계에 걸친 요소는 중복 제거
    raw = {"version": 0.6, "osm3s": base, "tiles": TILES, "elements": list(merged.values())}
    print("[OSM] 참고: 서버 혼잡 시 --source pbf (Geofabrik 추출본) 사용 권장", flush=True)
    path = OSM_DIR / f"overpass_corridor_{dt.date.today():%Y%m%d}.json"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    print(f"[OSM] 병합 저장 → {path.name} (요소 {len(merged):,})", flush=True)
    return raw, path


# ------------------------------------------------------------------------------
# 1-b. Geofabrik PBF 추출본에서 직접 추출 (서버 혼잡과 무관, 재현성 확보)
#   data/raw/osm/south-korea-YYYYMMDD.osm.pbf  (https://download.geofabrik.de/asia/south-korea.html)
#   추출 결과는 Overpass 응답과 같은 형식으로 data/processed/track_network/osm_corridor_extract.json 에 캐시
# ------------------------------------------------------------------------------
PBF_GLOB = "south-korea-*.osm.pbf"
EXTRACT_CACHE = OUT_DIR / "osm_corridor_extract.json"
NODE_KINDS = ("switch", "buffer_stop", "railway_crossing", "station", "halt")


def _in_bbox(lat: float, lon: float) -> bool:
    s, w, n, e = BBOX
    return s <= lat <= n and w <= lon <= e


def extract_from_pbf(pbf: Path) -> dict:
    import osmium

    tagged, ways = {}, []
    n_invalid = 0
    fp = (osmium.FileProcessor(str(pbf))
          .with_locations()
          .with_filter(osmium.filter.KeyFilter("railway")))
    for o in fp:
        rw = o.tags.get("railway")
        if o.is_node():
            if rw in NODE_KINDS and o.location.valid() and _in_bbox(o.location.lat, o.location.lon):
                tagged[o.id] = {"type": "node", "id": o.id, "lat": o.location.lat, "lon": o.location.lon,
                                "tags": dict(o.tags)}
        elif o.is_way():
            if rw not in ("rail", "subway", "platform"):
                continue
            if rw == "subway" and "1호선" not in o.tags.get("name", ""):
                continue
            refs, geom = [], []
            for nd in o.nodes:
                if not nd.location.valid():
                    n_invalid += 1
                    break
                refs.append(nd.ref)
                geom.append({"lat": nd.location.lat, "lon": nd.location.lon})
            else:
                if any(_in_bbox(g["lat"], g["lon"]) for g in geom):
                    ways.append({"type": "way", "id": o.id, "nodes": refs, "geometry": geom, "tags": dict(o.tags)})
    if n_invalid and not ways:
        raise RuntimeError("PBF 노드 좌표를 읽지 못했습니다(location cache). osmium 버전을 확인하세요.")
    # 분기기·종단·건널목 노드는 수집한 선로 위의 것만 유지 (Overpass node(w.w) 와 동일)
    on_track = {n for w in ways if w["tags"].get("railway") != "platform" for n in w["nodes"]}
    nodes = [v for k, v in tagged.items() if v["tags"].get("railway") in ("station", "halt") or k in on_track]
    print(f"[PBF] 선로·승강장 way {len(ways):,}, 태그 노드 {len(nodes):,} (좌표 누락 way {n_invalid})", flush=True)
    return {"version": 0.6, "osm3s": {"timestamp_osm_base": f"Geofabrik {pbf.name}"},
            "source_pbf": pbf.name, "bbox": BBOX, "elements": ways + nodes}


def load_osm(source: str = "auto", refresh: bool = False) -> tuple[dict, Path]:
    pbfs = sorted(OSM_DIR.glob(PBF_GLOB))
    if source == "overpass" or (source == "auto" and not pbfs):
        return fetch_osm(refresh)
    if not pbfs:
        raise FileNotFoundError(f"PBF 파일이 없습니다: {OSM_DIR / PBF_GLOB}")
    pbf = pbfs[-1]
    if EXTRACT_CACHE.exists() and not refresh:
        raw = json.loads(EXTRACT_CACHE.read_text(encoding="utf-8"))
        if raw.get("source_pbf") == pbf.name and tuple(raw.get("bbox", ())) == BBOX:
            print(f"[PBF] 추출 캐시 사용 ({pbf.name})", flush=True)
            return raw, pbf
    print(f"[PBF] {pbf.name} 에서 병목 축 선로 추출 중 (수 분 소요)...", flush=True)
    raw = extract_from_pbf(pbf)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    EXTRACT_CACHE.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    return raw, pbf


# ==============================================================================
# 2. 선로 라벨·코드 지정
# ==============================================================================
def raw_label(w: dict) -> str:
    t = w.get("tags", {})
    a = t.get("alt_name", "")
    if "본선" in a:
        return a.split(";")[0]
    return t.get("name", "")


def assign_track_codes(ways: dict[int, dict], node_ways: dict[int, set]) -> dict[int, str | None]:
    code = {wid: TRACK_CODES.get(raw_label(w)) for wid, w in ways.items()}
    # 이름이 '경부선'뿐인 본선 way → 끝점으로 이어진 본선 코드가 하나로 일치하면 전파
    pending = [wid for wid, w in ways.items()
               if code[wid] is None and raw_label(w) == "경부선" and "service" not in w.get("tags", {})]
    changed = True
    while changed:
        changed = False
        for wid in pending:
            if code[wid]:
                continue
            w = ways[wid]
            nb = collections.Counter(
                code[x] for n in (w["nodes"][0], w["nodes"][-1]) for x in node_ways[n]
                if x != wid and code.get(x) in ("GB1", "GB2", "GB3")
            )
            if len(nb) == 1:
                code[wid] = next(iter(nb))
                changed = True
    return code


# ==============================================================================
# 3. 역 기준선(방향·거리)
# ==============================================================================
def pick_station_points(stations: list[dict], ways, code) -> dict[str, tuple[float, float]]:
    """역 이름별로 대상 본선에 가장 가까운 역 노드 선택. 서울(지하)는 지하 1호선에 가장 가까운 '서울' 노드."""
    idx = TrackIndex({wid: [xy(g["lat"], g["lon"]) for g in w["geometry"]]
                      for wid, w in ways.items() if code[wid] in MAINLINE_CODES})

    def near(p, codes):
        hits = [d for d, k in idx.within(p, 500) if code[k] in codes]
        return min(hits, default=1e9)

    cand = collections.defaultdict(list)
    for s in stations:
        nm = s.get("tags", {}).get("name", "")
        nm = nm[:-1] if nm.endswith("역") and len(nm) > 2 else nm
        cand[nm].append((s["lat"], s["lon"]))
    out = {}
    for nm in (TARGET_STATIONS | {"광명", "천안아산"}) - {"시흥연결선(분기점)", "서울(지하)"}:
        cs = cand.get(nm)
        if not cs:
            continue
        codes = ("GB1", "GB2", "GB3", "GU", "HSL", "SHL")
        out[nm] = min(cs, key=lambda c: near(xy(*c), codes))
    if "서울" in cand:
        out["서울(지하)"] = min(cand["서울"], key=lambda c: near(xy(*c), ("L1U",)))
    return out


def corridor_direction(p, st_xy: dict[str, tuple[float, float]]) -> tuple[float, float]:
    """점 p 부근의 하행(행신→서울→천안) 진행 방향 단위벡터 — 인접 역 순서 기준."""
    seq = [st_xy[n] for n in CORRIDOR_ORDER if n in st_xy]
    best, vec = 1e18, (0.0, -1.0)
    for a, b in zip(seq, seq[1:]):
        d = seg_dist(p, a, b)
        if d < best:
            L = math.dist(a, b) or 1.0
            best, vec = d, ((b[0] - a[0]) / L, (b[1] - a[1]) / L)
    return vec


# ==============================================================================
# 4. 복선 쌍 방향(하행/상행) 판정 — 좌측통행
# ==============================================================================
def assign_directions(ways, code, st_xy) -> dict[int, str | None]:
    pts = {wid: [xy(g["lat"], g["lon"]) for g in w["geometry"]] for wid, w in ways.items()}
    by_code = collections.defaultdict(list)
    for wid in ways:
        if code[wid] in MAINLINE_CODES:
            by_code[code[wid]].append(wid)
    idx_by_code = {c: TrackIndex({w: pts[w] for w in wids}) for c, wids in by_code.items()}
    direction, conf = {}, {}
    for c, wids in by_code.items():
        for wid in wids:
            votes = collections.Counter()
            for s, (a, b) in _samples(pts[wid], step=DIRECTION_SAMPLE_M):
                others = [(d, o) for d, o in idx_by_code[c].within(s, PAIR_SEARCH_M) if o != wid and d > 1.0]
                if not others:
                    continue
                _, o = min(others)
                cp = _closest_point(s, pts[o])          # 짝 선로 위 실제 최근접점
                ox, oy = cp[0] - s[0], cp[1] - s[1]
                # 선로 국소 진행 방향을 하행(행신→서울→천안) 쪽으로 맞춤
                tx, ty = b[0] - a[0], b[1] - a[1]
                cx, cy = corridor_direction(s, st_xy)
                if tx * cx + ty * cy < 0:
                    tx, ty = -tx, -ty
                cross = tx * oy - ty * ox
                # 짝이 진행 방향 오른쪽(cross<0)이면 자신이 왼쪽 → 하행선 (좌측통행)
                votes["하행" if cross < 0 else "상행"] += 1
            if not votes:
                direction[wid], conf[wid] = None, None
                continue
            best, n = votes.most_common(1)[0]
            share = n / sum(votes.values())
            direction[wid] = best if share >= 0.6 else None
            conf[wid] = round(share, 2)
    return direction, conf


DIRECTION_SAMPLE_M = 50.0


def _samples(pts, step: float):
    """polyline 을 step 간격으로 샘플링 → (점, 해당 선분 (a,b)) 목록. 짧은 way 는 중점 1개."""
    out, acc = [], 0.0
    for a, b in zip(pts, pts[1:]):
        L = math.dist(a, b)
        while acc <= L and L > 0:
            t = acc / L
            out.append(((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])), (a, b)))
            acc += step
        acc -= L
    if not out and len(pts) > 1:
        a, b = pts[len(pts) // 2 - 1], pts[len(pts) // 2]
        out.append((((a[0] + b[0]) / 2, (a[1] + b[1]) / 2), (a, b)))
    return out


def _closest_point(p, pts):
    best = (1e18, pts[0])
    for a, b in zip(pts, pts[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = dx * dx + dy * dy
        t = 0.0 if L == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L))
        q = (a[0] + t * dx, a[1] + t * dy)
        d = math.dist(p, q)
        if d < best[0]:
            best = (d, q)
    return best[1]


# ==============================================================================
# 5. 그래프 간선·거리
# ==============================================================================
def build_edges(ways, code, direction) -> pd.DataFrame:
    rows = []
    for wid, w in ways.items():
        g = w["geometry"]
        for (n1, a), (n2, b) in zip(zip(w["nodes"], g), zip(w["nodes"][1:], g[1:])):
            rows.append({
                "way_id": wid, "from_node": n1, "to_node": n2,
                "length_m": round(math.dist(xy(a["lat"], a["lon"]), xy(b["lat"], b["lon"])), 2),
                "track_code": code[wid], "direction": direction.get(wid),
                "service": w["tags"].get("service"), "maxspeed": w["tags"].get("maxspeed"),
                "railway": w["tags"].get("railway"),
            })
    return pd.DataFrame(rows)


def dijkstra(edges: pd.DataFrame, source: int, allowed_codes: set[str]) -> dict[int, float]:
    adj = collections.defaultdict(list)
    e = edges[edges["track_code"].isin(allowed_codes) | edges["service"].notna()]
    for r in e.itertuples(index=False):
        adj[r.from_node].append((r.to_node, r.length_m))
        adj[r.to_node].append((r.from_node, r.length_m))
    dist = {source: 0.0}
    pq = [(0.0, source)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist.get(u, 1e18):
            continue
        for v, w in adj[u]:
            nd = d + w
            if nd < dist.get(v, 1e18):
                dist[v] = nd
                heapq.heappush(pq, (nd, v))
    return dist


def dijkstra_path(edges: pd.DataFrame, source: int, target: int, allowed_codes: set[str]) -> list[int]:
    # 지정 본선은 가중치 1, 본선 표기 없는 역 구내·연결 선로(rail)는 3배 가중 → 가능하면 본선을 따름
    adj = collections.defaultdict(list)
    e = edges[edges["track_code"].isin(allowed_codes) | (edges["track_code"].isna() & (edges["railway"] == "rail"))]
    for r in e.itertuples(index=False):
        w = r.length_m * (1.0 if r.track_code in allowed_codes else 3.0)
        adj[r.from_node].append((r.to_node, w))
        adj[r.to_node].append((r.from_node, w))
    dist, prev, pq = {source: 0.0}, {}, [(0.0, source)]
    while pq:
        d, u = heapq.heappop(pq)
        if u == target:
            break
        if d > dist.get(u, 1e18):
            continue
        for v, w in adj[u]:
            nd = d + w
            if nd < dist.get(v, 1e18):
                dist[v], prev[v] = nd, u
                heapq.heappush(pq, (nd, v))
    if target not in dist:
        return []
    path = [target]
    while path[-1] != source:
        path.append(prev[path[-1]])
    return path[::-1]


class Chainage:
    """기준선(행신 —경의선→ 서울 —경부1선 하행 방향→ 천안) 위 투영 거리(km, 서울=0, 행신 방향 음수)."""

    def __init__(self, north_xy: list, south_xy: list):
        # north_xy: 서울→행신 순서, south_xy: 서울→천안 순서
        self.parts = [(north_xy, -1), (south_xy, 1)]
        self.cum = []
        for pts, _ in self.parts:
            c = [0.0]
            for a, b in zip(pts, pts[1:]):
                c.append(c[-1] + math.dist(a, b))
            self.cum.append(c)

    def km(self, p) -> tuple[float, float]:
        best = (1e18, None)
        for (pts, sign), cum in zip(self.parts, self.cum):
            for i, (a, b) in enumerate(zip(pts, pts[1:])):
                d = seg_dist(p, a, b)
                if d < best[0]:
                    dx, dy = b[0] - a[0], b[1] - a[1]
                    L = dx * dx + dy * dy
                    t = 0.0 if L == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L))
                    best = (d, sign * (cum[i] + t * math.sqrt(L)) / 1000)
        return round(best[1], 3), round(best[0], 1)


# ==============================================================================
# 6. 메인
# ==============================================================================
def main(source: str = "auto", refresh: bool = False) -> None:
    raw, src_path = load_osm(source, refresh)
    el = raw["elements"]
    ways = {e["id"]: e for e in el if e["type"] == "way" and e.get("tags", {}).get("railway") in ("rail", "subway")
            and e.get("geometry")}
    plats = [e for e in el if e["type"] == "way" and e.get("tags", {}).get("railway") == "platform" and e.get("geometry")]
    tagged_nodes = {e["id"]: e for e in el if e["type"] == "node"}
    stations = [n for n in tagged_nodes.values() if n.get("tags", {}).get("railway") in ("station", "halt")]
    node_ways = collections.defaultdict(set)
    node_xy = {}
    for wid, w in ways.items():
        for n, g in zip(w["nodes"], w["geometry"]):
            node_ways[n].add(wid)
            node_xy[n] = (g["lat"], g["lon"])

    code = assign_track_codes(ways, node_ways)
    st_ll = pick_station_points(stations, ways, code)
    st_xy = {k: xy(*v) for k, v in st_ll.items()}
    direction, dir_conf = assign_directions(ways, code, st_xy)
    edges = build_edges(ways, code, direction)

    # --- 서울 기점 거리: GB1(경부) / GU(경의선) / HSL·SHL(고속) 그래프 최단거리
    def nearest_node(p, codes):
        best = (1e18, None)
        for wid, w in ways.items():
            if code[wid] not in codes:
                continue
            for n, g in zip(w["nodes"], w["geometry"]):
                d = math.dist(p, xy(g["lat"], g["lon"]))
                if d < best[0]:
                    best = (d, n)
        return best
    src = nearest_node(st_xy["서울"], {"GB1"})[1]
    dist_hsl = dijkstra(edges, src, {"GB1", "GB3", "SHL", "HSL"})
    # 기준선: 서울→천안(GB1), 서울→행신(GU)
    to_xy = lambda ns: [xy(*node_xy[n]) for n in ns]
    south = dijkstra_path(edges, src, nearest_node(st_xy["천안"], {"GB1"})[1], {"GB1"})
    src_gu = nearest_node(st_xy["서울"], {"GU"})[1]
    north = dijkstra_path(edges, src_gu, nearest_node(st_xy["행신"], {"GU"})[1], {"GU"})
    if not south or not north:
        raise RuntimeError(f"기준선 경로 생성 실패 (경부1선 {len(south)}, 경의선 {len(north)} 노드)")
    chain = Chainage(to_xy(north), to_xy(south))
    print(f"[기준선] 서울→천안 {chain.cum[1][-1]/1000:.2f}km, 서울→행신 {chain.cum[0][-1]/1000:.2f}km", flush=True)

    # --- 역별 승강장 × 선로코드 × 방향
    track_pts = {wid: [xy(g["lat"], g["lon"]) for g in w["geometry"]] for wid, w in ways.items()}
    main_idx = TrackIndex({wid: track_pts[wid] for wid in ways if code[wid] in MAINLINE_CODES})
    plat_rows = []
    for p in plats:
        pp = [xy(g["lat"], g["lon"]) for g in p["geometry"]]
        cx, cy = sum(x for x, _ in pp) / len(pp), sum(y for _, y in pp) / len(pp)
        nm, (sx, sy) = min(st_xy.items(), key=lambda kv: math.dist((cx, cy), kv[1]))
        if math.dist((cx, cy), (sx, sy)) > 400:
            continue
        touch = collections.Counter()
        for q in pp:
            for _, wid in main_idx.within(q, PLATFORM_TOUCH_M):
                touch[(code[wid], direction.get(wid))] += 1
        for (c, d), n in touch.items():
            if n >= 2:
                plat_rows.append({"역": nm, "platform_way": p["id"], "platform_ref": p["tags"].get("ref"),
                                  "track_code": c, "direction": d})
    plat = pd.DataFrame(plat_rows).drop_duplicates()

    # --- 역 테이블
    st_rows = []
    for nm, (la, lo) in st_ll.items():
        p = xy(la, lo)
        codes = ("L1U",) if nm == "서울(지하)" else ("GB1", "GB2", "GB3", "GU", "HSL", "SHL")
        d_track, n_near = nearest_node(p, set(codes))
        if nm in ("광명", "천안아산"):   # 고속선 역: 서울→시흥연결선→고속선 그래프 거리
            km, off = (round(dist_hsl[n_near] / 1000, 3) if n_near in dist_hsl else None), None
        else:
            km, off = chain.km(p)
        pl = plat[plat["역"] == nm] if len(plat) else plat
        st_rows.append({
            "역": nm, "lat": la, "lon": lo,
            "서울기점_km": km, "기준선_이격_m": off,
            "최근접본선_m": round(d_track, 1), "좌표경고": d_track > 150,
            "승강장_선로": ",".join(sorted({f"{r.track_code}{'' if r.direction is None else ('하' if r.direction == '하행' else '상')}"
                                        for r in pl.itertuples()})) if len(pl) else "",
            "대상역": nm in TARGET_STATIONS or nm == "서울(지하)",
        })
    st_df = pd.DataFrame(st_rows)
    st_df["순서"] = st_df["역"].map({n: i for i, n in enumerate(CORRIDOR_ORDER)})
    st_df = st_df.sort_values(["순서", "서울기점_km"]).drop(columns="순서").reset_index(drop=True)

    # --- 건넘선 (service 선로가 서로 다른 본선/방향을 연결)
    xo_rows = []
    for wid, w in ways.items():
        if code[wid] in MAINLINE_CODES or w["tags"].get("railway") != "rail":
            continue
        length = sum(math.dist(a, b) for a, b in zip(track_pts[wid], track_pts[wid][1:]))
        if length > 600:
            continue
        def ends(n):
            return {(code[x], direction.get(x)) for x in node_ways[n] if x != wid and code[x] in MAINLINE_CODES}
        a, b = ends(w["nodes"][0]), ends(w["nodes"][-1])
        if a and b and a != b:
            mid = track_pts[wid][len(track_pts[wid]) // 2]
            nm, sp = min(st_xy.items(), key=lambda kv: math.dist(mid, kv[1]))
            mid_node = w["nodes"][len(w["nodes"]) // 2]
            km, _ = chain.km(mid)
            fmt = lambda s: "/".join(sorted(f"{c}{'' if d is None else ('하' if d == '하행' else '상')}" for c, d in s))
            xo_rows.append({
                "way_id": wid, "근처역": nm, "역까지_m": round(math.dist(mid, sp)),
                "서울기점_km": km,
                "연결A": fmt(a), "연결B": fmt(b), "길이_m": round(length), "service": w["tags"].get("service"),
                "lat": node_xy[mid_node][0], "lon": node_xy[mid_node][1],
            })
    xo = pd.DataFrame(xo_rows)
    if len(xo):
        xo = xo.sort_values("서울기점_km", na_position="last").reset_index(drop=True)

    # --- 저장
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    feats = []
    for wid, w in ways.items():
        feats.append({
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": [[g["lon"], g["lat"]] for g in w["geometry"]]},
            "properties": {
                "way_id": wid, "track_code": code[wid], "direction": direction.get(wid),
                "direction_conf": dir_conf.get(wid),
                "name": w["tags"].get("name"), "alt_name": w["tags"].get("alt_name"),
                "railway": w["tags"].get("railway"), "service": w["tags"].get("service"),
                "maxspeed": w["tags"].get("maxspeed"),
                "length_m": round(sum(math.dist(a, b) for a, b in zip(track_pts[wid], track_pts[wid][1:])), 1),
            },
        })
    meta = {"source": "© OpenStreetMap contributors (ODbL)", "osm_snapshot": src_path.name,
            "osm_base": raw.get("osm3s", {}).get("timestamp_osm_base"), "bbox": BBOX}
    (OUT_DIR / "railway_tracks.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "metadata": meta, "features": feats}, ensure_ascii=False), encoding="utf-8")
    edges.to_csv(OUT_DIR / "track_edges.csv", index=False, encoding="utf-8-sig")
    st_df.to_csv(OUT_DIR / "stations.csv", index=False, encoding="utf-8-sig")
    (OUT_DIR / "stations_coords.json").write_text(
        json.dumps({r["역"]: {"lat": r["lat"], "lon": r["lon"], "km": r["서울기점_km"]} for r in st_rows},
                   ensure_ascii=False, indent=1), encoding="utf-8")
    plat.to_csv(OUT_DIR / "station_platforms.csv", index=False, encoding="utf-8-sig")
    xo.to_csv(OUT_DIR / "crossovers.csv", index=False, encoding="utf-8-sig")

    # --- 요약 리포트
    lines = [f"OSM 스냅샷: {src_path.name} (osm_base {meta['osm_base']})",
             f"선로 way {len(ways):,} | 간선 {len(edges):,} | 승강장 {len(plats)} | 역 노드 {len(stations)}"]
    cc = collections.Counter(code[w] for w in ways if code[w])
    lines.append("선로코드별 way 수: " + ", ".join(f"{k} {v}" for k, v in sorted(cc.items())))
    dd = collections.Counter((code[w], direction.get(w)) for w in ways if code[w] in MAINLINE_CODES)
    lines.append("방향 판정(선로코드, 방향): " + ", ".join(f"{k[0]}-{k[1]} {v}" for k, v in sorted(dd.items(), key=str)))
    mixed = [(wid, code[wid], dir_conf[wid]) for wid in ways
             if code[wid] in MAINLINE_CODES and dir_conf.get(wid) is not None and dir_conf[wid] < 0.9]
    lines.append(f"방향 판정 일치율 0.9 미만 way {len(mixed)}개 (배치 전환·역 구내 의심): "
                 + ", ".join(f"{w}({c},{s})" for w, c, s in mixed[:15]))
    lines.append("")
    lines.append("[역별 서울 기점 거리·승강장 선로] (하=하행선, 상=상행선)")
    lines.append(st_df.drop(columns=["lat", "lon", "대상역"]).to_string(index=False))
    lines.append("")
    lines.append(f"[건넘선 {len(xo)}개]")
    if len(xo):
        lines.append(xo.drop(columns=["lat", "lon", "way_id"]).to_string(index=False))
    report = "\n".join(lines)
    (OUT_DIR / "build_report.txt").write_text(report, encoding="utf-8")
    print(report, flush=True)
    print(f"\n→ {OUT_DIR}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=["auto", "pbf", "overpass"], default="auto",
                    help="auto: data/raw/osm 에 PBF가 있으면 PBF, 없으면 Overpass")
    ap.add_argument("--refresh", action="store_true", help="캐시(추출본·Overpass 응답)를 무시하고 다시 생성")
    a = ap.parse_args()
    main(a.source, a.refresh)
