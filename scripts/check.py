"""Check the project before CI and require an installable tree for a release."""
import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "planet_fitness_es"
VERSION = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def read(path):
    path = ROOT / path
    require(path.is_file() and not path.is_symlink(), f"Missing or linked: {path.name}")
    result = path.read_text(encoding="utf-8").strip()
    require(result, f"Empty: {path.name}")
    return result


def check(release=None):
    hacs = json.loads(read("hacs.json"))
    require(hacs["name"] and VERSION.fullmatch(hacs["homeassistant"]), "Invalid hacs.json")
    require(not hacs.get("content_in_root") and not hacs.get("zip_release"), "Use standard layout")
    for path in ["LICENSE", "README.md", "SECURITY.md", "THIRD_PARTY.md", "docs/RELEASES.md"]:
        read(path)
    base = ROOT / "custom_components"
    if not base.exists() and release is None:
        print("Repository bootstrap only. No component validated.")
        return
    require(base.is_dir(), "No integration to release")
    require([p.name for p in base.iterdir() if p.is_dir() and p.name != "__pycache__"] == [DOMAIN],
            "Expected one integration folder: " + DOMAIN)
    component = base / DOMAIN
    require(not any(p.is_symlink() for p in component.rglob("*")), "No symlinks in package")
    manifest = json.loads(read(component / "manifest.json"))
    require(manifest["domain"] == DOMAIN and manifest["config_flow"] is True, "Domain or config flow")
    for key in ["name", "codeowners", "documentation", "issue_tracker"]:
        require(manifest[key], key)
    version = manifest["version"]
    require(VERSION.fullmatch(version), "Use X.Y.Z without prefix")
    if release is not None:
        require(release == version, "Release must match manifest.version")
    for name in ["__init__.py", "config_flow.py", "translations/es.json", "translations/en.json"]:
        read(component / name)
    for path in component.rglob("*.json"):
        json.loads(read(path))
    for path in component.rglob("*.py"):
        compile(path.read_text(encoding="utf-8"), str(path), "exec")
    require((component / "brand/icon.png").is_file(), "Missing original icon")
    read("requirements-test.txt")
    read(f"releases/{version}.md")
    require(any((ROOT / "tests").rglob("test_*.py")), "Missing tests")
    print(f"Package structure OK: {version}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--release")
    check(parser.parse_args().release)
