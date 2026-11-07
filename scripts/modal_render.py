"""Transport an approved OpenMontage compose job to Modal; no stage orchestration.

Local preparation: python scripts/modal_render.py PROJECT --prepare-only
Cloud render:     python scripts/modal_render.py PROJECT --approved
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tarfile
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
REMOTE = "/opt/openmontage"
SKIP = {"node_modules", ".venv", ".git", "__pycache__", "renders", ".cache", ".aws", ".codex"}


def excluded(path):
    return any(p in SKIP or p.startswith(".env") for p in path.parts) or path.suffix in {".pem", ".key", ".pyc"} or path.name in {"auth.json", "credentials.json"}


def bundle(project, destination, concurrency=None):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", project):
        raise ValueError("Use a project folder name, not a path")
    directory = ROOT / "projects" / project
    edit = json.loads((directory / "artifacts/edit_decisions.json").read_text())
    if edit.get("render_runtime") not in {"remotion", "hyperframes", "ffmpeg"}:
        raise ValueError("Project must have an explicitly approved render_runtime")
    if concurrency is not None:
        if concurrency < 1:
            raise ValueError("Concurrency must be positive")
        if edit["render_runtime"] != "remotion" or not edit.get("bespoke", {}).get("entry"):
            raise ValueError("Concurrency override currently supports bespoke Remotion projects only")
        edit["bespoke"]["concurrency"] = concurrency
    inputs = {"operation": "render", "edit_decisions": edit,
              "output_path": f"projects/{project}/renders/modal/final.mp4"}
    for name in ("asset_manifest", "proposal_packet"):
        file = directory / "artifacts" / f"{name}.json"
        if file.exists():
            inputs[name] = json.loads(file.read_text())
    override = directory / "artifacts/modal_render_inputs.json"
    if override.exists():
        extra = json.loads(override.read_text())
        if set(extra) & {"operation", "edit_decisions", "output_path"}:
            raise ValueError("modal_render_inputs cannot override operation, edit decisions or output")
        inputs.update(extra)
    roots = [directory, ROOT / "remotion-composer/public",
             ROOT / "remotion-composer/projects" / project]
    count = total = 0
    with tarfile.open(destination, "w:gz") as archive:
        for base in roots:
            if not base.exists():
                continue
            for file in sorted(base.rglob("*")):
                relative = file.relative_to(ROOT)
                if excluded(relative):
                    continue
                if file.is_symlink():
                    raise ValueError(f"Copy symlink targets into the project first: {relative}")
                if not file.is_file():
                    continue
                data = file.read_bytes()
                if file.suffix.lower() in {".json", ".tsx", ".ts", ".jsx", ".js", ".html", ".css", ".mjs"}:
                    data = data.replace(str(ROOT).encode(), REMOTE.encode())
                item = tarfile.TarInfo(relative.as_posix())
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))
                count += 1
                total += len(data)
        data = json.dumps(inputs).replace(str(ROOT), REMOTE).encode()
        item = tarfile.TarInfo("modal-job.json")
        item.size = len(data)
        archive.addfile(item, io.BytesIO(data))
    return {"project": project, "runtime": edit["render_runtime"], "files": count,
            "concurrency": edit.get("bespoke", {}).get("concurrency"),
            "uncompressed_bytes": total, "bundle_bytes": destination.stat().st_size}


def cloud_job(archive_name, project):
    """Runs inside Modal. Stream files back without a public endpoint."""
    import subprocess
    os.chdir(REMOTE)
    sys.path.insert(0, REMOTE)
    with tarfile.open(f"/transfer/{archive_name}") as archive:
        archive.extractall(REMOTE, filter="data")
    from tools.tool_registry import registry
    registry.discover()
    inputs = json.loads(Path("modal-job.json").read_text())
    print(f"Rendering {project} with {inputs['edit_decisions']['render_runtime']}", flush=True)
    result = registry.get("video_compose").execute(inputs)
    if not result.success:
        raise RuntimeError(result.error)
    output = Path(inputs["output_path"])
    subprocess.run(["ffprobe", "-v", "error", "-show_format", str(output)], check=True)
    report = {"success": True, "data": result.data,
              "duration_seconds": result.duration_seconds, "backend": "modal",
              "concurrency": inputs["edit_decisions"].get("bespoke", {}).get("concurrency")}
    report_file = output.parent / "transport_report.json"
    report_file.write_text(json.dumps(report, indent=2, default=str))
    for file in sorted(output.parent.rglob("*")):
        if file.is_file():
            yield ("start", file.relative_to(output.parent).as_posix(), b"")
            digest = hashlib.sha256()
            with file.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                    yield ("chunk", "", chunk)
            yield ("end", digest.hexdigest(), b"")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("--prepare-only", action="store_true", help="Validate/package locally, no Modal calls")
    parser.add_argument("--approved", action="store_true", help="Confirm the project's compose inputs and upstream approvals are ready")
    parser.add_argument("--cpu", type=int, default=4, choices=range(1, 33), metavar="1-32")
    parser.add_argument("--memory-mib", type=int, default=8192)
    parser.add_argument("--concurrency", type=int, default=None, help="Override bespoke Remotion frame concurrency in uploaded job only")
    args = parser.parse_args()
    started = time.monotonic()
    if args.memory_mib < 1024 or (args.concurrency is not None and args.concurrency < 1):
        parser.error("Memory must be at least 1024 MiB and concurrency must be positive")
    if args.concurrency is not None and args.concurrency > args.cpu:
        parser.error("Request at least as many CPU cores as concurrency; Remotion rejects higher concurrency")
    if not args.prepare_only and not args.approved:
        parser.error("Review upstream approvals and pass --approved, or use --prepare-only")
    run_id = uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="openmontage-modal-") as scratch:
        archive = Path(scratch) / f"{run_id}.tar.gz"
        summary = bundle(args.project, archive, args.concurrency)
        summary.update(cpu_physical_cores_requested=args.cpu, memory_mib_requested=args.memory_mib)
        print(json.dumps(summary, indent=2), flush=True)
        if args.prepare_only:
            return
        import modal
        image = (modal.Image.from_registry("node:22-bookworm-slim", add_python="3.11")
                 .apt_install("ffmpeg", "libnss3", "libatk1.0-0", "libatk-bridge2.0-0", "libcups2",
                              "libdrm2", "libxkbcommon0", "libxcomposite1", "libxdamage1", "libxfixes3",
                              "libxrandr2", "libgbm1", "libasound2", "libpango-1.0-0", "libcairo2", "fonts-dejavu", "fonts-noto-color-emoji")
                 .pip_install_from_requirements(str(ROOT / "requirements.txt"))
                 .add_local_dir(ROOT / "remotion-composer", f"{REMOTE}/remotion-composer", copy=True,
                                ignore=lambda p: excluded(p) or "public" in p.parts or "projects" in p.parts)
                 .run_commands(f"cd {REMOTE}/remotion-composer && npm ci && npx remotion browser ensure",
                               "npx --yes hyperframes --version"))
        for folder in ("tools", "lib", "schemas", "styles", "pipeline_defs"):
            image = image.add_local_dir(ROOT / folder, f"{REMOTE}/{folder}", ignore=excluded)
        image = image.add_local_file(ROOT / "config.yaml", f"{REMOTE}/config.yaml")
        app = modal.App("openmontage-render")
        volume = modal.Volume.from_name("openmontage-render-transfer", create_if_missing=True)
        render = app.function(image=image, cpu=args.cpu, memory=args.memory_mib, timeout=3600,
                              max_containers=1, volumes={"/transfer": volume})(cloud_job)
        target = ROOT / "projects" / args.project / "renders" / f"modal-{run_id}"
        target.mkdir(parents=True)
        (target / "request.json").write_text(json.dumps(summary, indent=2))
        print("Uploading project to Modal...", flush=True)
        with volume.batch_upload() as upload:
            upload.put_file(str(archive), f"/{archive.name}")
        print("Upload complete. Preparing cloud renderer...", flush=True)
        handle = None
        try:
            with modal.enable_output(), app.run():
                for event, name, chunk in render.remote_gen(archive.name, args.project):
                    if event == "start":
                        file = (target / name).resolve()
                        if not file.is_relative_to(target.resolve()):
                            raise ValueError("Invalid output path from worker")
                        file.parent.mkdir(parents=True, exist_ok=True)
                        handle = file.with_name(file.name + ".partial").open("wb")
                        digest = hashlib.sha256()
                    elif event == "chunk":
                        handle.write(chunk)
                        digest.update(chunk)
                    else:
                        partial = Path(handle.name)
                        handle.close()
                        handle = None
                        if digest.hexdigest() != name:
                            raise ValueError(f"Download checksum failed: {file}")
                        partial.replace(file)
            print(f"Downloaded render: {target}")
            print(f"Total elapsed: {time.monotonic() - started:.1f} seconds")
        finally:
            if handle:
                handle.close()
            volume.remove_file(f"/{archive.name}")


if __name__ == "__main__":
    main()
