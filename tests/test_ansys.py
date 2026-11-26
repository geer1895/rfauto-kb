from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from design_kb.ansys_probe import read_project
from design_kb.connectors import ansys
from design_kb.connectors.ansys import AnsysConnector
from design_kb.contracts import ExtractContext, FileRecord, Level

PROBE_RESULT = {
    "project": "patch", "aedt_version": "Ansoft.ElectronicsDesktop.2025.1",
    "designs": [{
        "name": "HFSSModel", "type": "HFSS", "solution_type": "Modal",
        "variables": {"patch_len": "L_free / 2", "substrate_h": "0.8mm"},
        "setups": {"Setup1": ["Sweep"]}, "excitations": ["PortInput:1"], "boundaries": ["Radiation"],
        "optimizations": ["OptimetricsSetup"], "mesh_operations": ["Length"], "reports": ["S Parameter Plot 1"],
        "objects": {"Patch": "copper", "Substrate": "rogers ro4350 (tm)"}, "unread": [],
    }],
}


class _Variable:
    def __init__(self, expression: str) -> None:
        self.expression = expression


class _Object:
    def __init__(self, material: str) -> None:
        self.material_name = material


class _Modeler:
    object_names = ["Patch", "Ground"]
    _objects = {"Patch": _Object("copper"), "Ground": _Object("")}

    def __getitem__(self, name: str):
        return self._objects[name]


class _DesktopApp:
    """Stands in for PyAEDT's Hfss object: the same attributes, none of AEDT.

    Its second design is there to show what happens when AEDT will not say:
    every read of it fails, and the probe writes that down.
    """

    project_name = "antenna"
    aedt_version_id = "2025.1"
    design_list = ["Antenna", "Broken design"]
    desktop_class = type("D", (), {"aedt_version_string": "Ansoft.ElectronicsDesktop.2025.1"})()
    closed: list[str] = []

    def __init__(self) -> None:
        self.active = "Antenna"

    def _read(self, value):
        if self.active == "Broken design":
            raise RuntimeError("not available in this stand-in")
        return value

    @property
    def design_type(self):
        return self._read("HFSS")

    @property
    def solution_type(self):
        return self._read("Modal")

    @property
    def excitation_names(self):
        return self._read(["PortInput:1"])

    @property
    def boundaries(self):
        return self._read(["RadiationBoundary"])

    @property
    def setup_sweeps_names(self):
        return self._read({"Setup1": ["Nominal", "Sweep"]})

    @property
    def variable_manager(self):
        return self._read(type("V", (), {"variables": {"h": _Variable("1.6mm"), "w": _Variable("30mm")}})())

    @property
    def modeler(self):
        return self._read(_Modeler())

    @property
    def post(self):
        return self._read(type("P", (), {"all_report_names": []})())

    @property
    def optimizations(self):
        return self._read(type("O", (), {"design_setups": {"Optim1": object()}})())

    @property
    def mesh(self):
        return self._read(type("Mesh", (), {"meshoperations": ["Length"]})())

    def set_active_design(self, name: str) -> None:
        self.active = name

    def close_project(self, name: str, save: bool = True) -> None:
        self.closed.append(f"close {name} save={save}")

    def release_desktop(self, close_projects: bool = True, close_desktop: bool = True) -> None:
        self.closed.append("release")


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

    def probe(project_copy, out_json, *, version, timeout_s, cwd):
        seen.update(copy=Path(project_copy), version=version, timeout=timeout_s, cwd=Path(cwd))
        out_json.write_text(__import__("json").dumps(PROBE_RESULT), encoding="utf-8")
        return PROBE_RESULT

    monkeypatch.setattr(ansys, "run_probe", probe)
    monkeypatch.setattr(ansys, "library", lambda: object())
    drafts = read(source, tmp_path, ansys_read=True, ansys_version="2025.1", ansys_timeout_s=120)

    # The copy lives in the scratch folder, with the results folder beside it, and the source did not move.
    assert seen["copy"] == tmp_path / "tmp" / "w" / "patch.aedt" and (seen["copy"].parent / "patch.aedtresults").is_dir()
    assert (source.read_bytes(), source.stat().st_mtime_ns) == before
    assert (seen["version"], seen["timeout"]) == ("2025.1", 120)
    assert seen["cwd"] == seen["copy"].parent  # AEDT litters its working folder: that is the scratch one

    whole, design = drafts
    assert whole.kind == "em_project" and whole.level == Level.TOOL and whole.method == "tool"
    assert whole.fields["project"] == "patch" and whole.fields["unread"] == {} and "HFSSModel" in whole.text
    assert whole.evidence == {"tool": "AEDT Ansoft.ElectronicsDesktop.2025.1", "copied_as": "patch.aedt"}
    assert design.kind == "design" and design.locator == "design:HFSSModel" and design.parent == "root"
    assert (design.fields["type"], design.fields["solution_type"]) == ("HFSS", "Modal")
    assert design.fields["variables"] == {"patch_len": "L_free / 2", "substrate_h": "0.8mm"}  # as written
    assert design.fields["setups"] == {"Setup1": ["Sweep"]} and design.fields["excitations"] == ["PortInput:1"]
    assert design.fields["materials"] == ["copper", "rogers ro4350 (tm)"] and design.fields["n_objects"] == 2
    assert design.fields["optimizations"] == ["OptimetricsSetup"] and design.fields["mesh_operations"] == ["Length"]
    assert "patch_len = L_free / 2" in design.text and "PortInput:1" in design.text and "Patch: copper" in design.text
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


def test_a_project_too_large_to_copy_is_registered_with_the_reason(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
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
    app = _DesktopApp()
    report = read_project(Path("copy.aedt"), "2025.1", opener=lambda path, version: app)

    assert (report["project"], report["aedt_version"]) == ("antenna", "Ansoft.ElectronicsDesktop.2025.1")
    antenna, broken = report["designs"]
    assert antenna["unread"] == []
    assert (antenna["type"], antenna["solution_type"]) == ("HFSS", "Modal")
    assert antenna["variables"] == {"h": "1.6mm", "w": "30mm"}  # as written, with their units
    assert antenna["setups"] == {"Setup1": ["Nominal", "Sweep"]} and antenna["excitations"] == ["PortInput:1"]
    assert antenna["objects"] == {"Patch": "copper", "Ground": ""}
    assert antenna["optimizations"] == ["Optim1"] and antenna["reports"] == [] \
        and antenna["mesh_operations"] == ["Length"]
    # A design AEDT would not tell about is listed with what went missing; nothing is guessed for it.
    assert broken["name"] == "Broken design" and "type" not in broken
    assert [item.split(":")[0] for item in broken["unread"]] == [
        "type", "solution_type", "variables", "setups", "excitations", "boundaries", "objects", "reports",
        "optimizations", "mesh_operations",
    ]
    assert app.closed == ["close antenna save=False", "release"]  # closed without saving the copy


def test_a_probe_that_cannot_open_the_project_says_so() -> None:
    def opener(path, version):
        raise RuntimeError("licence not available")

    # The probe lets it out; the script that wraps the probe turns it into the project's error record.
    with pytest.raises(RuntimeError, match="licence not available"):
        read_project(Path("copy.aedt"), None, opener=opener)
