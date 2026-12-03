# -*- coding: utf-8 -*-
"""
코레일 GIS(KTX·일반열차) + 서울 열린데이터광장(1호선·경의중앙선) 통합 실시간 수집 로거
- 동일 SQLite DB(data/raw/realtime/korail_gis_realtime.db)에 두 테이블로 동기화 적재:
    1) train_positions  : 코레일 GIS 전국 여객열차 (24시간 2분 주기)
    2) subway_positions : 1호선·경의중앙선 전동열차 (07:00~22:59 KST 2분 주기 동기화, 일 ~960회)
- DB 기반 일일 호출 카운터(상한 980회) 내장: 스크립트를 재시작해도 일 1,000회 한도 초과 원천 방지
- 프로젝트 루트(pyproject.toml 기준) 자동 탐색 및 .env 자동 로드 지원
"""

import os
import time
import random
import sqlite3
import logging
from pathlib import Path
from urllib.parse import quote
from datetime import datetime, timezone, timedelta
import requests


# ==============================================================================
# 1. 프로젝트 경로 및 환경변수(.env) 자동 설정
# ==============================================================================
def find_project_root(start_path: Path) -> Path:
    """현재 파일 위치에서 상위로 올라가며 pyproject.toml이 있는 프로젝트 루트를 탐색."""
    for parent in [start_path, *start_path.parents]:
        if (parent / "pyproject.toml").exists():
            return parent
    return start_path.parents[1] if len(start_path.parents) > 1 else start_path.parent


def load_dotenv_simple(env_path: Path) -> None:
    """python-dotenv 없이 프로젝트 루트의 .env 파일을 읽어 환경변수로 등록."""
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


PROJECT_ROOT = find_project_root(Path(__file__).resolve())
load_dotenv_simple(PROJECT_ROOT / ".env")

RAW_DATA_DIR = PROJECT_ROOT / "data" / "raw"
REALTIME_DATA_DIR = RAW_DATA_DIR / "realtime"     # 2026-12-03 정리: 수집 DB·로그 전용 폴더
REALTIME_DATA_DIR.mkdir(parents=True, exist_ok=True)


def _with_legacy(name: str) -> Path:
    """새 경로(data/raw/realtime/)를 쓰되, 새 경로에 파일이 없고 예전 위치(data/raw/)에 있으면 예전 위치를 계속 사용.
    운영 서버에서 수집을 끊지 않고 코드만 갱신할 수 있게 하기 위함 — 서버 파일 이동은 서비스 중지 후 별도로 수행."""
    new, old = REALTIME_DATA_DIR / name, RAW_DATA_DIR / name
    return old if (old.exists() and not new.exists()) else new

DB_PATH = _with_legacy("korail_gis_realtime.db")
LOG_PATH = _with_legacy("collector.log")


# ==============================================================================
# 2. 수집 대상 및 파라미터 설정
# ==============================================================================
KORAIL_GIS_URL = (
    "https://gis.korail.com/api/train?"
    "bbox=118.47250509164972,30.584882086821807,136.5274949083503,41.99563962366804"
)
KORAIL_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Referer": "https://gis.korail.com/korailTalk/entrance?route=main",
    "Accept": "application/json, text/plain, */*",
}

SEOUL_SUBWAY_API_KEY = os.getenv("SEOUL_SUBWAY_API_KEY", "").strip()
SUBWAY_TARGET_LINES = ["1호선", "경의중앙선"]
SUBWAY_END_INDEX = 200                  # 피크 시간대 1호선 100대 초과 대비
SUBWAY_ACTIVE_HOURS_KST = set(range(7, 23))  # 07:00 ~ 22:59 (16시간 * 30회 * 2노선 = 약 960회/일)
SUBWAY_DAILY_SAFE_LIMIT = 980           # 일일 트래픽(1,000회) 초과 방지 안전 상한

POLL_INTERVAL_SEC = 120   # 코레일·지하철 공통 수집 주기: 2분 (120초)
JITTER_SEC = 10           # 랜덤 편차: ±10초 (960회 기준 한도 내 안정 유지)
KST = timezone(timedelta(hours=9))

# 수도권 병목 축 Bounding Box (코레일 GIS용: 행신/수색 ~ 서울/용산 ~ 광명/수원 ~ 천안아산/천안)
BBOX_LAT_MIN, BBOX_LAT_MAX = 36.75, 37.65
BBOX_LON_MIN, BBOX_LON_MAX = 126.75, 127.25

# 수도권 병목 축 타깃 역 집합 (1호선·경의중앙선 태깅용)
SUBWAY_CORRIDOR_STATIONS = {
    # 경의중앙선 / 경의선 축 (행신~수색~서울/용산)
    "행신", "강매", "한국항공대", "화전", "수색", "디지털미디어시티", "가좌", "신촌",
    "서울", "서울역", "홍대입구", "서강대", "공덕", "효창공원앞", "용산",
    # 1호선 경부·광명셔틀 축 (서울~용산~금천구청~광명/수원~천안)
    "남영", "노량진", "대방", "신길", "영등포", "신도림", "구로",
    "가산디지털단지", "독산", "금천구청", "광명",
    "석수", "관악", "안양", "명학", "금정", "군포", "당정", "의왕",
    "성균관대", "화서", "수원", "세류", "병점", "서동탄", "세마", "오산대",
    "오산", "진위", "송탄", "서정리", "평택지제", "평택", "성환", "직산", "두정", "천안",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler()
    ]
)


# ==============================================================================
# 3. SQLite DB 초기화 및 일일 호출량 조회
# ==============================================================================
def init_db(db_path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL;")

    # 1) 코레일 GIS (KTX·일반열차) 테이블
    cur.execute("""
        CREATE TABLE IF NOT EXISTS train_positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collected_kst TEXT NOT NULL,
            server_timestamp TEXT,
            trn_no TEXT NOT NULL,
            trn_main_cat TEXT,
            trn_clsf TEXT,
            trn_clsf_cd TEXT,
            trn_case TEXT,
            up_dn TEXT,
            dpt_stn_nm TEXT,
            dpt_pln_dttm TEXT,
            arv_stn_nm TEXT,
            arv_pln_dttm TEXT,
            now_stn TEXT,
            next_stn TEXT,
            delay INTEGER,
            unif_delay INTEGER,
            delay_source TEXT,
            lon REAL,
            lat REAL,
            bearing REAL,
            trn_opr_cd INTEGER,
            in_target_corridor INTEGER
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_train_time
        ON train_positions (trn_no, collected_kst)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_corridor_time
        ON train_positions (in_target_corridor, collected_kst)
    """)

    # 2) 서울 열린데이터광장 (1호선·경의중앙선) 테이블
    cur.execute("""
        CREATE TABLE IF NOT EXISTS subway_positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collected_kst TEXT NOT NULL,
            subway_id TEXT,
            subway_nm TEXT NOT NULL,
            statn_id TEXT,
            statn_nm TEXT,
            train_no TEXT NOT NULL,
            train_no_norm TEXT,
            last_recptn_dt TEXT,
            recptn_dt TEXT,
            updn_line TEXT,
            statn_tid TEXT,
            statn_tnm TEXT,
            train_sttus TEXT,
            direct_at TEXT,
            lstcar_at TEXT,
            in_target_corridor INTEGER,
            is_gwangmyeong_shuttle INTEGER
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_subway_train_time
        ON subway_positions (subway_nm, train_no, collected_kst)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_subway_corridor_time
        ON subway_positions (in_target_corridor, collected_kst)
    """)

    # 3) API 호출 로그 (2026-12-03): 빈 응답·HTTP 오류·예외를 포함한 실제 호출 수 집계용
    cur.execute("""
        CREATE TABLE IF NOT EXISTS api_call_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            called_kst TEXT NOT NULL,
            collected_kst TEXT,
            api TEXT NOT NULL,          -- 'subway' | 'korail'
            target TEXT,                -- 지하철 노선명 등
            http_status INTEGER,        -- 응답 없음(예외)이면 NULL
            result_code TEXT,           -- INFO-000 / INFO-200 / 오류 코드 / EXCEPTION
            n_rows INTEGER,             -- 적재 행 수
            error TEXT
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_api_call_time
        ON api_call_log (api, called_kst)
    """)

    conn.commit()
    return conn


def log_api_call(conn: sqlite3.Connection, api: str, collected_kst: str, target: str | None = None,
                 http_status: int | None = None, result_code: str | None = None,
                 n_rows: int | None = None, error: str | None = None) -> None:
    """API 호출 1건 기록. 로그 실패가 수집을 멈추지 않도록 예외는 경고만 남김."""
    try:
        conn.execute(
            "INSERT INTO api_call_log (called_kst, collected_kst, api, target, http_status, result_code, n_rows, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"), collected_kst, api, target,
             http_status, result_code, n_rows, (error or "")[:300] or None),
        )
        conn.commit()
    except Exception as e:  # noqa: BLE001
        logging.warning(f"[로그] api_call_log 기록 실패: {e}")


def get_today_subway_api_calls(conn: sqlite3.Connection, today_str: str) -> int:
    """오늘(KST) 지하철 API 누적 호출 수.
    api_call_log 건수(빈 응답·오류 포함, 정확)와 적재된 (collected_kst, subway_nm) 배치 수(기존 방식, 과소 가능) 중 큰 값.
    배포 당일 로그 도입 이전 호출까지 보수적으로 반영하기 위함."""
    cur = conn.cursor()
    cur.execute(
        """
        SELECT COUNT(DISTINCT collected_kst || '_' || subway_nm)
        FROM subway_positions
        WHERE collected_kst LIKE ?
        """,
        (f"{today_str}%",),
    )
    row = cur.fetchone()
    legacy = int(row[0]) if row and row[0] is not None else 0
    try:
        cur.execute("SELECT COUNT(*) FROM api_call_log WHERE api = 'subway' AND called_kst LIKE ?", (f"{today_str}%",))
        logged = int(cur.fetchone()[0] or 0)
    except sqlite3.OperationalError:
        logged = 0
    return max(legacy, logged)


# ==============================================================================
# 4. 파싱 및 적재 함수
# ==============================================================================
def normalize_subway_train_no(train_no: str) -> str:
    """'0650' -> '650', 'K7022' -> '7022' 형태로 정규화하여 기준 스케줄과 조인 지원."""
    s = str(train_no).strip().upper()
    if s.startswith(("K", "S")):
        s = s[1:]
    return s.lstrip("0") or "0"


def parse_and_insert_korail(conn: sqlite3.Connection, data: dict, collected_kst: str) -> tuple[int, int]:
    server_ts = data.get("timeStamp")
    features = data.get("features", [])

    rows = []
    corridor_cnt = 0

    for feat in features:
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or [None, None]
        lon = coords[0] if len(coords) >= 2 else None
        lat = coords[1] if len(coords) >= 2 else None
        props = feat.get("properties") or {}

        in_corridor = 0
        if lat is not None and lon is not None:
            if (BBOX_LAT_MIN <= lat <= BBOX_LAT_MAX) and (BBOX_LON_MIN <= lon <= BBOX_LON_MAX):
                in_corridor = 1
                corridor_cnt += 1

        rows.append((
            collected_kst,
            server_ts,
            str(props.get("trn_no", "")).strip(),
            props.get("trn_main_cat"),
            props.get("trn_clsf"),
            props.get("trn_clsf_cd"),
            props.get("trn_case"),
            props.get("up_dn"),
            props.get("dpt_stn_nm"),
            props.get("dpt_pln_dttm"),
            props.get("arv_stn_nm"),
            props.get("arv_pln_dttm"),
            props.get("now_stn"),
            props.get("next_stn"),
            props.get("delay"),
            props.get("unif_delay"),
            props.get("delay_source"),
            lon,
            lat,
            props.get("bearing"),
            props.get("trn_opr_cd"),
            in_corridor,
        ))

    if rows:
        cur = conn.cursor()
        cur.executemany("""
            INSERT INTO train_positions (
                collected_kst, server_timestamp, trn_no, trn_main_cat, trn_clsf,
                trn_clsf_cd, trn_case, up_dn, dpt_stn_nm, dpt_pln_dttm,
                arv_stn_nm, arv_pln_dttm, now_stn, next_stn, delay,
                unif_delay, delay_source, lon, lat, bearing,
                trn_opr_cd, in_target_corridor
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, rows)
        conn.commit()

    return len(rows), corridor_cnt


def parse_and_insert_subway(conn: sqlite3.Connection, items: list[dict], collected_kst: str) -> tuple[int, int]:
    rows = []
    corridor_cnt = 0

    for item in items:
        subway_nm = str(item.get("subwayNm", "")).strip()
        statn_nm = str(item.get("statnNm", "")).strip()
        statn_tnm = str(item.get("statnTnm", "")).strip()
        train_no = str(item.get("trainNo", "")).strip()
        train_no_norm = normalize_subway_train_no(train_no)

        in_corridor = 1 if statn_nm in SUBWAY_CORRIDOR_STATIONS else 0
        if in_corridor:
            corridor_cnt += 1

        is_gm_shuttle = 1 if (
            subway_nm == "1호선"
            and (
                "광명" in statn_tnm
                or statn_nm == "광명"
                or (len(train_no_norm) == 4 and train_no_norm.startswith("70"))
            )
        ) else 0

        rows.append((
            collected_kst,
            str(item.get("subwayId", "")).strip(),
            subway_nm,
            str(item.get("statnId", "")).strip(),
            statn_nm,
            train_no,
            train_no_norm,
            str(item.get("lastRecptnDt", "")).strip(),
            str(item.get("recptnDt", "")).strip(),
            str(item.get("updnLine", "")).strip(),
            str(item.get("statnTid", "")).strip(),
            statn_tnm,
            str(item.get("trainSttus", "")).strip(),
            str(item.get("directAt", "")).strip(),
            str(item.get("lstcarAt", "")).strip(),
            in_corridor,
            is_gm_shuttle,
        ))

    if rows:
        cur = conn.cursor()
        cur.executemany("""
            INSERT INTO subway_positions (
                collected_kst, subway_id, subway_nm, statn_id, statn_nm,
                train_no, train_no_norm, last_recptn_dt, recptn_dt, updn_line,
                statn_tid, statn_tnm, train_sttus, direct_at, lstcar_at,
                in_target_corridor, is_gwangmyeong_shuttle
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, rows)
        conn.commit()

    return len(rows), corridor_cnt


# ==============================================================================
# 5. 개별 수집 실행 함수
# ==============================================================================
def collect_subway_once(
    session: requests.Session,
    conn: sqlite3.Connection,
    collected_kst: str,
    now_kst: datetime,
    daily_tracker: dict,
) -> None:
    if not SEOUL_SUBWAY_API_KEY:
        return

    today_str = now_kst.strftime("%Y-%m-%d")
    if daily_tracker["date"] != today_str:
        daily_tracker["date"] = today_str
        daily_tracker["calls"] = get_today_subway_api_calls(conn, today_str)

    if now_kst.hour not in SUBWAY_ACTIVE_HOURS_KST:
        logging.info("[지하철] 비수집 시간대(23:00~06:59) -> 호출 생략")
        return

    if daily_tracker["calls"] + len(SUBWAY_TARGET_LINES) > SUBWAY_DAILY_SAFE_LIMIT:
        logging.warning(
            f"[지하철] 일일 안전 상한 도달({daily_tracker['calls']}/{SUBWAY_DAILY_SAFE_LIMIT}회) -> 금일 호출 중단"
        )
        return

    summary_parts = []
    for line_name in SUBWAY_TARGET_LINES:
        url = (
            f"http://swopenAPI.seoul.go.kr/api/subway/"
            f"{SEOUL_SUBWAY_API_KEY}/json/realtimePosition/0/{SUBWAY_END_INDEX}/{quote(line_name)}"
        )
        status = None
        daily_tracker["calls"] += 1   # 요청 직전 집계: 타임아웃 등 예외 호출도 서버 한도에 포함될 수 있음 (보수적)
        try:
            resp = session.get(url, timeout=10)
            status = resp.status_code

            if resp.status_code != 200:
                logging.warning(f"[지하철-{line_name}] HTTP {resp.status_code}")
                log_api_call(conn, "subway", collected_kst, line_name, status, f"HTTP-{status}")
                continue

            data = resp.json()
            err = data.get("errorMessage") or {}
            code = err.get("code") or data.get("code")

            if code == "INFO-200":
                summary_parts.append(f"{line_name} 0대(운행없음)")
                log_api_call(conn, "subway", collected_kst, line_name, status, code, 0)
                continue
            if code != "INFO-000":
                msg = err.get("message") or data.get("message")
                logging.warning(f"[지하철-{line_name}] API 오류: {code} ({msg})")
                log_api_call(conn, "subway", collected_kst, line_name, status, str(code), error=str(msg))
                continue

            items = data.get("realtimePositionList", [])
            tot, corr = parse_and_insert_subway(conn, items, collected_kst)
            summary_parts.append(f"{line_name} {tot}대(타깃 {corr}대)")
            log_api_call(conn, "subway", collected_kst, line_name, status, code, tot)

        except Exception as e:
            logging.error(f"[지하철-{line_name}] 요청/파싱 오류: {e}")
            log_api_call(conn, "subway", collected_kst, line_name, status, "EXCEPTION", error=str(e))

    if summary_parts:
        logging.info(
            f"[지하철] 적재 완료 | {' / '.join(summary_parts)} "
            f"(금일 누적 {daily_tracker['calls']}/{SUBWAY_DAILY_SAFE_LIMIT}회)"
        )


# ==============================================================================
# 6. 메인 통합 수집 루프 (2분 주기 동기화)
# ==============================================================================
def run_collector():
    conn = init_db(DB_PATH)
    session = requests.Session()
    korail_errors = 0

    now_init = datetime.now(KST)
    today_init = now_init.strftime("%Y-%m-%d")
    daily_tracker = {
        "date": today_init,
        "calls": get_today_subway_api_calls(conn, today_init),
    }

    logging.info(f"프로젝트 루트: {PROJECT_ROOT}")
    logging.info(f"통합 DB 경로 : {DB_PATH}")
    logging.info(
        f"수집 주기    : 코레일(24h)·지하철(07:00~22:59) 공통 {POLL_INTERVAL_SEC}초(±{JITTER_SEC}초) 동기화"
    )
    if not SEOUL_SUBWAY_API_KEY:
        logging.warning(
            "SEOUL_SUBWAY_API_KEY가 설정되지 않아 코레일 GIS만 수집합니다. "
            "(.env 파일 또는 환경변수로 키를 설정하세요)"
        )

    try:
        while True:
            t0 = time.time()
            now_kst = datetime.now(KST)
            # 동일 사이클 내 코레일·지하철 스냅샷 타임스탬프 통일
            cycle_kst = now_kst.strftime("%Y-%m-%d %H:%M:%S")

            # (A) 코레일 GIS 수집
            try:
                resp = session.get(KORAIL_GIS_URL, headers=KORAIL_HEADERS, timeout=15)
                if resp.status_code == 200:
                    data = resp.json()
                    total_cnt, corridor_cnt = parse_and_insert_korail(conn, data, cycle_kst)
                    log_api_call(conn, "korail", cycle_kst, None, 200, "OK", total_cnt)
                    elapsed = round(time.time() - t0, 2)
                    logging.info(
                        f"[코레일] 적재 완료 | 전국 {total_cnt}대 (타깃 구간 {corridor_cnt}대) | "
                        f"server_ts={data.get('timeStamp')} | {elapsed}s"
                    )
                    korail_errors = 0
                    sleep_sec = POLL_INTERVAL_SEC + random.uniform(-JITTER_SEC, JITTER_SEC)
                elif resp.status_code in (403, 429, 500, 502, 503, 504):
                    log_api_call(conn, "korail", cycle_kst, None, resp.status_code, f"HTTP-{resp.status_code}")
                    korail_errors += 1
                    sleep_sec = min(1800, 300 * (2 ** (korail_errors - 1)))
                    logging.warning(
                        f"[코레일] HTTP {resp.status_code} (연속 {korail_errors}회) -> {sleep_sec}초 대기"
                    )
                else:
                    log_api_call(conn, "korail", cycle_kst, None, resp.status_code, f"HTTP-{resp.status_code}")
                    korail_errors += 1
                    sleep_sec = min(900, 180 * korail_errors)
                    logging.warning(f"[코레일] 예상치 못한 HTTP {resp.status_code} -> {sleep_sec}초 대기")
            except Exception as e:
                log_api_call(conn, "korail", cycle_kst, None, None, "EXCEPTION", error=str(e))
                korail_errors += 1
                sleep_sec = min(900, 120 * korail_errors)
                logging.error(f"[코레일] 요청/파싱 오류: {e} -> {sleep_sec}초 대기")

            # (B) 서울 지하철 (1호선·경의중앙선) 동기화 수집 (07:00~22:59 KST)
            collect_subway_once(session, conn, cycle_kst, now_kst, daily_tracker)

            time.sleep(max(10, sleep_sec))

    except KeyboardInterrupt:
        logging.info("사용자에 의해 통합 수집이 정상 종료되었습니다.")
    finally:
        conn.close()


if __name__ == "__main__":
    run_collector()
