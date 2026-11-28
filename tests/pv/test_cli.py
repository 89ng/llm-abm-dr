import csv
import json
from datetime import datetime

import pytest

pytest.importorskip("pvlib")
pd = pytest.importorskip("pandas")

from urban_energy.pv import __main__ as cli


def test_snapshot_selects_seed_and_standing_stock(tmp_path):
    snapshot = tmp_path / "snapshot.csv"
    snapshot.write_text(
        "seed,egid,pv_adoptionYear\n"
        "20000,123,2025.0\n"
        "20001,123,0\n"
        "20000,SYNB_2031_1_7,2031.25\n"
        "20000,SYNB_2032_1_1,2032.0\n"
        "20000,456,0\n"
    )
    ids = tmp_path / "ids.csv"
    ids.write_text("egid\n123.0\n456\nSYNB_2031_1_7\nSYNB_2032_1_1\n")
    override = tmp_path / "override.csv"
    override.write_text("egid,roof_egid,coverage_fraction\nSYNB_2031_1_7,123.0,0.25\n")
    args = cli._parser().parse_args([
        "--epw", "weather.epw", "--year", "2031", "--roofs", "roofs.csv",
        "--real-snapshot", str(snapshot), "--seed", "20000", "--ids-file", str(ids),
        "--system-overrides", str(override), "--output-dir", str(tmp_path / "out"),
    ])
    buildings = {row.egid: row for row in cli._buildings(args)}
    assert set(buildings) == {"123", "456", "SYNB_2031_1_7"}
    assert buildings["123"].activated_at == datetime(2025, 1, 1)
    assert not buildings["456"].active
    synthetic = buildings["SYNB_2031_1_7"]
    assert synthetic.activated_at == datetime(2031, 4, 1)
    assert synthetic.roof_egid == "123"
    assert synthetic.coverage_fraction == 0.25


def test_cli_publishes_only_after_all_buildings_succeed(monkeypatch, tmp_path, capsys):
    stock = tmp_path / "stock.csv"
    stock.write_text("egid,active,installed_kwp\n123,false,\n456,true,8.36\n")
    roofs = tmp_path / "roofs.csv"
    roofs.write_text("GWR_EGID,DF_UID,FLAECHE,KLASSE,NEIGUNG,AUSRICHTUNG\n")
    destination = tmp_path / "out"
    timestamps = pd.DatetimeIndex(["2025-01-01T00:00:00+01:00"], name="timestamp")
    monkeypatch.setattr(cli, "prepare_weather", lambda epw, year: object())

    def simulate(weather, planes, *, active, installed_kwp, **options):
        if active and not planes:
            raise ValueError("No suitable roof planes")
        power = 1.0 if active else 0.0
        result = pd.DataFrame({"ac_kw": [power], "ac_kwh": [power]}, index=timestamps)
        result.attrs.update(
            installed_kwp=installed_kwp if active else 0,
            coverage_fraction=0.5 if active else 0,
            capacity_source="measured" if active else "inactive",
            suitable_area_m2=80 if active else None,
        )
        return result

    monkeypatch.setattr(cli, "simulate_building", simulate)
    argv = [
        "--epw", "weather.epw", "--year", "2025", "--roofs", str(roofs), "--stock",
        str(stock), "--output-dir", str(destination),
    ]
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)
    assert exit_info.value.code == 2
    assert "building 456" in capsys.readouterr().err
    assert not destination.exists()

    with pytest.raises(SystemExit):
        cli.main(argv + ["--coverage", "nan"])
    assert "--coverage must be in (0, 1]" in capsys.readouterr().err
    assert not destination.exists()

    with roofs.open("a") as stream:
        stream.write("456,42,80,5,37,22\n")
    cli.main(argv)
    with (destination / "summary.csv").open(newline="") as stream:
        summary = list(csv.DictReader(stream))
    assert [(row["egid"], row["capacity_source"]) for row in summary] == [
        ("123", "inactive"), ("456", "measured"),
    ]
    with (destination / "hourly.csv").open(newline="") as stream:
        hourly = list(csv.DictReader(stream))
    assert [(row["egid"], row["ac_kwh"]) for row in hourly] == [("123", "0.0"), ("456", "1.0")]
    settings = json.loads((destination / "settings.json").read_text())
    assert settings["irradiance_source"] == "epw"
    assert settings["module_efficiency"] == 0.20
    assert settings["stock"] == str(stock.resolve())
