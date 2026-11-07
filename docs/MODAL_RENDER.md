# Render an approved project on Modal

This opt-in CLI transports a compose job. It does not change the production
pipeline, approve stages, or automatically redirect local renders. Run it only
after the project's upstream approvals and compose inputs are ready. The agent
still reviews the output and records the canonical render report/checkpoint.

From the repository root, using Python 3.11 or newer:

```sh
source .venv/bin/activate
python -m pip install modal
python -m modal setup
python scripts/modal_render.py PROJECT --prepare-only
python scripts/modal_render.py PROJECT --approved
```

To test more resources and render four frames concurrently (bespoke Remotion):

```sh
python scripts/modal_render.py PROJECT --cpu 8 --memory-mib 16384 --concurrency 4 --approved
```

The concurrency override changes only the uploaded job. Original local edit
decisions and previous outputs are preserved. `request.json` in the result folder
records the requested resources. More CPU is useful only if rendering can use it;
benchmark before assuming linear speed improvements.

Replace PROJECT with a directory name under `projects/`. Preparation reads
`artifacts/edit_decisions.json` and optional `asset_manifest.json` and
`proposal_packet.json`. Missing render-runtime selection is an error. It never
silently changes Remotion, HyperFrames, or FFmpeg. Optional extra VideoCompose
inputs (profile, audio_path, subtitle_path, script_path, options) can be supplied
in `artifacts/modal_render_inputs.json`; the operation, edit decisions, and output
location cannot be overridden there.

Cloud execution uses a standard Modal Function with 4 physical CPU cores, 8 GiB
RAM, a one-hour timeout, one container, and no GPU. It builds Node 22/Python 3.11,
FFmpeg, browser libraries, Remotion's browser, and HyperFrames. First build takes
longer. Account availability, runtime compatibility, fonts and network access
still need a real cloud smoke test; local preparation alone does not verify them.

Your selected project, shared `remotion-composer/public`, and same-name
`remotion-composer/projects/PROJECT` are packaged. Repository source needed by
VideoCompose is included in the Modal image, including local composer changes.
Dependencies are installed on Linux rather than uploading local node_modules.
Local repository paths in JSON/TS/JS/HTML/CSS are rewritten in the uploaded copy.
External absolute paths and extra packages required by bespoke compositions are
not automatically supported: copy assets into the project and add dependencies
to the composer package first. Symlinks must be replaced with actual files before
packaging. The bundle excludes renders, dependency caches, .env files, .pem/.key,
auth.json and credentials.json. Review project contents for embedded secrets;
name-based filtering cannot identify secrets inside normal source/JSON files.

Input is staged in the Modal Volume `openmontage-render-transfer` under a unique
job ID, then deleted in cleanup after the invocation. This is temporary managed
storage, not an external object-storage account. If the local process is killed,
cleanup may not run: inspect that Volume and remove abandoned input archives.
Modal may retain execution logs and function outputs under its retention policy.

Results stream back to `projects/PROJECT/renders/modal-JOB_ID/`. Each file is
checksum-verified before its `.partial` name becomes final. Existing local
renders are not overwritten; failed downloads remain identifiable as partial.
Keep the local command running and online until download finishes. This version
does not resume interrupted downloads or split a render across workers.

`transport_report.json` records the tool result, not a replacement for the
pipeline's canonical render report. Inspect the video and tool review findings
before marking compose complete. Downloaded report paths still describe the
remote filesystem; use the local result folder for the delivered files.

`--approved` submits a billable Modal job (including image preparation). Check
your workspace budget/credits first. No cloud resources are used by
`--prepare-only`. No provider API credentials are needed when assets are complete.
