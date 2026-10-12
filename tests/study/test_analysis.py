import csv
import gzip
import json

import pytest

from urban_energy.study.analysis import NUMERIC_METRICS, distribution, load_completed, read_csv


def test_descriptive_distribution_keeps_absolute_values_and_extremes():
    result=distribution([0.,0.,2.,6.])
    assert result["n"]==4
    assert result["mean"]==2.
    assert result["sum"]==8.
    assert result["median"]==1.
    assert result["q25"]==0.
    assert result["q75"]==3.
    assert result["max"]==6.
    assert not any("confidence" in k for k in result)


@pytest.mark.parametrize("value",[float("nan"),float("inf"),float("-inf")])
def test_nonfinite_summary_values_fail(value):
    with pytest.raises(ValueError,match="nonfinite"):
        distribution([0,value])


def test_gzip_compact_series_keeps_categorical_ids(tmp_path):
    path=tmp_path/"series.csv.gz"
    with gzip.open(path,"wt") as f:
        f.write("household_id,elapsed_s,heat_kW\n0007,15,1.5\n")
    assert read_csv(path)==[{"household_id":"0007","elapsed_s":"15","heat_kW":"1.5"}]


@pytest.fixture
def completed_matrix(tmp_path):
    task={"task_id":"fixture", "task_sha256":"abc", "output_dir":str(tmp_path),
        "household_ids":["1"],"windows":{"evaluation":[0,900]}}
    matrix=tmp_path/"matrix.json"
    matrix.write_text(json.dumps({"tasks":[task]}))
    metrics=tmp_path/"paired_metrics.csv"
    row={"task_id":"fixture","household_id":"1","window":"evaluation"}
    row.update({f"{arm}_{key}":0. for arm in ("no_dr","dr","delta") for key in NUMERIC_METRICS})
    with metrics.open("w",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=list(row))
        writer.writeheader()
        writer.writerow(row)
    (tmp_path/"pair_result.json").write_text(json.dumps({"status":"completed", "task_sha256":"abc",
        "pair_metrics":str(metrics)}))
    return matrix,metrics,row


def test_completed_metrics_require_full_household_window_coverage(completed_matrix):
    matrix,metrics,row=completed_matrix
    assert len(load_completed(matrix)[3])==1
    row["household_id"]="wrong"
    with metrics.open("w",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=list(row))
        writer.writeheader()
        writer.writerow(row)
    with pytest.raises(ValueError,match="coverage differs"):
        load_completed(matrix)


def test_missing_absolute_metric_cannot_be_silently_zero(completed_matrix):
    matrix,metrics,row=completed_matrix
    del row["dr_thermal_kWh"]
    with metrics.open("w",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=list(row))
        writer.writeheader()
        writer.writerow(row)
    with pytest.raises(ValueError,match="missing numerical"):
        load_completed(matrix)


def test_duplicate_pair_rows_fail(completed_matrix):
    matrix,metrics,row=completed_matrix
    with metrics.open("a",newline="") as f:
        csv.DictWriter(f,fieldnames=list(row)).writerow(row)
    with pytest.raises(ValueError,match="duplicate"):
        load_completed(matrix)
