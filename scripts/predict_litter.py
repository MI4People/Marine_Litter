import concurrent.futures
import json
import logging
import os
import re
import shutil
import time
from argparse import ArgumentParser, Namespace
from collections import defaultdict
from concurrent.futures import Future
from pathlib import Path

import torch
from pydantic import TypeAdapter, ValidationError
from torch.cuda.random import device_count  # noqa

from marine_litter.landmask import NoWaterError, load_sea_areas
from marine_litter.ml_settings import MLSettings
from marine_litter.tif_processing import load_model, predict_litter
from marine_litter.zip_processing import process_zip

log = logging.getLogger(__name__)


def show_progress(futures: list[Future[Path | None]]) -> None:
    """Track and log progress of parallel execution.
    :param futures: list of Future objects representing the tasks being executed
    """
    total = len(futures)
    while True:
        done_count = sum(f.done() for f in futures)
        running_count = sum(1 for f in futures if f.running())
        print(f"  {done_count}/{total} completed, {running_count} running.", end="\r")
        if done_count == total:
            break
        time.sleep(5)


def move_predictions_to_output_path(predicted_files: list[Path], output_path: Path) -> list[Path]:
    """Move the predicted files of this run to the output directory.
    Only these are moved: stale predictions of an interrupted run must not be published.
    :param predicted_files: the predicted TIFFs of this run
    :param output_path: directory to move the predicted TIFFs to
    :returns: list of moved files
    """
    moved_files = []
    for prediction_tif in predicted_files:
        try:
            shutil.move(prediction_tif, output_path / prediction_tif.name)
            moved_files.append(prediction_tif)
            log.info(f"Moved '{prediction_tif.name}' to {output_path}/")
        except Exception as e:
            log.error(f"Failed to move '{prediction_tif.name}': {e}")

    return moved_files


def cleanup_input_tifs(tif_files: list[Path]) -> None:
    """Remove the processed input tif files, so they are not predicted and uploaded again on the next run.
    :param tif_files: the extracted input tif files that have been passed to the prediction
    """
    removed = 0
    for tif_file in tif_files:
        try:
            tif_file.unlink(missing_ok=True)
            removed += 1
        except Exception as e:
            log.error(f"Failed to delete '{tif_file.name}': {e}")
    log.info(f"Removed {removed}/{len(tif_files)} processed input tif file(s)")


def cleanup_zip_files(input_path: Path) -> None:
    """Remove the zip files from the input directory.
    :param input_path: directory containing the zip files to be deleted
    """
    for zip_file in input_path.glob("*.zip"):
        try:
            zip_file.unlink()
            log.info(f"Deleted '{zip_file.name}'")
        except Exception as e:
            log.error(f"Failed to delete '{zip_file.name}': {e}")


def update_dates_json(dates_path: Path, predicted_files: list[Path]) -> None:
    """Update the dates JSON file with the predicted files.
    :param dates_path: path to the JSON file containing the dates and filenames
    :param predicted_files: list of predicted files to be added to the JSON file
    """
    json_data: dict[str, list[str]] = {}
    if dates_path.exists():
        try:
            json_data = TypeAdapter(dict[str, list[str]]).validate_json(dates_path.read_text(encoding="utf-8"))
        except ValidationError:
            log.warning(f"Could not load '{dates_path}'. Re-creating file.")

    new_dates = defaultdict(list)
    for json_key, json_values in json_data.items():
        new_dates[json_key].extend(json_values)
    for predicted in sorted(predicted_files):
        filename = predicted.name
        m = re.search(r"_(20\d{2})(\d{2})(\d{2})T\d{6}_", filename)
        if not m:
            log.warning(f"Could not extract date from '{filename}'")
            continue
        new_dates[f"{m.group(1)}-{m.group(2)}-{m.group(3)}"].append(filename)
    for json_key, filenames in new_dates.items():
        new_dates[json_key] = list(dict.fromkeys(filenames))  # drop duplicates, keep order

    with dates_path.open("w", encoding="utf-8") as json_file:
        json.dump(new_dates, json_file, indent=4)
        json_file.write("\n")
    log.info(f"Updated {dates_path} with {len(predicted_files)} predicted file(s)")


def _extract_tiff_files(input_path: Path) -> list[Path]:
    """Combine the bands of each .zip archive in the input directory into one .tif file.
    :param input_path: directory containing the zip files to be processed
    :returns: the .tif files produced from the zip files of this run only, not older ones left in `input_path`
    """
    zip_files = sorted(input_path.glob("*.zip"))
    if not zip_files:
        log.warning(f"No UP42 zip files found in '{input_path}'!")
        return []

    tif_files = []
    for i, zip_file in enumerate(zip_files):
        log.info(f"Processing {i + 1:2}/{len(zip_files)} '{zip_file.name}'")
        tif_files.append(process_zip(zip_file))
        log.info(f"-> Extracted TIFFs from '{zip_file.name}'")

    tif_files = sorted(set(tif_files))
    log.info(f"Extracted {len(tif_files)} TIFF file(s) from {len(zip_files)} zip file(s)")
    return tif_files


def main(
    settings: MLSettings | None = None,
    delete_zip: bool = True,
    dry_run: bool = False,
) -> None:
    """Run the marine litter prediction pipeline on TIFF files extracted from UP42 zip archives.
    :param settings: MLSettings object containing configuration for the prediction pipeline. If None, settings will be
    loaded from .env file.
    :param delete_zip: whether to delete the zip files after processing
    :param dry_run: if True, only print settings and do some checks without running the prediction
    """
    if settings is None:
        settings = MLSettings(".env")
        logging.basicConfig(level=settings.log_level, format=settings.log_format)
        log.info(f"Settings:\n{settings.as_table()}")

    log.info(10 * "-" + " Run prediction on images")

    if dry_run:
        return

    input_path = settings.input_path

    tif_files = _extract_tiff_files(input_path)
    if not tif_files:
        log.warning(f"No tif files found in '{input_path}'!")
        return

    output_path = settings.output_path
    if output_path.exists():
        shutil.rmtree(output_path)
        log.info(f"Cleared existing output directory: '{output_path}'")
    output_path.mkdir(parents=True, exist_ok=True)
    log.info(f"Created output directory: {output_path}")

    device = settings.device
    if device == "cuda" and (device_count() == 0 or not torch.cuda.is_available()):
        log.warning("No CUDA devices found, falling back to CPU")
        device = "cpu"

    checkpoint_path = settings.checkpoints.expanduser() / settings.checkpoint_file if settings.checkpoint_file else None
    model = load_model(device, checkpoint_path)

    sea_areas = None
    if settings.landmask_enabled:
        sea_areas = load_sea_areas(settings.geojson_path, settings.landmask_path)
    else:
        log.info("Land masking is disabled (ML_LANDMASK_ENABLED)")

    with concurrent.futures.ThreadPoolExecutor(max_workers=settings.predict_workers) as executor:
        futures = [
            executor.submit(predict_litter, tif_file, model, device, sea_areas, settings.landmask_buffer_m)
            for tif_file in tif_files
        ]
        show_progress(futures)

    predicted_files: list[Path] = []
    skipped = 0
    for f in futures:
        try:
            if (predicted := f.result()) is not None:
                predicted_files.append(predicted)
        except NoWaterError:
            skipped += 1
    failed = len(tif_files) - len(predicted_files) - skipped
    log.info(f"Successfully predicted {len(predicted_files)}/{len(tif_files)} files ({skipped} without water skipped)")
    if failed:
        log.warning(f"Failed to predict {failed}/{len(tif_files)} files")

    moved_files: list[Path] = move_predictions_to_output_path(predicted_files, output_path)

    cleanup_input_tifs(tif_files)

    if delete_zip:
        cleanup_zip_files(input_path)

    update_dates_json(settings.dates_path, moved_files)


def parse_args(argv: list[str] | None = None) -> Namespace:
    """Parse the command line, deleting the zip files after processing by default."""
    ap = ArgumentParser(description="Run marine litter prediction on TIFF files extracted from UP42 zip archives.")
    ap.add_argument("-d", "--dry-run", action="store_true", help="only tell settings and do some checks")
    ap.add_argument("--delete-zip", action="store_true", help="delete zip files after processing (default)")
    ap.add_argument(
        "--no-delete-zip", action="store_false", dest="delete_zip", help="do not delete zip files after processing"
    )
    ap.set_defaults(delete_zip=True)
    return ap.parse_args(argv)


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parents[1])

    args = parse_args()
    main(dry_run=args.dry_run, delete_zip=args.delete_zip)
