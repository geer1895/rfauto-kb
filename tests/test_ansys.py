from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from design_kb.connectors import ansys
from design_kb.connectors.ansys import AnsysConnector
from design_kb.contracts import ExtractContext, FileRecord, Level

PROBE_RESULT = {
    "project": "patch", "aedt_version": "2025.1.0",
    "designs": [{
        "name": "HFSSModel", "type": "HFSS Modal Network", "solution_type": "Modal",
        "variables": {"patch_len": "L_free / 2", "substrate_h": "0.8mm"},
        "setups": {"Setup1": ["Sweep"]}, "excitations": ["Port1"], "boundaries": ["Radiation"],
        "optimetrics": ["OptimetricsSetup"], "mesh_setups": ["Length"], "reports": ["S Parameter Plot 1"],
        "objects": {"Patch": "copper", "Substrate": "Rogers RO4350B (tm)"}, "unread": [],
    }],
}
PROBE_SCRIPTING = """from design_kb.ansys_probe import _read_design
import json, sys


class Design:
    def GetName(self):
        return "Antenna"

    def GetDesignType(self):
        return "HFSS Modal Network"

    def GetSolutionType(self):
        raise RuntimeError("no solution type here")

    def GetVariables(self):
        return ["h", "w"]

    def GetVariableValue(self, name):
        return {"h": "1.6mm", "w": "30mm"}[name]

    def GetSetups(self):
        return ["Setup1"]

    def GetSweeps(self, setup):
        return ["Sweep", "LastAdaptive"]

    def GetExcitations(self):
        return ["Port1"]

    def GetBoundaries(self):
        return []

    def GetModule(self, name):
        raise AttributeError("no modules in a stand-in")

    def SetActiveModule(self, name):
        raise AttributeError("no modules in a stand-in")

    def SetActiveEditor(self, name):
        raise AttributeError("no editor in a stand-in")


print(json.dumps(_read_design(Design())))
"""


def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip(".").lower(), size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(path: Path, home: Path, **settings) -> list:
    return list(AnsysConnector().extract(context(path, home, **settings)))


def project(tmp_path: Path, *, results: bool = True) -> Path:
    source = tmp_path / "sources" / "patch.aedt"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"\xd0\xcf\x11\xe0" + b"a project, as far as this test is concerned" * 8)
    if results:
        (source.with_name("patch.aedtresults")).mkdir()
        (source.with_name("patch.aedtresults") / "result.bin").write_bytes(b"\0" * 64)
    return source


def test_a_project_is_registered_by_default_because_reading_it_starts_aedt(tmp_path: Path) -> None:
    source = project(tmp_path)
    (draft,) = read(source, tmp_path)
    assert draft.level == Level.CATALOG and "ansys_read" in draft.fields["note"]
    assert not (tmp_path / "tmp").exists()  # nothing was copied, nothing was started


def test_without_pyaedt_the_project_waits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = project(tmp_path)
    monkeypatch.setattr(ansys, "library", lambda: None)
    (draft,) = read(source, tmp_path, ansys_read=True)
    assert draft.level == Level.CATALOG and "PyAEDT is not installed" in draft.fields["note"]


def test_when_asked_the_project_is_read_from_a_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = project(tmp_path)
    before = source.read_bytes(), source.stat().st_mtime_ns
    seen = {}

    def probe(project_copy, out_json, *, version, timeout_s):
        seen.update(copy=Path(project_copy), version=version, timeout=timeout_s)
        out_json.write_text(__import__("json").dumps(PROBE_RESULT), encoding="utf-8")
        return PROBE_RESULT

    monkeypatch.setattr(ansys, "run_probe", probe)
    monkeypatch.setattr(ansys, "library", lambda: object())
    drafts = read(source, tmp_path, ansys_read=True, ansys_version="2025.1", ansys_timeout_s=120)

    # The copy lives in the scratch folder, with the results folder beside it, and the source did not move.
    assert seen["copy"] == tmp_path / "tmp" / "w" / "patch.aedt" and (seen["copy"].parent / "patch.aedtresults").is_dir()
    assert (source.read_bytes(), source.stat().st_mtime_ns) == before
    assert (seen["version"], seen["timeout"]) == ("2025.1", 120)

    whole, design = drafts
    assert whole.kind == "em_project" and whole.level == Level.TOOL and whole.method == "tool"
    assert whole.fields["project"] == "patch" and whole.fields["aedt_version"] == "2025.1.0"
    assert whole.fields["n_designs"] == 1 and whole.fields["unread"] == {} and "HFSSModel" in whole.text
    assert design.kind == "design" and design.locator == "design:HFSSModel" and design.parent == "root"
    assert (design.fields["type"], design.fields["solution_type"]) == ("HFSS Modal Network", "Modal")
    assert design.fields["variables"] == {"patch_len": "L_free / 2", "substrate_h": "0.8mm"}  # as written
    assert design.fields["setups"] == {"Setup1": ["Sweep"]} and design.fields["excitations"] == ["Port1"]
    assert design.fields["materials"] == ["Rogers RO4350B (tm)", "copper"] and design.fields["n_objects"] == 2
    assert "Port1" in design.text and "Radiation" in design.text and "copper" in design.text
    assert design.level == Level.TOOL


def test_when_aedt_takes_too_long_the_project_is_recorded_as_not_read(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    source = project(tmp_path, results=False)
    monkeypatch.setattr(ansys, "library", lambda: object())

    def slow(*args, **kwargs):
        raise TimeoutError("AEDT did not finish reading the copy within 5 s")

    monkeypatch.setattr(ansys, "run_probe", slow)
    (draft,) = read(source, tmp_path, ansys_read=True, ansys_timeout_s=5)
    assert draft.level == Level.CATALOG and "not read: timeout" in draft.fields["note"]


def test_a_project_too_large_to_copy_is_registered_with_the_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = project(tmp_path)
    monkeypatch.setattr(ansys, "library", lambda: object())
    monkeypatch.setattr(ansys, "run_probe", lambda *a, **k: pytest.fail("must not start AEDT"))
    (draft,) = read(source, tmp_path, ansys_read=True, ansys_copy_mb=0)
    assert draft.level == Level.CATALOG and "larger than 0 MB" in draft.fields["note"]


def test_an_archive_project_is_unpacked_into_the_scratch_folder_only(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "bundle.aedtz"
    with zipfile.ZipFile(source, "w") as box:
        box.writestr("design/patch.aedt", b"\xd0\xcf\x11\xe0project")
    monkeypatch.setattr(ansys, "library", lambda: object())
    seen = {}

    def probe(project_copy, out_json, **kwargs):
        seen["copy"] = Path(project_copy)
        out_json.write_text(__import__("json").dumps(PROBE_RESULT), encoding="utf-8")
        return PROBE_RESULT

    monkeypatch.setattr(ansys, "run_probe", probe)
    drafts = read(source, tmp_path, ansys_read=True)
    assert seen["copy"] == tmp_path / "tmp" / "w" / "unpacked" / "design" / "patch.aedt"
    assert [draft.kind for draft in drafts] == ["em_project", "design"]

    evil = tmp_path / "evil.aedtz"
    with zipfile.ZipFile(evil, "w") as box:
        box.writestr("../escape.aedt", b"\xd0\xcf\x11\xe0project")
    monkeypatch.setattr(ansys, "run_probe", lambda *a, **k: pytest.fail("must not start AEDT"))
    (draft,) = read(evil, tmp_path, ansys_read=True)
    assert draft.level == Level.CATALOG and "outside itself" in draft.fields["note"]
    assert not (tmp_path / "escape.aedt").exists()


def test_the_probe_reports_what_aedt_told_and_what_it_did_not(tmp_path: Path) -> None:
    import json
    import subprocess
    import sys

    script = tmp_path / "probe_stand_in.py"
    script.write_text(PROBE_SCRIPTING, encoding="utf-8")
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, encoding="utf-8",
                          cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    entry = json.loads(done.stdout)
    assert entry["name"] == "Antenna" and entry["type"] == "HFSS Modal Network"
    assert "solution_type" not in entry  # AEDT would not say: it is not guessed
    assert entry["variables"] == {"h": "1.6mm", "w": "30mm"} and entry["setups"] == {"Setup1": ["Sweep", "LastAdaptive"]}
    assert entry["excitations"] == ["Port1"] and entry["boundaries"] == []
    assert entry["unread"] == [
        "solution_type: RuntimeError: no solution type here",
        "optimetrics: AttributeError: no modules in a stand-in",
        "mesh_setups: AttributeError: no modules in a stand-in",
        "reports: AttributeError: no modules in a stand-in",
        "objects: AttributeError: no editor in a stand-in",
    ]
