"""Build a Windows/Linux portable ZIP from public files in the current commit."""
import argparse
import io
from pathlib import Path, PurePosixPath
import re
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
ENTRYPOINTS = {
    "pyproject.toml", "setup.sh", "bootstrap.py", "setup.ps1", "kai.ps1", "bin/kai",
    "tools/lock.json", "src/kai/core.py", "skills/kicad-verify-route/SKILL.md", "LICENSE",
}
PUBLIC = ENTRYPOINTS | {
    ".gitignore", "AGENTS.md", "datasheets/sources.json",
    "examples/two-resistor/review-parts/passives.json",
    *(f"examples/two-resistor/two_resistor.kicad_{ext}" for ext in ("pro", "sch", "pcb")),
    *(f"profiles/{name}.{ext}" for name in ("default", "keyboard") for ext in ("md", "json")),
    *(f"{name}{lang}.md" for lang in ("", ".ko") for name in (
        "CHANGELOG", "CONTRIBUTING", "README", "SECURITY", "THIRD_PARTY_NOTICES",
        "bin/README", "datasheets/README", "examples/two-resistor/README", "profiles/README")),
}


def public_member(name):
    path = PurePosixPath(name)
    if "\\" in name or ":" in name or ".." in path.parts or path.is_absolute():
        return False
    return (name in PUBLIC
            or (name.startswith("src/kai/") and path.suffix in {".py", ".c", ".html"})
            or (name.startswith(("docs/", "skills/kicad-verify-route/")) and path.suffix == ".md"))


def build(output=None):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT)

    # Never walk the checkout or include changes from the working tree or index.
    commit = git("rev-parse", "--verify", "HEAD").decode().strip()
    members = []
    for record in git("ls-tree", "-rz", commit).split(b"\0"):
        if record:
            meta, name = record.decode().split("\t", 1)
            if public_member(name):
                if meta.split()[0] not in ("100644", "100755"):
                    raise ValueError(f"Not a regular file in {commit}: {name}")
                members.append(name)
    missing = ENTRYPOINTS.difference(members)
    if missing:
        raise ValueError(f"Missing release files in {commit}: {sorted(missing)}")

    # Avoid including checked-out machine paths, links, local settings or binaries.
    archive = git("archive", "--format=zip", commit, "--", *members)
    with ZipFile(io.BytesIO(archive)) as source:
        if {n for n in source.namelist() if not n.endswith("/")} != set(members):
            raise ValueError("Archive contents did not match the public manifest")
        version = re.search(rb'^version\s*=\s*"([0-9.]+)"', source.read("pyproject.toml"), re.M)[1].decode()
        folder = f"kicad-ai-workbench-{version}"
        target = output or ROOT / "dist" / f"{folder}-portable.zip"
        target.parent.mkdir(parents=True, exist_ok=True)
        with ZipFile(target, "x") as release:
            release.comment = commit.encode()
            for name in [*members, ".kai-portable"]:
                content = b"1" if name == ".kai-portable" else source.read(name)
                info = ZipInfo(f"{folder}/{name}")
                info.create_system = 3
                info.external_attr = (0o100755 if name in ("setup.sh", "bin/kai") else 0o100644) << 16
                release.writestr(info, content, compress_type=ZIP_DEFLATED)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="new ZIP file, defaults to dist/")
    print(build(parser.parse_args().output))
