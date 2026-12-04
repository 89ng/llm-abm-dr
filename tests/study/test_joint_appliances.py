"""Exercise the frozen-block adapter with a deterministic event timeline."""

from contextlib import redirect_stderr
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np
try:
    import pandas as pd
except ImportError as error:
    raise unittest.SkipTest('Appliance tests require the isolated simulator environment') from error


REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
from prepare_joint_appliances import (  # noqa: E402
    EVENT_FIRST, EVENT_STOP, TIMES, carry_tails, first_shift, observed_response, seed_for,
)
from prepare_joint_weeks_appliances import FixedCluster, daily_behavior_kwargs, main  # noqa: E402


def example_cycle(start, end, appliance="washer", meter="household", channel=0):
    return {"start": start, "end": end, "appliance": appliance,
            "meter": meter, "channel": channel, "touches_day_boundary": False}


def loads_at(*awake):
    loads = pd.DataFrame({"occupancy": np.zeros(len(TIMES)), "sleeping": np.zeros(len(TIMES))})
    loads.loc[list(awake), "occupancy"] = 1
    return loads


class JointApplianceTests(unittest.TestCase):
    def test_weekday_cluster_guard_resolves_original_release_alias(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            original = root / "outputs/joint_weeks_2026-11-28/appliance"
            original.mkdir(parents=True)
            alias = root / "alias"
            alias.symlink_to(original, target_is_directory=True)
            stderr = StringIO()
            with redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                main(["--source-root", temp, "--output-dir", str(alias), "--weekday-cluster", "0"])
            self.assertEqual(error.exception.code, 2)
            self.assertIn("outside the original appliance release", stderr.getvalue())

    def test_weekday_cluster_only_replaces_daily_predictor_monday_to_friday(self):
        original = {"gmm_pipe": FixedCluster(2), "stock_models": object()}
        weekdays = {**original, "gmm_pipe": FixedCluster(0)}
        monday = date(2025, 1, 13)
        for i in range(7):
            current = monday + timedelta(days=i)
            selected = daily_behavior_kwargs(current, original, weekdays)
            self.assertEqual(selected["gmm_pipe"].predict([None]).tolist(), [0 if i < 5 else 2])
            self.assertIs(selected["stock_models"], original["stock_models"])
            self.assertIs(daily_behavior_kwargs(current, original, original), original)
        self.assertEqual(original["gmm_pipe"].predict([None]).tolist(), [2])

    def test_chain_starts_awake_and_completes_with_no_same_device_overlap(self):
        washer = example_cycle(EVENT_STOP - 8, EVENT_STOP - 6)
        dryer = example_cycle(EVENT_STOP - 4, EVENT_STOP - 2, appliance="dryer", channel=1)
        baseline = np.zeros((len(TIMES), 2))
        baseline[washer["start"]:washer["end"], 0] = [0.7, 0.3]
        baseline[dryer["start"]:dryer["end"], 1] = [1.1, 0.8]
        baseline[EVENT_STOP, 0] = 0.6
        loads = loads_at(EVENT_STOP, EVENT_STOP + 1, EVENT_STOP + 4, EVENT_STOP + 5)
        (delay, shifted), status = first_shift(loads, baseline, baseline, [washer, dryer], False,
                                               {"washer": 240, "dryer": 240})
        assert status == "feasible"
        assert delay == 9
        np.testing.assert_allclose(shifted.sum(axis=0), baseline.sum(axis=0))
        np.testing.assert_array_equal(shifted[EVENT_STOP + 1:EVENT_STOP + 3, 0], [0.7, 0.3])
        np.testing.assert_array_equal(shifted[EVENT_STOP + 5:EVENT_STOP + 7, 1], [1.1, 0.8])
    def test_locks_running_fixed_and_shared_cycles(self):
        loads = loads_at(EVENT_STOP)
        power = np.zeros((len(TIMES), 1))
        cycle = example_cycle(EVENT_STOP - 2, EVENT_STOP)
        args = (loads, power, power)
        caps = {"washer": 45}
        assert first_shift(*args, [cycle], True, caps)[1] == "fixed_laundry_schedule"
        assert first_shift(*args, [{**cycle, "meter": "shared_laundry"}], False, caps)[1] == "shared_reservation_locked"
        running = {**cycle, "start": EVENT_FIRST - 1}
        assert first_shift(*args, [running], False, caps)[1] == "already_running_or_chain_started"
    def test_survey_refusal_and_strict_less_than_hour_override_fitted_values(self):
        survey = {"willingness_DR": "Non likely - I would prefer not to adjust my usage"}
        for appliance in ("dishwasher", "washer", "dryer"):
            survey[f"{appliance}_operation_time"] = "Rarely"
            survey[f"{appliance}_delay_time"] = "less than 1 hour"
        probs, deadlines, sources = observed_response({}, survey)
        assert probs["overall_participation_probability"] == 0
        assert probs["dishwasher_operation_shift_probability"] == 0
        assert probs["dishwasher_delay_less_1h_probability"] == 1
        assert deadlines["dishwasher"] == 45
        assert sources["dishwasher_delay"] == "survey"
    def test_seed_is_stable_and_separates_date_household_and_stream(self):
        key = ("23", "behavior", "2025-01-15")
        assert seed_for(*key) == seed_for(*key)
        assert len({seed_for(*key), seed_for("24", *key[1:]),
                    seed_for("23", "shape", key[-1]), seed_for(*key[:2], "2025-01-16")}) == 4


    def test_cross_midnight_tails_update_the_appropriate_meter(self):
        loads = pd.DataFrame({key: np.zeros(8) for key in (
            "dryer_kw", "dryer_kwh", "shared_dryer_kw", "shared_dryer_kwh",
            "total_kw", "total_kwh")})
        carry_tails(loads, [(3, "dryer", [0.5, 0.25]), (6, "shared_dryer", [0.4])])
        self.assertEqual(loads.attrs["cross_midnight_repair"], {(3, "dryer"): 5, (6, "shared_dryer"): 7})
        np.testing.assert_array_equal(loads["total_kw"], [0, 0, 0, 0.5, 0.25, 0, 0, 0])
        self.assertAlmostEqual(loads["shared_dryer_kwh"].sum(), 0.1)
        self.assertAlmostEqual(loads["total_kwh"].sum(), 0.1875)


if __name__ == '__main__':
    unittest.main()
