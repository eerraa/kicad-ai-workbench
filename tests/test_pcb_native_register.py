"""scripts/pcb_native/build.py register(): a verified MSVC x64 build is pinned in the kernel registration
atomically, beside the other operations' entries, and `kai pcb geodesic --backend native` selects it through
core.native_kernel; a record that does not verify is refused and leaves the registration untouched."""
import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from kai import core  # noqa: E402
from kai.pcb_native.build import MsvcUnavailable, RegistrationError, build, register  # noqa: E402
from test_pcb_cli import TempRun, kai_pcb  # noqa: E402
from test_pcb_geodesic import geometry, pad, rect, spec, zone  # noqa: E402

# Another operation's entry the registration must keep as it is.
OTHER = {"build_record": "route-x/provenance.json", "build_record_sha256": "0" * 64}


class RegisterTest(TempRun, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        local = ROOT / "tools" / "pcb-native"
        local.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="test-register-", dir=local)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name).resolve()
        try:
            cls.record = build(cls.root / "build", "geodesic")
            cls.route_record = build(cls.root / "route", "route")
        except MsvcUnavailable as exc:
            raise unittest.SkipTest(f"registration needs MSVC x64 geodesic and route builds: {exc}") from exc

    def setUp(self):
        self.registration = self.root / "kernels.json"
        self.registration.write_text(json.dumps({"schema": core.NATIVE_KERNELS_SCHEMA,
                                                 "kernels": {"route": OTHER}}), encoding="utf-8")
        self.addCleanup(self.registration.unlink)

    def test_a_verified_build_is_registered_and_selected_by_kai_pcb_geodesic(self):
        self.assertEqual(register(self.record, "geodesic", self.registration), self.registration)
        digest = hashlib.sha256(self.record.read_bytes()).hexdigest()
        self.assertEqual(json.loads(self.registration.read_text(encoding="utf-8")), {
            "schema": core.NATIVE_KERNELS_SCHEMA,
            "kernels": {"route": OTHER, "geodesic": {"build_record": self.record.relative_to(self.root).as_posix(),
                                                     "build_record_sha256": digest}}})
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".kernels-")], [])

        run = self.make_run()
        g = geometry()
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (3.5, 2.5))
        zone(g, [rect(0, 0, 5, 5)])
        (run.path / "scratch" / "g.json").write_text(json.dumps(g), encoding="utf-8")
        (run.path / "scratch" / "q.json").write_text(json.dumps(spec(a, b, "legacy-retm-4")), encoding="utf-8")
        with mock.patch.object(core, "NATIVE_KERNELS", self.registration):
            code, out, err = kai_pcb("geodesic", run.path, "--geometry", "scratch/g.json",
                                     "--queries", "scratch/q.json", "--backend", "native")
        self.assertEqual(code, 0, err + out)
        result = json.loads(Path(json.loads(out)["result"]).read_text(encoding="utf-8"))
        self.assertEqual(result["parameters"]["backend"]["build_record_sha256"], digest)
        self.assertEqual(result["data"]["backend"]["name"], "native-geodesic")
        # Four-neighbour steps of 1 mm from cell (0, 0) to cell (3, 2): 3 + 2.
        self.assertEqual(result["data"]["queries"][0]["targets"][0]["distance_mm"], 5.0)

    def test_concurrent_registrations_of_two_operations_keep_both_entries(self):
        self.registration.write_text(json.dumps({"schema": core.NATIVE_KERNELS_SCHEMA, "kernels": {}}),
                                     encoding="utf-8")
        real, waiting, other_done, errors = os.replace, threading.Event(), threading.Event(), []

        def replace(src, dst):
            if threading.current_thread().name == "geodesic":  # hold before the swap; let the route one run
                waiting.set()
                other_done.wait(3)
            return real(src, dst)

        def run(record, operation, done=None):
            try:
                register(record, operation, self.registration)
            except BaseException as exc:  # reported by the assertion below
                errors.append(exc)
            finally:
                if done:
                    done.set()
        with mock.patch.object(os, "replace", replace):
            first = threading.Thread(target=run, args=(self.record, "geodesic"), name="geodesic")
            first.start()
            self.assertTrue(waiting.wait(60))
            second = threading.Thread(target=run, args=(self.route_record, "route", other_done), name="route")
            second.start()
            first.join(60)
            second.join(60)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(json.loads(self.registration.read_text(encoding="utf-8"))["kernels"]),
                         ["geodesic", "route"])

    def test_a_record_that_does_not_verify_is_refused_and_the_registration_is_untouched(self):
        before = self.registration.read_bytes()
        with self.assertRaisesRegex(RegistrationError, "not a verified route build"):
            register(self.record, "route", self.registration)  # a geodesic build is not a route kernel
        self.assertEqual(self.registration.read_bytes(), before)
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".kernels-")], [])


if __name__ == "__main__":
    unittest.main()
