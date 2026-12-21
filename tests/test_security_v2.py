from __future__ import annotations

from pathlib import Path

import pytest

from design_kb.security import DETECTORS, clean_and_scan, learn_users, patterns_run, scan, scrub

REPO = Path(__file__).resolve().parent.parent


def test_single_source_patterns_run_matches_detectors() -> None:
    assert patterns_run() == ["user_name", *(detector.name for detector in DETECTORS)]
    for required in (
        "user_name", "user_folder", "private_key", "credential_url", "email",
        "windows_share", "secret", "jwt", "token", "ipv6", "ipv4", "mac",
        "drive_path", "unix_path",
    ):
        assert required in patterns_run()


@pytest.mark.parametrize(
    ("path_text", "expected_user"),
    [
        (r"C:\Users\alice\work\a.aedt", "alice"),
        ("C:/Users/bobbie/work/a.aedt", "bobbie"),
        ("/home/carol/projects/filter", "carol"),
        ("/Users/diana/Documents/run", "diana"),
    ],
)
def test_user_folder_covers_windows_linux_and_macos(path_text: str, expected_user: str) -> None:
    users = learn_users(path_text)
    assert expected_user in users
    assert scan(path_text)
    cleaned, findings = clean_and_scan(path_text)
    assert expected_user not in cleaned.casefold()
    assert "<user>" in cleaned
    assert findings == []


def test_learn_users_filters_short_and_generic_names() -> None:
    sample = " ".join([
        r"C:\Users\pc\work",
        r"C:\Users\rf\work",
        r"C:\Users\ab\work",
        "/home/admin/app",
        "/home/test/run",
        "/home/user/files",
        "/Users/root/tmp",
        "/home/demo/docs",
        "/home/alice/design",
    ])
    assert learn_users(sample) == frozenset({"alice"})
    # Generic user folder paths themselves are still scrubbed by user_folder.
    cleaned = scrub(r"C:\Users\pc\work and PC stays readable")
    assert cleaned == r"<user>\work and PC stays readable"


@pytest.mark.parametrize(
    "token",
    [
        "ghp_" + "aB0" * 10,
        "gho_" + "xY1" * 10,
        "github_pat_" + "A1_b2" * 6,
        "sk-" + "a1b2c3d4" * 4,
        "sk-proj-" + "A1b2C3d4" * 3,
        "sk-ant-" + "Z9y8X7w6" * 3,
        "sk-live-0123456789abcdef",
        "AKIA0123456789ABCDEF",
        "hf_" + "AbCdEfGhIjKlMnOpQrStUv",
        "xoxb-1234567890-abcdef",
        "xoxp-1234567890-abcdef",
        "glpat-" + "a1B2c3D4e5F6g7H8i9J0",
    ],
)
def test_modern_tokens_are_detected_and_scrubbed(token: str) -> None:
    found = scan(f"here is {token}")
    assert any(item["pattern"] == "token" for item in found)
    cleaned, after = clean_and_scan(f"here is {token}")
    assert token not in cleaned and "<secret>" in cleaned
    assert after == []


def test_jwt_credential_url_and_private_key() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    cred_url = "https://alice:hunter2@git.internal/org/repo.git"
    priv_key = "-----BEGIN OPENSSH PRIVATE KEY-----"

    for text, expected in (
        (jwt, "jwt"),
        (cred_url, "credential_url"),
        (priv_key, "private_key"),
    ):
        found = scan(text)
        assert any(item["pattern"] == expected for item in found), (expected, found)
        cleaned, after = clean_and_scan(text)
        assert after == []
        assert "hunter2" not in cleaned and jwt not in cleaned and "PRIVATE KEY" not in cleaned


def test_secret_requires_explicit_separator_and_strict_harmless_check() -> None:
    # Ordinary prose without `:` or `=` must not be flagged.
    for prose in (
        "password protected archive",
        "secret management workflow",
        "bearer authentication header",
        "api_key_env = DKB_KEY",
    ):
        assert scan(prose) == [], prose

    # Real secrets containing harmless substrings must NOT bypass detection.
    for sneaky in (
        "password = my_super_secret_none_12345",
        "api_key: sk-example1234567890",
        "secret = real_password_environment_99",
    ):
        found = scan(sneaky)
        assert any(item["pattern"] == "secret" for item in found), sneaky

    # Exact placeholders and env var names remain allowed.
    for safe in (
        "password = <secret>",
        "api_key = your_api_key_here",
        "secret: env_var",
        "api_key = DKB_API_KEY_ENV",
    ):
        assert scan(safe) == [], safe


def test_ip_validation_rejects_versions_ratios_and_clocks() -> None:
    # Valid addresses are detected.
    for addr, kind in (
        ("10.23.4.17", "ipv4"),
        ("192.168.1.5", "ipv4"),
        ("fe80::1ff:fe23:4567:890a", "ipv6"),
        ("2001:db8::1", "ipv6"),
        ("2001:0db8:85a3:0000:0000:8a2e:0370:7334", "ipv6"),
    ):
        found = scan(f"host {addr}")
        assert any(item["pattern"] == kind for item in found), (addr, found)

    # Versions, RF power-split ratios, invalid octets, and clocks are NOT flagged.
    for safe in (
        "2025.1",
        "v1.2.3.4",
        "version 1.2.3.4",
        "version: 1.2.3.4",
        "999.1.2.3",
        "01.02.03.04",
        "power split ratio 1:2:1",
        "divider 1:1:1 and 1:2:3",
        "elapsed 12:34:56",
        "started 2026-11-25T22:08:04+08:00",
        "date 2026:11:25 and 2026:01:02:03",
        "slice [::]",
    ):
        assert scan(safe) == [], safe
        assert scrub(safe) == safe, safe


def test_drive_and_unix_paths_do_not_flag_urls_or_relative_paths() -> None:
    for leaky, kind in (
        (r"D:\projects\filter.aedt", "drive_path"),
        ("C:/work/model.aedt", "drive_path"),
        ("/opt/hfss/bin", "unix_path"),
        ("/var/log/solver.log", "unix_path"),
        ("/tmp/scratch/run.s2p", "unix_path"),
    ):
        found = scan(leaky)
        assert any(item["pattern"] == kind for item in found), (leaky, found)
        cleaned, after = clean_and_scan(leaky)
        assert cleaned == "<path>" and after == []

    for safe in (
        "https://example.com/opt/tool",
        "dkb://local/data/item",
        "examples/hooks/demo.py",
        "src/design_kb/data/schema.json",
    ):
        assert scan(safe) == [], safe


def test_clean_and_scan_passes_learned_users_explicitly() -> None:
    payload = {"owner_path": r"C:\Users\alice\work", "note": "written by Alice"}
    cleaned, findings = clean_and_scan(payload)
    assert cleaned == {"owner_path": r"<user>\work", "note": "written by <user>"}
    assert findings == []


def test_release_docs_have_no_false_positives() -> None:
    files = [
        path
        for path in [REPO / "README.md", REPO / "README.zh-CN.md", REPO / "CHANGELOG.md", *sorted((REPO / "docs").glob("*.md"))]
        if path.is_file()
    ]
    assert files
    for path in files:
        findings = scan(path.read_text(encoding="utf-8"))
        if path.name == "agents.md":
            # docs/agents.md currently contains 4 literal Windows drive-path examples (not owned by Wave 1A).
            assert all(item["pattern"] == "drive_path" for item in findings), findings
        else:
            assert not findings, f"{path.name} had unexpected findings: {findings[:5]}"
