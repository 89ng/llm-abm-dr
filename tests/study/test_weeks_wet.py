from datetime import datetime, timedelta, timezone

import numpy as np

from scripts.weeks_wet import WetSchedule


START = datetime(2025, 4, 16, tzinfo=timezone(timedelta(hours=2)))
DAY = "2025-04-16"
TOMORROW = "2025-04-17"
DEVICES = ("dishwasher", "washer", "dryer", "shared_washer", "shared_dryer")


def baseline(cycles, pv=None, asleep=(), advance=True, fixed=False, consent=1.,
             minutes=1440, service_days=()):
    stamps = [(START + timedelta(minutes=15 * i)).isoformat() for i in range(288)]
    wet = np.zeros((288, 5))
    values = np.zeros((288, 6))
    values[:, 4] = 1
    for index in asleep:
        values[index, 5] = 1
    records = []
    for i, (device, start, shape, predecessor) in enumerate(cycles):
        channel = DEVICES.index(device)
        end = start + len(shape)
        wet[start:end, channel] = shape
        meter = "shared_laundry" if channel >= 3 else "household"
        records.append(dict(cycle_id=str(i), appliance=device, channel=channel, start=start, end=end,
                            meter=meter, predecessor_cycle_id=predecessor))
    values[:, 0] = wet[:, :3].sum(axis=1)
    values[:, 1] = wet[:, 3:].sum(axis=1)
    values[:, 2] = values[:, 0] / 2
    response = {"overall_participation_probability": consent}
    for name in DEVICES[:3]:
        response.update({name + suffix: value for suffix, value in (
            ("_operation_shift_probability", 1), ("_delay_one_day_probability", 1),
            ("_delay_few_hours_probability", 0), ("_delay_less_1h_probability", 0))})
    generation = np.zeros(288) if pv is None else pv
    return WetSchedule(stamps, values, wet, records, fixed, response,
                       {name: minutes for name in DEVICES[:3]}, generation, "fixture", advance,
                       solar_service_days=service_days)


def test_solar_supports_partial_pv_and_moves_linked_cycles_together():
    # 4000 W cycle draws one kWh in a slot, more than PV in every destination slot.
    pv = np.zeros(288)
    pv[40:60] = .18
    cycles = [("washer", 62, [4000, 3000], None), ("dryer", 67, [2000], "0"),
              ("dishwasher", 66, [700], None), ("shared_washer", 64, [1000], None)]
    schedule = baseline(cycles, pv=pv, asleep=[61])
    (move,) = schedule.conditional_solar(DAY, schedule.values[:, 0] / 4000)
    assert [c.appliance for c in move.cycles] == ["washer", "dryer"]
    assert move.delay_slots < 0
    expected = schedule.ledger[0]
    assert expected["cycles"][1]["transfer_gap_minutes"] == 45
    assert expected["completion_lateness_minutes"] == 0
    assert expected["completion_advance_minutes"] > 0
    assert np.isclose(expected["destination_cycle_kwh"], 2.25)
    assert np.isclose(expected["incremental_pv_self_consumption_kwh"], 0.54)
    assert np.array_equal(schedule.base_wet[:, 3], schedule.wet[:, 3])
    locked = baseline(cycles, pv=pv, fixed=True)
    assert not locked.conditional_solar(DAY, locked.values[:, 0] / 4000)
    no_advance = baseline(cycles, pv=pv, advance=False)
    assert not no_advance.conditional_solar(DAY, no_advance.values[:, 0] / 4000)


def test_same_horizon_collision_tail_and_conditional_refusal():
    cycles = [("dishwasher", 86, [2000] * 4, None), ("dishwasher", 97, [1800] * 2, None),
              ("washer", 87, [2000, 1800], None), ("dryer", 95, [2900, 1800], "2")]
    schedule = baseline(cycles, asleep=[88, 89, 90])
    moves = schedule.target_options(DAY, schedule.values[:, 0] / 4000)
    first = next(m for m in moves if m.gid == "0")
    assert first.cycles[0].start + first.delay_slots == 91
    assert not any(m.gid == "0" and m.cycles[0].start + m.delay_slots == 94 for m in moves)
    schedule.apply(first, "conditional_target", schedule.values[:, 0] / 4000)
    assert not schedule.can_apply(first)
    earlier_chain = next(m for m in moves if m.gid == "2")
    schedule.apply(earlier_chain, "conditional_target", schedule.values[:, 0] / 4000)
    assert schedule.ledger[-1]["cycles"][-1]["shifted_end"].startswith(TOMORROW)
    assert not schedule.voluntary_evening(TOMORROW, schedule.values[:, 0] / 4000)
    assert np.allclose(schedule.wet.sum(axis=0), schedule.base_wet.sum(axis=0))
    refused = baseline(cycles, consent=0.)
    assert not refused.target_options(DAY, refused.values[:, 0] / 4000)
    assert any(row["outcome"] == "stated_or_fitted_no_support" for row in refused.offers)


def test_solar_destination_export_exceeds_net_gain_only_if_source_was_already_solar():
    pv = np.zeros(288)
    pv[40:60] = .2
    pv[37] = .1
    schedule = baseline([("dishwasher", 37, [2000], None)], pv=pv)
    assert schedule.voluntary_solar(DAY, schedule.values[:, 0] / 4000)
    ledger = schedule.ledger[0]
    assert np.isclose(ledger["added_kwh_from_preexisting_export"], .2)
    assert np.isclose(ledger["incremental_pv_self_consumption_kwh"], .1)
    assert np.isclose(ledger["original_cycle_kwh"], .5)


def test_overnight_solar_requires_original_deadline_and_next_contracted_day():
    pv = np.zeros(288)
    pv[136:156] = .25  # next day, 10:00–15:00
    pv[232:252] = .4   # following day, outside the contract
    cycles = [("dishwasher", 80, [2000, 1100], None),
              ("dishwasher", 176, [1500], None)]
    options = dict(pv=pv, service_days=[DAY, TOMORROW])
    schedule = baseline(cycles, **options)
    (move,) = schedule.conditional_solar(DAY, schedule.values[:, 0] / 4000)
    assert move.day == DAY and move.service_day == TOMORROW
    assert move.delay_slots * 15 == 14 * 60
    assert schedule.ledger[0]["cycles"][0]["baseline_start"].startswith(DAY)
    assert schedule.ledger[0]["cycles"][0]["shifted_start"].startswith(TOMORROW)
    assert not schedule.can_apply(move)
    assert not schedule.conditional_solar(TOMORROW, schedule.values[:, 0] / 4000)
    short = baseline(cycles, minutes=240, **options)
    assert not short.conditional_solar(DAY, short.values[:, 0] / 4000)
    missed_plan = baseline(cycles, **options)
    assert not missed_plan.conditional_solar(TOMORROW, missed_plan.values[:, 0] / 4000)
    assert np.array_equal(missed_plan.base_wet, missed_plan.wet)
