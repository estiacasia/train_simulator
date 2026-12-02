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
- **데이터베이스:** SQLite3 (WAL 모드)
- **코드 작성 원칙:**
  - `src/ax_data/` 하위에 모듈화하여 작성하고, 탐색적 분석은 `notebooks/` 활용
  - `data/raw/` 원본 파일 및 실시간 DB(`korail_gis_cloud.db`)는 절대 직접 수정(UPDATE/DELETE)하지 않고 읽기 전용으로 취급
  - 전처리 산출물 및 시뮬레이션 결과는 `data/processed/` 하위에 저장

---

## 3. 디렉터리 구조 및 데이터 명세

```text
ax-data/
├── data/
│   ├── raw/
│   │   ├── ktx시간표.xlsx
│   │   ├── 일반열차시간표.xlsx
│   │   ├── 1호선평일_0901.xlsx
│   │   ├── 1호선휴일_0901.xlsx
│   │   ├── 경의중앙선평일_0901.xlsx
│   │   ├── 경의중앙선휴일_0901.xlsx
│   │   ├── 한국철도공사_화물열차운행 시간표_2*
│   │   ├── korail_gis_cloud.db        # [메인 분석용] OCI 서버 안전 백업 DB
│   │   ├── korail_gis_realtime.db     # 로컬 테스트용 DB
│   │   └── collector.log
│   └── processed/
│       ├── 병목구간_통합시각표_광역및일반열차*
│       └── 병목구간_기준스케줄_마스터_완성본*  # 실시간 데이터 조인 대상 기준 시간표
├── notebooks/
├── src/
│   └── ax_data/
│       ├── __init__.py
│       ├── merge_master_schedule.py   # 정적 시간표 통합 → 마스터 스케줄 생성
│       └── collect_korail_gis.py      # 코레일 GIS + 서울 지하철 실시간 수집기
├── .env                               # SEOUL_SUBWAY_API_KEY (Git 추적 제외)
├── CLAUDE.md
└── pyproject.toml
```

---

## 4. 실시간 수집 데이터 스키마 및 클라우드 운영 정보

### 4.1 수집 파이프라인 (`src/ax_data/collect_korail_gis.py`)
- **운영 서버:** OCI 오사카 리전 `VM.Standard.E2.1.Micro` (Ubuntu 24.04, RAM 1GB + Swap 2GB, KST)
- **서비스 관리:** `systemd` (`korail-collector.service`)로 24/7 무인 자동 가동 및 재부팅 시 자동 복구
- **수집 주기:** 120초(±10초 지터) 공통 사이클 타임스탬프(`collected_kst`)로 코레일·지하철 스냅샷 동기화

### 4.2 SQLite 테이블 구조 (`data/raw/korail_gis_cloud.db`)
1. **`train_positions` (코레일 GIS — KTX·일반열차, 24시간 수집)**
   - 주요 컬럼: `collected_kst`, `server_timestamp`, `trn_no`, `trn_main_cat`, `trn_clsf`, `trn_clsf_cd`, `trn_case`, `up_dn`, `dpt_stn_nm`, `dpt_pln_dttm`, `arv_stn_nm`, `arv_pln_dttm`, `now_stn`, `next_stn`, `delay`, `unif_delay`, `delay_source`, `lon`, `lat`, `bearing`, `trn_opr_cd`, `in_target_corridor`
   - `in_target_corridor = 1`: 위도 `36.75 ~ 37.65`, 경도 `126.75 ~ 127.25`
2. **`subway_positions` (서울 열린데이터광장 — 1호선·경의중앙선, 07:00~22:59 KST, 일 상한 980회)**
   - 주요 컬럼: `collected_kst`, `subway_id`, `subway_nm`, `statn_id`, `statn_nm`, `train_no`, `train_no_norm`, `last_recptn_dt`, `recptn_dt`, `updn_line`, `statn_tid`, `statn_tnm`, `train_sttus`, `direct_at`, `lstcar_at`, `in_target_corridor`, `is_gwangmyeong_shuttle`
   - `train_no_norm`: 선행 `K`/`S` 및 앞자리 `0`을 제거한 정규화 열차번호 (마스터 스케줄 조인 키)

### 4.3 데이터 전처리 시 필수 주의사항 (실측 DB 교차검증 결과)
- **지하철 스냅샷 중복 제거 필수:** 서울시 API 특성상 동일 `(collected_kst, subway_nm, train_no)`에 서로 다른 `recptn_dt`가 2건씩 내려오는 경우가 존재함 → 분석·조인 전 `(collected_kst, subway_nm, train_no)` 기준 **최신 `recptn_dt` 1건만 유지**할 것.
- **코레일 `delay` 결측 처리:** `delay IS NULL` 행의 대다수는 `now_stn = '운행 준비중'` 열차이므로 실운행 지연 분석 시 제외할 것.
- **새벽 수집 공백:** 약 `02:40 ~ 04:45 KST` 구간은 전국 운행 열차가 0대여서 `INSERT`가 생략되는 정상 패턴임.
- **DB 백업 규칙:** 서버 DB가 SQLite WAL 모드이므로 단순 `scp` 금지. 반드시 서버에서 Python `sqlite3.backup()`으로 `/tmp/korail_backup.db` 스냅샷을 생성한 뒤 로컬 `data/raw/korail_gis_cloud.db`로 복사할 것.

---

## 5. 현재까지 완료된 작업
1. KTX·일반열차·화물열차·1호선·경의중앙선 정적 시간표 수집 및 병목 구간 기준 마스터 스케줄 생성 (`merge_master_schedule.py`)
2. 코레일 GIS(브라우저 헤더 적용) + 서울 지하철 통합 실시간 수집기 개발 및 DB 기반 일일 호출 상한(980회) 방어 로직 구현 (`collect_korail_gis.py`)
3. OCI 클라우드 배포, `systemd` 자동 실행 등록 및 첫 백업본(`korail_gis_cloud.db`) 무결성(`PRAGMA integrity_check = ok`)·2분 주기 타임스탬프 동기화 교차검증 완료

---

## 6. 향후 작업 로드맵 (우선순위 순)
1. **실시간 데이터 정제 파이프라인 구축 (`src/ax_data/`):**
   - `korail_gis_cloud.db` 로드 → 지하철 스냅샷 중복 제거(최신 `recptn_dt`) → 코레일 `운행 준비중` 제외 → 타깃 구간(`in_target_corridor = 1`) 정제 데이터셋 생성
2. **기준 스케줄 조인 및 실측 지연·전파 패턴 분석:**
   - `data/processed/병목구간_기준스케줄_마스터_완성본*`과 `train_positions`(`trn_no`), `subway_positions`(`train_no_norm`) 조인
   - 역별 계획 시각 대비 실측 통과·도착 추정 시각 및 지연량 산출
   - 시간대별(첨두/비첨두)·구간별(서울~용산~구로~금천구청~광명/수원~천안) 선행-후속 열차 간 지연 전파 계수 및 병목 취약 지점 도출
3. **지연 저감 What-If 시뮬레이터 구현 및 효과 검증:**
   - 이산사건 시뮬레이션(DES) 또는 지연 전파 모델 기반으로 현재 운행 상태(Baseline) 재현
   - 가상 개입 시나리오(선행 열차 출발 시각 미세 조정, 대피·추월 순서 변경, 돌발 지연 시 관제 우선순위 변경) 적용
   - **Baseline 대비 누적 지연시간 감소량, 정시율 개선폭, 시격 여유도**를 정량 비교 및 시각화
4. **운영 자동화 (병행):**
   - OCI 서버 `sqlite3.backup()` + `scp` 백업 + 테이블별 적재 건수·기간 점검을 한 번에 수행하는 원클릭 쉘 스크립트 작성

### 6.1 지도 기반 시각화 및 1일 비교 뷰어 (시뮬레이터 UI)
- **선로·역 공간 데이터 구축 (`src/ax_data/`):**
  - OSM(Overpass API / `osmnx`)에서 수도권 병목 축 선로(`railway=rail`)와 타깃 역 좌표를 1회 추출해 `data/processed/railway_tracks.geojson`, `stations_coords.json`으로 저장
  - 시뮬레이션 결과(열차별 역 통과·도착 시각)를 선로 Polyline 위 `(lat, lon, bearing)` 타임스텝 데이터로 보간하여 JSON 출력
- **1일 Baseline vs. 지연 저감 비교 대시보드 (MapLibre GL JS 또는 Leaflet):**
  - 1일 운행 타임라인(05:00~24:00) 배속 재생 및 **Baseline(기존 1일) vs. Optimized(개입 1일)** 동기화 비교
  - 열차 마커에 진행 방향 화살표와 지연 단계별 색상(정시/경미/심각) 표시
  - **구간별 지연 감소 히트맵:** 역 간 선로 세그먼트별 1일 총 지연시간 감소량(분, %)을 선로 색상·굵기 및 클릭 팝업으로 시각화하고, 상단에 1일 총 지연시간 절감 KPI 요약 표시

---

## 7. CLI 에이전트 작업 시작 지침
- 새로운 분석·전처리·시뮬레이션 코드를 작성하기 전에 반드시 아래 파일을 먼저 확인해 정확한 파일명과 컬럼 스키마를 파악할 것:
  1. `data/processed/` 내 실제 파일명 및 상위 행(컬럼 구조)
  2. `src/ax_data/merge_master_schedule.py` (열차번호 정규화 및 역명 매핑 규칙 일치 여부 확인)
  3. `docs/ASSUMPTIONS_AND_LIMITATIONS.md` (공개데이터 한계로 추정·보간·가정한 항목 목록)
- 실제 정보를 알 수 없어 추정·보간·가정으로 처리하는 작업을 새로 도입하거나 해소하면 `docs/ASSUMPTIONS_AND_LIMITATIONS.md`에 ID·현재 처리·한계·코레일 내부 데이터 보완 방안을 반드시 기록할 것 (향후 내부 데이터 기반 고도화 시 교체 체크리스트로 사용)