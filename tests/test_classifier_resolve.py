"""Resolving the pinned SpeciesNet model from the kagglehub cache.

kagglehub asks Kaggle for the model's current version on every load, even with the weights
cached, so a DNS blip fails stage 2 (2026-12-03: the whole night of classification was
skipped because api.kaggle.com did not resolve) and a newer publication under the same
handle would silently change classifications without anyone noticing. These tests drive
resolve_classifier() against a fake $HOME/.cache/kagglehub/models tree, and drive the stage
entry point with a stub speciesnet module; nothing touches the network and the real
speciesnet is never imported.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import ClassVar

import pytest

from hoseid import paths

REPO = Path(__file__).resolve().parents[1]
STAGE = REPO / "stages" / "classify.py"

HANDLE = "kaggle:google/speciesnet/pyTorch/v4.0.1a"
INFO = {
    "version": "4.0.1a",
    "classifier": "always_crop_x.pt",
    "classifier_labels": "always_crop_x.labels.txt",
    "detector": "https://github.com/agentmorris/MegaDetector/releases/download/v5.0/"
                  "md_v5a.0.0.pt",
    "taxonomy": "taxonomy_release.txt",
    "geofence": "geofence_release.json",
}
# The detector is named the way kagglehub names it on nvlm: the URL flattened, so the file
# ends with the URL's basename (md_v5a.0.0.pt) rather than being that basename.
DETECTOR = ("https___github.com_agentmorris_MegaDetector_releases_download_v5.0_"
            "md_v5a.0.0.pt")
FILES = ["always_crop_x.pt", "always_crop_x.labels.txt", "taxonomy_release.txt",
         "geofence_release.json", DETECTOR]


def _load_stage(monkeypatch, tmp_path):
    """Load classify.py without importing speciesnet (absent from this venv)."""
    monkeypatch.setenv("HOSEID_ROOT", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    sys.modules.pop("stages_classify", None)
    spec = importlib.util.spec_from_file_location("stages_classify", STAGE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def stage(tmp_path, monkeypatch):
    m = _load_stage(monkeypatch, tmp_path)
    paths.ensure_layout()
    return m


def make_cache(stage, home, version="1", complete=True, omit=(), drop_keys=()):
    """Write a fake kagglehub cache under <home>; return (version dir, variation dir)."""
    base = Path(home) / ".cache" / "kagglehub" / "models" / "google" / "speciesnet" / "pyTorch"
    variation = base / "v4.0.1a"
    variation.mkdir(parents=True, exist_ok=True)
    vdir = variation / version
    vdir.mkdir(exist_ok=True)
    info = {k: v for k, v in INFO.items() if k not in drop_keys}
    (vdir / "info.json").write_text(json.dumps(info), encoding="utf-8")
    for f in FILES:
        if f not in omit:
            (vdir / f).write_bytes(b"x")
    if complete:
        (variation / f"{version}.complete").write_bytes(b"")
    return vdir, variation


def test_complete_cache_resolves_to_local_path(stage, tmp_path):
    home = tmp_path / "home"
    vdir, _ = make_cache(stage, home)
    # tmp_path lives under a symlinked /var on macOS; the resolver reports what it walked.
    assert Path(stage.resolve_classifier(HANDLE, home=str(home))).resolve() == vdir.resolve()


def test_highest_version_dir_with_marker_wins(stage, tmp_path):
    home = tmp_path / "home"
    make_cache(stage, home, version="1")
    make_cache(stage, home, version="11")
    make_cache(stage, home, version="2")
    # Lexicographic max here is '2'; numeric max is '11'.
    base = home / ".cache" / "kagglehub" / "models" / "google" / "speciesnet" / "pyTorch" \
        / "v4.0.1a"
    assert Path(stage.resolve_classifier(HANDLE, home=str(home))).name == "11"
    (base / "11.complete").unlink()            # '11' is only half-downloaded
    assert Path(stage.resolve_classifier(HANDLE, home=str(home))).name == "2"
    (base / "2.complete").write_bytes(b"")
    assert Path(stage.resolve_classifier(HANDLE, home=str(home))).name == "2"


def test_missing_cache_returns_handle(stage, tmp_path):
    home = tmp_path / "home"
    assert stage.resolve_classifier(HANDLE, home=str(home)) == HANDLE


def test_version_without_complete_marker_returns_handle(stage, tmp_path):
    home = tmp_path / "home"
    make_cache(stage, home, complete=False)
    assert stage.resolve_classifier(HANDLE, home=str(home)) == HANDLE


def test_missing_weights_returns_handle(stage, tmp_path):
    home = tmp_path / "home"
    make_cache(stage, home, omit=("always_crop_x.pt",))
    assert stage.resolve_classifier(HANDLE, home=str(home)) == HANDLE


def test_missing_taxonomy_or_geofence_returns_handle(stage, tmp_path):
    home = tmp_path / "home"
    make_cache(stage, home, omit=("taxonomy_release.txt",))
    assert stage.resolve_classifier(HANDLE, home=str(home)) == HANDLE
    home2 = tmp_path / "home2"
    make_cache(stage, home2, omit=("geofence_release.json",))
    assert stage.resolve_classifier(HANDLE, home=str(home2)) == HANDLE


def test_missing_detector_file_returns_handle(stage, tmp_path):
    """The detector entry is a URL; without the file SpeciesNet would download it."""
    home = tmp_path / "home"
    make_cache(stage, home, omit=(DETECTOR,))
    assert stage.resolve_classifier(HANDLE, home=str(home)) == HANDLE


def test_missing_or_blank_detector_key_returns_handle(stage, tmp_path):
    """info.json without a usable `detector` entry is not a model we can load offline:
    SpeciesNet has nothing to point at and would try to fetch it."""
    home = tmp_path / "home"
    make_cache(stage, home, drop_keys=("detector",))
    assert stage.resolve_classifier(HANDLE, home=str(home)) == HANDLE
    home2 = tmp_path / "home2"
    make_cache(stage, home2, drop_keys=("detector",))
    (home2 / ".cache" / "kagglehub" / "models" / "google" / "speciesnet" / "pyTorch"
     / "v4.0.1a" / "1" / "info.json").write_text(
        json.dumps({**INFO, "detector": ""}), encoding="utf-8")
    assert stage.resolve_classifier(HANDLE, home=str(home2)) == HANDLE


def test_detector_must_carry_speciesnets_exact_flattened_name(stage, tmp_path):
    """SpeciesNet looks for the detector under the whole URL flattened (':' and '/' -> '_')
    and downloads it otherwise, so a file that merely ends in md_v5a.0.0.pt is not enough."""
    home = tmp_path / "home"
    vdir, _ = make_cache(stage, home)
    assert Path(stage.resolve_classifier(HANDLE, home=str(home))).name == "1"
    (vdir / DETECTOR).unlink()
    (vdir / "md_v5a.0.0.pt").write_bytes(b"x")
    (vdir / "prefix_md_v5a.0.0.pt").write_bytes(b"x")
    assert stage.resolve_classifier(HANDLE, home=str(home)) == HANDLE


def test_missing_classifier_labels_returns_handle(stage, tmp_path):
    home = tmp_path / "home"
    make_cache(stage, home, omit=("always_crop_x.labels.txt",))
    assert stage.resolve_classifier(HANDLE, home=str(home)) == HANDLE


def test_unreadable_info_json_returns_handle(stage, tmp_path):
    home = tmp_path / "home"
    vdir, _ = make_cache(stage, home)
    (vdir / "info.json").write_text("{not json", encoding="utf-8")
    assert stage.resolve_classifier(HANDLE, home=str(home)) == HANDLE
    # A JSON document that is not an object (a list) must not raise either.
    home2 = tmp_path / "home2"
    vdir2, _ = make_cache(stage, home2)
    (vdir2 / "info.json").write_text("[]", encoding="utf-8")
    assert stage.resolve_classifier(HANDLE, home=str(home2)) == HANDLE


def test_non_kaggle_handle_passes_through(stage, tmp_path):
    home = tmp_path / "home"
    make_cache(stage, home)
    assert stage.resolve_classifier("/some/local/dir", home=str(home)) == "/some/local/dir"
    assert stage.resolve_classifier("kaggle:google/speciesnet", home=str(home)) == \
        "kaggle:google/speciesnet"


def test_home_defaults_to_the_environment_home(stage, tmp_path, monkeypatch):
    """The nightly stage calls resolve_classifier() with no `home`, so the $HOME branch has
    to work on its own: a cache under the monkeypatched HOME must be found without passing it."""
    home = tmp_path / "home"
    vdir, _ = make_cache(stage, home)
    assert Path(stage.resolve_classifier()).resolve() == vdir.resolve()


def test_non_numeric_version_dirs_are_ignored(stage, tmp_path):
    """Only `<n>` directories are versions. A stray directory (kagglehub's 'latest'-style
    leftovers) that sorts after the numbers must not be handed to SpeciesNet."""
    home = tmp_path / "home"
    make_cache(stage, home, version="1")
    variation = (home / ".cache" / "kagglehub" / "models" / "google" / "speciesnet"
                 / "pyTorch" / "v4.0.1a")
    (variation / "latest").mkdir()
    (variation / "latest.complete").write_bytes(b"")
    # 'latest' > '1' lexicographically, so this fails if the digit check is dropped.
    assert Path(stage.resolve_classifier(HANDLE, home=str(home))).name == "1"


def test_version_dir_without_info_json_returns_handle(stage, tmp_path):
    """A downloaded-but-empty version directory has no info.json to check against."""
    home = tmp_path / "home"
    vdir, _ = make_cache(stage, home)
    (vdir / "info.json").unlink()
    assert stage.resolve_classifier(HANDLE, home=str(home)) == HANDLE


def test_newest_marked_version_is_not_replaced_by_an_older_complete_one(stage, tmp_path):
    """The brief picks the highest version with a `.complete` marker and returns the handle
    when that one is not self-contained -- it does not fall back to an older, complete copy."""
    home = tmp_path / "home"
    make_cache(stage, home, version="1")
    make_cache(stage, home, version="2", omit=("always_crop_x.pt",))
    assert stage.resolve_classifier(HANDLE, home=str(home)) == HANDLE


def test_malformed_kaggle_handles_pass_through(stage, tmp_path):
    """Anything that is not exactly kaggle:<owner>/<model>/<framework>/<variation> is handed
    back untouched for kagglehub to deal with."""
    home = tmp_path / "home"
    make_cache(stage, home)
    for bad in ("kaggle:google/speciesnet/pyTorch/v4.0.1a/extra",
                "kaggle:",
                "",
                "hf:google/speciesnet/pyTorch/v4.0.1a"):
        assert stage.resolve_classifier(bad, home=str(home)) == bad


def test_default_handle_is_the_pinned_one(stage):
    assert stage.resolve_classifier.__defaults__[0] == \
        "kaggle:google/speciesnet/pyTorch/v4.0.1a"
    assert stage.CLASSIFIER_KAGGLE == "kaggle:google/speciesnet/pyTorch/v4.0.1a"


# --- main() actually loads what resolve_classifier() returned -------------------
# This drives the real stage entry point with a stub speciesnet module and a tmp
# HOSEID_ROOT, so the resolve -> print -> SpeciesNet(...) hand-off is executed, not assumed.


class _FakeSpeciesNet:
    calls: ClassVar[list] = []

    def __init__(self, model, **kwargs):
        type(self).calls.append((model, kwargs))

    def classify(self, instances_dict=None, progress_bars=False):
        return {"predictions": [{"classifications": {"classes": ["x;Cervidae"],
                                                     "scores": [0.9]}}]}


class _FakeGeofencer:
    """Stands in for Geofencer, which needs the real speciesnet taxonomy loaders."""

    def __init__(self, net, country, admin1, enabled=True):
        self._args = (net, country, admin1, enabled)

    def apply(self, labels, scores):
        return "Odocoileus hemionus;mule deer", 0.9, "classifier"


def _seed_detection(stage):
    """One run row and one animal detection whose crop is a real (empty) crop file."""
    from hoseid import db

    detection_id = "abcd1234"
    crop = paths.crops_dir() / "2026" / "08" / f"{detection_id}.jpg"
    crop.parent.mkdir(parents=True, exist_ok=True)
    crop.write_bytes(b"x")
    with db.detections() as conn:
        conn.execute(
            """INSERT INTO runs (run_id, started_at, detector_model, detector_version,
                                 detector_threshold)
               VALUES ('r1', '2026-08-01T00:00:00+00:00', 'MegaDetector', 'v5a', 0.1)""")
        conn.execute(
            """INSERT INTO detections (detection_id, asset_id, run_id, bbox_x, bbox_y,
                                       bbox_w, bbox_h, detector_class, detector_confidence,
                                       crop_path)
               VALUES (?, 'a1', 'r1', 0.1, 0.1, 0.2, 0.2, 'animal', 0.9, ?)""",
            (detection_id, str(crop.relative_to(paths.crops_dir()))))
        conn.commit()
    return detection_id


def _run_main(stage, monkeypatch, argv_extra=()):
    """Call the stage's main() with argv set; return (exit code, stdout text)."""
    monkeypatch.setattr(sys, "argv", ["classify.py", "--run-id", "r1", *argv_extra])
    buf = StringIO()
    with redirect_stdout(buf):
        rc = stage.main()
    return rc, buf.getvalue()


@pytest.fixture
def stub_speciesnet(monkeypatch, stage):
    """Put a `speciesnet` module with a recording SpeciesNet on sys.modules, and the
    stage's own Geofencer replaced with the fake (it needs real taxonomy files)."""
    mod = types.ModuleType("speciesnet")
    mod.SpeciesNet = _FakeSpeciesNet
    monkeypatch.setitem(sys.modules, "speciesnet", mod)
    monkeypatch.setattr(stage, "Geofencer", _FakeGeofencer)
    _FakeSpeciesNet.calls = []
    return _FakeSpeciesNet


def test_main_loads_the_resolved_cache_dir(stage, monkeypatch, stub_speciesnet, tmp_path):
    home = tmp_path / "home"
    vdir, _ = make_cache(stage, home)
    _seed_detection(stage)
    rc, out = _run_main(stage, monkeypatch)
    assert rc == 0
    model, kwargs = _FakeSpeciesNet.calls[0]
    assert Path(model).resolve() == vdir.resolve()
    assert kwargs["components"] == "classifier"
    assert "classifier source:" in out and vdir.name in out


def test_main_falls_back_to_the_handle_without_a_cache(stage, monkeypatch, stub_speciesnet):
    _seed_detection(stage)
    rc, out = _run_main(stage, monkeypatch)
    assert rc == 0
    model, _kwargs = _FakeSpeciesNet.calls[0]
    assert model == HANDLE
    assert "classifier source:" in out and HANDLE in out


def test_main_records_the_pinned_classifier_version(stage, monkeypatch, stub_speciesnet):
    """Loading from the cache must not change the provenance the runs table records."""
    _seed_detection(stage)
    rc, _ = _run_main(stage, monkeypatch)
    assert rc == 0
    from hoseid import db

    with db.detections() as conn:
        row = conn.execute("SELECT classifier_model, classifier_version FROM runs "
                           "WHERE run_id='r1'").fetchone()
    assert (row["classifier_model"], row["classifier_version"]) == ("speciesnet-5.0.5", "v4.0.1a")
