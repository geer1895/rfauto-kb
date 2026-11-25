from __future__ import annotations

from pathlib import Path

from design_kb.readers.touchstone import read_touchstone


def touchstone_text(
    n_ports: int,
    *,
    points: int = 5,
    offdiagonal_zero: bool = False,
    option: str | None = "# GHz S DB R 50",
    wrapped: bool | None = None,
) -> str:
    """A valid Touchstone 1.0 document. Three or more ports wrap unless told otherwise."""
    lines = ["! generated for a test"]
    if option is not None:
        lines.append(option)
    wrap = n_ports >= 3 if wrapped is None else wrapped
    for index in range(points):
        frequency = 1.0 + 0.1 * index
        values: list[float] = []
        for i in range(n_ports):
            for j in range(n_ports):
                if i == j:
                    values += [-20.0, -10.0]
                elif offdiagonal_zero:
                    values += [0.0, 0.0]
                else:
                    values += [-30.0, -45.0]
        if wrap:
            for row in range(n_ports):
                first = frequency if row == 0 else values[2 * n_ports * row]
                lines.append(" ".join(f"{v:.6f}" for v in [first] + values[2 * n_ports * row : 2 * n_ports * (row + 1)]))
        else:
            lines.append(" ".join(f"{v:.6f}" for v in [frequency] + values))
    return "\n".join(lines) + "\n"


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="ascii")
    return path


def test_port_counts_for_every_layout(tmp_path: Path) -> None:
    for n_ports in range(1, 10):
        path = _write(tmp_path, f"a.s{n_ports}p", touchstone_text(n_ports))
        info = read_touchstone(path)
        assert info.n_ports == n_ports, n_ports
        assert info.n_points == 5 and info.freq_unit == "GHZ" and info.data_format == "DB"
        assert info.f_min_hz == 1e9 and abs(info.f_max_hz - 1.4e9) < 1.0
        # No verdict for a one-port file: it has no off-diagonal terms at all.
        assert info.offdiagonal_all_zero is (False if n_ports >= 2 else None)
        assert info.issues == []


def test_zero_filled_flag_also_works_for_wrapped_matrices(tmp_path: Path) -> None:
    for n_ports in (3, 5, 9):
        filled = read_touchstone(_write(tmp_path, "f.sNp".replace("N", str(n_ports)), touchstone_text(n_ports)))
        hollow = read_touchstone(
            _write(tmp_path, "h.sNp".replace("N", str(n_ports)), touchstone_text(n_ports, offdiagonal_zero=True))
        )
        assert filled.n_ports == n_ports
        assert filled.offdiagonal_all_zero is False and hollow.offdiagonal_all_zero is True


def test_four_port_wrapped_and_two_port_line_have_the_same_width(tmp_path: Path) -> None:
    wide = _write(tmp_path, "four.s4p", touchstone_text(4))
    narrow = _write(tmp_path, "two.s2p", touchstone_text(2))
    assert read_touchstone(wide).n_ports == 4
    assert read_touchstone(narrow).n_ports == 2
    # With no hint in the name the layout has to decide, and says so.
    for name, text, ports in (("x.txt", touchstone_text(4), 4), ("y.txt", touchstone_text(2), 2)):
        info = read_touchstone(_write(tmp_path, name, text))
        assert info.n_ports == ports
        assert any("inferred from the layout" in issue for issue in info.issues) == (ports == 4)


def test_name_that_disagrees_with_the_data_is_reported_not_trusted(tmp_path: Path) -> None:
    path = _write(tmp_path, "mislabeled.s2p", touchstone_text(3, wrapped=False))
    info = read_touchstone(path)
    assert info.n_ports == 3 and info.n_ports_from_name == 2
    assert any("file name says 2 ports, data has 3" in issue for issue in info.issues)


def test_zero_filled_matrix_is_flagged(tmp_path: Path) -> None:
    filled = read_touchstone(_write(tmp_path, "full.s2p", touchstone_text(2)))
    hollow = read_touchstone(_write(tmp_path, "hollow.s2p", touchstone_text(2, offdiagonal_zero=True)))
    assert filled.offdiagonal_all_zero is False
    assert hollow.offdiagonal_all_zero is True  # reported; what it means is not decided here


def test_missing_option_line_and_old_number_style(tmp_path: Path) -> None:
    text = touchstone_text(1, option=None).replace("-20.000000", "-2.0D+01")
    info = read_touchstone(_write(tmp_path, "old.s1p", text))
    assert info.n_ports == 1 and info.n_points == 5 and info.data_format is None
    assert any("no option line" in issue for issue in info.issues)
    assert info.freq_multiplier == 1.0  # no unit recorded: hertz, and nothing claimed


def test_touchstone_two_is_recognised_and_left_alone(tmp_path: Path) -> None:
    path = _write(tmp_path, "new.ts", "[Version] 2.0\n# Hz S DB R 50\n1e9 0 0 0 0 0 0 0 0\n")
    info = read_touchstone(path)
    assert info.version_2 is True and info.n_points == 0 and info.n_ports is None


def test_garbage_does_not_crash(tmp_path: Path) -> None:
    info = read_touchstone(_write(tmp_path, "junk.s2p", "hello world\n!\n1 2\n"))
    assert info.issues and info.n_ports is None


def test_fields_are_json_safe_and_keep_the_comment(tmp_path: Path) -> None:
    fields = read_touchstone(_write(tmp_path, "a.s2p", touchstone_text(2))).to_fields()
    assert fields["reference_impedance_comment"] == "50"
    assert set(fields) >= {"n_ports", "n_points", "f_min_hz", "f_max_hz", "offdiagonal_all_zero"}
