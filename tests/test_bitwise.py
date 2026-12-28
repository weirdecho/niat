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


class TestBitwiseOperators(unittest.TestCase):
    def test_lexer_and_parser_precedence_and_no_logic_conflict(self):
        sys.path.insert(0, str(ROOT))
        from niat_ast.lexer import tokenize
        from niat_ast.parser import parse
        from niat_ast import ast_nodes as A

        toks, errs = tokenize("a & b | c ^ d << 1 >> 2 dan e && f || g atau h")
        self.assertEqual(errs, [])
        kinds = [t.kind for t in toks if t.kind not in ("NEWLINE", "EOF")]
        self.assertEqual(
            kinds,
            [
                "IDENT", "AMP", "IDENT", "PIPE", "IDENT", "CARET", "IDENT",
                "LSHIFT", "INT", "RSHIFT", "INT", "IDENT", "IDENT",
                "ANDAND", "IDENT", "OROR", "IDENT", "IDENT", "IDENT",
            ],
        )

        # Precedence matches Python: (a | (b ^ (c & (d << 1)))) == 0
        prog = parse("r = a | b ^ c & d << 1 == 0\n")
        expr = prog.body[0].value
        self.assertIsInstance(expr, A.BinOp)
        self.assertEqual(expr.op, "==")
        self.assertEqual(expr.left.op, "|")
        self.assertEqual(expr.left.right.op, "^")
        self.assertEqual(expr.left.right.right.op, "&")
        self.assertEqual(expr.left.right.right.right.op, "<<")

        # Logical dan/atau bind looser than bitwise operators
        prog2 = parse("r = x & 1 == 1 dan y | 2 != 0 atau z ^ 3 == 0\n")
        e2 = prog2.body[0].value
        self.assertEqual(e2.op, "or")
        self.assertEqual(e2.left.op, "and")
        self.assertEqual(e2.left.left.op, "==")
        self.assertEqual(e2.left.left.left.op, "&")

        # 1 << 2 + 1 parses as 1 << (2 + 1)
        prog3 = parse("r = 1 << 2 + 1\n")
        e3 = prog3.body[0].value
        self.assertEqual(e3.op, "<<")
        self.assertEqual(e3.right.op, "+")

    def test_interpreter_and_native_parity(self):
        code = (
            "a = 12\n"
            "b = 10\n"
            "c_and = a & b\n"
            "c_or = a | b\n"
            "c_xor = a ^ b\n"
            "c_shl = 1 << 4\n"
            "c_shl0 = 42 << 0\n"
            "c_shl_add = 1 << 2 + 1\n"
            "c_shr = 64 >> 2\n"
            "c_shr0 = 42 >> 0\n"
            "c_shr_neg = -8 >> 1\n"
            "c_shr_neg2 = -5 >> 1\n"
            "c_neg_shl = 7 << -1\n"
            "c_neg_shr = 7 >> -1\n"
            "c_big_shl = 1 << 64\n"
            "c_big_shr_p = 7 >> 64\n"
            "c_big_shr_n = -7 >> 64\n"
            "c_prec = 1 | 2 ^ 3 & 6\n"
            "c_hex = 0x1a3f & 0x00ff\n"
            "c_eq = 0\n"
            "jika 5 & 1 == 1\n"
            "    c_eq = 1\n"
            "selesai\n"
            "c_str = \"a & b\"\n"
            'tampil "{c_and} {c_or} {c_xor} {c_shl} {c_shl0} {c_shl_add} {c_shr} {c_shr0} {c_shr_neg} {c_shr_neg2} {c_neg_shl} {c_neg_shr} {c_big_shl} {c_big_shr_p} {c_big_shr_n} {c_prec} {c_hex} {c_eq} {c_str}"\n'
        )
        expected = "8 14 6 16 42 8 16 42 -4 -3 0 0 0 0 -1 1 63 1 a & b"
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "bitwise.nt"
            exe = Path(td) / "bitwise_bin"
            src.write_text(code, encoding="utf-8")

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

    def test_native_c_uses_safe_helpers(self):
        sys.path.insert(0, str(ROOT))
        from niat_ast.codegen_c import transpile_ast_to_c

        c_src = transpile_ast_to_c("x = 1 << 32\ny = -8 >> 1\nz = x & y | 3 ^ 1\n")
        for helper in ("niat_bit_and", "niat_bit_or", "niat_bit_xor", "niat_bit_shl", "niat_bit_shr"):
            self.assertIn(helper, c_src)
        self.assertIn("sizeof(long) * 8u", c_src)

        c_wasm = transpile_ast_to_c("tugas f(a, b)\n    kembali (a & b) | (a << b)\nselesai\n", wasm=True)
        for helper in ("niat_bit_and", "niat_bit_or", "niat_bit_shl", "niat_bit_shr"):
            self.assertIn(helper, c_wasm)
        self.assertIn("sizeof(long) * 8u", c_wasm)

    @unittest.skipUnless(NODE and CLANG, "Node.js atau clang tidak tersedia untuk tes runtime WASM")
    def test_wasm_zero_import_runtime_parity(self):
        code = (
            "tugas b_and(a, b)\n"
            "    kembali a & b\n"
            "selesai\n"
            "tugas b_or(a, b)\n"
            "    kembali a | b\n"
            "selesai\n"
            "tugas b_xor(a, b)\n"
            "    kembali a ^ b\n"
            "selesai\n"
            "tugas b_shl(a, b)\n"
            "    kembali a << b\n"
            "selesai\n"
            "tugas b_shr(a, b)\n"
            "    kembali a >> b\n"
            "selesai\n"
            "tugas b_logic(x, y)\n"
            "    jika (x & 1) == 1 dan (y | 2) == 3\n"
            "        kembali 1\n"
            "    selesai\n"
            "    kembali 0\n"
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
  and_v: e.b_and(12, 10),
  or_v: e.b_or(12, 10),
  xor_v: e.b_xor(12, 10),
  shl_4: e.b_shl(1, 4),
  shl_0: e.b_shl(42, 0),
  shl_neg: e.b_shl(7, -1),
  shl_32: e.b_shl(1, 32),
  shl_64: e.b_shl(1, 64),
  shr_pos: e.b_shr(64, 2),
  shr_0: e.b_shr(42, 0),
  shr_neg_val: e.b_shr(-8, 1),
  shr_neg_val2: e.b_shr(-5, 1),
  shr_neg_cnt: e.b_shr(7, -1),
  shr_32_p: e.b_shr(7, 32),
  shr_32_n: e.b_shr(-7, 32),
  logic_t: e.b_logic(5, 1),
  logic_f: e.b_logic(4, 1),
}));
"""
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "bit_w.nt"
            wasm = Path(td) / "bit_w.wasm"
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
            self.assertEqual(data["and_v"], 8)
            self.assertEqual(data["or_v"], 14)
            self.assertEqual(data["xor_v"], 6)
            self.assertEqual(data["shl_4"], 16)
            self.assertEqual(data["shl_0"], 42)
            self.assertEqual(data["shl_neg"], 0)
            self.assertEqual(data["shl_32"], 0)
            self.assertEqual(data["shl_64"], 0)
            self.assertEqual(data["shr_pos"], 16)
            self.assertEqual(data["shr_0"], 42)
            self.assertEqual(data["shr_neg_val"], -4)
            self.assertEqual(data["shr_neg_val2"], -3)
            self.assertEqual(data["shr_neg_cnt"], 0)
            self.assertEqual(data["shr_32_p"], 0)
            self.assertEqual(data["shr_32_n"], -1)
            self.assertEqual(data["logic_t"], 1)
            self.assertEqual(data["logic_f"], 0)


if __name__ == "__main__":
    unittest.main()
