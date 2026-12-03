# ax-data — 수도권 철도 병목 구간 지연 분석 및 저감 시뮬레이터

행신/수색 ~ 서울/용산 ~ 구로/금천구청 ~ 광명/수원 ~ 천안아산/천안 병목 축을 공유하는 KTX·일반열차·화물열차·광역전철(1호선, 경의중앙선)의
정적 시간표와 실시간 운행 위치 데이터를 결합해 지연 발생·전파 패턴을 분석하고, What-If 개입 시나리오의 지연 저감 효과를 이산사건 시뮬레이션(DES)으로 정량화하는 프로토타입입니다.

> 공개 데이터만으로 만든 프로토타입입니다. 추정·보간·가정한 모든 항목과 코레일 내부 데이터로 보완할 방법은
> [`docs/ASSUMPTIONS_AND_LIMITATIONS.md`](docs/ASSUMPTIONS_AND_LIMITATIONS.md)에 정리되어 있습니다.

## 설치

```bash
uv sync            # Python 3.12, 의존성 설치 (.venv)
```

## 실행

```bash
uv run ax-data --help
uv run ax-data pipeline --date 2026-12-01   # 마스터 → 선로 네트워크 → 정제 → 검증 → 조인 → Baseline 시뮬레이션
uv run ax-data simulate --date 2026-12-01 --scenario config/scenarios/example_peak_delay.toml
```

| 명령 | 내용 | 주요 산출물 (`data/processed/`) |
|---|---|---|
| `ax-data master` | 원본 시간표(xlsx·csv) 직접 파싱 → 기준 시간표 마스터 | `병목구간_기준스케줄_마스터_완성본.csv` |
| `ax-data network [--source pbf\|overpass] [--refresh]` | OpenStreetMap 선로 네트워크 (선로코드·방향·건넘선·승강장·서울기점 km) | `track_network/` |
| `ax-data clean` | 실시간 수집 DB 정제 (읽기 전용 접속) | `realtime_*_corridor_clean.*` |
| `ax-data validate` | 실시간 ↔ 마스터 조인 키 매칭률 검증 | `join_validation/` |
| `ax-data join` | 운행일별 조인, 역별 실측 지연량 산출 | `delay_events_*.*` |
| `ax-data simulate --date D [--scenario F]` | DES 시뮬레이션, Baseline 대비 KPI 비교 | `simulation/<날짜>_<시나리오>/` |
| `ax-data viewer --date D [--scenario 이름]` | 지도 기반 1일 Baseline vs 시나리오 비교 뷰어 (배속 재생·지연 단계 색상·구간 지연 히트맵) | `viewer/<날짜>_<시나리오>/index.html` |
| `ax-data collect` | 코레일 GIS + 서울 지하철 실시간 수집기 (OCI 서버용) | `data/raw/realtime/korail_gis_realtime.db` |
| `ax-data backup [--check-only\|--dry-run\|--print-migration]` | OCI 서버 DB 백업(sqlite3.backup→scp→검증→교체)·적재 현황 리포트. `.env`에 `OCI_HOST`·`OCI_USER`·`OCI_SSH_KEY`·`OCI_PROJECT_DIR` 필요 | `data/raw/realtime/korail_gis_cloud.db`, `ops/` |

각 명령은 `python -m ax_data.<모듈>`과 같습니다.

## 데이터

```
data/raw/timetable/   정적 시간표 원본 (KTX·일반열차·1호선·경의중앙선 xlsx, 화물 csv)
data/raw/realtime/    실시간 수집 DB (korail_gis_cloud.db: OCI 서버 백업본)
data/raw/osm/         Geofabrik 대한민국 OSM 추출본 (south-korea-YYYYMMDD.osm.pbf, Git 제외)
config/               선로 배정 규칙, 시뮬레이터 파라미터, 운행 이벤트 달력, 시나리오
```

원본은 읽기 전용으로 취급하고, 산출물은 모두 `data/processed/`에 생성됩니다. 디렉터리·스키마 상세는 [`CLAUDE.md`](CLAUDE.md) §3을 참고하세요.

## 시나리오 (`config/scenarios/*.toml`)

`[[delays]]`(지연 주입), `[[schedule_shifts]]`(시간표 ±분 이동), `[[overtakes]]`(대피·선발 지정),
`[[route_rules]]`(선로 배정 덮어쓰기), `[params_override]`(파라미터 부분 덮어쓰기)를 지원합니다.
스키마는 `ax_data.simulator.load_scenario` 설명을 참고하세요.

## 비교 뷰어

```bash
uv run ax-data simulate --date 2026-12-01 --scenario config/scenarios/example_recovery.toml
uv run ax-data viewer --date 2026-12-01 --scenario example_recovery
# → data/processed/viewer/20261201_example_recovery/index.html 을 브라우저로 열기
```

- 상단 토글로 **노선도 / 지도** 보기를 전환합니다 (마지막 선택 기억).
  - 노선도: 지하철 노선도처럼 역을 등간격으로 펼치고, 같은 구간을 선로·방향별 평행선(GB1·GB2·GB3·GU·HSL·SHL)으로 나눠 그립니다. 위 Baseline, 아래 시나리오. 휠로 가로 확대, 드래그로 이동, 더블클릭으로 전체 보기.
  - 지도: 왼쪽 Baseline, 오른쪽 시나리오 지도가 같은 화면으로 움직입니다.
- 두 보기 모두 같은 시각으로 재생합니다 (05:00부터, 30~600배속).
- 열차 화살표 = 진행 방향, 색 = 지연 단계 (정시 1분 미만 / 경미 / 심각 = 종별 정시 기준 이상).
- "구간별 1일 지연 히트맵": 왼쪽은 Baseline 구간 지연 합, 오른쪽은 시나리오 감소량(파랑 감소·빨강 증가). 구간·열차를 누르면 상세.
- URL 해시로 상태 지정: `index.html#view=sch&t=08:10&heat=1&speed=120&play=1` (지도: `view=map&center=126.92,37.515&zoom=12.6`)
- 배경지도(OpenFreeMap)와 MapLibre 라이브러리만 인터넷에서 받고, 데이터는 `viewer_data.js`에 들어 있습니다.

## 테스트

```bash
uv run pytest                 # 전체 (data/processed 가 없으면 회귀 테스트는 자동 건너뜀)
uv run pytest -m "not slow"   # 시뮬레이션 회귀 제외
```
