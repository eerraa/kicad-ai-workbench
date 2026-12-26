"""Networked Linux CI smoke test of the committed ZIP, separate from offline unit tests."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from zipfile import ZipFile

REPO = Path(__file__).resolve().parents[1]


def smoke(cwd):
    archive = cwd / "release.zip"
    subprocess.run([sys.executable, REPO / "package_release.py", "--output", archive], check=True)
    with ZipFile(archive) as package:
        package.extractall(cwd)
    root = next(cwd.glob("kicad-ai-workbench-*")).rename(cwd / "테스트 release")
    sentinel = cwd / "outside"
    env = dict(os.environ, KAI_DATA_ROOT=str(sentinel), KAI_WORKBENCH=str(sentinel),
               KAI_SETTINGS_FILE=str(sentinel / "old.json"))

    def invoke(*args, ok=True, stdin=None):
        result = subprocess.run(args, cwd=cwd, env=env, input=stdin, capture_output=True,
                                text=True, encoding="utf-8", timeout=300)
        expected = 0 if ok else 2
        if result.returncode != expected:
            raise AssertionError((args, result.returncode, result.stderr[-1000:]))
        return result.stdout

    def kai(*args, **kwargs):
        return json.loads(invoke(root / "bin/kai", *args, **kwargs))

    assert not any((root / p).exists() for p in ("runs", "archive", ".venv", ".kai-state", "kai.settings.json"))
    invoke("sh", root / "setup.sh")
    assert kai("doctor", "--quick")["data_root"]["runs"] == str(root / "runs")
    assert kai("doctor")["ok"]
    example = kai("job", "schema", "run.start")["example"]
    project = "examples/two-resistor/two_resistor.kicad_pro"
    source = root / project
    example["parameters"]["source"] = str(source)
    assert not kai("job", "validate", "--request", "-", stdin=json.dumps(example))["reserved"]
    run = Path(kai("start", source, "--new")["run"])
    assert run.is_absolute() and run.resolve().parent == root / "runs"
    assert kai("verify-source", run)["source_state"] == "identical"
    # Real launcher, valid run, conflicting data root. Refusal must not even take the lock.
    def snapshot():
        return {p: (p.stat().st_mtime_ns, p.stat().st_size) for parent in
                (root / "runs", root / "archive", root / ".kai-state") for p in [parent, *parent.rglob("*")]}

    before = snapshot()
    for command in (["job", "submit", "--request", "-"],
                    ["source-apply", run, "example.kicad_sch", "--approval", "test"],
                    ["source-apply", run, "example.kicad_sch", "--approval", "test", "--dry-run"]):
        result = kai("--json", *command, ok=False, stdin=json.dumps(example))
        assert result["execution"] == "refused" and "Windows" in result["error"]["message"]
        assert snapshot() == before
    for cmd in ("erc", "netlist", "drc"):
        assert kai("--json", cmd, run)["execution"] == "completed"
    assert kai("verify-source", run)["source_state"] == "identical"
    assert not (cwd / "kicad").exists() and not (root / "kicad").exists()
    assert (root / ".kai-state/kicad-config/10.0/kicad.json").exists()
    assert not list(run.rglob("kai-proc-*"))
    assert not (run / ".kai-lock").exists()
    saved = (run / "run.json").read_bytes()
    (root / "archive/keep").write_bytes(b"keep")
    settings = root / "kai.settings.json"
    settings.write_text(json.dumps(dict(json.loads(settings.read_text()), data_root=str(sentinel))))
    root = root.rename(cwd / "옮긴 release")
    invoke(root / "bin/kai", "doctor", "--quick", ok=False)
    invoke("sh", root / "setup.sh")
    invoke("sh", root / "setup.sh")
    run = root / "runs" / run.name
    assert kai("status", run.name)["run"] == str(run)
    assert (run / "run.json").read_bytes() == saved
    assert (root / "archive/keep").read_bytes() == b"keep"
    runs = root / "runs"
    mode = runs.stat().st_mode
    try:
        runs.chmod(0o555)
        invoke(root / "bin/kai", "start", root / project, "--new", ok=False)
    finally:
        runs.chmod(mode)
    assert list(runs.iterdir()) == [run] and not sentinel.exists()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="kai-release-") as folder:
        smoke(Path(folder).resolve())
