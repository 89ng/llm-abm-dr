"""P08: carrier accounting — separate columns, unknown is not electric
resistance, AC electricity counted exactly once."""
from __future__ import annotations

import pytest

from ph_builders import (
    frame,
    hb_row,
    hh_controls,
    ideal_household,
    make_backend,
    param_set,
    weather,
)
from urban_energy.contracts.enums import CarrierKind
from urban_energy.parameters.thermal import CarrierComponent
from urban_energy.parameters.thermal.mapping import carrier_components_from_source


def _run_one(hp, steps=4):
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 15.0, "room_target_C": 24.0}})
    last = None
    for i in range(steps):
        last = be.step(be.state, 300, weather(0.0), frame(hb_row("h1", power_W=0.0)),
                       hh_controls(h1=24.0))
    return last.households[0]


def test_gas_carrier_column() -> None:
    hp = ideal_household(carrier=CarrierKind.GAS, capacity_W=2000.0)
    h = _run_one(hp)
    fe = h.hvac_final_energy_kWh
    assert fe.gas == pytest.approx(h.thermal_delivered_kWh)  # eta=1
    for c in ("electricity", "oil", "district", "biomass", "other", "unknown"):
        assert getattr(fe, c) == 0.0


def test_heat_pump_electricity_uses_cop() -> None:
    hp = ideal_household(carrier=CarrierKind.ELECTRICITY, cop=3.0, capacity_W=2000.0)
    h = _run_one(hp)
    assert h.hvac_final_energy_kWh.electricity == pytest.approx(
        h.thermal_delivered_kWh / 3.0
    )


def test_unknown_not_resistance_and_not_grid() -> None:
    hp = ideal_household(carrier=CarrierKind.UNKNOWN, capacity_W=2000.0)
    h = _run_one(hp)
    fe = h.hvac_final_energy_kWh
    assert fe.unknown == pytest.approx(h.thermal_delivered_kWh)
    assert fe.electricity == 0.0
    assert "carrier_unknown_separate_accounting" in h.quality_flags


def test_composite_source_requires_shares() -> None:
    comps, flags = carrier_components_from_source("Oil/Other")
    assert comps[0].carrier == CarrierKind.UNKNOWN
    assert any("composite" in f for f in flags)
    comps2, _ = carrier_components_from_source(
        "Oil/Other", composite_shares={"oil": 0.7, "other": 0.3}
    )
    assert {c.carrier: c.share for c in comps2} == {
        CarrierKind.OIL: 0.7,
        CarrierKind.OTHER: 0.3,
    }


def test_mixed_components_split_heat() -> None:
    hp = ideal_household(carrier=CarrierKind.GAS, capacity_W=2000.0)
    hp = hp.model_copy(update={
        "carriers": [
            CarrierComponent(carrier=CarrierKind.GAS, share=0.6, provenance="t"),
            CarrierComponent(carrier=CarrierKind.DISTRICT, share=0.4, provenance="t"),
        ]
    })
    h = _run_one(hp)
    assert h.hvac_final_energy_kWh.gas == pytest.approx(0.6 * h.thermal_delivered_kWh)
    assert h.hvac_final_energy_kWh.district == pytest.approx(0.4 * h.thermal_delivered_kWh)


def test_ac_electricity_single_counted() -> None:
    """Cooling electricity appears only in the HVAC column; non-HVAC electric
    input is metered separately and never double counted."""
    hp = ideal_household(carrier=CarrierKind.ELECTRICITY, cop=1.0,
                         capacity_W=5000.0, cooling=True, cooling_capacity_W=3000.0)
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 27.0, "room_target_C": 21.0}})
    r = be.step(be.state, 300, weather(35.0), frame(hb_row("h1", power_W=500.0)), hh_controls(h1=21.0))
    h = r.households[0]
    cool_kWh = h.cooling_removed_W_avg * 300 / 3.6e6
    assert h.hvac_final_energy_kWh.electricity == pytest.approx(cool_kWh / 3.0)
    assert h.non_hvac_electricity_kWh == pytest.approx(500.0 * 300 / 3.6e6)


def test_source_label_mapping_table() -> None:
    table = {
        "Oil": CarrierKind.OIL,
        "Gas": CarrierKind.GAS,
        "District heat": CarrierKind.DISTRICT,
        "Wood": CarrierKind.BIOMASS,
        "Not determined": CarrierKind.UNKNOWN,
        "": CarrierKind.UNKNOWN,
        "Heat pumps": CarrierKind.ELECTRICITY,
    }
    for label, expected in table.items():
        comps, _ = carrier_components_from_source(label)
        assert comps[0].carrier == expected, label
