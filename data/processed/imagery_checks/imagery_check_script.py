"""위성사진(Esri World Imagery) + OSM 선로 오버레이로 승강장·건넘선 육안 확인용 이미지 생성.
사용: python imagery_check.py <project_root> <out_dir> <site>[,<site>...]
site: 역 이름(stations.csv) 또는 '이름@lat,lon'
"""
import sys, json, math, io, time, urllib.request
from pathlib import Path
import pandas as pd
from PIL import Image, ImageDraw, ImageFont

ROOT, OUT = Path(sys.argv[1]), Path(sys.argv[2])
SITES = sys.argv[3].split(";")
Z = 19
HALF_M = float(__import__('os').environ.get('HALF_M', 130))  # 중심에서 가로 반폭(m)
TILE_CACHE = OUT / "tiles"; TILE_CACHE.mkdir(parents=True, exist_ok=True)
URL = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
UA = "rail-corridor-research/0.1"

def ll2px(lat, lon, z=Z):
    n = 256 * 2 ** z
    x = (lon + 180) / 360 * n
    y = (1 - math.log(math.tan(math.radians(lat)) + 1 / math.cos(math.radians(lat))) / math.pi) / 2 * n
    return x, y

def tile(z, x, y):
    p = TILE_CACHE / f"{z}_{x}_{y}.jpg"
    if not p.exists():
        for i in range(4):
            try:
                req = urllib.request.Request(URL.format(z=z, x=x, y=y), headers={"User-Agent": UA})
                p.write_bytes(urllib.request.urlopen(req, timeout=30).read()); break
            except Exception as ex:
                time.sleep(2 * (i + 1))
    return Image.open(p).convert("RGB")

gj = json.load(open(ROOT / "data/processed/track_network/railway_tracks.geojson", encoding="utf-8"))
ext = json.load(open(ROOT / "data/processed/track_network/osm_corridor_extract.json", encoding="utf-8"))
plats = [e for e in ext["elements"] if e["type"] == "way" and e["tags"].get("railway") == "platform"]
st = pd.read_csv(ROOT / "data/processed/track_network/stations.csv")
COL = {("GB1", "하행"): (255, 60, 60), ("GB1", "상행"): (255, 160, 0), ("GB2", "하행"): (40, 120, 255),
       ("GB2", "상행"): (0, 220, 255), ("GB3", "하행"): (40, 200, 60), ("GB3", "상행"): (160, 255, 80)}
try:
    FONT = ImageFont.truetype("malgun.ttf", 18)
except Exception:
    FONT = ImageFont.load_default()

for site in SITES:
    if "@" in site:
        name, ll = site.split("@"); lat, lon = map(float, ll.split(","))
    else:
        name = site; r = st[st["역"] == site].iloc[0]; lat, lon = r.lat, r.lon
        best = (1e18, lat, lon)
        for f in gj["features"]:
            if f["properties"]["track_code"] != "GB1": continue
            for lo2, la2 in f["geometry"]["coordinates"]:
                dd = (la2 - r.lat) ** 2 + ((lo2 - r.lon) * 0.8) ** 2
                if dd < best[0]: best = (dd, la2, lo2)
        lat, lon = best[1], best[2]
    m_per_px = 156543.03392 * math.cos(math.radians(lat)) / 2 ** Z
    half_px = HALF_M / m_per_px
    cx, cy = ll2px(lat, lon)
    x0, y0, x1, y1 = cx - half_px, cy - half_px * 0.75, cx + half_px, cy + half_px * 0.75
    tx0, ty0, tx1, ty1 = int(x0 // 256), int(y0 // 256), int(x1 // 256), int(y1 // 256)
    canvas = Image.new("RGB", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256))
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            canvas.paste(tile(Z, tx, ty), ((tx - tx0) * 256, (ty - ty0) * 256))
    ox, oy = tx0 * 256, ty0 * 256
    crop = (int(x0 - ox), int(y0 - oy), int(x1 - ox), int(y1 - oy))
    raw = canvas.crop(crop)
    over = raw.copy(); d = ImageDraw.Draw(over, "RGBA")
    to = lambda la, lo: (ll2px(la, lo)[0] - x0, ll2px(la, lo)[1] - y0)
    for f in gj["features"]:
        p = f["properties"]; cs = f["geometry"]["coordinates"]
        pts = [to(la, lo) for lo, la in cs]
        if not any(0 <= x <= raw.width and 0 <= y <= raw.height for x, y in pts):
            continue
        if p["service"] in ("crossover", "siding") and p["track_code"] is None:
            d.line(pts, fill=(255, 255, 0, 230), width=5)
        elif p["track_code"] in ("GB1", "GB2", "GB3"):
            d.line(pts, fill=COL.get((p["track_code"], p["direction"]), (200, 200, 200)) + (210,), width=4)
    for pl in plats:
        pts = [to(g["lat"], g["lon"]) for g in pl["geometry"]]
        if any(0 <= x <= raw.width and 0 <= y <= raw.height for x, y in pts):
            d.line(pts + pts[:1], fill=(255, 255, 255, 255), width=3)
    legend = "GB1하 빨강  GB1상 주황  GB2하 파랑  GB2상 하늘  GB3 초록  건넘선/측선 노랑  승강장 흰색"
    d.rectangle([0, 0, raw.width, 26], fill=(0, 0, 0, 170)); d.text((6, 3), f"{name}  {legend}", fill="white", font=FONT)
    W = 800
    sc = W / raw.width
    raw_s, over_s = raw.resize((W, int(raw.height * sc))), over.resize((W, int(raw.height * sc)))
    out = Image.new("RGB", (W * 2 + 6, raw_s.height), "black")
    out.paste(over_s, (0, 0)); out.paste(raw_s, (W + 6, 0))
    path = OUT / f"sat_{name}.png"
    out.save(path)
    print(path, f"{HALF_M*2}m x {HALF_M*1.5:.0f}m, {m_per_px:.2f} m/px")
