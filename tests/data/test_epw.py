"""D07: EPW/TMY hour24, cross-midnight, year-end, standard time, units."""
from __future__ import annotations

import pytest

from urban_energy.behavior.adapters.epw import parse_epw, year_month_days


@pytest.fixture(scope="module")
def epw(synth):
    return parse_epw(synth / "weather" / "synth_tmy.epw")


def test_hour_semantics_1_to_24(epw) -> None:
    # hour=1 row covers [00:00,01:00) local standard time
    p = epw.at(1, 1, 0)
    assert p.hour == 1 and p.hour_index == 0
    # hour=24 covers [23:00,24:00) -- no separate hour-0 row exists
    p24 = epw.at(12, 31, 23)
    assert p24.hour == 24 and p24.hour_index == 23


def test_cross_midnight_and_year_end(epw) -> None:
    days = year_month_days(epw)
    assert days[12] == [30, 31] and days[1] == [1, 2]
    # Dec31 hour24 is the last cell of the stitched year...
    assert (12, 31, 23) in epw.cells
    # ...followed by Jan1 hour1 (index 0), not by an hour-25 row
    assert (1, 1, 0) in epw.cells
    assert (12, 31, 24) not in epw.cells  # hour_index is 0..23 only


def test_tmy_source_years_not_contiguous(epw) -> None:
    dec = epw.at(12, 31, 12)
    jan = epw.at(1, 1, 12)
    assert dec.source_year == 1998 and jan.source_year == 1999
    # the stitched calendar is the adapter's job; source years stay visible


def test_radiation_is_interval_mean_W_per_m2(epw) -> None:
    noon = epw.at(1, 1, 11)
    assert noon.ghi_W_m2 == 300.0
    assert "W/m2" in noon.unit_note


def test_data_periods_weekday_parsed(epw) -> None:
    assert epw.data_periods["start_day_of_week"].strip() == "Sunday"


def test_missing_cell_keyerror_not_zero(epw) -> None:
    with pytest.raises(KeyError):
        epw.at(6, 15, 12)  # June not in the fixture -> unknown, not 0


def test_bad_hour_or_minute_rejected(tmp_path) -> None:
    head = "DATA PERIODS,1,1,Data,Sunday,1/ 1,12/31\n"
    base = "1999,1,1,{h},0,x,5,0,80,94000,0,0,0,0,0,0,0,0,0,0,1,7,7\n"
    p = tmp_path / "bad.epw"
    p.write_text(head + base.format(h=25))
    with pytest.raises(ValueError):
        parse_epw(p)
    p.write_text(head + base.format(h=3).replace(",0,x,", ",30,x,"))
    with pytest.raises(ValueError):
        parse_epw(p)
