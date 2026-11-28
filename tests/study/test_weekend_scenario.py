from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from urban_energy.study.weekend_scenario import apply_weekend_daytime_presence


def _replay():
    start = datetime(2026, 4, 3, tzinfo=ZoneInfo("Europe/Zurich"))
    stamps = [start + timedelta(hours=i) for i in range(96)]
    sleeping = np.array([t.hour < 7 or t.hour >= 23 or t.hour == 13 for t in stamps])
    occupied = sleeping | np.array([t.hour == 17 for t in stamps])
    return stamps, occupied, sleeping


def test_weekend_stays_preserve_weekdays_sleep_and_hours_outside_window():
    stamps, occupied, sleeping = _replay()
    local_daytime = np.array([t.weekday() >= 5 and 9 <= t.hour < 17 for t in stamps])
    result = apply_weekend_daytime_presence(stamps, occupied, sleeping, "h1", 9, daytime_stay_prob=1.0)
    assert result.occupancy_bool[~local_daytime].tobytes() == occupied[~local_daytime].tobytes()
    assert result.sleeping_bool.tobytes() == sleeping.tobytes()
    assert result.occupancy_bool[local_daytime & ~sleeping].all()
    assert not occupied[local_daytime & ~sleeping].any()
    assert "weekend_daytime_presence_v1" in result.provenance
    zero = apply_weekend_daytime_presence(stamps, occupied, sleeping, "h1", 9, daytime_stay_prob=0)
    assert np.array_equal(zero.occupancy_bool, occupied)


def test_draw_is_deterministic_for_seed_and_constant_within_away_block():
    stamps, occupied, sleeping = _replay()
    outcomes = []
    for seed in range(20):
        result = apply_weekend_daytime_presence(stamps, occupied, sleeping, "h1", seed)
        repeat = apply_weekend_daytime_presence(stamps, occupied, sleeping, "h1", seed)
        assert np.array_equal(result.occupancy_bool, repeat.occupancy_bool)
        assert np.array_equal(result.sleeping_bool, sleeping)
        assert np.all(result.occupancy_bool[occupied])
        for block in ((33, 37), (38, 41), (57, 61), (62, 65)):
            assert np.unique(result.occupancy_bool[slice(*block)]).size == 1
        outcomes.append(int((result.occupancy_bool & ~sleeping).sum()))
    baseline = (occupied & ~sleeping).sum()
    assert max(outcomes) > baseline
    assert len(set(outcomes)) > 1


def test_weekend_classification_uses_local_time_and_requires_timezone():
    zone = ZoneInfo("Pacific/Auckland")
    local = datetime(2026, 4, 4, 10, tzinfo=zone)
    assert local.utctimetuple().tm_wday == 4
    r = apply_weekend_daytime_presence([local], [False], [False], "h1", 0, daytime_stay_prob=1)
    assert r.occupancy_bool[0]
    with pytest.raises(ValueError, match="timezone-aware"):
        apply_weekend_daytime_presence([local.replace(tzinfo=None)], [False], [False], "h1", 0)
