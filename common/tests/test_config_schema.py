"""config.schema.json is generated from every section's own settings; it must be current."""

import json
import subprocess
import sys
from pathlib import Path

from tectum_common import siteconfig as sc

REPO = Path(__file__).resolve().parents[2]


def test_the_schema_file_is_up_to_date():
    result = subprocess.run([sys.executable, str(REPO / "scripts" / "config-schema.py"), "--check"],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr


def test_every_section_of_the_example_has_a_schema():
    example = sc.load(REPO / "tectum.example.yaml").plain()
    assert set(example) <= set(sc.schema()["properties"])


def test_every_ref_resolves():
    text = json.dumps(sc.schema())
    defs = sc.schema()["$defs"]
    for chunk in text.split('"$ref": "#/$defs/')[1:]:
        assert chunk.split('"')[0] in defs
