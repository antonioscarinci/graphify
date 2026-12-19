"""A refused Step 4 save must not leave this run's files recorded as done.

The --update runbook saves the manifest in its merge block, before Step 4
writes graph.json. When Step 4's #479 guard refuses the write, the changed
files were stamped but their new content never reached the graph, so the
next --update skipped them for good. Step 4 now restores the manifest the
merge block saved aside.

The blocks run as the Windows skill renders them: each PowerShell block pipes
a verbatim here-string to Python, so the body runs here with sys.executable
on any OS.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from graphify.build import build
from graphify.cluster import cluster
from graphify.detect import detect_incremental, save_manifest
from graphify.export import to_json
from tools.skillgen import gen

REPO_ROOT = Path(__file__).resolve().parent.parent


def _bodies(text: str) -> list[str]:
    return [m.group(1) for m in re.finditer(r"@'\n(.*?)\n'@", text, re.S)]


def _one(bodies: list[str], anchor: str) -> str:
    hits = [b for b in bodies if anchor in b]
    assert len(hits) == 1, f"expected one block containing {anchor!r}, found {len(hits)}"
    return hits[0]


def _run(body: str, proj: Path) -> subprocess.CompletedProcess[str]:
    body = body.replace("IS_DIRECTED", "False").replace("IS_FORCE", "False")
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, "-"], input=body, cwd=proj, env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=300)


def _doc(proj: Path, stem: str, tag: str) -> tuple[list[dict], list[dict]]:
    sf = str(proj / f"{stem}.md")
    nodes = [
        {"id": f"{stem}_doc_{tag}", "label": f"{stem} doc", "file_type": "document", "source_file": sf},
        {"id": f"{stem}_idea_{tag}", "label": f"{stem} idea {tag}", "file_type": "concept", "source_file": sf},
    ]
    edges = [{"source": nodes[0]["id"], "target": nodes[1]["id"], "relation": "references",
              "confidence": "EXTRACTED", "source_file": sf}]
    return nodes, edges


def test_refused_step4_restores_the_pre_update_manifest(tmp_path, monkeypatch):
    artifacts = {a.path: a.content for a in gen.render_all(gen.load_platforms(), only="windows")}
    update = _bodies(artifacts["graphify/skills/windows/references/update.md"])
    step4 = _one(_bodies(artifacts["graphify/skill-windows.md"]), "wrote = to_json(G, communities, 'graphify-out/graph.json', force=")

    proj = tmp_path / "proj"
    proj.mkdir()
    out = proj / "graphify-out"
    out.mkdir()
    for stem in ("a", "b"):
        (proj / f"{stem}.md").write_text(f"# {stem}\n\nfirst version\n", encoding="utf-8")
    monkeypatch.chdir(proj)

    # A finished full build: graph.json + manifest.
    nodes, edges = [], []
    for stem in ("a", "b"):
        n, e = _doc(proj, stem, "v1")
        nodes += n
        edges += e
    G0 = build([{"nodes": nodes, "edges": edges}], root=str(proj))
    assert to_json(G0, cluster(G0), str(out / "graph.json"))
    save_manifest({"document": [str(proj / "a.md"), str(proj / "b.md")]}, str(out / "manifest.json"), root=proj)
    (out / ".graphify_root").write_text(str(proj), encoding="utf-8")
    before = (out / "manifest.json").read_bytes()

    # a.md changes; run the --update detection blocks.
    (proj / "a.md").write_text("# a\n\nsecond version\n", encoding="utf-8")
    for anchor in ("result = detect_incremental(", "'all_files': r.get('files'"):
        r = _run(_one(update, anchor), proj)
        assert r.returncode == 0, r.stdout + r.stderr

    # This run's fresh extraction of a.md, then the merge block (which stamps the manifest).
    n, e = _doc(proj, "a", "v2")
    (out / ".graphify_extract.json").write_text(json.dumps({"nodes": n, "edges": e, "hyperedges": []}), encoding="utf-8")
    r = _run(_one(update, "build_merge("), proj)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (out / "manifest.json").read_bytes() != before, "the merge block should have stamped a.md"

    # Make Step 4's guard refuse: graph.json holds a saved node the rebuild lacks.
    g = json.loads((out / "graph.json").read_text(encoding="utf-8"))
    g["nodes"].append({"id": "orphan_note", "label": "orphan", "file_type": "concept",
                       "source_file": str(proj / "b.md"), "community": 0})
    (out / "graph.json").write_text(json.dumps(g), encoding="utf-8")

    r = _run(step4, proj)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "refused to shrink" in r.stdout
    assert (out / "manifest.json").read_bytes() == before, "the refused save must restore the pre-update manifest"
    assert not (out / ".graphify_manifest_before_update.json").exists()

    # The next --update queues a.md again instead of skipping it.
    again = detect_incremental(proj, manifest_path=str(out / "manifest.json"))
    queued = [Path(f).name for files in again["new_files"].values() for f in files]
    assert queued == ["a.md"], queued
