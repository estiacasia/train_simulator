# -*- coding: utf-8 -*-
"""
ax-data 명령행 진입점 (pyproject.toml [project.scripts] ax-data = "ax_data.cli:main")

  ax-data master                          기준 시간표 마스터 생성 (merge_master_schedule)
  ax-data network [--source pbf] [--refresh]  OSM 선로 네트워크 구축 (build_track_network)
  ax-data clean                           실시간 DB 정제 (clean_realtime)
  ax-data validate                        조인 키 매칭률 검증 (validate_join_keys)
  ax-data join                            운행일별 조인·지연량 산출 (join_realtime_schedule)
  ax-data simulate --date YYYY-MM-DD [--scenario 파일]   DES 시뮬레이션 (simulator)
  ax-data viewer --date YYYY-MM-DD [--scenario 이름]      지도 기반 Baseline vs 시나리오 비교 뷰어 (build_viewer)
  ax-data pipeline [--date YYYY-MM-DD]    master → network → clean → validate → join (→ simulate baseline)
  ax-data collect                         실시간 수집기 실행 (OCI 서버용, 무한 루프)
  ax-data backup [--check-only|--dry-run|--print-migration]   OCI 서버 DB 백업·점검 (ops_backup)

하위 명령 뒤의 인자는 각 모듈의 `python -m ax_data.<모듈>` 인자로 그대로 전달된다.
"""

from __future__ import annotations

import runpy
import sys

COMMANDS = {
    "master": "ax_data.merge_master_schedule",
    "network": "ax_data.build_track_network",
    "clean": "ax_data.clean_realtime",
    "validate": "ax_data.validate_join_keys",
    "join": "ax_data.join_realtime_schedule",
    "simulate": "ax_data.simulator",
    "viewer": "ax_data.build_viewer",
    "collect": "ax_data.collect_korail_gis",
    "backup": "ax_data.ops_backup",
}
PIPELINE = ["master", "network", "clean", "validate", "join"]


def run_module(module: str, argv: list[str]) -> None:
    saved = sys.argv
    sys.argv = [module] + argv
    try:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    finally:
        sys.argv = saved


def usage() -> str:
    return (__doc__ or "").strip()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(usage())
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "pipeline":
        date = None
        if "--date" in rest:
            i = rest.index("--date")
            date = rest[i + 1] if i + 1 < len(rest) else None
        for step in PIPELINE:
            print(f"\n===== ax-data {step} =====", flush=True)
            run_module(COMMANDS[step], ["--source", "auto"] if step == "network" else [])
        if date:
            print(f"\n===== ax-data simulate --date {date} =====", flush=True)
            run_module(COMMANDS["simulate"], ["--date", date])
        return 0
    if cmd not in COMMANDS:
        print(f"알 수 없는 명령: {cmd}\n\n{usage()}", file=sys.stderr)
        return 2
    run_module(COMMANDS[cmd], rest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
