"""The occupied-peak profile uses elapsed covered seconds, including partial cells."""
from types import SimpleNamespace

import pytest

from urban_energy.study.ventilation import _occupied_seconds


def _row(start_s, occupancy):
    return SimpleNamespace(start_s=start_s, occupancy=occupancy)


def test_peak_weights_partial_replay_cells_at_the_configured_origin():
    rows = [_row(0, False), _row(900, True), _row(1800, False)]
    origin = 3600
    assert _occupied_seconds(
        rows, origin + 750, origin + 1600, day_origin_s=origin, tile_days=1,
    ) == 700
    assert _occupied_seconds(
        rows, origin + 86400 + 1200, origin + 86400 + 1950,
        day_origin_s=origin, tile_days=2,
    ) == 600


@pytest.mark.parametrize("rows", (
    [_row(0, True)],  # trailing gap
    [_row(900, True)],  # leading gap
    [_row(0, True), _row(900, None)],  # unknown occupancy
    [_row(0, True), _row(0, False), _row(900, True)],  # overlapping cells
))
def test_peak_rejects_missing_or_ambiguous_occupancy(rows):
    with pytest.raises(ValueError, match="occupancy"):
        _occupied_seconds(rows, 600, 1050, day_origin_s=0, tile_days=1)


def test_peak_rejects_queries_outside_the_tiled_replay():
    with pytest.raises(ValueError, match="declared replay coverage"):
        _occupied_seconds([_row(0, True)], 86400, 86460, day_origin_s=0, tile_days=1)
