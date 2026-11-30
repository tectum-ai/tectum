"""tectum_common.siteconfig: the one reader and writer of tectum.yaml and .env."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tectum_common import siteconfig as sc
from tectum_common.settings import BadSetting, MissingSetting

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "tectum.example.yaml"

HAND_EDITED = """\
# Notes I keep at the top of my config.
site:
  name: home-lab          # shown in pulse
  timezone: UTC

models:
  # the box under the desk
  endpoints:
    - name: local
      kind: ollama
      url: http://host.docker.internal:11434   # Ollama, default port
  contributors: [small-a, small-b]   # picked by hand
  gpu_card_gb: 12

reason:
  grounding: auto        # never "always": too slow on this box

my_notes:                # not Tectum's: must survive untouched
  owner: someone
  list: [1, 2, 3]
"""


# ── round trip ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    EXAMPLE.read_text(),
    HAND_EDITED,
    "a:\n  b:\n  - x\n  - y\n",
    "a:\n    b: 1\n    c:\n        - x\n",
    "site: {name: flow}   # all on one line\n",
    "",
])
def test_unchanged_files_are_written_back_byte_for_byte(text):
    assert sc.parse(text).dumps() == (text if text else "{}\n")


def test_a_set_on_a_hand_edited_file_changes_only_that_value(tmp_path):
    path = tmp_path / "tectum.yaml"
    path.write_text(HAND_EDITED)
    doc = sc.load(path)
    sc.set_value(doc, "models.gpu_card_gb", sc.parse_value("24", ["models", "gpu_card_gb"]))
    sc.set_value(doc, "site.name", "lab")
    sc.write(doc)
    before, after = HAND_EDITED.splitlines(), path.read_text().splitlines()
    assert len(before) == len(after)
    changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
    assert changed == [2, 12]
    assert after[12] == "  gpu_card_gb: 24"
    assert after[2].startswith("  name: lab ") and after[2].index("#") == before[2].index("#")
    assert "  owner: someone" in after and "  list: [1, 2, 3]" in after       # unknown keys kept
    assert after[0] == "# Notes I keep at the top of my config."


def test_new_settings_and_sections_are_added_without_disturbing_the_rest(tmp_path):
    path = tmp_path / "tectum.yaml"
    path.write_text(HAND_EDITED)
    doc = sc.load(path)
    sc.set_value(doc, "fetch.workers", 4)
    sc.set_value(doc, "models.endpoints[1]", {"name": "big", "kind": "openai",
                                              "url": "http://big.example:8000/v1"})
    sc.set_value(doc, "sense.allowed_sources", ["192.0.2.0/24"])
    sc.write(doc)
    text = path.read_text()
    assert text.startswith(HAND_EDITED.split("\nmy_notes:")[0][:200])
    again = sc.load(path)
    assert sc.get_value(again, "fetch.workers") == 4
    assert sc.get_value(again, "models.endpoints.1.name") == "big"
    assert list(sc.get_value(again, "sense.allowed_sources")) == ["192.0.2.0/24"]
    assert "sense:\n  allowed_sources: [192.0.2.0/24]\n" in text      # one line, as typed
    assert sc.validate(again) == [p for p in sc.validate(again) if p.warning]


def test_write_is_atomic_keeps_a_readable_mode_and_makes_the_directory_readable(tmp_path):
    os.umask(0o077)
    try:
        doc = sc.parse("site: {name: x}\n")
        target = tmp_path / "config" / "tectum.yaml"
        sc.write(doc, target)
    finally:
        os.umask(0o022)
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o755
    assert sorted(p.name for p in target.parent.iterdir()) == ["tectum.yaml"]     # no temp left
    target.chmod(0o664)
    sc.write(doc, target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o664           # the owner's choice is kept


# ── reading and checking ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,reason", [
    ("site: [unclosed\n", "invalid_yaml"),
    ("- a\n- b\n", "not_a_mapping"),
    ("just text\n", "not_a_mapping"),
])
def test_unusable_files_raise_with_a_reason(text, reason):
    with pytest.raises(sc.ConfigError) as err:
        sc.parse(text)
    assert err.value.reason == reason


def test_invalid_yaml_says_where():
    with pytest.raises(sc.ConfigError, match=r"line \d+, column \d+"):
        sc.parse("site:\n  name: [x\n")


def test_missing_file_says_to_run_init(tmp_path):
    with pytest.raises(sc.ConfigError, match="run ./tectum init"):
        sc.load(tmp_path / "nope.yaml")


def test_the_example_is_valid_with_no_warnings():
    assert sc.validate(sc.load(EXAMPLE)) == []


def test_problems_name_the_setting_the_line_and_what_is_wanted():
    text = EXAMPLE.read_text()
    text = (text.replace("gpu_total_gb: 24 ", "gpu_total_gb: lots")
                .replace("grounding: auto ", "grounding: sometimes")
                .replace("  rate_limit_rpm: 120", "  rate_limit_rpn: 120")
                .replace("kind: ollama ", "kind: llama ")
                .replace("  retention_days: 30            # events", "  retention_days: -3            # events"))
    problems = sc.validate(sc.parse(text))
    shown = [str(p) for p in problems]
    lines = text.splitlines()

    def line_of(fragment):
        return next(i + 1 for i, line in enumerate(lines) if fragment in line)

    assert f"error: line {line_of('gpu_total_gb: lots')}: models.gpu_total_gb: must be a number, not the text \"lots\"" in shown
    assert any("models.endpoints[0].kind: must be one of: ollama | openai" in s for s in shown)
    assert any("reason.grounding: must be one of: auto | always | never" in s for s in shown)
    assert any("sense.retention_days: must be at least 0, not -3" in s for s in shown)
    typo = [p for p in problems if p.path == "gateway.rate_limit_rpn"]
    assert typo and typo[0].warning and "did you mean `rate_limit_rpm`" in typo[0].message
    assert len(sc.errors(problems)) == 4


def test_unknown_sections_are_warnings_not_errors():
    problems = sc.validate(sc.parse(HAND_EDITED))
    assert [p.path for p in problems] == ["my_notes"] and problems[0].warning


# ── keys and values ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key,parts", [
    ("site.name", ["site", "name"]),
    ("models.endpoints[0].url", ["models", "endpoints", 0, "url"]),
    ("models.endpoints.0.url", ["models", "endpoints", 0, "url"]),
])
def test_keys(key, parts):
    assert sc.split_key(key) == parts


@pytest.mark.parametrize("key", ["", ".a", "a.", "a..b", "[0].a", "a.b[x]"])
def test_bad_keys(key):
    with pytest.raises(ValueError):
        sc.split_key(key)


@pytest.mark.parametrize("raw,key,value", [
    ("5", "fetch.workers", 5),
    ("0.85", "reason.claim_match_threshold", 0.85),
    ("true", "reason.use_memory", True),
    ("[a, b]", "models.contributors", ["a", "b"]),
    ("007", "site.name", "007"),                    # text setting: kept as written
    ("true", "site.name", "true"),
    ('"quoted"', "site.name", "quoted"),
    ("", "models.synthesis", ""),
    ("2m", "models.keep_alive", "2m"),
])
def test_values_are_read_as_the_setting_wants(raw, key, value):
    assert sc.parse_value(raw, sc.split_key(key)) == value


# ── secrets ─────────────────────────────────────────────────────────────────────────

def test_new_secrets_are_strong_and_unique():
    made = {sc.new_secret() for _ in range(200)}
    assert len(made) == 200
    assert all(len(s) == 43 and sc.secret_problem(s) is None for s in made)


@pytest.mark.parametrize("value,problem", [
    ("", "empty"), ("   ", "empty"), ("changeme", "placeholder"), ("CHANGE-ME", "placeholder"),
    ("change-me-before-production", "placeholder"), ("password", "placeholder"),
    ("<your secret here>", "placeholder"), ("${TECTUM_ROOT_KEY}", "placeholder"),
    ("x" * 64, "placeholder"), ("abababababababababab", "placeholder"),
    ("short-1", "shorter than 16"),
])
def test_placeholders_and_weak_values_are_refused(value, problem):
    assert problem in sc.secret_problem(value)


def test_require_secret_names_the_variable_and_never_the_value():
    with pytest.raises(MissingSetting, match="TECTUM_ROOT_KEY.*run ./tectum init"):
        sc.require_secret("TECTUM_ROOT_KEY", {})
    with pytest.raises(BadSetting) as err:
        sc.require_secret("TECTUM_DB_PASSWORD", {"TECTUM_DB_PASSWORD": "changeme"})
    assert "TECTUM_DB_PASSWORD" in str(err.value) and "changeme" not in str(err.value)
    assert "./tectum init" in str(err.value)
    good = sc.new_secret()
    assert sc.require_secret("X", {"X": f"  {good} "}) == good


def test_env_file_keeps_every_other_line_and_writes_mode_600(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# mine\nOTHER=1\nTECTUM_ROOT_KEY=   # empty\nTECTUM_DB_PASSWORD=changeme\n"
                    "TECTUM_GATEWAY_KEY=a-real-value-that-is-long  # note\n")
    path.chmod(0o644)
    env = sc.EnvFile.read(path)
    generated, replaced, kept = sc.fill_secrets(env, list(sc.ROOT_SECRETS))
    env.write()
    assert (generated, replaced, kept) == (["TECTUM_ROOT_KEY"], ["TECTUM_DB_PASSWORD"],
                                           ["TECTUM_GATEWAY_KEY"])
    lines = path.read_text().splitlines()
    assert lines[:2] == ["# mine", "OTHER=1"]
    assert lines[4] == "TECTUM_GATEWAY_KEY=a-real-value-that-is-long  # note"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env"]


# ── the CLI needs nothing but ruamel.yaml ───────────────────────────────────────────

def test_the_cli_imports_without_the_service_stack(tmp_path):
    """`./tectum init` on a host: python3 with ruamel.yaml, and common/ on the path.
    Importing it must not pull in fastapi, httpx or anything else of the services."""
    code = ("import sys, tectum_common.cli, tectum_common.siteconfig; "
            "heavy = {'fastapi', 'httpx', 'uvicorn', 'pydantic', 'prometheus_client', 'yaml'}; "
            "print(sorted(heavy & set(sys.modules)))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         env={**os.environ, "PYTHONPATH": str(REPO / "common")})
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"


def test_a_model_pool_is_added_round_trip_and_checked_against_the_schema(tmp_path):
    path = tmp_path / "tectum.yaml"
    path.write_text(HAND_EDITED)
    doc = sc.load(path)
    sc.set_value(doc, "models.endpoints[0].priority", sc.parse_value("0", ["models", "endpoints", 0, "priority"]))
    sc.set_value(doc, "models.endpoints[1]", {"name": "spare", "kind": "ollama",
                                              "url": "http://spare.example:11434", "priority": 10,
                                              "gpu_card_gb": 8, "gpu_total_gb": 8})
    sc.write(doc)
    text = path.read_text()
    assert "      url: http://host.docker.internal:11434   # Ollama, default port\n" in text
    assert "  # the box under the desk\n" in text and "  owner: someone\n" in text
    again = sc.load(path)
    assert sc.get_value(again, "models.endpoints[0].priority") == 0
    assert sc.get_value(again, "models.endpoints[1].priority") == 10
    assert sc.get_value(again, "models.endpoints[1].gpu_card_gb") == 8
    assert sc.errors(sc.validate(again)) == []
    assert sc.parse(text).dumps() == text                       # and it reads back byte for byte

    sc.set_value(again, "models.endpoints[1].priority", "high")
    bad = sc.errors(sc.validate(again))
    assert [p.path for p in bad] == ["models.endpoints[1].priority"]
    sc.set_value(again, "models.endpoints[1].priority", 10)
    sc.set_value(again, "models.endpoints[1].arbiter", "yes")
    assert [p.path for p in sc.errors(sc.validate(again))] == ["models.endpoints[1].arbiter"]
    assert sc.parse_value("5", ["models", "endpoints", 1, "priority"]) == 5
