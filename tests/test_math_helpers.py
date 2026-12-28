import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NIAT = str(ROOT / "niat.py")
NODE = shutil.which("node")
CLANG = shutil.which("clang")


class TestMathHelpers(unittest.TestCase):
    def _parity_program(self) -> str:
        return (
            "a1 = abs(-7.5)\n"
            "a2 = abs(0.0)\n"
            "a3 = abs(3.25)\n"
            "mn1 = min(4.0, -2.0)\n"
            "mn2 = min(-5.0, -1.0)\n"
            "mx1 = max(4.0, -2.0)\n"
            "mx2 = max(-5.0, -1.0)\n"
            "s1 = sign(-9.0)\n"
            "s2 = sign(0.0)\n"
            "s3 = sign(4.0)\n"
            "p1 = approach(0.0, 10.0, 3.0)\n"
            "p2 = approach(8.0, 10.0, 5.0)\n"
            "p3 = approach(10.0, 2.0, 3.0)\n"
            "p4 = approach(4.0, 2.0, 5.0)\n"
            "p5 = approach(5.0, 5.0, 2.0)\n"
            "p6 = approach(0.0, 10.0, -4.0)\n"
            'tampil "{a1} {a2} {a3} {mn1} {mn2} {mx1} {mx2} {s1} {s2} {s3} {p1} {p2} {p3} {p4} {p5} {p6}"\n'
        )

    def test_interpreter_and_native_parity(self):
        expected = "7.5 0.0 3.25 -2.0 -5.0 4.0 -1.0 -1.0 0.0 1.0 3.0 10.0 7.0 2.0 5.0 4.0"
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "math_helpers.nt"
            exe = Path(td) / "math_helpers_bin"
            src.write_text(self._parity_program(), encoding="utf-8")

            interp = subprocess.run(
                [sys.executable, NIAT, str(src)],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(interp.returncode, 0, msg=interp.stdout + interp.stderr)
            self.assertEqual(interp.stdout.strip(), expected)

            build = subprocess.run(
                [sys.executable, NIAT, "--build", str(src), "-o", str(exe)],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(build.returncode, 0, msg=build.stdout + build.stderr)
            native = subprocess.run([str(exe)], capture_output=True, text=True)
            self.assertEqual(native.returncode, 0, msg=native.stderr)
            self.assertEqual(native.stdout.strip(), expected)

    @unittest.skipUnless(NODE and CLANG, "Node.js atau clang tidak tersedia untuk tes runtime WASM")
    def test_wasm_zero_import_runtime_parity(self):
        code = (
            "tugas t_abs(x)\n"
            "    kembali abs(x)\n"
            "selesai\n"
            "tugas t_min(a, b)\n"
            "    kembali min(a, b)\n"
            "selesai\n"
            "tugas t_max(a, b)\n"
            "    kembali max(a, b)\n"
            "selesai\n"
            "tugas t_sign(x)\n"
            "    kembali sign(x)\n"
            "selesai\n"
            "tugas t_approach(cur, target, step)\n"
            "    kembali approach(cur, target, step)\n"
            "selesai\n"
        )
        js_runner = r"""
const fs = require("fs");
const bytes = fs.readFileSync(process.argv[2]);
const mod = new WebAssembly.Module(bytes);
const imports = WebAssembly.Module.imports(mod);
if (imports.length !== 0) {
  console.error("Expected 0 imports, got:", imports);
  process.exit(2);
}
const inst = new WebAssembly.Instance(mod, {});
const e = inst.exports;
console.log(JSON.stringify({
  abs_neg: e.t_abs(-7.5),
  abs_zero: e.t_abs(0.0),
  abs_pos: e.t_abs(3.25),
  min_val: e.t_min(4.0, -2.0),
  max_val: e.t_max(4.0, -2.0),
  sign_neg: e.t_sign(-9.0),
  sign_zero: e.t_sign(0.0),
  sign_pos: e.t_sign(4.0),
  app_up: e.t_approach(0.0, 10.0, 3.0),
  app_clamp_up: e.t_approach(8.0, 10.0, 5.0),
  app_down: e.t_approach(10.0, 2.0, 3.0),
  app_clamp_down: e.t_approach(4.0, 2.0, 5.0),
  app_eq: e.t_approach(5.0, 5.0, 2.0),
  app_neg_step: e.t_approach(0.0, 10.0, -4.0),
}));
"""
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "math_w.nt"
            wasm = Path(td) / "math_w.wasm"
            js = Path(td) / "run.js"
            src.write_text(code, encoding="utf-8")
            js.write_text(js_runner, encoding="utf-8")

            b = subprocess.run(
                [sys.executable, NIAT, "--wasm", str(src), "-o", str(wasm)],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(b.returncode, 0, msg=b.stdout + b.stderr)
            r = subprocess.run([NODE, str(js), str(wasm)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)
            data = json.loads(r.stdout)
            self.assertEqual(data["abs_neg"], 7.5)
            self.assertEqual(data["abs_zero"], 0.0)
            self.assertEqual(data["abs_pos"], 3.25)
            self.assertEqual(data["min_val"], -2.0)
            self.assertEqual(data["max_val"], 4.0)
            self.assertEqual(data["sign_neg"], -1.0)
            self.assertEqual(data["sign_zero"], 0.0)
            self.assertEqual(data["sign_pos"], 1.0)
            self.assertEqual(data["app_up"], 3.0)
            self.assertEqual(data["app_clamp_up"], 10.0)
            self.assertEqual(data["app_down"], 7.0)
            self.assertEqual(data["app_clamp_down"], 2.0)
            self.assertEqual(data["app_eq"], 5.0)
            self.assertEqual(data["app_neg_step"], 4.0)

    def test_e0009_redefine_math_helpers_rejected(self):
        cases = [
            ("abs", "tugas abs(x)\n    kembali x\nselesai\n"),
            ("min", "tugas min(a, b)\n    kembali a\nselesai\n"),
            ("max", "tugas max(a, b)\n    kembali a\nselesai\n"),
            ("sign", "tugas sign(x)\n    kembali x\nselesai\n"),
            ("approach", "tugas approach(a, b, c)\n    kembali a\nselesai\n"),
        ]
        with tempfile.TemporaryDirectory() as td:
            for name, code in cases:
                with self.subTest(name=name):
                    src = Path(td) / f"redef_{name}.nt"
                    src.write_text(code, encoding="utf-8")
                    r = subprocess.run(
                        [sys.executable, NIAT, "--build", str(src), "-o", str(Path(td) / f"out_{name}")],
                        cwd=ROOT,
                        capture_output=True,
                        text=True,
                    )
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("E0009", r.stdout + r.stderr)

    def test_arity_errors_rejected(self):
        cases = [
            ("abs_2", "x = abs(1.0, 2.0)\n"),
            ("min_1", "x = min(1.0)\n"),
            ("max_3", "x = max(1.0, 2.0, 3.0)\n"),
            ("sign_0", "x = sign()\n"),
            ("approach_2", "x = approach(0.0, 1.0)\n"),
        ]
        with tempfile.TemporaryDirectory() as td:
            for name, code in cases:
                with self.subTest(name=name):
                    src = Path(td) / f"arity_{name}.nt"
                    src.write_text(code, encoding="utf-8")
                    r = subprocess.run(
                        [sys.executable, NIAT, "--build", str(src), "-o", str(Path(td) / f"out_{name}")],
                        cwd=ROOT,
                        capture_output=True,
                        text=True,
                    )
                    self.assertNotEqual(r.returncode, 0)
                    self.assertNotIn("Flag tidak dikenal", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
