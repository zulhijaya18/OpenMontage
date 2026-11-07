import importlib.util
import json
from pathlib import Path
import tarfile

import pytest

spec = importlib.util.spec_from_file_location(
    "modal_render_transport", Path(__file__).parents[1] / "scripts/modal_render.py"
)
transport = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transport)


def project(tmp_path, monkeypatch):
    monkeypatch.setattr(transport, "ROOT", tmp_path)
    folder = tmp_path / "projects/demo"
    (folder / "artifacts").mkdir(parents=True)
    (folder / "artifacts/edit_decisions.json").write_text(json.dumps({
        "render_runtime": "remotion", "bespoke": {"entry": str(folder / "index.tsx")}
    }))
    return folder


def test_bundle_relocates_copy_and_excludes_credentials_and_results(tmp_path, monkeypatch):
    folder = project(tmp_path, monkeypatch)
    (folder / ".env").write_text("SECRET=private")
    (folder / "auth.json").write_text("private")
    (folder / "renders").mkdir()
    (folder / "renders/old.mp4").write_bytes(b"keep locally")
    source = f"const asset = '{folder}/assets/image.png'"
    (folder / "index.tsx").write_text(source)
    destination = tmp_path / "input.tar.gz"
    transport.bundle("demo", destination)
    with tarfile.open(destination) as archive:
        assert not any(".env" in n or "auth.json" in n or "renders/" in n for n in archive.getnames())
        assert transport.REMOTE in archive.extractfile("projects/demo/index.tsx").read().decode()
        job = json.load(archive.extractfile("modal-job.json"))
        assert job["edit_decisions"]["render_runtime"] == "remotion"
    assert (folder / "index.tsx").read_text() == source
    assert (folder / "renders/old.mp4").read_bytes() == b"keep locally"


def test_rejects_project_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(transport, "ROOT", tmp_path)
    with pytest.raises(ValueError):
        transport.bundle("../private", tmp_path / "input.tar.gz")


def test_rejects_symlinks_to_external_files(tmp_path, monkeypatch):
    folder = project(tmp_path, monkeypatch)
    secret = tmp_path / "outside.txt"
    secret.write_text("private")
    (folder / "asset.txt").symlink_to(secret)
    with pytest.raises(ValueError, match="symlink"):
        transport.bundle("demo", tmp_path / "input.tar.gz")


def test_concurrency_override_only_changes_uploaded_job(tmp_path, monkeypatch):
    folder = project(tmp_path, monkeypatch)
    source = (folder / "artifacts/edit_decisions.json").read_bytes()
    destination = tmp_path / "input.tar.gz"
    summary = transport.bundle("demo", destination, concurrency=4)
    with tarfile.open(destination) as archive:
        job = json.load(archive.extractfile("modal-job.json"))
        assert job["edit_decisions"]["bespoke"]["concurrency"] == 4
        assert job["edit_decisions"]["render_runtime"] == "remotion"
    assert summary["concurrency"] == 4
    assert (folder / "artifacts/edit_decisions.json").read_bytes() == source


def test_concurrency_rejects_other_runtime(tmp_path, monkeypatch):
    folder = project(tmp_path, monkeypatch)
    (folder / "artifacts/edit_decisions.json").write_text('{"render_runtime": "ffmpeg"}')
    with pytest.raises(ValueError, match="bespoke Remotion"):
        transport.bundle("demo", tmp_path / "input.tar.gz", concurrency=4)
