# -*- coding: utf-8 -*-
"""
OCI 수집 서버 DB 원클릭 백업·점검 (로드맵 6, CLAUDE.md §4.3 백업 규칙)

  ax-data backup                    서버 sqlite3.backup() → scp → 로컬 무결성·건수 검증 → 교체 → 적재 현황 리포트
  ax-data backup --check-only       로컬 data/raw/realtime/korail_gis_cloud.db 만 점검 (서버 접속 없음)
  ax-data backup --dry-run          실행할 ssh/scp 명령만 출력
  ax-data backup --print-migration  서버 수집 DB를 data/raw/realtime/ 로 옮기는 수동 절차 출력 (실행하지 않음)

접속 정보 (.env 또는 환경변수)
  OCI_HOST         서버 주소 (IP 또는 호스트명)
  OCI_USER         SSH 사용자 (예: ubuntu)
  OCI_SSH_KEY      개인키 경로 (예: C:/Users/me/.ssh/oci.key)
  OCI_PROJECT_DIR  서버의 프로젝트 루트 (예: /home/ubuntu/ax-data)
  OCI_PYTHON       서버 파이썬 (기본 python3)

안전 장치
  - 서버 DB는 WAL 모드 → 파일 복사 대신 sqlite3.backup() 스냅샷만 전송
  - 받은 파일은 무결성(ok)·행 수(기존 로컬보다 줄지 않음) 검증 후에만 교체, 기존 파일은 *.prev.db(+wal/shm)로 1세대 보관
  - 서버 DB 경로는 새 위치(data/raw/realtime/) → 예전 위치(data/raw/) 순으로 자동 감지 (수집기와 동일 규칙)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pandas as pd

from ax_data.merge_master_schedule import PROCESSED_DATA_DIR, PROJECT_ROOT, REALTIME_DATA_DIR

LOCAL_DB = REALTIME_DATA_DIR / "korail_gis_cloud.db"
REPORT_DIR = PROCESSED_DATA_DIR / "ops"
REMOTE_SNAPSHOT = "/tmp/korail_backup.db"
SERVER_DB_NAME = "korail_gis_realtime.db"
EXPECTED_KORAIL_NIGHT_GAP = ("02:00", "05:00")   # 전국 운행 0대 → INSERT 생략 (실측 02:28~04:44, CLAUDE.md §4.3)
SUBWAY_HOURS = (7, 23)                            # 07:00~22:59 수집
GAP_ALERT_MIN = 10                                # 2분 주기 기준 10분 넘는 공백 경고


# ------------------------------------------------------------------------------
# 설정
# ------------------------------------------------------------------------------
def load_env() -> dict:
    env = dict(os.environ)
    p = PROJECT_ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


def ssh_config(env: dict) -> dict:
    need = ["OCI_HOST", "OCI_USER", "OCI_SSH_KEY", "OCI_PROJECT_DIR"]
    missing = [k for k in need if not env.get(k)]
    if missing:
        raise SystemExit(f"[설정] .env 또는 환경변수에 {', '.join(missing)} 가 필요합니다 (ops_backup.py 상단 설명 참고)")
    return {"host": env["OCI_HOST"], "user": env["OCI_USER"], "key": env["OCI_SSH_KEY"],
            "proj": _unmangle_msys(env["OCI_PROJECT_DIR"]).rstrip("/"), "py": env.get("OCI_PYTHON", "python3")}


def _unmangle_msys(path: str) -> str:
    """Git Bash(MSYS)가 환경변수의 POSIX 경로를 'C:/Program Files/Git/home/...'로 바꾼 경우 서버 경로로 되돌림."""
    p = path.replace("\\", "/")
    i = p.find("/Git/")
    if len(p) > 2 and p[1] == ":" and i != -1:
        return p[i + len("/Git"):]
    return path


def _ssh_base(c: dict) -> list[str]:
    return ["ssh", "-i", c["key"], "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", f"{c['user']}@{c['host']}"]


# 서버에서 실행할 스크립트 (stdin 으로 전달 → 따옴표 이스케이프 불필요)
REMOTE_SCRIPT = r'''
import json, os, sqlite3, sys
proj, snap, name = sys.argv[1], sys.argv[2], sys.argv[3]
cands = [os.path.join(proj, "data", "raw", "realtime", name), os.path.join(proj, "data", "raw", name)]
src = next((p for p in cands if os.path.exists(p)), None)
if src is None:
    print(json.dumps({"error": "서버 DB를 찾지 못함", "candidates": cands})); sys.exit(1)
if os.path.exists(snap):
    os.remove(snap)
s = sqlite3.connect("file:" + src + "?mode=ro", uri=True)
d = sqlite3.connect(snap)
s.backup(d)
s.close()
ok = d.execute("PRAGMA integrity_check").fetchone()[0]
counts = {t: d.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
          for (t,) in d.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
last = d.execute("SELECT MAX(collected_kst) FROM train_positions").fetchone()[0]
d.close()
print(json.dumps({"source": src, "snapshot": snap, "bytes": os.path.getsize(snap), "integrity": ok,
                  "counts": counts, "last_collected_kst": last}, ensure_ascii=False))
'''


def remote_backup(c: dict, dry: bool) -> dict | None:
    cmd = _ssh_base(c) + [c["py"], "-", c["proj"], REMOTE_SNAPSHOT, SERVER_DB_NAME]
    print("[1/4] 서버 스냅샷:", " ".join(cmd), "< (원격 스크립트)")
    if dry:
        return None
    r = subprocess.run(cmd, input=REMOTE_SCRIPT, capture_output=True, text=True, encoding="utf-8", timeout=600)
    if r.returncode != 0:
        raise SystemExit(f"[서버] 실패 (code {r.returncode})\n{r.stdout}\n{r.stderr}")
    info = json.loads(r.stdout.strip().splitlines()[-1])
    if info.get("integrity") != "ok":
        raise SystemExit(f"[서버] 스냅샷 무결성 실패: {info.get('integrity')}")
    print(f"      서버 DB {info['source']} → {info['snapshot']} ({info['bytes'] / 1e6:.1f}MB, integrity ok, "
          f"마지막 수집 {info['last_collected_kst']})")
    return info


def download(c: dict, dry: bool) -> Path:
    incoming = LOCAL_DB.with_name(LOCAL_DB.name + ".incoming")
    cmd = ["scp", "-i", c["key"], "-o", "BatchMode=yes", f"{c['user']}@{c['host']}:{REMOTE_SNAPSHOT}", str(incoming)]
    print("[2/4] 다운로드:", " ".join(cmd))
    if not dry:
        subprocess.run(cmd, check=True, timeout=1800)
    return incoming


# ------------------------------------------------------------------------------
# 로컬 검증·교체
# ------------------------------------------------------------------------------
def db_counts(path: Path) -> tuple[str, dict]:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        ok = con.execute("PRAGMA integrity_check").fetchone()[0]
        tabs = [t for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return ok, {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tabs}
    finally:
        con.close()


def verify_and_replace(incoming: Path) -> None:
    print("[3/4] 로컬 검증·교체")
    ok, new = db_counts(incoming)
    if ok != "ok":
        raise SystemExit(f"      받은 파일 무결성 실패: {ok} — 기존 파일 유지 ({incoming})")
    if LOCAL_DB.exists():
        _, old = db_counts(LOCAL_DB)
        shrunk = {t: (old[t], new.get(t, 0)) for t in old if new.get(t, 0) < old[t]}
        if shrunk:
            raise SystemExit(f"      행 수 감소 {shrunk} — 서버 DB 경로·상태 확인 필요, 기존 파일 유지 ({incoming})")
        for suf in ("", "-wal", "-shm"):                 # 기존 파일은 WAL·SHM 과 함께 1세대 보관
            src = Path(str(LOCAL_DB) + suf)
            dst = Path(str(LOCAL_DB.with_name("korail_gis_cloud.prev.db")) + suf)
            if dst.exists():
                dst.unlink()
            if src.exists():
                shutil.move(src, dst)
    shutil.move(incoming, LOCAL_DB)
    # 검증 시 열면서 생긴 받은 파일의 WAL·SHM: 비어 있으면 삭제, 내용이 있으면 본 파일과 함께 이동 (데이터 유실 방지)
    for suf in ("-wal", "-shm"):
        f = Path(str(incoming) + suf)
        if not f.exists():
            continue
        target = Path(str(LOCAL_DB) + suf)
        if suf == "-wal" and f.stat().st_size > 0:
            if target.exists():
                target.unlink()
            shutil.move(f, target)
        else:
            f.unlink()
    print("      교체 완료:", ", ".join(f"{t} {n:,}" for t, n in new.items()), "(이전본: korail_gis_cloud.prev.db)")


# ------------------------------------------------------------------------------
# 적재 현황 리포트
# ------------------------------------------------------------------------------
def _gaps(ts: pd.Series, allowed=None, hours=None) -> pd.DataFrame:
    t = pd.Series(sorted(pd.to_datetime(ts.unique())))
    d = t.diff().dt.total_seconds() / 60
    g = pd.DataFrame({"from": t.shift(), "to": t, "gap_min": d}).dropna()
    g = g[g["gap_min"] > GAP_ALERT_MIN]
    if allowed:                                         # 새벽 정상 공백(같은 날 lo~hi 안에 완전히 포함) 제외
        lo, hi = allowed
        inside = ((g["from"].dt.date == g["to"].dt.date) & (g["from"].dt.strftime("%H:%M") >= lo)
                  & (g["to"].dt.strftime("%H:%M") <= hi))
        g = g[~inside]
    if hours:                                           # 수집 시간대 경계를 넘는 공백 제외
        g = g[(g["from"].dt.hour >= hours[0]) & (g["to"].dt.hour < hours[1]) & (g["from"].dt.date == g["to"].dt.date)]
    return g


def report(path: Path = LOCAL_DB, days: int = 14) -> Path:
    print("[4/4] 적재 현황 리포트")
    ok, counts = db_counts(path)
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    lines = [f"DB: {path} ({path.stat().st_size / 1e6:.1f}MB)", f"integrity_check: {ok}",
             "테이블 행 수: " + ", ".join(f"{t} {n:,}" for t, n in counts.items()), ""]
    k = pd.read_sql("SELECT collected_kst, in_target_corridor FROM train_positions", con)
    s = pd.read_sql("SELECT collected_kst, subway_nm FROM subway_positions", con)
    for name, x in (("train_positions", k), ("subway_positions", s)):
        lines.append(f"{name}: {x['collected_kst'].min()} ~ {x['collected_kst'].max()}")
    k["day"] = k["collected_kst"].str[:10]
    s["day"] = s["collected_kst"].str[:10]
    daily = pd.DataFrame({
        "코레일_행": k.groupby("day").size(),
        "코레일_스냅샷": k.groupby("day")["collected_kst"].nunique(),
        "코레일_타깃구간_행": k.groupby("day")["in_target_corridor"].sum(),
        "지하철_행": s.groupby("day").size(),
        "지하철_배치": s.groupby("day").apply(lambda x: x[["collected_kst", "subway_nm"]].drop_duplicates().shape[0]),
    }).fillna(0).astype(int).tail(days)
    if "api_call_log" in counts:
        a = pd.read_sql("SELECT substr(called_kst,1,10) day, api, result_code FROM api_call_log", con)
        if len(a):
            sub = a[a["api"] == "subway"]
            daily["지하철_API호출"] = sub.groupby("day").size().reindex(daily.index).fillna(0).astype(int)
            daily["지하철_오류·예외"] = sub[~sub["result_code"].isin(["INFO-000", "INFO-200"])].groupby("day").size() \
                .reindex(daily.index).fillna(0).astype(int)
    con.close()
    lines += ["", f"[일자별 적재 (최근 {days}일)]", daily.to_string(), ""]
    kg = _gaps(k["collected_kst"], allowed=EXPECTED_KORAIL_NIGHT_GAP)
    sg = _gaps(s["collected_kst"], hours=SUBWAY_HOURS)
    lines.append(f"[수집 공백 > {GAP_ALERT_MIN}분] 코레일 {len(kg)}건 (새벽 {EXPECTED_KORAIL_NIGHT_GAP[0]}~{EXPECTED_KORAIL_NIGHT_GAP[1]} 정상 공백 제외), "
                 f"지하철 {len(sg)}건 (07~23시 내)")
    for name, g in (("코레일", kg), ("지하철", sg)):
        for r in g.sort_values("gap_min", ascending=False).head(10).itertuples():
            lines.append(f"  {name}: {r._1} → {r.to} ({r.gap_min:.0f}분)")
    text = "\n".join(lines)
    print(text)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    out = REPORT_DIR / f"backup_report_{stamp}.txt"
    out.write_text(text, encoding="utf-8")
    daily.to_csv(REPORT_DIR / f"backup_daily_{stamp}.csv", encoding="utf-8-sig")
    print(f"→ {out}")
    return out


MIGRATION_STEPS = """서버 수집 DB를 data/raw/realtime/ 로 옮기는 절차 (서버에서 수동 실행, 수집 약 1분 중단)
  cd $OCI_PROJECT_DIR
  sudo systemctl stop korail-collector.service
  mkdir -p data/raw/realtime
  mv data/raw/korail_gis_realtime.db data/raw/korail_gis_realtime.db-wal data/raw/korail_gis_realtime.db-shm data/raw/realtime/ 2>/dev/null
  mv data/raw/collector.log data/raw/realtime/ 2>/dev/null
  python3 -c "import sqlite3;print(sqlite3.connect('data/raw/realtime/korail_gis_realtime.db').execute('PRAGMA integrity_check').fetchone())"
  git pull                       # 새 경로를 쓰는 수집기 코드 (예전 위치 호환 포함)
  sudo systemctl start korail-collector.service
  journalctl -u korail-collector.service -n 20   # '통합 DB 경로 : .../data/raw/realtime/...' 확인
※ -wal 파일은 반드시 DB와 함께 옮길 것 (서비스 중지 상태에서). 옮기지 않아도 수집기는 예전 위치를 계속 사용함."""


def main() -> None:
    ap = argparse.ArgumentParser(description="OCI 수집 서버 DB 백업·점검")
    ap.add_argument("--check-only", action="store_true", help="로컬 DB만 점검")
    ap.add_argument("--dry-run", action="store_true", help="ssh/scp 명령만 출력")
    ap.add_argument("--print-migration", action="store_true", help="서버 DB 경로 이전 절차 출력")
    ap.add_argument("--days", type=int, default=14, help="리포트 일자 수")
    a = ap.parse_args()
    if a.print_migration:
        print(MIGRATION_STEPS)
        return
    if a.check_only:
        report(LOCAL_DB, a.days)
        return
    c = ssh_config(load_env())
    remote_backup(c, a.dry_run)
    incoming = download(c, a.dry_run)
    if a.dry_run:
        print("[3/4] (dry-run) 검증·교체 생략\n[4/4] (dry-run) 리포트 생략")
        return
    verify_and_replace(incoming)
    report(LOCAL_DB, a.days)


if __name__ == "__main__":
    main()
