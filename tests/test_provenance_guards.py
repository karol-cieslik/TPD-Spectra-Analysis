"""Regression cases for changed preview sources and reused batch directories."""
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from tpd_spectra.analysis import load_spectrum
from tpd_spectra.cli import main
from tpd_spectra.gui import TpdSpectraApp
from tpd_spectra.workflow_state import WorkflowProject

DEMO = Path(__file__).resolve().parents[1] / "examples/synthetic_two_peak_demo.csv"


def test_replaced_preview_rejected_in_project_and_desktop(tmp_path):
    source = tmp_path / "source.csv"
    raw = b"ms;DHTA+;Temperatura\n0;1;100\n1000;2;101\n2000;3;102\n"
    source.write_bytes(raw)
    preview = load_spectrum(source)
    source.write_bytes(raw.replace(b";2;", b";9;"))
    project = WorkflowProject()
    with pytest.raises(ValueError, match="changed"):
        project.add_dataset(source, preview)
    assert not project.datasets
    app = Mock(spectra={})
    app._register_source = TpdSpectraApp._register_source.__get__(app)
    with patch("tpd_spectra.gui.messagebox.showwarning") as warn:
        TpdSpectraApp._load_paths(app, [source], {str(source.resolve()): preview})
        warn.assert_called_once()
    assert not app.spectra
    source.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    assert preview.import_report["source_sha256"] == digest
    assert project.add_dataset(source, preview).digest == digest


def test_failed_rerun_cannot_replace_or_relabel_previous_outputs(tmp_path):
    out = tmp_path / "run"
    assert main([str(DEMO), "--output", str(out)]) == 0
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    bad = tmp_path / "bad.csv"
    bad.write_text("invalid\n")
    with pytest.raises(SystemExit) as exc:
        main([str(bad), "--output", str(out)])
    assert exc.value.code == 2
    assert before == {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    fresh = tmp_path / "new"
    assert main([str(bad), "--output", str(fresh)]) == 1
    manifest = json.loads((fresh / "analysis_project.json").read_text())
    assert manifest["outputs"] == ["analysis_errors.csv"]
    assert not manifest["successful_files"]


def test_cli_binds_diagnostics_to_bytes_read_once(tmp_path, monkeypatch):
    source = tmp_path / "changing.csv"
    raw = DEMO.read_bytes()
    source.write_bytes(raw)
    read_bytes = Path.read_bytes

    def replace_after_read(path):
        data = read_bytes(path)
        if path == source:
            source.write_bytes(b"replacement")
        return data

    monkeypatch.setattr(Path, "read_bytes", replace_after_read)
    out = tmp_path / "snapshot"
    assert main([str(source), "--output", str(out)]) == 0
    assert read_bytes(source) == b"replacement"
    record = json.loads((out / "analysis_project.json").read_text())
    report = json.loads((out / "diagnostics/changing_import.json").read_text())
    assert record["inputs_processed"][0]["sha256"] == report["source_sha256"] == hashlib.sha256(raw).hexdigest()


def test_desktop_child_checks_exact_reviewed_input(tmp_path, monkeypatch):
    out = tmp_path / "desktop"
    out.mkdir()
    status = {"state": "running", "inputs": [{"path": str(DEMO.resolve()), "sha256": "0" * 64}]}
    (out / "run_status.json").write_text(json.dumps(status))
    monkeypatch.setenv("TPD_REVIEWED_OUTPUT", str(out.resolve()))
    assert main([str(DEMO), "--output", str(out)]) == 1
    record = json.loads((out / "analysis_project.json").read_text())
    assert "changed since review" in record["failed_files"][0]["error"]
    assert record["outputs"] == ["analysis_errors.csv"]


def test_rejection_precedes_config_writes(tmp_path):
    out = tmp_path / "partial"
    out.mkdir()
    config = out / "settings.json"
    config.write_text("original")
    with pytest.raises(SystemExit):
        main([str(DEMO), "--output", str(out), "--save-config", str(config)])
    assert config.read_text() == "original"
    assert list(out.iterdir()) == [config]


def test_changed_file_cannot_silently_refresh_under_old_preview(tmp_path):
    from tpd_spectra.importer import inspect_spectrum_file
    from tpd_spectra.import_preview_gui import ImportPreviewDialog

    path = tmp_path / "input.csv"
    path.write_bytes(DEMO.read_bytes())
    preview = inspect_spectrum_file(path)
    path.write_bytes(path.read_bytes() + b"\n")
    record = {"path": path, "preview": preview, "options": {
        "time_column": "Time_ms", "signal_column": "Signal", "temperature_column": "Temperature",
        "time_unit": "ms", "temperature_unit": "degC"}}
    dialog = Mock(current=0, records=[record])
    ImportPreviewDialog._refresh_counts(dialog)
    assert record["spec"] is None
    assert "changed since preview" in record["error"]


def test_rejected_preview_is_never_labelled_imported(tmp_path):
    from tpd_spectra.import_preview_gui import ImportPreviewDialog

    record = {"path": tmp_path / "old.csv", "spec": object(), "status": "Ready"}
    dialog = Mock(records=[record])
    dialog.on_import.return_value = set()
    ImportPreviewDialog._import_ready(dialog)
    assert record["status"] == "Not imported"
    assert record["spec"] is None
    dialog.destroy.assert_not_called()
