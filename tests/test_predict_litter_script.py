import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "predict_litter.py"


@pytest.fixture(scope="module")
def script() -> ModuleType:
    """:returns: `scripts/predict_litter.py`, which is not part of a package"""
    spec = importlib.util.spec_from_file_location("predict_litter_script", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PREDICTION = "S2C_OPER_MSI_L2A_TL_2CPS_20260515T125211_A008829_T33TYF_N05.12_prediction.tif"


def test_parse_args_deletes_zip_by_default(script: ModuleType) -> None:
    assert script.parse_args([]).delete_zip is True
    assert script.parse_args(["--delete-zip"]).delete_zip is True
    assert script.parse_args(["--no-delete-zip"]).delete_zip is False


def test_extract_tiff_files_returns_only_this_runs_tifs(
    script: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "old_input.tif").touch()  # left over from an earlier run
    (tmp_path / f"stale_{PREDICTION}").touch()
    (tmp_path / "new.zip").touch()

    def fake_process_zip(zip_path: Path) -> Path:
        tif = zip_path.with_suffix(".tif")
        tif.touch()
        return tif

    monkeypatch.setattr(script, "process_zip", fake_process_zip)

    assert script._extract_tiff_files(tmp_path) == [tmp_path / "new.tif"]


def test_move_predictions_moves_only_given_files(script: ModuleType, tmp_path: Path) -> None:
    input_path, output_path = tmp_path / "in", tmp_path / "out"
    input_path.mkdir()
    output_path.mkdir()
    predicted = input_path / PREDICTION
    stale = input_path / PREDICTION.replace("T33TYF", "T33TVL")  # e.g. from an interrupted run
    predicted.touch()
    stale.touch()

    moved = script.move_predictions_to_output_path([predicted], output_path)

    assert moved == [predicted]
    assert sorted(f.name for f in output_path.iterdir()) == [PREDICTION]
    assert stale.exists()


def test_update_dates_json_drops_duplicates(script: ModuleType, tmp_path: Path) -> None:
    dates_path = tmp_path / "dates.json"
    dates_path.write_text(json.dumps({"2026-05-15": [PREDICTION, PREDICTION]}))

    script.update_dates_json(dates_path, [Path(PREDICTION)])

    assert json.loads(dates_path.read_text()) == {"2026-05-15": [PREDICTION]}
