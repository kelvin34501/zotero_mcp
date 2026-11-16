"""Ensure the dependency audit does not silently omit locked dependencies."""

from pathlib import Path
import runpy

import pytest

locked_packages = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "script/audit_dependencies.py")
)["locked_packages"]


def test_audit_includes_all_registry_versions_and_excludes_local_project(tmp_path):
    lock = tmp_path / "uv.lock"
    lock.write_text('''version = 1
[[package]]
name = "zotero-mcp"
version = "0.1.0"
source = { editable = "." }
[[package]]
name = "example"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "example"
version = "2.0"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "example"
version = "2.0"
source = { registry = "https://pypi.org/simple" }
''')
    assert locked_packages(lock) == [
        {"package": {"ecosystem": "PyPI", "name": "example"}, "version": "1.0"},
        {"package": {"ecosystem": "PyPI", "name": "example"}, "version": "2.0"},
    ]


@pytest.mark.parametrize("content", [
    'version = 2\n',
    'version = 1\npackage = []\n',
    'version = 1\n[[package]]\nname = "example"\nversion = "1.0"\nsource = { git = "https://example.invalid/repo" }\n',
    'version = 1\n[[package]]\nname = "zotero-mcp"\nversion = "0.1.0"\nsource = { editable = "." }\n',
])
def test_audit_rejects_unsupported_or_empty_inputs(tmp_path, content):
    lock = tmp_path / "uv.lock"
    lock.write_text(content)
    with pytest.raises(ValueError):
        locked_packages(lock)
