# CLAUDE.md — ax-data (수도권 철도 병목 구간 지연 분석 및 저감 시뮬레이터)

## 1. 프로젝트 개요 및 목적
- **프로젝트명:** `ax-data` (원격 저장소: `train_simulator`, 로컬 경로: `C:\work\ax-data`)
- **대상 구간:** 수도권 철도 병목 축 (**행신/수색 ~ 서울/용산 ~ 구로/금천구청 ~ 광명/수원 ~ 천안아산/천안**)
- **핵심 목적:** 병목 구간을 공유하는 KTX·일반열차·화물열차·광역전철(1호선, 경의중앙선)의 정적 시간표와 24시간 실시간 운행 위치 데이터를 결합하여, **지연 발생·전파 패턴을 규명하고 실질적인 지연시간 저감 방안을 검증하는 의사결정 지원 시뮬레이터**를 구축한다.
- **실질적 기대효과:**
  1. 병목 구간 내 연쇄 지연(도미노 현상)을 유발하는 핵심 시간대·구간·열차 종별 조합 식별
  2. 시간표(다이아) 미세 조정(±2~3분), 대피역(안양·수원 등) 추월·대피 순서 변경, 돌발 지연(5~15분) 발생 시 관제 우선순위 조정 등 **What-If 개입 시나리오별 지연 저감 효과 사전 정량화**
  3. 개입 전후의 **총 누적 지연시간(분) 절감량, 병목 구간 정시율 개선폭, 선로 시격(Headway) 여유도** 등 실측 데이터 기반의 정량 KPI 산출

---

## 2. 개발 환경 및 실행 규칙
- **OS / 런타임:** Windows 11, Python 3.12
- **패키지 매니저:** `uv` (가상환경 `.venv` 사용, 모든 파이썬 실행은 `uv run python ...` 기준)
- **실행 진입점:** `uv run ax-data <master|network|clean|validate|join|simulate|viewer|pipeline|collect|backup>` (`src/ax_data/cli.py`, 각 명령은 `python -m ax_data.<모듈>`과 동일)
- **테스트:** `uv run pytest` (`tests/`, data/processed 없으면 회귀 테스트 자동 건너뜀, `-m "not slow"`로 시뮬레이션 회귀 제외). 코드 수정 후 반드시 실행하고, 모델·가정 변경으로 Baseline KPI가 의도적으로 바뀌면 `tests/test_regression.py` 기준값을 함께 갱신할 것
- **데이터베이스:** SQLite3 (WAL 모드)
- **Git push:** 사내 인터넷망에서는 GitHub push가 403으로 차단됨(인증 문제 아님) → 외부망으로 전환 후 push
- **코드 작성 원칙:**
  - `src/ax_data/` 하위에 모듈화하여 작성하고, 탐색적 분석은 `notebooks/` 활용
  - `data/raw/` 원본 파일 및 실시간 DB(`realtime/korail_gis_cloud.db`)는 절대 직접 수정(UPDATE/DELETE)하지 않고 읽기 전용으로 취급
  - 원본 경로는 `merge_master_schedule.py`의 `TIMETABLE_DIR`·`REALTIME_DATA_DIR`·`OSM_RAW_DIR`·`REFERENCE_DIR` 상수를 사용할 것
  - 전처리 산출물 및 시뮬레이션 결과는 `data/processed/` 하위에 저장

---

## 3. 디렉터리 구조 및 데이터 명세

```text
ax-data/
├── config/
│   ├── track_assignment_rules.csv     # 계통코드 × 구간 → 선로코드 규칙 (시뮬레이터 Router 단일 원천, 근거·확신도·가정ID)
│   ├── calendar_events.toml           # 운행 이벤트 달력 (파업·기상특보·임시다이아·임시공휴일 기간, 운행이벤트 컬럼 원천)
│   ├── sim_params.toml                # 시뮬레이터 파라미터 (블록·시격·역 용량·우선순위·회복운전·속도·분기점·KPI 정시 기준)
│   └── scenarios/                     # What-If 시나리오 TOML (delays·schedule_shifts·overtakes·route_rules·params_override)
├── data/                              # (Git 추적 제외)
│   ├── raw/                           # 원본 — 읽기 전용 (2026-12-03 성격별 폴더로 정리)
│   │   ├── timetable/                 # 정적 시간표 원본
│   │   │   ├── ktx시간표.xlsx           # 가로형, 시트별 좌·우 하행/상행 블록, '비고'=운행요일
│   │   │   ├── 일반열차시간표.xlsx       # 세로형 블록, '비 고' 행=운행요일 (빈칸=매일)
│   │   │   ├── 1호선평일_0901.xlsx / 1호선휴일_0901.xlsx      # 역 행=도착, 다음 무라벨 행=출발 (휴일=토·일·공휴일)
│   │   │   ├── 경의중앙선평일_0901.xlsx / 경의중앙선휴일_0901.xlsx  # 동일 구조, 'ITX청춘' 시트 포함
│   │   │   └── 한국철도공사_화물열차운행 시간표_20250414.csv   # 역별 행, '운행요일' 컬럼
│   │   ├── realtime/                  # 실시간 수집
│   │   │   ├── korail_gis_cloud.db    # [메인 분석용] OCI 서버 안전 백업 DB (ax-data backup으로 갱신, Git 제외)
│   │   │   ├── korail_gis_cloud.prev.db # 직전 백업본 (교체 시 자동 보관, Git 제외)
│   │   │   ├── korail_gis_realtime.db # 로컬 테스트용 DB (수집기 기본 적재 경로, Git 제외)
│   │   │   └── collector.log          # (Git 제외)
│   │   ├── osm/
│   │   │   ├── south-korea-YYYYMMDD.osm.pbf (+ .md5)  # Geofabrik 대한민국 OSM 추출본 (선로 네트워크 원천, Git 제외)
│   │   │   └── tiles/                 # (대안) Overpass 구역별 응답 캐시
│   │   └── reference/
│   │       └── llm_track_diagrams/    # 외부 LLM 생성 배선 도식 스크린샷 (1차 자료 아님)
│   └── processed/
│       ├── 병목구간_통합시각표_광역및일반열차_병합본.csv  # 1호선·경의중앙선·일반열차 원본 직접 파싱 결과 (merge_master_schedule.build_base_from_raw)
│       ├── 병목구간_기준스케줄_마스터_완성본.csv          # 기준 시간표 마스터 (merge_master_schedule.py)
│       ├── realtime_korail_corridor_clean.{parquet,csv}  # 코레일 GIS 정제본 (clean_realtime.py)
│       ├── realtime_subway_corridor_clean.{parquet,csv}  # 지하철 정제본
│       ├── delay_events_korail.{parquet,csv}             # 코레일 열차×역 지연 이벤트 (join_realtime_schedule.py)
│       ├── delay_events_subway.{parquet,csv}             # 지하철 열차×역 지연 이벤트
│       ├── join_validation/                              # 조인 키 검증·제외 열차 리포트 CSV
│       ├── simulation/<YYYYMMDD>_<시나리오>/              # 시뮬레이션 결과 (simulator.py)
│       │   ├── train_events.{parquet,csv}                # 열차×역 계획/모의 도착·출발·지연
│       │   ├── train_summary.csv / skipped_trains.csv / kpi.json / kpi_headway.csv / kpi_delay_by_station_hour.csv
│       │   └── compare_vs_baseline.csv / compare_by_station.csv (시나리오 실행 시)
│       ├── viewer/<YYYYMMDD>_<시나리오>/                  # 지도 비교 뷰어 (build_viewer.py)
│       │   ├── index.html / viewer_data.js                 # MapLibre 뷰어 + 역·구간 Polyline·열차별 역 시각 데이터
│       │   └── segment_delay_compare.csv                   # 역 간 구간별 1일 지연 합 Baseline vs 시나리오
│       ├── ops/                                          # 백업·적재 현황 리포트 (backup_report_*.txt, backup_daily_*.csv)
│       ├── imagery_checks/                               # 위성사진+OSM 오버레이 판독 이미지 (Esri, 재배포 금지)
│       └── track_network/                                # 선로 네트워크 (build_track_network.py)
│           ├── railway_tracks.geojson                    # 선로 way LineString (track_code·direction·maxspeed)
│           ├── track_edges.csv                           # 그래프 간선 (OSM 노드 간)
│           ├── stations.csv / stations_coords.json       # 역 좌표·서울기점 km·승강장 선로
│           ├── station_platforms.csv                     # 승강장 × 선로코드 × 방향
│           ├── crossovers.csv                            # 건넘선 위치·연결 선로
│           ├── osm_corridor_extract.json                 # PBF 추출 캐시
│           └── build_report.txt
├── docs/
│   └── ASSUMPTIONS_AND_LIMITATIONS.md  # 추정·보간·가정 목록 (R/S/D/T/V ID) 및 내부 데이터 보완 방안
├── notebooks/
├── src/
│   └── ax_data/
│       ├── __init__.py
│       ├── cli.py                     # ax-data 명령행 진입점 (하위 명령 → 각 모듈)
│       ├── collect_korail_gis.py      # 코레일 GIS + 서울 지하철 실시간 수집기 (OCI 서버 가동)
│       ├── merge_master_schedule.py   # 정적 시간표 통합 → 마스터 스케줄 생성
│       ├── service_calendar.py        # 운행요일·공휴일(holidays 패키지)·운행 이벤트 판정 (runs_on, is_holiday, event_label)
│       ├── clean_realtime.py          # 실시간 DB 정제 (읽기 전용 접속)
│       ├── validate_join_keys.py      # 실시간 ↔ 마스터 조인 키 매칭률 검증
│       ├── join_realtime_schedule.py  # 운행일별 조인 및 역별 지연량 산출
│       ├── build_track_network.py     # OSM 기반 선로 네트워크 구축
│       ├── simulator.py               # SimPy DES 시뮬레이터 (Baseline·시나리오 비교)
│       ├── build_viewer.py            # 지도 기반 1일 비교 뷰어 생성 (ax-data viewer)
│       ├── viewer_template.html       # 뷰어 HTML 템플릿 (MapLibre GL, OpenFreeMap 배경지도)
│       └── ops_backup.py              # OCI 서버 DB 원클릭 백업·점검 (ax-data backup)
├── tests/                             # pytest: 운행요일·파서·자정 넘김·중련·라우팅·시나리오 단위 + Baseline KPI 회귀
├── README.md
├── .env                               # SEOUL_SUBWAY_API_KEY, OCI_HOST·OCI_USER·OCI_SSH_KEY·OCI_PROJECT_DIR(백업용) (Git 추적 제외)
├── CLAUDE.md
└── pyproject.toml                     # 의존성: pandas, pyarrow, openpyxl, osmium, simpy, holidays, requests 등 (dev: pytest)
```

### 3.1 주요 산출물 스키마
- **마스터 스케줄** (`병목구간_기준스케줄_마스터_완성본.csv`): `시간표유형`(매일/평일/토요일/휴일/요일지정), `운행요일`(예: `금토일`, 항상 월화수목금토일 순), `공휴일운행`(Y/N/요일준용), `운행요일_원문`, `노선군`, `시트명`, `상하행`, `열차번호`, `시발역_표준`, `종착역_표준`, `운행순서`, `표준역명`, `역명_원본`, `정차구분`(정차/무정차통과/무정차통과(보간)/시발·기점출발/종착), `도착시각`, `출발또는통과시각`, `정차시간_초`, `구간분류`
  - 특정 날짜의 유효 행은 반드시 `service_calendar.runs_on(master, date)`로 거를 것 (`요일구분` 컬럼은 폐지됨)
  - 같은 날 `(노선군, 열차번호, 표준역명)`은 유일 (생성 시 점검)
  - 노선군: 1호선, 경의중앙선, 고속열차(KTX/KTX-산천/KTX-이음/KTX-청룡), 일반열차(ITX-새마을/ITX-마음/ITX-청춘/무궁화/새마을), 화물열차
- **정제 실시간**: 원본 컬럼 + `service_date`(03시 이전은 전일), `요일`, `공휴일`, `요일구분`(평일/토요일/휴일, 참고용), `운행이벤트`(calendar_events, 빈 값 = 미등록), `trn_no_norm`/`train_no_norm`, `now_stn_std`·`next_stn_std`·`statn_nm_std`(표준역명). 코레일 정제본은 `is_preparing`(운행 준비중, 역명 비움) 행을 포함하므로 운행 분석 시 `~is_preparing`으로 거를 것
- **지연 이벤트**: 코레일 = 열차×역 1행 (`obs_quality`: bracketed/first_seen/gap_gt_5min, `bracket_from_preparing`, `est_delay_dep_min`, `est_delay_arr_min`, `reported_delay_min`, `delay_valid`, `delay_band`, `outlier_type`(오매칭의심/대지연), `is_outlier`(=오매칭의심, 통계 제외), `운행이벤트`). 지하철 = 열차×역 1행 (`recptn_dt_진입/도착/출발`, `arr_delay_min`, `dep_delay_min`, `delay_min`, `outlier_type`, `is_outlier`, `운행이벤트`)
- **선로 네트워크 선로코드**: `GB1` 경부1선(KTX·일반·화물, 구로 이남 급행), `GB2` 경부2선(1호선 완행, 서울 지하 직결), `GB3` 경부3선(서울~구로, 용산~구로 경인급행), `GU` 경의선, `HSL` 경부고속선, `SHL` 시흥연결선, `L1U` 서울 지하 1호선. `direction` = 하행/상행 (좌측통행 가정, T-09). 서울~구로는 선로별 배치, 구로 이남은 방향별 배치(GB2하|GB1하|GB1상|GB2상)
- **서울기점 km**: 행신(−15.1) —경의선— 서울(0) —경부1선— 천안(95.8) 기준선 투영값 (OSM 측정, 공식 철도거리표 아님, T-10)
- **시뮬레이션** (`uv run python -m ax_data.simulator --date YYYY-MM-DD [--scenario config/scenarios/x.toml]`): `train_events`의 `계통`(KTX_HSL/KTX_GB1/GEN/FRT/L1_GB_LOC/L1_GB_EXP/L1_GI_LOC/L1_GI_EXP/L1_SEOUL_EXP/L1_GM_SHUTTLE), `보간`(통과시각 보간 지점), `대피전환`(T-17), `plan_*`/`sim_*`, `arr_delay_min`/`dep_delay_min`. Baseline은 잔여 충돌이 있으므로(docs §7) 시나리오는 Baseline 대비 차이로 해석. KPI: 종별 정시율(`[kpi.on_time_min]`), 선로별 시격 하위10% 여유·여유 1분 미만 비율, 역×시간대 지연 증가량. 시나리오 스키마는 `simulator.load_scenario` docstring 참고

---

## 4. 실시간 수집 데이터 스키마 및 클라우드 운영 정보

### 4.1 수집 파이프라인 (`src/ax_data/collect_korail_gis.py`)
- **운영 서버:** OCI 오사카 리전 `VM.Standard.E2.1.Micro` (Ubuntu 24.04, RAM 1GB + Swap 2GB, KST)
- **서비스 관리:** `systemd` (`korail-collector.service`)로 24/7 무인 자동 가동 및 재부팅 시 자동 복구
- **수집 주기:** 120초(±10초 지터) 공통 사이클 타임스탬프(`collected_kst`)로 코레일·지하철 스냅샷 동기화

### 4.2 SQLite 테이블 구조 (`data/raw/realtime/korail_gis_cloud.db`)
1. **`train_positions` (코레일 GIS — KTX·일반열차, 24시간 수집)**
   - 주요 컬럼: `collected_kst`, `server_timestamp`, `trn_no`, `trn_main_cat`, `trn_clsf`, `trn_clsf_cd`, `trn_case`, `up_dn`, `dpt_stn_nm`, `dpt_pln_dttm`, `arv_stn_nm`, `arv_pln_dttm`, `now_stn`, `next_stn`, `delay`, `unif_delay`, `delay_source`, `lon`, `lat`, `bearing`, `trn_opr_cd`, `in_target_corridor`
   - `in_target_corridor = 1`: 위도 `36.75 ~ 37.65`, 경도 `126.75 ~ 127.25`
2. **`subway_positions` (서울 열린데이터광장 — 1호선·경의중앙선, 07:00~22:59 KST, 일 상한 980회)**
   - 주요 컬럼: `collected_kst`, `subway_id`, `subway_nm`, `statn_id`, `statn_nm`, `train_no`, `train_no_norm`, `last_recptn_dt`, `recptn_dt`, `updn_line`, `statn_tid`, `statn_tnm`, `train_sttus`, `direct_at`, `lstcar_at`, `in_target_corridor`, `is_gwangmyeong_shuttle`
   - `train_no_norm`: 선행 `K`/`S` 및 앞자리 `0`을 제거한 정규화 열차번호 (마스터 스케줄 조인 키)
3. **`api_call_log` (2026-12-03 추가, 서버 배포 후 적재)** — `called_kst`, `collected_kst`, `api`(subway/korail), `target`, `http_status`, `result_code`(INFO-000/INFO-200/오류/EXCEPTION), `n_rows`, `error`. 지하철 일일 호출 수 = 이 로그 건수와 적재 배치 수 중 큰 값

### 4.3 데이터 전처리 시 필수 주의사항 (실측 DB 교차검증 결과)
- **지하철 스냅샷 중복 제거 필수:** 서울시 API 특성상 동일 `(collected_kst, subway_nm, train_no)`에 서로 다른 `recptn_dt`가 2건씩 내려오는 경우가 존재함 → 분석·조인 전 `(collected_kst, subway_nm, train_no)` 기준 **최신 `recptn_dt` 1건만 유지**할 것.
- **코레일 `delay` 결측 처리:** `delay IS NULL` 행의 대다수는 `now_stn = '운행 준비중'` 열차이므로 실운행 지연 분석 시 제외할 것. 정제본은 준비중 행을 `is_preparing`으로 보존해 시발역 출발 시각 브래킷에만 사용함(R-05).
- **새벽 수집 공백:** 약 `02:40 ~ 04:45 KST` 구간은 전국 운행 열차가 0대여서 `INSERT`가 생략되는 정상 패턴임.
- **DB 백업 규칙:** `uv run ax-data backup` 사용 (서버 `sqlite3.backup()` → `scp` → 로컬 무결성·행 수 검증 → 교체(이전본 `*.prev.db` 보관) → 적재 현황·수집 공백 리포트 `data/processed/ops/`). 정상 공백 허용창: 코레일 02:00~05:00, 지하철 07~23시 외 (그 밖의 10분 초과 공백만 경고). `--check-only`(로컬 점검), `--dry-run`, `--print-migration`(서버 DB 경로 이전 절차). 서버 DB가 SQLite WAL 모드이므로 단순 `scp` 금지. 반드시 서버에서 Python `sqlite3.backup()`으로 `/tmp/korail_backup.db` 스냅샷을 생성한 뒤 로컬 `data/raw/realtime/korail_gis_cloud.db`로 복사할 것.
- **수집 DB Git 제외(2026-12-03):** `data/**/*.db`는 `.gitignore` 대상 (GitHub 용량 한도, 사내 데이터 정리 대상 아님). DB 유실 시 `ax-data backup`으로 서버에서 다시 받을 것. 예전에 push한 22MB 버전만 저장소 이력에 남아 있음.
- **수집기 경로 전환(2026-12-03):** 수집기 기본 적재 경로가 `data/raw/realtime/`로 바뀜. 서버에 새 코드를 배포해도 새 경로에 DB가 없고 예전 위치(`data/raw/korail_gis_realtime.db`)에 있으면 예전 위치를 계속 사용함. 서버 파일을 옮기려면 `korail-collector.service`를 중지한 뒤 DB·`-wal`·`-shm`·로그를 함께 `data/raw/realtime/`로 이동하고 재시작할 것.

---

## 5. 현재까지 완료된 작업 (2026-12-03 기준)
> 상세 수치·검증 기록은 `docs/ASSUMPTIONS_AND_LIMITATIONS.md` §6~§7, 브랜치 `feat/realtime-clean-join` 참고

1. **실시간 수집·운영:** 코레일 GIS + 서울 지하철 통합 수집기(`collect_korail_gis.py`, 일 980회 상한 방어), OCI `systemd` 24/7 가동, 백업본 무결성·2분 주기 동기화 검증
2. **기준 시간표 마스터** (`merge_master_schedule.py`)
   - 원본 엑셀(1호선·경의중앙선·일반열차·KTX)과 화물 CSV를 **직접 파싱** (생성 스크립트 없던 병합본 의존 제거, 예전 계획 시각과 정차·통과역 15,463곳 일치)
   - 운행요일 체계(`시간표유형`·`운행요일`·`공휴일운행`) + `service_calendar.runs_on()` — '금토일' 열차 평일 혼입 오류 수정
   - 1호선 경인·경인급행 보강, ITX-청춘 재분류, 일반열차 정차시간 보정, 무정차 직행 KTX 통과시각 보간(서울·용산↔광명 기준 운행시간), 거리 기준 OSM 통일
3. **실시간 정제·조인·지연량** (`clean_realtime.py`, `validate_join_keys.py`, `join_realtime_schedule.py`)
   - 지하철 중복 제거·타깃 구간 정제, 운행일별 유효 시간표 조인 (1호선·경의중앙선 열차번호 매칭 100%)
   - 코레일 역 통과 시각 추정(공식 delay 대비 상관 0.95, MAE 1.7분), 지하철 `recptn_dt` 기반 역별 지연
4. **선로 네트워크** (`build_track_network.py`): Geofabrik PBF에서 선로코드(GB1/GB2/GB3/GU/HSL/SHL/L1U)·좌측통행 방향·건넘선·승강장·서울기점 km 산출. Gemini 답변·공식 자료(철도통계연보)·위성사진으로 교차검증(§6.1~6.4)
5. **DES 시뮬레이터** (`simulator.py`, `config/sim_params.toml`, `config/track_assignment_rules.csv`)
   - 블록·최소 시격·역 정차선 용량·분기점 경합·중련 병합·등급 우선순위(KTX > ITX > 새마을·무궁화 > 1호선 급행 > 완행 > 화물, `[dispatch.priority_by_group]`)·출발 순서 유지 규칙
   - 시나리오(지연 저감 수단): 지연 주입·시간표 이동(`schedule_shifts`)·대피/선발 지정(`overtakes`)·선로 배정 덮어쓰기(`route_rules`)·파라미터 덮어쓰기(우선순위표·추월 규칙·시격·역 용량·회복 운전, `params_override`)
   - KPI: 최종 지연 합, 종별 정시율, 선로별 시격 여유도, 역×시간대 지연 증가, Baseline 비교
   - 2026-12-01 Baseline: 1,205편, 최종지연 합 1,630.5분(일반열차 세분화 후, §7.6), 1호선 완행·경인급행 거의 완전 재현, 잔여 충돌은 공개 시간표의 도착·통과시각 부재가 주원인(§7.3)
6. **데이터 파이프라인 보완:** 운행 준비중 브래킷(출발 추정 상한값 이벤트 240→67건), 운행 이벤트 달력 구조, 이상치 오매칭의심/대지연 분리, 공휴일 자동 판정, 수집기 API 호출 로그
7. **운영 자동화:** `ax-data backup` 원클릭 백업·점검 (서버 스냅샷·검증·교체, 일자별 적재·수집 공백 리포트). 2026-12-03 실제 서버 백업 1회 성공 (58MB, 무결성 ok, 코레일 144,726행·지하철 95,248행, 12/2 스냅샷 653회·지하철 배치 956회)
8. **엔지니어링 정비:** `ax-data` CLI, README, pytest 38개(단위 + Baseline KPI 회귀), 누락 의존성(`requests`) 보완
9. **1일 비교 뷰어 — 노선도·지도** (`build_viewer.py`, `ax-data viewer`): 상단 토글로 노선도(스키매틱)/지도 전환, Baseline·시나리오 동기화 배속 재생, 진행 방향 화살표·지연 단계(정시/경미/심각) 색상, 구간별 1일 지연·감소량 히트맵, 1일·현재 시각 KPI, 열차·구간 팝업. 역 간 경로 175개 모두 OSM 선로 경로(직선 대체 0, T-23)
10. **문서·운영 정비:** 가정·한계 목록(`docs/ASSUMPTIONS_AND_LIMITATIONS.md`, R/S/D/T/V ID), 데이터 유실 복구(§7.5), `data/` 임시 Git 백업(수집 DB는 제외), `data/raw` 성격별 폴더 정리

---

## 6. 향후 작업 로드맵 (우선순위 순)
1. **[대기] 평시 데이터 적재 후 실측 지연 전파 분석** — 수집 1주~1개월 지속 중
   - 파업 종료 후 사용자가 기간을 알려주면 운행일별 `운행상황`(파업/정상) 컬럼 설정 (먼저 구현하지 않음)
   - 시간대별(첨두/비첨두)·구간별 선행-후속 열차 지연 전파 계수, 병목 취약 지점 도출
2. **[대기] 실측 기반 시뮬레이터 보정·재현**
   - 실측 지연을 열차 진입 지연으로 넣어 실제 1일 재현, `min_headway_s`·`recovery`·`dispatch` 보정
   - 회복 운전 등 정책 시나리오는 같은 설정의 Baseline과 비교(T-22)
   - **보류(사용자 결정 2026-12-03):** 같은 등급 안에서 지연이 긴 열차 우선(`[dispatch] tiebreak = "delay"` 같은 옵션) — 현재는 계획 출발 순서·선착순, 실측 보정 시 재검토
3. **데이터 파이프라인 보완 — 완료(2026-12-03)**: 운행 준비중 브래킷(R-05), `calendar_events.toml`·`운행이벤트` 컬럼(R-09, 파업 기간은 미등록), 이상치 오매칭의심/대지연 분리(D-05), 공휴일 자동화(S-09), 수집기 `api_call_log`(R-11)
   - **남은 일:** 파업 기간 확정 시 `calendar_events.toml` 등록
   - **보류:** 수집기 변경분 OCI 서버 배포 — 현재 수집 유지를 위해 배포하지 않음 (배포 전까지 `api_call_log` 미적재, 지하철 호출 수는 적재 배치 수로 대체)
4. **시뮬레이터 정밀도 (1차 자료 필요 항목 포함)**
   - 구로 경인선 평면교차, 건넘선 그래프 경로·분기기 위치 반영(T-19)
   - 정보공개청구로 정거장 배선약도·열차운전시행세칙 확보 시 승강장 배치·제한속도·시격 교체(V-01·V-04·T-05)
   - 우선순위표 공식화: 현재 KTX > ITX > 새마을·무궁화 > 1호선 급행 > 완행 > 화물은 가정(T-18), 화물 위치 포함 운전취급규정 확인 필요
   - 시나리오 수단 확장 후보: 운행 취소·단축 운행, 정차역 생략(무정차 전환), 개입 조합 자동 탐색
5. **1일 비교 뷰어(노선도·지도) — 완료(2026-12-03)** (§6.1)
   - **후속:** 비교 기준 시나리오 선택(`--base`, 예: peak_delay vs recovery로 회복 운전 순효과), 실측 지연(`delay_events_*`) 재생 레이어, 역×시간대 지연 증가(`kpi_delay_by_station_hour.csv`) 차트, 시나리오 3개 이상 동시 비교
6. **운영 자동화 — 완료(2026-12-03)**: `ax-data backup` (서버 스냅샷·전송·검증·교체·리포트), `.env` OCI 접속 설정, 실제 서버 백업 1회 성공
   - **필요 시:** 주기적으로 `uv run ax-data backup` 실행해 로컬 DB 갱신, 서버 수집 DB 경로 이전은 `ax-data backup --print-migration` 절차로 수동 진행
7. **엔지니어링 정비 — 완료(2026-12-03)**: `requests`·`holidays` 의존성, `ax-data` CLI(`ax_data.cli:main`), `README.md`, `tests/` 38개(pytest)
8. **보안 정책 예외 처리 후:** `.gitignore`의 `data/` 제외 원복(현재 임시 백업 중, 공개 저장소. 수집 DB `*.db`는 이미 제외)

### 6.1 1일 비교 뷰어 (노선도·지도, 시뮬레이터 UI) — 완료(2026-12-03)
- **실행:** `uv run ax-data simulate ...`로 Baseline·시나리오 결과를 만든 뒤 `uv run ax-data viewer --date 2026-12-01 [--scenario example_recovery]` → `data/processed/viewer/<날짜>_<시나리오>/index.html` 브라우저로 열기 (배경지도·MapLibre만 인터넷 필요). `simulate`는 뷰어를 자동 생성하지 않음
- **비교 기준:** 항상 같은 날짜 Baseline(지연 주입 없음, 잔여 충돌 지연 포함) 대비. `example_recovery`는 돌발 지연 + 지연 열차 전체 회복 운전이므로 Baseline 대비 차이에 두 효과가 섞임(T-22)
- **데이터 방식:** 타임스텝 위치를 미리 펼치지 않고 역 간 구간 Polyline(OSM 선로 경로) + 열차별 역 모의 도착·출발 시각만 `viewer_data.js`로 내보내고, 브라우저가 시각별 `(lat, lon, bearing)`을 보간 (1,205편 1.1~1.6MB)
- **보기 전환(상단 토글):** 노선도(역 순번 등간격 개념도, 선로·방향별 평행선 GB1/GB2/GB3/GU/HSL/SHL, 위 Baseline·아래 시나리오, 가로 확대·이동) / 지도(MapLibre, 좌 Baseline·우 시나리오). 노선도 배치는 `build_viewer.SCHEMATIC_*` 상수
- **기능:** 05:00부터 30~600배속 재생, Baseline/시나리오 지도 이동·시각 동기화, 진행 방향 화살표·지연 단계 색상(정시 1분 미만 / 경미 / 심각 = `[kpi.on_time_min]` 종별 기준 이상), 노선군 필터, 구간별 1일 지연 히트맵(Baseline 패널 = 구간 지연 합, 시나리오 패널 = 감소량 색상·굵기, 클릭 팝업, 노선도·지도 공통), 1일 KPI·종별 정시율·현재 운행 지연 요약, 역별 지연 변화(`compare_by_station.csv`)
- **URL 해시:** `#view=sch|map&t=08:10&heat=1&center=lon,lat&zoom=12&speed=120&play=1`
- **한계:** 역 간 등속 보간·최단경로 진로(T-23), 시각화 전용으로 KPI 계산에는 영향 없음

---

## 7. CLI 에이전트 작업 시작 지침
- 새로운 분석·전처리·시뮬레이션 코드를 작성하기 전에 반드시 아래 파일을 먼저 확인해 정확한 파일명과 컬럼 스키마를 파악할 것:
  1. `data/processed/` 내 실제 파일명 및 상위 행(컬럼 구조)
  2. `src/ax_data/merge_master_schedule.py` (열차번호 정규화 및 역명 매핑 규칙 일치 여부 확인)
  3. `docs/ASSUMPTIONS_AND_LIMITATIONS.md` (공개데이터 한계로 추정·보간·가정한 항목 목록)
- 실제 정보를 알 수 없어 추정·보간·가정으로 처리하는 작업을 새로 도입하거나 해소하면 `docs/ASSUMPTIONS_AND_LIMITATIONS.md`에 ID·현재 처리·한계·코레일 내부 데이터 보완 방안을 반드시 기록할 것 (향후 내부 데이터 기반 고도화 시 교체 체크리스트로 사용)