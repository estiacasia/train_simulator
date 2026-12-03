"""운행요일·공휴일·운행 이벤트 판정 (service_calendar)."""

import pandas as pd
import pytest

from ax_data.service_calendar import (
    apply_saturday_override,
    day_label,
    is_holiday,
    parse_operating_days,
    runs_on,
    subway_day_fields,
    weekday_char,
)


@pytest.mark.parametrize("remark,days,hol,kind", [
    ("", "월화수목금토일", "Y", "매일"),
    ("매일", "월화수목금토일", "Y", "매일"),
    ("00:00:00", "월화수목금토일", "Y", "매일"),      # 일반열차 시간표의 빈 비고
    ("금토일", "금토일", "요일준용", "요일지정"),       # 구 로직은 평일·휴일 양쪽에 넣던 오류 사례
    ("월화수목", "월화수목", "요일준용", "요일지정"),
    ("화목토", "화목토", "요일준용", "요일지정"),       # 화물 운행요일
    ("일월화수목", "월화수목일", "요일준용", "요일지정"),  # 항상 월~일 순으로 정렬
    ("월화수목금토일", "월화수목금토일", "Y", "매일"),
])
def test_parse_operating_days(remark, days, hol, kind):
    f = parse_operating_days(remark)
    assert (f["운행요일"], f["공휴일운행"], f["시간표유형"]) == (days, hol, kind)


def test_subway_day_fields():
    assert subway_day_fields("평일")["운행요일"] == "월화수목금"
    assert subway_day_fields("휴일") == {"시간표유형": "휴일", "운행요일": "토일", "공휴일운행": "Y", "운행요일_원문": "휴일시간표"}


def test_holidays_auto():
    assert is_holiday("2026-12-25")          # 성탄절
    assert is_holiday("2027-02-09")          # 설 대체공휴일 (holidays 패키지)
    assert not is_holiday("2026-12-02")
    assert weekday_char("2026-12-01") == "화"
    assert day_label("2026-12-05") == "토요일" and day_label("2026-12-06") == "휴일" and day_label("2026-12-25") == "휴일"


def _master():
    return pd.DataFrame([
        {"노선군": "1호선", "시간표유형": "평일", "운행요일": "월화수목금", "공휴일운행": "N"},
        {"노선군": "1호선", "시간표유형": "휴일", "운행요일": "토일", "공휴일운행": "Y"},
        {"노선군": "KTX", "시간표유형": "요일지정", "운행요일": "금토일", "공휴일운행": "요일준용"},
        {"노선군": "KTX", "시간표유형": "매일", "운행요일": "월화수목금토일", "공휴일운행": "Y"},
    ])


def test_runs_on_weekday_and_holiday():
    m = _master()
    assert runs_on(m, "2026-12-01").tolist() == [True, False, False, True]    # 화요일
    assert runs_on(m, "2026-12-04").tolist() == [True, False, True, True]     # 금요일: 금토일 열차 운행
    assert runs_on(m, "2026-12-25").tolist() == [False, True, True, True]     # 금요일이자 공휴일: 요일준용 → 금 운행


def test_saturday_override():
    m = pd.concat([_master(), pd.DataFrame([{"노선군": "1호선", "시간표유형": "토요일", "운행요일": "토", "공휴일운행": "N"}])],
                  ignore_index=True)
    out = apply_saturday_override(m)
    assert out.loc[1, "운행요일"] == "일"                                       # 토요일 시간표가 생기면 휴일 시간표에서 토 제거
    assert out.loc[0, "운행요일"] == "월화수목금"
