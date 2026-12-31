"""Cross-interface scientific and data integrity regressions."""
import json
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

from tpd_spectra.analysis import analyze_file, clean_temperature, load_spectrum
from tpd_spectra.cli import main
from tpd_spectra.import_preview_gui import ImportPreviewDialog
from tpd_spectra.importer import inspect_spectrum_file
from tpd_spectra.workflow_analysis import calculate
from tpd_spectra.workflow_state import WorkflowProject

DEMO = Path(__file__).resolve().parents[1] / "examples/synthetic_two_peak_demo.csv"


def workflow(path, low, high):
    project = WorkflowProject()
    dataset = project.add_dataset(path)
    project.add_region("peak", low, high)
    return calculate(dataset, project.snapshot("Redhead"))


def test_default_assumption_and_decade_sensitivity_match_across_interfaces(tmp_path):
    result = workflow(DEMO, 70, 210)["values"]
    options = dict(redhead_region_c=(70, 210), smoothing_method="none")
    api = analyze_file(DEMO, **options)
    assert main([str(DEMO), "--output", str(tmp_path), "--redhead-region", "70", "210",
                 "--filter", "none"]) == 0
    batch = pd.read_csv(tmp_path / "batch_summary.csv").iloc[0]
    for row in (api, batch):
        assert row["redhead_prefactor_assumed_s_inv"] == result["assumed_prefactor_s_inv"] == 1e13
        assert row["redhead_energy_eV"] == pytest.approx(result["energy_ev"])
        assert row["redhead_energy_change_for_prefactor_decade_eV"] == pytest.approx(
            result["energy_change_per_decade_ev"])
    assert analyze_file(DEMO, prefactor_s_inv=1e20, **options)["redhead_energy_eV"] == pytest.approx(1.862984, abs=1e-6)


@pytest.mark.parametrize("sep", [";", "\t"])
def test_mixed_decimal_tokens_preserve_all_valid_records(tmp_path, sep):
    path = tmp_path / "export.txt"
    path.write_text(("Time;Signal;Temperature\n0;1;130\n1;2;131\n2;2,1;132\n"
                     "3;NA;133\n4;bad;134\n5;3,2;135\n6;1;136\n").replace(";", sep))
    preview = inspect_spectrum_file(path)
    assert preview.decimal_mark == ","
    for spec in (load_spectrum(path, time_unit="s"),
                 load_spectrum(path, time_unit="s", delimiter=preview.delimiter,
                               decimal=preview.decimal_mark, skiprows=0)):
        np.testing.assert_allclose(spec.signal, [1, 2, 2.1, 3.2, 1])
        assert spec.import_report["accepted_original_records"] == [1, 2, 3, 6, 7]
        assert [x["data_record"] for x in spec.import_report["rejected_records"]] == [4, 5]


@pytest.mark.parametrize("unit", ["K", "degC"])
def test_hot_ramp_retains_tail_and_explicit_limit_rejects(tmp_path, unit):
    t = np.arange(780., 840., 10.)
    file = tmp_path / "hot.csv"
    pd.DataFrame(dict(Time_ms=np.arange(6)*1000, Signal=t/100,
                      Temperature=t+(273.15 if unit == "K" else 0))).to_csv(file, index=False)
    spec = load_spectrum(file, temperature_unit=unit)
    np.testing.assert_allclose(spec.temperature_clean_c, t)
    assert spec.points_temperature_corrected == 0
    with pytest.raises(ValueError, match="limit"):
        clean_temperature(t, max_temperature_c=800)


@pytest.mark.parametrize("shape", ["return", "hold", "curved", "second_pass"])
def test_redhead_requires_one_contiguous_linear_heating_segment(tmp_path, shape):
    t = np.arange(130., 231.)
    grid = {"return": np.r_[t, t[-2::-1]], "hold": np.minimum(t, 212),
            "curved": 130+(t-130)**2/100, "second_pass": np.r_[t, 260, t]}[shape]
    path = tmp_path / "ramp.csv"
    pd.DataFrame(dict(Time_ms=np.arange(len(grid))*1000, Signal=np.exp(-((grid-175)/10)**2),
                      Temperature=grid)).to_csv(path, index=False)
    with pytest.raises(ValueError, match="Redhead"):
        workflow(path, 130, min(230, grid.max()))
    result = analyze_file(path, redhead_region_c=(130, 230), max_time_min=1)
    assert np.isnan(result["redhead_energy_eV"])
    assert np.isnan(result["redhead_energy_prefactor_10x_eV"])
    assert "Redhead" in result["diagnostic_warnings"]


@pytest.mark.parametrize("column", ["Time_ms", "Temperature"])
def test_duplicate_channel_fails_in_core_and_preview(column):
    with pytest.raises(ValueError, match="distinct"):
        load_spectrum(DEMO, signal_column=column)
    record = dict(path=DEMO, preview=inspect_spectrum_file(DEMO), options=dict(
        time_column="Time_ms", signal_column=column, temperature_column="Temperature",
        time_unit="ms", temperature_unit="degC"))
    dialog = Mock(current=0, records=[record])
    ImportPreviewDialog._refresh_counts(dialog)
    assert record["spec"] is None
    assert "distinct" in record["error"]


@pytest.mark.parametrize("mapped", [False, True])
def test_saved_config_replays_outputs(tmp_path, mapped):
    source, args = DEMO, []
    if mapped:
        source = tmp_path / "custom.tsv"
        df = pd.read_csv(DEMO)
        df.columns = ["Clock", "Current", "Sample"]
        df.Clock /= 1000
        df.Sample += 273.15
        df.to_csv(source, sep="\t", decimal=",", index=False)
        mapping = tmp_path / "map.json"
        mapping.write_text(json.dumps({str(source.resolve()): dict(
            time_unit="s", temperature_unit="K", delimiter="\t", decimal=",", skiprows=0,
            time_column="Clock", signal_column="Current", temperature_column="Sample")}))
        args = ["--import-options-file", str(mapping)]
    saved = tmp_path / "saved.json"
    first, second = tmp_path / "one", tmp_path / "two"
    assert main([str(source), "--output", str(first), "--save-config", str(saved),
                 "--prefactor", "1e15", *args]) == 0
    if mapped:
        mapping.unlink()
    assert main([str(source), "--output", str(second), "--config", str(saved)]) == 0
    assert (first/"batch_summary.csv").read_bytes() == (second/"batch_summary.csv").read_bytes()
    assert json.loads((second/"analysis_project.json").read_text())["parameters"] == json.loads(saved.read_text())


def test_repeated_temperatures_outside_selected_segment_do_not_block_it(tmp_path):
    path = tmp_path / "ramp.csv"
    grid = np.r_[np.full(5, 120.), np.arange(121., 241.), np.full(5, 240.)]
    pd.DataFrame(dict(Time_ms=np.arange(len(grid))*1000, Signal=np.exp(-((grid-175)/10)**2),
                      Temperature=grid)).to_csv(path, index=False)
    assert workflow(path, 140, 210)["values"]["peak_temperature_c"] == 175


@pytest.mark.parametrize("mapping", [[], {"demo": None}, {"demo": {"unknown_unit": "s"}}])
def test_bad_import_config_fails_before_batch_writes(tmp_path, mapping):
    config = tmp_path / "bad.json"
    config.write_text(json.dumps({"input_import_options_by_path": mapping}))
    out = tmp_path / "out"
    with pytest.raises(SystemExit):
        main([str(DEMO), "--config", str(config), "--output", str(out)])
    assert not out.exists()


@pytest.mark.parametrize("time_unit,factor", [("ms", 1000), ("s", 1), ("min", 1/60)])
@pytest.mark.parametrize("temp_unit,offset", [("K", 273.15), ("degC", 0)])
@pytest.mark.parametrize("sep,decimal", [(";", ","), (";", "."), ("\t", ","), (",", ".")])
def test_vendor_preview_and_import_agree(tmp_path, time_unit, factor, temp_unit, offset, sep, decimal):
    path = tmp_path / "vendor.csv"
    a = np.arange(121)
    frame = pd.DataFrame(dict(Time=a*factor, Signal=.25+.01*a, Temperature=130.+a+offset))
    frame.to_csv(path, sep=sep, decimal=decimal, index=False)
    preview = inspect_spectrum_file(path)
    assert (preview.delimiter, preview.decimal_mark) == (sep, decimal)
    spec = load_spectrum(path, time_unit=time_unit, temperature_unit=temp_unit, skiprows=0,
                         delimiter=preview.delimiter, decimal=preview.decimal_mark)
    np.testing.assert_allclose(spec.time_min, a/60)
    np.testing.assert_allclose(spec.temperature_c, 130+a)
    np.testing.assert_allclose(spec.signal, frame.Signal)


def test_old_config_keeps_explicit_prefactor_and_rejects_future_version(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"prefactor": 1e20, "input_import_options_by_path": {}}))
    out = tmp_path / "old"
    assert main([str(DEMO), "--output", str(out), "--config", str(settings)]) == 0
    assert pd.read_csv(out/"batch_summary.csv").iloc[0].redhead_prefactor_assumed_s_inv == 1e20
    settings.write_text(json.dumps({"config_version": 2}))
    with pytest.raises(SystemExit, match="unsupported configuration version"):
        main([str(DEMO), "--output", str(tmp_path / "future"), "--config", str(settings)])
    assert not (tmp_path / "future").exists()


def test_wrong_heating_rate_blocked_and_pre_guard_result_stale():
    project = WorkflowProject()
    dataset = project.add_dataset(DEMO)
    project.add_region("first", 70, 210)
    result = calculate(dataset, project.snapshot("Redhead"))
    assert project.result_is_current(result)
    del result["snapshot"]["redhead_engine_revision"]
    assert not project.result_is_current(result)
    project.method_settings("Redhead")["beta"] = 2.
    with pytest.raises(ValueError, match="2 K"):
        calculate(dataset, project.snapshot("Redhead"))


def test_cli_hold_keeps_independent_result_and_explains_missing_energy(tmp_path, capsys):
    grid = np.minimum(np.arange(130., 231.), 210.)
    path = tmp_path / "hold.csv"
    pd.DataFrame(dict(Time_ms=np.arange(len(grid))*1000, Signal=np.exp(-((grid-175)/10)**2),
                      Temperature=grid)).to_csv(path, index=False)
    out = tmp_path / "results"
    assert main([str(path), "--output", str(out), "--redhead-region", "130", "230"]) == 0
    row = pd.read_csv(out / "batch_summary.csv").iloc[0]
    assert np.isfinite(row.leading_edge_energy_eV)
    assert np.isnan(row.redhead_energy_eV) and np.isnan(row.second_peak_temperature_C)
    assert "Redhead" in row.redhead_error
    assert "withheld" in capsys.readouterr().out
