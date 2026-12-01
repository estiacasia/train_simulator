# CLAUDE.md

이 파일은 Claude Code가 이 저장소에서 작업할 때 따르는 규칙입니다.

## 프로젝트 개요

- 데이터 분석/가공 프로젝트 (`ax-data`)
- Python 3.12, 패키지 관리는 `uv`
- 소스 코드: `src/ax_data/`
- 데이터: `data/raw/` (원본), `data/processed/` (가공 결과)

## 명령어

```bash
uv sync                 # 의존성 설치
uv run python <script>  # 스크립트 실행
uv run jupyter lab      # 노트북
uv add <package>        # 의존성 추가 (pip install 사용 금지)
```

## 데이터 규칙 (반드시 준수)

1. **`data/raw/`는 읽기 전용**
   - 원본 파일을 수정·덮어쓰기·삭제·이동·이름 변경하지 않는다.
   - 새 파일도 `data/raw/`에 쓰지 않는다.

2. **CSV는 `cp949` 인코딩으로 읽는다**
   - polars: `pl.read_csv(path, encoding="cp949")`
     (`pl.scan_csv`는 cp949를 지원하지 않으므로 CSV는 `read_csv`로 읽은 뒤 필요하면 `.lazy()`로 전환)
   - pandas(불가피한 경우): `pd.read_csv(path, encoding="cp949")`
   - 디코딩 오류가 나면 임의로 인코딩을 바꾸지 말고 사용자에게 알린다.

3. **결과는 `data/processed/`에 parquet으로 저장한다**
   - polars: `df.write_parquet("data/processed/<name>.parquet")`
   - CSV/Excel 등 다른 포맷으로 저장하지 않는다 (사용자가 명시적으로 요청한 경우 제외).

4. **데이터 처리는 polars 우선**
   - 기본은 polars (가능하면 lazy API: `pl.scan_parquet` 등).
   - pandas는 polars로 어려운 경우나 라이브러리 호환(예: 일부 시각화)이 필요할 때만 사용하고, 이유를 주석으로 남긴다.
   - SQL이 더 명확한 경우 duckdb 사용 가능.

## 예시

```python
import polars as pl

df = pl.read_csv("data/raw/sales.csv", encoding="cp949")

result = (
    df.lazy()
    .filter(pl.col("amount") > 0)
    .group_by("region")
    .agg(pl.col("amount").sum())
    .collect()
)

result.write_parquet("data/processed/sales_by_region.parquet")
```
