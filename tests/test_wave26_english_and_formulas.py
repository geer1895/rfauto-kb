"""Wave 26A tests: English RF terminology, UK/US variants, unit twins, LaTeX/RF symbols, part numbers, CamelCase."""

from __future__ import annotations

import pytest

from design_kb.formula_normalizer import (
    normalize_index_tokens,
    normalize_query_text,
    uk_us_variants,
)
from design_kb.synonyms import DEFAULT_SYNONYM_GROUPS, expand_terms
from design_kb.textutil import extra_rf_tokens, match_terms, token_string, tokenize


@pytest.mark.parametrize(
    ("uk", "us"),
    [
        ("analyser", "analyzer"),
        ("analysers", "analyzers"),
        ("centre", "center"),
        ("centres", "centers"),
        ("polarisation", "polarization"),
        ("polarisations", "polarizations"),
        ("optimisation", "optimization"),
        ("optimisations", "optimizations"),
        ("modelling", "modeling"),
        ("metre", "meter"),
        ("millimetre", "millimeter"),
        ("millimetres", "millimeters"),
        ("behaviour", "behavior"),
        ("colour", "color"),
        ("aluminium", "aluminum"),
        ("catalogue", "catalog"),
        ("normalised", "normalized"),
        ("characterisation", "characterization"),
        ("parametrise", "parameterize"),
        ("synthesise", "synthesize"),
        ("minimise", "minimize"),
        ("maximise", "maximize"),
    ],
)
def test_uk_us_spelling_bidirectional(uk: str, us: str) -> None:
    assert us in uk_us_variants(uk)
    assert uk in uk_us_variants(us)
    assert us in uk_us_variants(uk.upper())
    assert uk in normalize_index_tokens(f"RF {us} study")
    assert us in normalize_index_tokens(f"RF {uk} study")
    assert uk_us_variants("wilkinson") == ()


def test_frequency_and_length_unit_equivalences() -> None:
    q_ghz = normalize_query_text("2.4 GHz patch")
    assert "2400 MHz" in q_ghz["equivalents"]
    assert "2400" in q_ghz["normalized_terms"]
    assert "mhz" in q_ghz["normalized_terms"]

    q_ghz_tight = normalize_query_text("2.4GHz")
    assert "2400 MHz" in q_ghz_tight["equivalents"]
    assert "2400mhz" in q_ghz_tight["normalized_terms"]

    q_mhz = normalize_query_text("2400 MHz filter")
    assert "2.4 GHz" in q_mhz["equivalents"]
    assert "2.4ghz" in q_mhz["normalized_terms"]

    q_58 = normalize_query_text("5800 MHz coupler")
    assert "5.8 GHz" in q_58["equivalents"]

    q_1g = normalize_query_text("1000 MHz")
    assert "1 GHz" in q_1g["equivalents"]

    # mil <-> mm (1 mil = 0.0254 mm)
    for mils, mm_str in (("10 mil", "0.254 mm"), ("20 mil", "0.508 mm"), ("30 mil", "0.762 mm"), ("60 mil", "1.524 mm")):
        q_mil = normalize_query_text(f"thickness {mils}")
        assert mm_str in q_mil["equivalents"]
        q_mm = normalize_query_text(f"thickness {mm_str}")
        assert mils in q_mm["equivalents"]

    # "millimeter" must not trigger "mil"
    assert "mm" not in normalize_index_tokens("millimeter substrate")
    assert "2400" in normalize_index_tokens("center frequency 2.4 GHz")
    assert "0.508" in normalize_index_tokens("20 mil RO4350B")


def test_impedance_and_db_spacing_normalization() -> None:
    for variant in ("50 Ω", "50Ω", "50 ohm", "50-ohm"):
        toks = normalize_index_tokens(f"port {variant} line")
        assert "50" in toks
        assert "ohm" in toks
        assert "50ohm" in toks

    for variant in ("3dB", "3-dB", "3 dB"):
        toks = normalize_index_tokens(f"loss {variant} max")
        assert "3" in toks
        assert "db" in toks
        assert "3db" in toks

    assert "50 ohm" in normalize_query_text("50Ω line")["equivalents"]
    assert "3db" in normalize_query_text("3 dB bandwidth")["equivalents"]
    assert "3 dB" in normalize_query_text("3dB bandwidth")["equivalents"]


def test_latex_and_unicode_rf_symbols() -> None:
    for expr in (r"\varepsilon_r", r"\varepsilon_{r}", r"\epsilon_r", r"\epsilon_{r}", "ε_r", "εr"):
        toks = normalize_index_tokens(f"substrate {expr} = 3.48")
        assert "er" in toks and "dk" in toks

    for expr in (r"\tan\delta", "tan δ", "tan_delta", "tanδ"):
        toks = normalize_index_tokens(f"loss {expr} = 0.0037")
        assert "tan_delta" in toks and "df" in toks

    for expr, sym in (
        (r"S_{11}", "s11"),
        (r"S_{21}", "s21"),
        ("|S11|", "s11"),
        ("S(1,1)", "s11"),
        ("S(2, 1)", "s21"),
        ("S_{12}", "s12"),
        ("S_{22}", "s22"),
    ):
        assert sym in normalize_index_tokens(f"measured {expr} curve")

    for expr in (r"\lambda/4", "λ/4", "lambda/4", "quarter-wave", "quarter wave"):
        toks = normalize_index_tokens(f"{expr} transformer")
        assert "quarter_wave" in toks and "lambda_4" in toks

    q_qw = normalize_query_text(r"\lambda/4 transformer")
    assert "quarter wave" in q_qw["equivalents"]

    assert "z0" in normalize_index_tokens(r"Z_{0} = 50")
    assert "z0" in normalize_index_tokens("Z_0 = 50")
    assert "f0" in normalize_index_tokens(r"f_{0} = 2.4")
    assert "ql" in normalize_index_tokens(r"Q_{L} = 120")
    assert "qu" in normalize_index_tokens(r"Q_{u} = 250")

    # Guard against prose false positives like "is 24 mm" -> s24
    assert "s24" not in normalize_index_tokens("width is 24 mm")
    assert "z0" not in normalize_index_tokens("hz 0 offset")


def test_part_numbers_and_camelcase_splitting() -> None:
    for text, expected in (
        ("RO4350B", "ro4350b"),
        ("RO4003C", "ro4003c"),
        ("FR-4", "fr4"),
        ("QFN-16", "qfn16"),
        ("BGA-256", "bga256"),
        ("WD-2242", "wd2242"),
        ("SMA-J", "smaj"),
    ):
        toks = normalize_index_tokens(f"using {text} package")
        assert expected in toks

    assert "fr-4" in normalize_index_tokens("FR-4 laminate")
    assert "branchline" not in normalize_index_tokens("branch-line coupler")

    camel = normalize_index_tokens("MicrostripPatchAntenna ReturnLossDB EnforcePassivity")
    for sub in (
        "microstrippatchantenna",
        "microstrip",
        "patch",
        "antenna",
        "returnlossdb",
        "return",
        "loss",
        "db",
        "enforcepassivity",
        "enforce",
        "passivity",
    ):
        assert sub in camel

    # Units like GHz / dBm must not be split as CamelCase.
    unit_toks = normalize_index_tokens("2.4 GHz 10 dBm")
    assert "hz" not in unit_toks
    assert "bm" not in unit_toks


def test_textutil_backward_compat_and_additive_token_string() -> None:
    # tokenize() stays strictly backward compatible
    assert tokenize("2.4GHz") == ["2.4", "ghz"]
    assert tokenize("S11_db_max") == ["s", "11", "s11", "db", "max"]
    assert tokenize("Wilkinson") == ["wilkinson"]
    assert tokenize("arm_len_mm = 18.1") == ["arm", "len", "mm", "18.1"]
    assert tokenize("S11 滤波") == ["s", "11", "s11", "滤", "波", "滤波"]

    # token_string() preserves exact base tokens prefix and adds normalized RF tokens
    assert token_string("S11 滤波").split() == ["s", "11", "s11", "滤", "波", "滤波"]
    indexed = token_string("2.4 GHz analyser MicrostripPatchAntenna FR-4").split()
    assert indexed[:6] == ["2.4", "ghz", "analyser", "microstrippatchantenna", "fr", "4"]
    assert "2400" in indexed
    assert "analyzer" in indexed
    assert "microstrip" in indexed
    assert "patch" in indexed
    assert "antenna" in indexed
    assert "fr4" in indexed
    assert extra_rf_tokens("20 mil") == normalize_index_tokens("20 mil")

    # match_terms() produces valid quoted FTS5 expressions without syntax breakage
    assert match_terms(r"S_{11}") == ['"s"', '"11"']
    assert match_terms(r"\varepsilon_r") == ['"varepsilon"', '"r"']
    assert match_terms("2.4GHz") == ['"2.4"', '"ghz"*']


def test_synonym_groups_expansion_and_non_conflict() -> None:
    # Original 27 groups + 45+ new IEEE/datasheet RF groups = 72+
    assert len(DEFAULT_SYNONYM_GROUPS) >= 70

    # Zero forbidden private terms, zero ultra-ambiguous 2-letter acronyms, and no unintended duplicates
    allowed_legacy_shared = {"series_w_mm", "shunt_w_mm", "arm_len_mm"}
    seen_terms: dict[str, int] = {}
    for idx, group in enumerate(DEFAULT_SYNONYM_GROUPS):
        for term in group:
            low = term.lower().strip()
            for forbidden in ("rfauto", "ollama", "embedding_concurrent_requests", "不限并发"):
                assert forbidden not in low
            assert low not in ("sa", "ar"), f"ambiguous acronym {low!r} in group {idx}"
            if low in seen_terms and low not in allowed_legacy_shared:
                pytest.fail(f"duplicate term {low!r} across groups {seen_terms[low]} and {idx}")
            seen_terms[low] = idx

    # Spot-check new groups and merged acronyms
    assert "vector network analyzer" in expand_terms("VNA measurement").added_terms
    assert "low noise amplifier" in expand_terms("LNA gain").added_terms
    assert "bandpass filter" in expand_terms("BPF ripple").added_terms
    assert "noise figure" in expand_terms("NF target").added_terms
    assert "return loss" in expand_terms("RL spec").added_terms
    assert "insertion loss" in expand_terms("IL max").added_terms
    assert "dielectric constant" in expand_terms("Dk value").added_terms
    assert "loss tangent" in expand_terms("Df value").added_terms
    assert "substrate integrated waveguide" in expand_terms("SIW cavity").added_terms
    assert "rogers 4350b" in expand_terms("RO4350B board").added_terms
    assert "device under test" in expand_terms("DUT fixture").added_terms

    # Short acronym boundaries must not false-trigger
    assert not expand_terms("dkb search tool").has_expansion
    assert not expand_terms("eval_point table").has_expansion
    assert not expand_terms("early url filter").has_expansion

    # Trigger-span deduplication: grounded coplanar waveguide fires gcpw, not cpw
    gcpw_exp = expand_terms("grounded coplanar waveguide line")
    assert "gcpw" in gcpw_exp.added_terms
    assert "共面波导" not in gcpw_exp.added_terms

    # Formula normalization integration inside expand_terms()
    combo = expand_terms("2.4 GHz analyser", max_added=10)
    assert "analyzer" in combo.added_terms
    assert "2400 MHz" in combo.added_terms
    combo_off = expand_terms("2.4 GHz analyser", max_added=10, normalize_formulas=False)
    assert not combo_off.has_expansion

    sym_exp = expand_terms(r"measured S_{11} and \varepsilon_r on 20 mil", max_added=10)
    assert "s11" in sym_exp.added_terms
    assert "er" in sym_exp.added_terms
    assert "0.508 mm" in sym_exp.added_terms
