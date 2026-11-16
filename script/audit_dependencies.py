"""Query OSV for public registry package names/versions in uv.lock."""

import argparse
import json
from pathlib import Path
import tomllib
import urllib.request


def locked_packages(path: Path) -> list[dict]:
    lock = tomllib.loads(path.read_text())
    if lock.get("version") != 1 or not lock.get("package"):
        raise ValueError("Unsupported or empty uv lockfile.")
    packages = []
    seen = set()
    for package in lock["package"]:
        source = package.get("source", {})
        if source == {"editable": "."} and package.get("name") == "zotero-mcp":
            continue
        if "registry" not in source or not package.get("name") or not package.get("version"):
            raise ValueError("Cannot audit a package without a registry name and version.")
        identity = (package["name"], package["version"])
        if identity not in seen:
            seen.add(identity)
            packages.append({"package": {"ecosystem": "PyPI", "name": identity[0]}, "version": identity[1]})
    if not packages:
        raise ValueError("No registry packages to audit.")
    return packages


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lockfile", nargs="?", default="uv.lock")
    args = parser.parse_args()
    try:
        packages = locked_packages(Path(args.lockfile))
    except ValueError as error:
        raise SystemExit(str(error)) from None
    request = urllib.request.Request("https://api.osv.dev/v1/querybatch",
        data=json.dumps({"queries": packages}).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        results = json.load(response)["results"]
    if len(results) != len(packages):
        raise SystemExit("OSV returned an incomplete response.")
    findings = [{"name": package["package"]["name"], "version": package["version"],
                 "advisories": [v["id"] for v in result.get("vulns", [])]}
                for package, result in zip(packages, results) if result.get("vulns")]
    print(json.dumps({"packages_checked": len(packages), "findings": findings}, indent=2))
    raise SystemExit(bool(findings))


if __name__ == "__main__":
    main()
