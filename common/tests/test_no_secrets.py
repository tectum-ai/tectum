"""Nothing shaped like a secret is in a tracked file, and the plain secret files are ignored.

`make test` runs this. It looks at every tracked (and not-yet-tracked, not ignored) file
for the shapes below. They are the shapes of real credentials, chosen so that the fakes in
test fixtures (words, repeated letters) do not match; anything that does match is either a
leak or needs a deliberate, named exception here.

gitleaks is not required: these patterns work offline with no tool. When gitleaks is
installed its own rules are run over the same files as well (the last test here). The two
overlap but neither covers the other: gitleaks knows many vendors' key formats; the
patterns here know the exact shape of what ./tectum generates, with or without a name.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

# name -> pattern. Each matches a whole credential, not a mention of one.
SHAPES = {
    # what ./tectum init and rotate generate: 32 random bytes as hex
    "64 hex characters (a generated Tectum secret, or a raw key)":
        re.compile(r"(?<![0-9a-fA-F])[0-9a-f]{64}(?![0-9a-fA-F])"),
    "an age private key": re.compile(r"AGE-SECRET-KEY-1[0-9A-Z]{50,}"),
    "a PEM private key": re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
    "a JSON Web Token": re.compile(r"eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}"),
    "a GitHub token": re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"),
    "an AWS access key id": re.compile(r"(?<![A-Z0-9])AKIA[0-9A-Z]{16}(?![A-Z0-9])"),
    "a Slack token": re.compile(r"xox[baprs]-[A-Za-z0-9-]{20,}"),
    "an API key with the sk- prefix": re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{32,}"),
    "a Cloudflare-style API token in a header": re.compile(r"Bearer [A-Za-z0-9_-]{40,}(?![A-Za-z0-9_-])"),
}
# A secret variable with a real-looking value on one line, in any file: `NAME=value`.
ASSIGNED = re.compile(
    r"^\s*(?:export\s+)?((?:TECTUM_(?:ROOT_KEY|DB_PASSWORD|GATEWAY_KEY|MODULE_SECRET|SECRET_[A-Z0-9_]+))"
    r"|GATEWAY_KEY_[A-Z0-9_]+)\s*=\s*[\"']?([^\s\"'#]+)", re.MULTILINE)
PLACEHOLDER = re.compile(r"^(\$\{|\$\(|<|\.\.\.|\*+$|changeme$|example$|xxx+$)", re.IGNORECASE)
SEALED_VALUE = re.compile(r"^ENC\[[A-Za-z0-9_]+,data:")


def files() -> list[Path]:
    try:
        out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=REPO,
                             capture_output=True, text=True, timeout=30, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git is not available")
    return [REPO / line for line in out.splitlines() if line]


def texts():
    for path in files():
        try:
            yield path, path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue


def is_sealed(path: Path) -> bool:
    return path.name.endswith(".sops")


def is_generated_value(value: str) -> bool:
    """Long and random-looking enough to be a real secret rather than a fixture's stand-in:
    at least 20 characters, no run of one character 6 long, at least 10 different characters,
    and none of the words fixtures are written with."""
    lowered = value.lower()
    if len(value) < 20 or PLACEHOLDER.match(value):
        return False
    if any(word in lowered for word in ("secret", "test", "fake", "example", "dummy", "key-", "token-")):
        return False
    return len(set(value)) >= 10 and not re.search(r"(.)\1{5}", value)


def test_no_tracked_file_holds_anything_shaped_like_a_secret():
    hits = []
    for path, text in texts():
        if is_sealed(path):
            continue
        rel = path.relative_to(REPO)
        for name, pattern in SHAPES.items():
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                hits.append(f"{rel}:{line}: {name}")       # where and what, never the value
        for match in ASSIGNED.finditer(text):
            if is_generated_value(match.group(2)):
                line = text.count("\n", 0, match.start()) + 1
                hits.append(f"{rel}:{line}: {match.group(1)} has a value")
    assert hits == []


def test_a_sealed_file_holds_only_encrypted_values():
    """`.env.sops` may be committed: every value in it must be SOPS ciphertext."""
    for path, text in texts():
        if not is_sealed(path):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key.startswith("sops_"):
                continue                                   # SOPS's own metadata
            assert SEALED_VALUE.match(value), f"{path.relative_to(REPO)}:{number}: {key} is not encrypted"


def test_plain_secret_files_are_ignored_and_sealed_ones_are_not():
    def ignored(name: str) -> bool:
        return subprocess.run(["git", "check-ignore", "-q", name], cwd=REPO, timeout=30).returncode == 0

    try:
        for name in (".env", ".env.gateway", ".env.prev", ".env.gateway.prev", ".env.local",
                     ".env.tmp.123", "config/tectum.yaml", "sub/dir/.env", "sub/dir/.env.gateway"):
            assert ignored(name), f"{name} would be committed"
        for name in (".env.example", ".env.sops", ".env.gateway.sops"):
            assert not ignored(name), f"{name} should be committable"
    except OSError:
        pytest.skip("git is not available")
    tracked = [p.relative_to(REPO).as_posix() for p in files()]
    plain = [p for p in tracked if Path(p).name.startswith(".env")
             and Path(p).name != ".env.example" and not p.endswith(".sops")]
    assert plain == []


def test_env_example_names_every_secret_and_holds_no_value():
    text = (REPO / ".env.example").read_text()
    names = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, _, value = line.partition("=")
        names.append(key)
        assert value.split("#", 1)[0].strip() == "", f"{key} has a value in .env.example"
    assert {"TECTUM_ROOT_KEY", "TECTUM_DB_PASSWORD", "TECTUM_GATEWAY_KEY"} <= set(names)
    assert any(n.startswith("TECTUM_SECRET_") for n in names)


def test_the_scan_catches_each_shape_and_lets_fixtures_through(tmp_path):
    """The patterns themselves: every shape is found, and the fakes tests use are not."""
    samples = {
        "64 hex": "c0ffee" + "9b1d" * 14 + "a7",
        "age": "AGE-SECRET-" + "KEY-1" + "QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L" * 2,
        "pem": "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
        "jwt": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" + "." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0xyz" + "." + "SflKxwRJSMeKKF2QT4fwpM",
        "github": "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
        "aws": "AKIA" + "IOSFODNN7EXAMPL0",
        "slack": "xoxb-" + "1234567890-abcdefghijklmnop",
        "sk": "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6",
    }
    for label, sample in samples.items():
        assert any(p.search(f"value: {sample}\n") for p in SHAPES.values()), label
    assigned = "TECTUM_SECRET_FETCH=" + "4f9a1c0be27d" * 4 + "\n"
    found = ASSIGNED.search(assigned)
    assert found and is_generated_value(found.group(2))
    for fine in ('TECTUM_MODULE_SECRET: ${TECTUM_SECRET_FETCH:?run ./tectum init}',
                 "TECTUM_ROOT_KEY=            # core only", "TECTUM_SECRET_GATEWAY=",
                 'TECTUM_MODULE_SECRET = "itest-reason-secret-' + "r" * 40 + '"',
                 "TECTUM_GATEWAY_KEY=<the key from .env>",
                 "sha256 of nothing: " + "e3b0c442" * 7 + "e3b0",       # 60 hex: too short to be ours
                 "a" * 64):                                              # 64 of one letter is hex, see below
        hit = [n for n, p in SHAPES.items() if p.search(fine)]
        match = ASSIGNED.search(fine)
        flagged = bool(match and is_generated_value(match.group(2)))
        if fine == "a" * 64:
            assert hit, "64 hex characters are reported whatever they are: fixtures must not use them"
        else:
            assert not hit and not flagged, fine


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="gitleaks is not installed")
def test_gitleaks_finds_nothing_in_the_files_that_would_be_committed(tmp_path):
    """gitleaks' own rules over every tracked (and not-yet-tracked, not ignored) file.
    The files are copied out first, so the ignored .env beside them is never read."""
    export = tmp_path / "export"
    for path in files():
        if not path.is_file() or is_sealed(path):
            continue
        target = export / path.relative_to(REPO)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    report = tmp_path / "report.json"
    result = subprocess.run(
        ["gitleaks", "dir", "--no-banner", "--redact", "--report-format", "json",
         "--report-path", str(report), str(export)],
        capture_output=True, text=True, timeout=300)
    findings = json.loads(report.read_text()) if report.exists() and report.read_text().strip() else []
    # where and which rule; the report is redacted and the value is not repeated here
    hits = [f"{Path(f['File']).relative_to(export)}:{f['StartLine']}: {f['RuleID']}" for f in findings]
    assert hits == [] and result.returncode == 0, result.stderr[-400:]
