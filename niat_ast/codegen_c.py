import ast
import dataclasses
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from . import ast_nodes as A
from .parser import parse
from .typecheck import SemanticError, TypeInfo, analyze, _infer_expr_type, STR_BUILTINS, LEN_BUILTINS

NIAT_PY_PATH = Path(__file__).resolve().parent.parent / "niat.py"


def load_c_runtime() -> str:
    src = NIAT_PY_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "C_RUNTIME":
                    return ast.literal_eval(node.value)
    raise RuntimeError("C_RUNTIME tidak ditemukan di /opt/niat/niat.py")


def load_source_with_imports(file_nt: str, visited: Optional[Set[str]] = None) -> str:
    if visited is None:
        visited = set()
    real = os.path.abspath(file_nt)
    if real in visited:
        return ""
    visited.add(real)
    base_dir = os.path.dirname(real)
    lines = Path(real).read_text(encoding="utf-8").splitlines()
    out = []
    for ln in lines:
        m = re.match(r'^\s*(?:impor|import)\s+"([^"]+)"\s*$', ln)
        if m:
            raw_inc = m.group(1)
            stdlib_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "stdlib")
            candidates = [raw_inc] if raw_inc.endswith(".nt") else [raw_inc, raw_inc + ".nt"]
            inc = None
            for cand in candidates:
                if os.path.isabs(cand):
                    if os.path.exists(cand):
                        inc = cand
                        break
                else:
                    local_c = os.path.join(base_dir, cand)
                    std_c = os.path.join(stdlib_dir, cand)
                    if os.path.exists(local_c):
                        inc = local_c
                        break
                    if os.path.exists(std_c):
                        inc = std_c
                        break
            if inc is None:
                inc = raw_inc if os.path.isabs(raw_inc) else os.path.join(base_dir, raw_inc)
            out.append(load_source_with_imports(inc, visited))
        else:
            out.append(ln)
    return "\n".join(out) + "\n"


def c_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\t", "\\t")
        .replace("\r", "\\r")
    )


def c_type_for(t: str) -> str:
    if t == "str":
        return "char*"
    if t == "double":
        return "double"
    if t == "dict":
        return "NiatDict"
    if t == "list_str":
        return "char**"
    if t == "list_long":
        return "long*"
    if t == "list_double":
        return "double*"
    return "long"


def _walk_vars_in_expr(expr, out: Set[str]):
    if isinstance(expr, A.Var):
        out.add(expr.name)
    elif isinstance(expr, A.BinOp):
        _walk_vars_in_expr(expr.left, out)
        _walk_vars_in_expr(expr.right, out)
    elif isinstance(expr, A.UnaryOp):
        _walk_vars_in_expr(expr.operand, out)
    elif isinstance(expr, A.Index):
        _walk_vars_in_expr(expr.target, out)
        _walk_vars_in_expr(expr.index, out)
    elif isinstance(expr, A.Call):
        for a in expr.args:
            _walk_vars_in_expr(a, out)
    elif isinstance(expr, A.SumList):
        _walk_vars_in_expr(expr.target, out)
    elif isinstance(expr, A.ListLit):
        for it in expr.items:
            _walk_vars_in_expr(it, out)


def _has_unsafe_fast_loop_node(stmts: List[object]) -> bool:
    for node in stmts:
        if isinstance(node, (A.FuncDef, A.TryCatch, A.Return, A.Print, A.Save, A.Append, A.Exec, A.Call, A.StringLit, A.FloatLit)):
            return True
        if isinstance(node, A.BinOp):
            if node.op == "/" or _has_unsafe_fast_loop_node([node.left, node.right]):
                return True
        elif isinstance(node, A.Assign):
            if node.op == "/=" or _has_unsafe_fast_loop_node([node.value]):
                return True
        elif isinstance(node, A.IndexAssign):
            return True
        elif isinstance(node, A.UnaryOp):
            if _has_unsafe_fast_loop_node([node.operand]):
                return True
        elif isinstance(node, A.If):
            if _has_unsafe_fast_loop_node([node.cond] + node.body + node.else_body):
                return True
            if any(_has_unsafe_fast_loop_node([c] + b) for c, b in node.elifs):
                return True
        elif isinstance(node, A.While):
            if _has_unsafe_fast_loop_node([node.cond] + node.body):
                return True
        elif isinstance(node, A.Repeat):
            if _has_unsafe_fast_loop_node([node.count] + node.body):
                return True
        elif isinstance(node, A.ForEach):
            return True
        elif isinstance(node, A.ExprStmt):
            if _has_unsafe_fast_loop_node([node.expr]):
                return True
    return False


def _collect_loop_info(stmts: List[object], assigned: Set[str], used_in_mod: Set[str], in_mod: bool = False):
    for node in stmts:
        if isinstance(node, A.Assign):
            assigned.add(node.name)
            _collect_loop_info([node.value], assigned, used_in_mod, in_mod)
        elif isinstance(node, A.BinOp):
            next_mod = in_mod or (node.op == "%")
            _collect_loop_info([node.left, node.right], assigned, used_in_mod, next_mod)
        elif isinstance(node, A.UnaryOp):
            _collect_loop_info([node.operand], assigned, used_in_mod, in_mod)
        elif isinstance(node, A.Var):
            if in_mod:
                used_in_mod.add(node.name)
        elif isinstance(node, A.If):
            _collect_loop_info([node.cond] + node.body + node.else_body, assigned, used_in_mod, in_mod)
            for c, b in node.elifs:
                _collect_loop_info([c] + b, assigned, used_in_mod, in_mod)
        elif isinstance(node, A.While):
            _collect_loop_info([node.cond] + node.body, assigned, used_in_mod, in_mod)
        elif isinstance(node, A.Repeat):
            _collect_loop_info([node.count] + node.body, assigned, used_in_mod, in_mod)
        elif isinstance(node, A.ExprStmt):
            _collect_loop_info([node.expr], assigned, used_in_mod, in_mod)


_RAII_HEAP_TYPES = ("list_double", "list_long", "list_str", "dict")


def _menulis(node, nama: str, cek_call: bool = False) -> bool:
    """True kalau blok ini mengisi ulang, menulis elemen, atau (bila cek_call) meneruskan 'nama' ke fungsi."""
    import dataclasses
    if isinstance(node, (list, tuple)):
        return any(_menulis(c, nama, cek_call) for c in node)
    if isinstance(node, A.Assign) and node.name == nama:
        return True
    if isinstance(node, A.IndexAssign) and isinstance(node.target, A.Var) and node.target.name == nama:
        return True
    if cek_call and isinstance(node, A.Call) and any(
        (isinstance(a, A.Var) and a.name == nama)
        or (isinstance(a, (A.Borrow, A.Move)) and a.target == nama)
        for a in node.args
    ):
        return True
    if dataclasses.is_dataclass(node):
        return any(_menulis(getattr(node, f.name), nama, cek_call) for f in dataclasses.fields(node))
    return False


def _collect_raii_sets(
    stmts: List[object], scope: Dict[str, str], params: Optional[Set[str]] = None, raw_params: bool = False
) -> Tuple[Set[str], Set[str]]:
    """Kembalikan (no_free, no_copy).
    - no_copy: pointer mentah tanpa metadata panjang (alloc_f64/alloc_long/hasil fungsi/param WASM mentah).
    - no_free: tidak boleh di-auto-free (params | no_copy | variabel yang di-kembali-kan).
      Variabel yang di-kembali-kan TIDAK masuk no_copy agar `b = a` tetap deep copy & b tetap di-free.
    """
    import dataclasses
    param_set: Set[str] = set(params) if params else set()
    no_copy: Set[str] = set(param_set) if raw_params else set()
    returned: Set[str] = set()
    copy_edges: List[Tuple[str, str]] = []
    stack: List[object] = list(stmts)
    while stack:
        n = stack.pop()
        if n is None or isinstance(n, (str, int, float, bool)):
            continue
        if isinstance(n, (list, tuple)):
            stack.extend(n)
            continue
        if isinstance(n, A.FuncDef):
            continue
        if isinstance(n, A.Assign):
            val = getattr(n, "value", None)
            nm = getattr(n, "name", None)
            if isinstance(val, A.Call) and val.name in ("alloc_f64", "alloc_long"):
                no_copy.add(nm)
            elif isinstance(val, A.Var) and scope.get(val.name) in _RAII_HEAP_TYPES:
                copy_edges.append((nm, val.name))
            elif isinstance(val, A.Move) and val.target in param_set and scope.get(val.target) in _RAII_HEAP_TYPES:
                returned.add(nm)
            elif isinstance(val, A.Call) and val.name != "pisah" and scope.get(nm) in _RAII_HEAP_TYPES:
                no_copy.add(nm)
        elif isinstance(n, A.Return):
            val = getattr(n, "value", None)
            if isinstance(val, A.Var) and scope.get(val.name) in _RAII_HEAP_TYPES:
                returned.add(val.name)
        elif isinstance(n, A.Call):
            if n.name in ("free_f64", "free_long"):
                for a in n.args:
                    if isinstance(a, A.Var):
                        no_copy.add(a.name)
        if dataclasses.is_dataclass(n) and not isinstance(n, type):
            for f in dataclasses.fields(n):
                stack.append(getattr(n, f.name))
        elif hasattr(n, "__dict__"):
            stack.extend(n.__dict__.values())
    changed = True
    while changed:
        changed = False
        for dst, src in copy_edges:
            if src in no_copy and dst not in no_copy:
                no_copy.add(dst)
                changed = True
    no_free = param_set | no_copy | returned
    return no_free, no_copy


class CCodeGen:
    def __init__(self, program: A.Program, info: TypeInfo, wasm: bool = False, safe: bool = False):
        self.program = program
        self.info = info
        self.wasm = wasm
        self.safe = safe
        self._cur_params: Set[str] = set()
        self._cur_list_ptr_params: Set[str] = set()
        self._cur_dict_ptr_params: Set[str] = set()
        self._cur_no_copy: Set[str] = set()
        self._aliases: Dict[str, str] = {}
        self._pure_borrows: Set[str] = set()
        self._cur_raii_vars: List[Tuple[str, str]] = []
        self._cur_raii_set: Set[str] = set()
        self._cur_unsafe_raii: Set[str] = set()
        self.tmp_id = 0
        self._str_milik: List[str] = []   # variabel char* yang memiliki isinya
        self._dalam_fungsi = False
        self._cur_str_scope_active = False
        self._cur_fe_scopes: List[Tuple[str, str]] = []
        self._cur_try_saves: List[Tuple[str, str, str]] = []
        self._cur_loop_try_depth: List[int] = []

    def next_id(self, prefix: str) -> str:
        self.tmp_id += 1
        return f"_{prefix}_{self.tmp_id}"

    def generate(self) -> str:
        if self.wasm:
            runtime = WASM_RUNTIME_C + _BITWISE_C
        else:
            runtime = load_c_runtime()
            runtime = runtime + '\n' + Path(__file__).with_name('http_runtime.c').read_text(encoding='utf-8') + '\n'
            runtime = runtime + '\n#ifdef _WIN32\n#ifndef WIN32_LEAN_AND_MEAN\n#define WIN32_LEAN_AND_MEAN\n#endif\n#include <windows.h>\n#endif\n#include <math.h>\n#include <time.h>\n\nstatic double niat_waktu_ms(void) {\n#ifdef _WIN32\n    static LARGE_INTEGER freq = {0};\n    LARGE_INTEGER now;\n    if (freq.QuadPart == 0) QueryPerformanceFrequency(&freq);\n    QueryPerformanceCounter(&now);\n    return (double)now.QuadPart * 1000.0 / (double)freq.QuadPart;\n#else\n    struct timespec ts;\n    clock_gettime(CLOCK_MONOTONIC, &ts);\n    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1000000.0;\n#endif\n}\nstatic unsigned long long _niat_rng_state = 88172645463325252ULL;\nstatic long niat_acak_seed(long s) {\n    unsigned long long v = (unsigned long long)s;\n    _niat_rng_state = (v == 0ULL) ? 88172645463325252ULL : v;\n    return 0L;\n}\nstatic double niat_acak(void) {\n    unsigned long long x = _niat_rng_state;\n    x ^= x << 13;\n    x ^= x >> 7;\n    x ^= x << 17;\n    _niat_rng_state = x;\n    return (double)(x >> 11) * (1.0 / 9007199254740992.0);\n}\nstatic double niat_clamp(double v, double lo, double hi) {\n    return v < lo ? lo : (v > hi ? hi : v);\n}\nstatic double niat_lerp(double a, double b, double t) {\n    return a + (b - a) * t;\n}\nstatic double niat_smoothstep(double e0, double e1, double x) {\n    if (e1 == e0) return x < e0 ? 0.0 : 1.0;\n    double t = niat_clamp((x - e0) / (e1 - e0), 0.0, 1.0);\n    return t * t * (3.0 - 2.0 * t);\n}\nstatic double niat_sign(double x) {\n    return x > 0.0 ? 1.0 : (x < 0.0 ? -1.0 : (x == 0.0 ? 0.0 : x));\n}\nstatic double niat_approach(double cur, double target, double step) {\n    double d = step < 0.0 ? -step : step;\n    if (cur < target) return (cur + d < target) ? (cur + d) : target;\n    if (cur > target) return (cur - d > target) ? (cur - d) : target;\n    return target;\n}\n'
        if self.wasm:
            runtime = runtime + (
                '\nstatic inline long niat_wasm_ptr_len(const void* ptr, unsigned int elem_size) { if (!ptr || elem_size == 0u) return 0L; const NiatBlock* blk = ((const NiatBlock*)ptr) - 1; return (long)(blk->size / elem_size); }\n'
            )
        if self.safe:
            if self.wasm:
                runtime = runtime + (
                    '\nstatic inline long niat_bounds_check(long idx, long len, int line) { (void)line; if (idx < 0 || idx >= len) { __builtin_trap(); } return idx; }\n'
                )
            else:
                runtime = runtime + '\n' + _PROTO_BATAS + '\n'
        func_chunks: List[str] = []
        main_stmts: List[object] = []
        func_protos: List[str] = []

        _list_param_types = ("list_double", "list_long", "list_str")
        self._safe_len_funcs: Set[str] = set()

        def _fmt_psig(sig_obj, with_len: bool) -> str:
            parts = []
            for p_nm in sig_obj.params:
                pt = sig_obj.param_types[p_nm]
                if not self.wasm and pt in _list_param_types:
                    parts.append(f"{c_type_for(pt)}* {p_nm}, long* {p_nm}_len, long* {p_nm}_cap")
                elif not self.wasm and pt == "dict":
                    parts.append(f"NiatDict* {p_nm}")
                else:
                    parts.append(f"{c_type_for(pt)} {p_nm}")
                    if with_len and pt in _list_param_types:
                        parts.append(f"long {p_nm}_len")
            return ", ".join(parts)

        for stmt in self.program.body:
            if isinstance(stmt, A.FuncDef):
                sig = self.info.funcs[stmt.name]
                ret_c = c_type_for(sig.ret_type) if sig.has_return else "void"
                has_lp = self.wasm and self.safe and any(sig.param_types[p] in _list_param_types for p in sig.params)
                if has_lp:
                    self._safe_len_funcs.add(stmt.name)
                if has_lp and self.wasm:
                    psig_int = _fmt_psig(sig, True)
                    psig_exp = _fmt_psig(sig, False)
                    func_protos.append(f"static {ret_c} _niat_safe_{stmt.name}({psig_int});")
                    func_protos.append(f"{ret_c} {stmt.name}({psig_exp});")
                else:
                    psig = _fmt_psig(sig, has_lp)
                    func_protos.append(f"{'' if self.wasm else 'static '}{ret_c} {stmt.name}({psig});")
            else:
                main_stmts.append(stmt)

        for stmt in self.program.body:
            if isinstance(stmt, A.FuncDef):
                sig = self.info.funcs[stmt.name]
                ret_c = c_type_for(sig.ret_type) if sig.has_return else "void"
                has_lp = stmt.name in self._safe_len_funcs
                psig = _fmt_psig(sig, has_lp)
                body_lines: List[str] = []
                self._cur_params = set(sig.params)
                if not self.wasm:
                    self._cur_list_ptr_params = {p for p in sig.params if sig.param_types[p] in _list_param_types}
                    self._cur_dict_ptr_params = {p for p in sig.params if sig.param_types[p] == "dict"}
                else:
                    self._cur_list_ptr_params = set()
                    self._cur_dict_ptr_params = set()
                self._aliases = {}
                self._pure_borrows = self.info.func_pure_borrows.get(sig.name, set())
                ro_consts = set(self.info.top_consts.keys()) - self.info.func_assigned_vars.get(stmt.name, set())
                excl = set(sig.params) | self._pure_borrows | ro_consts
                self._analyze_static_lists(stmt.body, sig.local_types, excl)
                hoisted = self._emit_hoist_decls(sig.local_types, excl, "    ")
                body_lines.extend(hoisted)
                unsafe_raii, no_copy = _collect_raii_sets(stmt.body, sig.local_types, set(sig.params), raw_params=self.wasm)
                self._cur_unsafe_raii = unsafe_raii
                self._cur_no_copy = no_copy
                self._cur_raii_vars = [
                    (nm, sig.local_types[nm])
                    for nm in sorted(sig.local_types.keys())
                    if nm not in excl and nm not in unsafe_raii and nm not in self._cur_static_lists and sig.local_types[nm] in _RAII_HEAP_TYPES
                ]
                # Backing lokal _loc_{p} (native C) dan _wloc_{p} (WASM) untuk parameter yang di-assign ulang
                rebound_ptr_params: Set[str] = set()
                returned_params: Set[str] = set()
                wasm_rebound_params: Set[str] = set()
                wasm_returned_params: Set[str] = set()
                if self._cur_list_ptr_params or self._cur_dict_ptr_params or self.wasm:
                    import dataclasses as _dc
                    _st = list(stmt.body)
                    while _st:
                        _n = _st.pop()
                        if _n is None or isinstance(_n, (str, int, float, bool)):
                            continue
                        if isinstance(_n, (list, tuple)):
                            _st.extend(_n)
                            continue
                        if isinstance(_n, A.FuncDef):
                            continue
                        if isinstance(_n, A.Assign) and _n.op == "=":
                            if _n.name in self._cur_list_ptr_params or _n.name in self._cur_dict_ptr_params:
                                rebound_ptr_params.add(_n.name)
                            if self.wasm and _n.name in self._cur_params and sig.param_types.get(_n.name) in ("list_double", "list_long"):
                                wasm_rebound_params.add(_n.name)
                        elif isinstance(_n, A.Return):
                            _rv = _n.value.value if hasattr(A, "Move") and isinstance(_n.value, A.Move) else _n.value
                            if isinstance(_rv, A.Var):
                                if _rv.name in self._cur_list_ptr_params or _rv.name in self._cur_dict_ptr_params:
                                    returned_params.add(_rv.name)
                                if self.wasm and _rv.name in self._cur_params and sig.param_types.get(_rv.name) in ("list_double", "list_long"):
                                    wasm_returned_params.add(_rv.name)
                        if _dc.is_dataclass(_n) and not isinstance(_n, type):
                            for _f in _dc.fields(_n):
                                _st.append(getattr(_n, _f.name))
                for _rp in sorted(rebound_ptr_params):
                    _rpt = sig.param_types[_rp]
                    if _rpt in _list_param_types:
                        body_lines.append(f"    {c_type_for(_rpt)} _loc_{_rp} = NULL; long _loc_{_rp}_len = 0; long _loc_{_rp}_cap = 0;")
                    elif _rpt == "dict":
                        body_lines.append(f"    NiatDict _loc_{_rp} = {{0}};")
                    if _rp not in returned_params:
                        self._cur_raii_vars.append((f"_loc_{_rp}", _rpt))
                self._cur_wasm_rebound_params = wasm_rebound_params
                for _wp in sorted(wasm_rebound_params):
                    _wpt = sig.param_types[_wp]
                    _wesz = "sizeof(long)" if _wpt == "list_long" else "sizeof(double)"
                    body_lines.append(f"    {c_type_for(_wpt)} _wloc_{_wp} = NULL; long _wloc_{_wp}_len = 0; long _wloc_{_wp}_cap = 0;")
                    body_lines.append(f"    long {_wp}_cap = 0;")
                    if not self.safe:
                        body_lines.append(f"    long {_wp}_len = niat_wasm_ptr_len((const void*){_wp}, (unsigned int){_wesz});")
                    if _wp not in wasm_returned_params:
                        self._cur_raii_vars.append((f"_wloc_{_wp}", _wpt))
                self._cur_raii_set = {nm for nm, _ in self._cur_raii_vars}
                self._dalam_fungsi = True
                self._str_milik = self._str_hoisted(sig.local_types, excl)
                self._cur_str_scope_active = False
                self._cur_fe_scopes = []
                self._cur_try_saves = []
                self._cur_loop_try_depth = []
                if not self.wasm:
                    body_lines.insert(0, "    size_t _niat_fm = niat_tmp_mark(); (void)_niat_fm;")
                    for p_nm in sig.params:
                        if sig.param_types[p_nm] == "str" and _menulis(stmt.body, p_nm):
                            body_lines.append(f"    {p_nm} = niat_salin({p_nm});")
                            self._str_milik.append(p_nm)
                    if self._str_milik or self._cur_raii_vars:
                        body_lines.append("    NiatStrScope _niat_sc;")
                        body_lines.append("    int _niat_sc_pushed = 0;")
                        if self._str_milik:
                            slots = ", ".join(f"&{nm}" for nm in self._str_milik)
                            body_lines.append(f"    char** _niat_sc_slots[] = {{ {slots} }};")
                        if self._cur_raii_vars:
                            rslots = ", ".join(self._emit_raii_slot(nm, t) for nm, t in self._cur_raii_vars)
                            body_lines.append(f"    NiatRaiiSlot _niat_raii_slots[] = {{ {rslots} }};")
                        body_lines.append("    if (_niat_in_try) {")
                        if self._str_milik:
                            body_lines.append(f"        _niat_sc.slots = _niat_sc_slots; _niat_sc.n = {len(self._str_milik)};")
                        else:
                            body_lines.append("        _niat_sc.slots = NULL; _niat_sc.n = 0;")
                        if self._cur_raii_vars:
                            body_lines.append(f"        _niat_sc.raii = _niat_raii_slots; _niat_sc.raii_n = {len(self._cur_raii_vars)};")
                        else:
                            body_lines.append("        _niat_sc.raii = NULL; _niat_sc.raii_n = 0;")
                        body_lines.append("        _niat_sc.prev = _niat_scope_top; _niat_scope_top = &_niat_sc; _niat_sc_pushed = 1;")
                        body_lines.append("    }")
                        self._cur_str_scope_active = True
                self._nonneg_long, self._nonneg_float = self._analyze_nonneg(stmt.body, dict(sig.local_types), set(sig.params))
                self._emit_block(
                    stmt.body,
                    body_lines,
                    dict(sig.local_types),
                    sig.promoted_vars,
                    {},
                    "    ",
                    sig.ret_type if sig.has_return else "void",
                )
                if not (stmt.body and isinstance(stmt.body[-1], A.Return)):
                    body_lines.extend(self._emit_raii_frees("    "))
                    body_lines.extend(self._emit_str_frees("    "))
                    if self._cur_str_scope_active:
                        body_lines.append("    if (_niat_sc_pushed) _niat_scope_top = _niat_sc.prev;")
                    if not self.wasm:
                        body_lines.append("    niat_tmp_lepas(_niat_fm);")
                if has_lp and self.wasm:
                    func_chunks.append(f"static {ret_c} _niat_safe_{stmt.name}({psig}) {{\n" + "\n".join(body_lines) + "\n}\n")
                    psig_exp = _fmt_psig(sig, False)
                    w_args = []
                    for p_nm in sig.params:
                        pt = sig.param_types[p_nm]
                        w_args.append(p_nm)
                        if pt == "list_double":
                            w_args.append(f"niat_wasm_ptr_len((const void*){p_nm}, (unsigned int)sizeof(double))")
                        elif pt == "list_long":
                            w_args.append(f"niat_wasm_ptr_len((const void*){p_nm}, (unsigned int)sizeof(long))")
                        elif pt == "list_str":
                            w_args.append(f"niat_wasm_ptr_len((const void*){p_nm}, (unsigned int)sizeof(char*))")
                    w_call = f"_niat_safe_{stmt.name}({', '.join(w_args)})"
                    w_body = f"    {w_call};" if ret_c == "void" else f"    return {w_call};"
                    func_chunks.append(f"{ret_c} {stmt.name}({psig_exp}) {{\n{w_body}\n}}\n")
                else:
                    func_chunks.append(f"{'' if self.wasm else 'static '}{ret_c} {stmt.name}({psig}) {{\n" + "\n".join(body_lines) + "\n}\n")

        self._cur_params = set()
        self._cur_list_ptr_params = set()
        self._cur_dict_ptr_params = set()
        self._aliases = {}
        self._pure_borrows = self.info.global_pure_borrows
        main_lines: List[str] = [
            "#ifdef _WIN32",
            "    SetConsoleOutputCP(CP_UTF8);",
            "#endif",
            "    _niat_argc = argc;",
            "    _niat_argv = argv;",
        ]
        main_excl = self._pure_borrows | set(self.info.top_consts.keys())
        main_stmts_emit = [
            s for s in main_stmts
            if not (isinstance(s, A.Assign) and s.op == "=" and s.name in self.info.top_consts)
        ]
        self._analyze_static_lists(main_stmts_emit, self.info.global_types, main_excl)
        main_lines.extend(self._emit_hoist_decls(self.info.global_types, main_excl, "    "))
        unsafe_main, main_no_copy = _collect_raii_sets(main_stmts_emit, self.info.global_types, raw_params=self.wasm)
        self._cur_no_copy = main_no_copy
        self._cur_unsafe_raii = unsafe_main
        self._cur_raii_vars = [
            (nm, self.info.global_types[nm])
            for nm in sorted(self.info.global_types.keys())
            if nm not in main_excl and nm not in unsafe_main and nm not in self._cur_static_lists and self.info.global_types[nm] in _RAII_HEAP_TYPES
        ]
        self._cur_raii_set = {nm for nm, _ in self._cur_raii_vars}
        self._dalam_fungsi = False
        self._cur_str_scope_active = False
        self._cur_fe_scopes = []
        self._cur_try_saves = []
        self._cur_loop_try_depth = []
        self._str_milik = self._str_hoisted(self.info.global_types, main_excl)
        self._nonneg_long, self._nonneg_float = self._analyze_nonneg(main_stmts_emit, dict(self.info.global_types), set())
        self._emit_block(
            main_stmts_emit,
            main_lines,
            dict(self.info.global_types),
            self.info.global_promoted,
            {},
            "    ",
            "void",
        )
        if self._cur_raii_vars:
            main_lines.extend(self._emit_raii_frees("    "))
        main_lines.extend(self._emit_str_frees("    "))
        if not self.wasm:
            main_lines.append("    niat_tmp_lepas(0);")
        main_lines.append("    return 0;")

        parts = [runtime]
        if self.info.top_consts:
            const_lines = [
                f"static const {c_type_for(ctype)} {cname} = {cval};"
                for cname, (ctype, cval) in self.info.top_consts.items()
            ]
            parts.append("\n".join(const_lines) + "\n")
        if func_protos:
            parts.append("\n".join(func_protos) + "\n")
        if func_chunks:
            parts.append("\n".join(func_chunks))
        if self.wasm:
            return "\n".join(parts) + "\n"
        parts.append("int main(int argc, char** argv) {\n" + "\n".join(main_lines) + "\n}\n")
        return "\n".join(parts)

    def _list_data(self, nm: str) -> str:
        return f"(*{nm})" if nm in self._cur_list_ptr_params else nm

    def _list_data_ptr(self, nm: str) -> str:
        return nm if nm in self._cur_list_ptr_params else f"&{nm}"

    def _list_len(self, nm: str) -> str:
        slens = getattr(self, "_cur_static_lens", None)
        if slens and nm in slens:
            return f"{slens[nm]}L"
        return f"(*{nm}_len)" if nm in self._cur_list_ptr_params else f"{nm}_len"

    def _list_len_ptr(self, nm: str) -> str:
        return f"{nm}_len" if nm in self._cur_list_ptr_params else f"&{nm}_len"

    def _list_cap(self, nm: str) -> str:
        return f"(*{nm}_cap)" if nm in self._cur_list_ptr_params else f"{nm}_cap"

    def _list_cap_ptr(self, nm: str) -> str:
        return f"{nm}_cap" if nm in self._cur_list_ptr_params else f"&{nm}_cap"

    def _dict_ptr(self, nm: str) -> str:
        return nm if nm in self._cur_dict_ptr_params else f"&{nm}"

    def _analyze_static_lists(self, stmts: List[object], scope: Dict[str, str], exclude: Set[str]):
        import math
        self._cur_static_lists: Dict[str, Tuple[str, str, List[str]]] = {}
        self._cur_ro_u8_lists: Set[str] = set()
        self._cur_static_lens: Dict[str, int] = {}

        disqualified: Set[str] = set(exclude)
        mutated: Set[str] = set()
        assign_count: Dict[str, int] = {}
        top_candidates: Dict[str, A.ListLit] = {}
        seen_vars: Set[str] = set()

        def _record_vars(x):
            if x is None or isinstance(x, (int, float, bool, str)):
                return
            if isinstance(x, (list, tuple)):
                for it in x:
                    _record_vars(it)
                return
            if isinstance(x, A.Var):
                seen_vars.add(x.name)
                return
            if isinstance(x, A.Assign):
                seen_vars.add(x.name)
                _record_vars(x.value)
                return
            if dataclasses.is_dataclass(x):
                for f in dataclasses.fields(x):
                    _record_vars(getattr(x, f.name))

        def _walk(x):
            if x is None or isinstance(x, (int, float, bool, str)):
                return
            if isinstance(x, (list, tuple)):
                for it in x:
                    _walk(it)
                return
            if isinstance(x, A.Index):
                if not isinstance(x.target, A.Var):
                    _walk(x.target)
                _walk(x.index)
                return
            if isinstance(x, A.IndexAssign):
                if isinstance(x.target, A.Var):
                    mutated.add(x.target.name)
                else:
                    _walk(x.target)
                _walk(x.index)
                _walk(x.value)
                return
            if isinstance(x, A.Append):
                if isinstance(x.target, A.Var):
                    disqualified.add(x.target.name)
                _walk(x.target)
                _walk(x.value)
                return
            if isinstance(x, A.ForEach):
                disqualified.add(x.var)
                _walk(x.iterable)
                _walk(x.body)
                return
            if isinstance(x, A.Borrow):
                disqualified.add(x.target)
                return
            if isinstance(x, A.Move):
                disqualified.add(x.target)
                return
            if isinstance(x, A.Var):
                disqualified.add(x.name)
                return
            if isinstance(x, A.Assign):
                assign_count[x.name] = assign_count.get(x.name, 0) + 1
                if isinstance(x.value, A.Borrow):
                    disqualified.add(x.name)
                    disqualified.add(x.value.target)
                    return
                if isinstance(x.value, A.Move):
                    disqualified.add(x.name)
                    disqualified.add(x.value.target)
                    return
                _walk(x.value)
                return
            if dataclasses.is_dataclass(x):
                for f in dataclasses.fields(x):
                    _walk(getattr(x, f.name))

        for s in stmts:
            if (
                isinstance(s, A.Assign)
                and s.op == "="
                and isinstance(s.value, A.ListLit)
                and s.name not in seen_vars
                and s.name not in exclude
            ):
                top_candidates[s.name] = s.value
            _record_vars(s)

        _walk(stmts)

        def _const_num(it):
            if isinstance(it, A.IntLit):
                return ("int", int(it.value))
            if isinstance(it, A.FloatLit):
                fv = float(it.value)
                return ("float", fv) if math.isfinite(fv) else None
            if isinstance(it, A.UnaryOp) and it.op == "-":
                if isinstance(it.operand, A.IntLit):
                    return ("int", -int(it.operand.value))
                if isinstance(it.operand, A.FloatLit):
                    fv = -float(it.operand.value)
                    return ("float", fv) if math.isfinite(fv) else None
            return None

        for nm, lit in top_candidates.items():
            if nm in disqualified or assign_count.get(nm, 0) != 1:
                continue
            t = scope.get(nm)
            items = lit.items
            if not items or t not in ("list_long", "list_double"):
                continue
            if t == "list_long":
                vals_int: List[int] = []
                ok = True
                for it in items:
                    c = _const_num(it)
                    if c is None or c[0] != "int" or abs(c[1]) > (1 << 62):
                        ok = False
                        break
                    vals_int.append(c[1])
                if not ok:
                    continue
                if nm not in mutated and len(vals_int) <= 4096 and all(0 <= v <= 255 for v in vals_int):
                    self._cur_static_lists[nm] = ("ro_u8", "unsigned char", [str(v) for v in vals_int])
                    self._cur_ro_u8_lists.add(nm)
                    self._cur_static_lens[nm] = len(vals_int)
                elif len(vals_int) <= 64:
                    self._cur_static_lists[nm] = ("stack", "long", [f"{v}L" for v in vals_int])
                    self._cur_static_lens[nm] = len(vals_int)
            else:
                if len(items) > 64:
                    continue
                vals_flt: List[str] = []
                ok = True
                for it in items:
                    c = _const_num(it)
                    if c is None:
                        ok = False
                        break
                    fv = float(c[1])
                    if not math.isfinite(fv):
                        ok = False
                        break
                    vals_flt.append(repr(fv))
                if ok:
                    self._cur_static_lists[nm] = ("stack", "double", vals_flt)
                    self._cur_static_lens[nm] = len(vals_flt)

    def _emit_hoist_decls(self, scope: Dict[str, str], exclude: Set[str], indent: str) -> List[str]:
        out = []
        static_lists = getattr(self, "_cur_static_lists", {})
        for name in sorted(scope.keys()):
            if name in exclude:
                continue
            if name in static_lists:
                kind, elem_c, vals = static_lists[name]
                init_str = ", ".join(vals)
                if kind == "ro_u8":
                    out.append(f"{indent}static const unsigned char {name}[{len(vals)}] = {{ {init_str} }};")
                else:
                    out.append(f"{indent}{elem_c} {name}[{len(vals)}] = {{ {init_str} }};")
                continue
            t = scope[name]
            if t == "str":
                awal = '""' if self.wasm else "niat_kosong"
                out.append(f'{indent}char* {name} = {awal};')
            elif t == "double":
                out.append(f"{indent}double {name} = 0.0;")
            elif t == "long":
                out.append(f"{indent}long {name} = 0;")
            elif t == "dict":
                out.append(f"{indent}NiatDict {name} = niat_dict_new();")
            elif t == "list_long":
                out.append(f"{indent}long* {name} = NULL; long {name}_len = 0; long {name}_cap = 0;")
            elif t == "list_double":
                out.append(f"{indent}double* {name} = NULL; long {name}_len = 0; long {name}_cap = 0;")
            elif t == "list_str":
                out.append(f"{indent}char** {name} = NULL; long {name}_len = 0; long {name}_cap = 0;")
        return out

    def _emit_free_var(self, name: str, t: str, indent: str) -> str:
        if t in ("list_double", "list_long"):
            fn = "niat_free((void*)" + name + ")" if self.wasm else f"free({name})"
            return f"{indent}if ({name}) {{ {fn}; {name} = NULL; }} {name}_len = 0; {name}_cap = 0;"
        if t == "list_str":
            return (
                f"{indent}{{ if ({name}) {{ for (long _nfi = 0; _nfi < {name}_len; _nfi++) free({name}[_nfi]); "
                f"free({name}); {name} = NULL; }} {name}_len = 0; {name}_cap = 0; }}"
            )
        if t == "dict":
            return f"{indent}niat_dict_free(&{name});"
        return ""

    def _emit_raii_slot(self, name: str, t: str) -> str:
        if t == "list_double":
            return f"{{ NIAT_RAII_DOUBLE_LIST, {{ .d = &{name} }}, &{name}_len, &{name}_cap }}"
        if t == "list_long":
            return f"{{ NIAT_RAII_LONG_LIST, {{ .l = &{name} }}, &{name}_len, &{name}_cap }}"
        if t == "list_str":
            return f"{{ NIAT_RAII_STR_LIST, {{ .s = &{name} }}, &{name}_len, &{name}_cap }}"
        if t == "dict":
            return f"{{ NIAT_RAII_DICT, {{ .dict = &{name} }}, NULL, NULL }}"
        return ""

    def _emit_raii_frees(self, indent: str) -> List[str]:
        lines: List[str] = []
        for nm, t in self._cur_raii_vars:
            line = self._emit_free_var(nm, t, indent)
            if line:
                lines.append(line)
        return lines

    def _emit_str_frees(self, indent: str) -> List[str]:
        return [f"{indent}niat_str_buang(&{nm});" for nm in self._str_milik]

    def _str_hoisted(self, scope: Dict[str, str], exclude: Set[str]) -> List[str]:
        if self.wasm:
            return []
        return [n for n in sorted(scope) if scope[n] == "str" and n not in exclude]

    _PURE_NUM_BUILTINS = frozenset({
        "abs", "fabs", "sqrt", "sin", "cos", "tan", "atan2", "hypot",
        "floor", "ceil", "round", "pow", "fmin", "fmax", "min", "max",
        "clamp", "lerp", "smoothstep", "sign", "approach",
        "acak", "acak_seed", "waktu_ms", "panjang", "len", "int_of",
    })
    _SAFE_TMP_NODES = frozenset({
        "Assign", "IndexAssign", "If", "While", "Repeat",
        "Break", "Continue", "Return", "ExprStmt", "Lunas",
        "BinOp", "UnaryOp", "Index", "Var", "IntLit", "FloatLit",
        "BoolLit", "Call", "Borrow", "Move",
    })
    _SAFE_TMP_SCALARS = frozenset({"long", "double", "list_long", "list_double"})
    _I32_MAX = 0x7FFFFFFF

    def _loop_needs_tmp(self, body: List[object], scope: Dict[str, str],
                        awal: Optional[List[str]], ret_type: str) -> bool:
        if awal or ret_type == "str":
            return True
        aliases = self._aliases
        pure_fns = self._PURE_NUM_BUILTINS
        safe_nodes = self._SAFE_TMP_NODES
        safe_types = self._SAFE_TMP_SCALARS

        def _needs(x) -> bool:
            if x is None or isinstance(x, (int, float, bool, str)):
                return False
            if isinstance(x, (list, tuple)):
                return any(_needs(it) for it in x)
            cls_name = type(x).__name__
            if cls_name not in safe_nodes:
                return True
            if isinstance(x, A.Var):
                nm = aliases.get(x.name, x.name)
                return scope.get(nm, "unknown") not in safe_types
            if isinstance(x, A.Assign):
                nm = aliases.get(x.name, x.name)
                if scope.get(nm, "unknown") not in safe_types:
                    return True
                return _needs(x.value)
            if isinstance(x, A.Call):
                if x.name not in pure_fns:
                    return True
                return any(_needs(a) for a in x.args)
            if isinstance(x, (A.Borrow, A.Move)):
                nm = aliases.get(x.target, x.target)
                return scope.get(nm, "unknown") not in safe_types
            if dataclasses.is_dataclass(x):
                for f in dataclasses.fields(x):
                    if _needs(getattr(x, f.name)):
                        return True
                return False
            return True

        return any(_needs(s) for s in body)

    def _long_interval(self, expr, nonneg_long: Dict[str, Tuple[int, int]],
                       scope: Dict[str, str], aliases: Dict[str, str]) -> Optional[Tuple[int, int]]:
        lim = self._I32_MAX
        if isinstance(expr, A.IntLit):
            v = int(expr.value)
            return (v, v) if 0 <= v <= lim else None
        if isinstance(expr, A.Var):
            nm = aliases.get(expr.name, expr.name)
            if scope.get(nm) != "long":
                return None
            return nonneg_long.get(nm)
        def _is_long_expr(e) -> bool:
            if isinstance(e, A.IntLit):
                return True
            if isinstance(e, A.Var):
                return scope.get(aliases.get(e.name, e.name)) == "long"
            if isinstance(e, A.Index) and isinstance(e.target, A.Var):
                return scope.get(aliases.get(e.target.name, e.target.name)) == "list_long"
            if isinstance(e, A.UnaryOp) and e.op in ("+", "-"):
                return _is_long_expr(e.operand)
            if isinstance(e, A.BinOp) and e.op in ("+", "-", "*", "%"):
                return _is_long_expr(e.left) and _is_long_expr(e.right)
            return False

        if isinstance(expr, A.BinOp):
            if expr.op == "%" and isinstance(expr.right, A.IntLit) and _is_long_expr(expr.left):
                k = int(expr.right.value)
                if 1 <= k <= lim:
                    return (0, k - 1)
            a = self._long_interval(expr.left, nonneg_long, scope, aliases)
            b = self._long_interval(expr.right, nonneg_long, scope, aliases)
            if a is None or b is None:
                return None
            if expr.op == "+":
                hi = a[1] + b[1]
                return (a[0] + b[0], hi) if hi <= lim else None
            if expr.op == "*":
                hi = a[1] * b[1]
                return (a[0] * b[0], hi) if hi <= lim else None
            if expr.op == "-":
                lo = a[0] - b[1]
                return (lo, a[1] - b[0]) if lo >= 0 else None
            if expr.op == "%" and b[0] >= 1:
                return (0, b[1] - 1)
        return None

    def _is_nonneg_float(self, expr, nonneg_long: Dict[str, Tuple[int, int]],
                         nonneg_float: Set[str], scope: Dict[str, str],
                         aliases: Dict[str, str]) -> bool:
        if isinstance(expr, (A.IntLit, A.FloatLit)):
            return float(expr.value) >= 0.0
        if isinstance(expr, A.Var):
            nm = aliases.get(expr.name, expr.name)
            return nm in nonneg_long or nm in nonneg_float
        if isinstance(expr, A.Call):
            return expr.name in ("fabs", "abs", "sqrt")
        if isinstance(expr, A.BinOp):
            if expr.op == "%" and isinstance(expr.right, (A.IntLit, A.FloatLit)):
                if float(expr.right.value) > 0.0:
                    return True
            if expr.op in ("+", "*", "/"):
                return (
                    self._is_nonneg_float(expr.left, nonneg_long, nonneg_float, scope, aliases)
                    and self._is_nonneg_float(expr.right, nonneg_long, nonneg_float, scope, aliases)
                )
        return False

    def _is_strictly_pos(self, expr, scope: Dict[str, str]) -> bool:
        if isinstance(expr, (A.IntLit, A.FloatLit)):
            return float(expr.value) > 0.0
        nl = getattr(self, "_nonneg_long", {})
        nf = getattr(self, "_nonneg_float", set())
        al = self._aliases
        if isinstance(expr, A.BinOp):
            if expr.op == "+":
                return (
                    (self._is_nonneg_float(expr.left, nl, nf, scope, al) and self._is_strictly_pos(expr.right, scope))
                    or (self._is_strictly_pos(expr.left, scope) and self._is_nonneg_float(expr.right, nl, nf, scope, al))
                )
            if expr.op == "*":
                return self._is_strictly_pos(expr.left, scope) and self._is_strictly_pos(expr.right, scope)
        return False

    def _analyze_nonneg(self, stmts: List[object], scope: Dict[str, str],
                        params: Set[str]) -> Tuple[Dict[str, Tuple[int, int]], Set[str]]:
        writes: Dict[str, List[Tuple[str, object]]] = {}
        bad: Set[str] = set(params)
        aliases: Dict[str, str] = {}

        def _walk(x):
            if x is None or isinstance(x, (int, float, bool, str)):
                return
            if isinstance(x, (list, tuple)):
                for it in x:
                    _walk(it)
                return
            if isinstance(x, A.ForEach):
                bad.add(x.var)
                _walk(x.iterable)
                _walk(x.body)
                return
            if isinstance(x, A.Borrow):
                bad.add(x.target)
                return
            if isinstance(x, A.Move):
                bad.add(x.target)
                return
            if isinstance(x, A.Assign):
                if isinstance(x.value, A.Borrow):
                    bad.add(x.name)
                    bad.add(x.value.target)
                    return
                if isinstance(x.value, A.Move):
                    bad.add(x.name)
                    bad.add(x.value.target)
                    return
                if x.op == "=" or (x.op == "%=" and isinstance(x.value, A.IntLit)):
                    writes.setdefault(x.name, []).append((x.op, x.value))
                else:
                    bad.add(x.name)
                _walk(x.value)
                return
            if dataclasses.is_dataclass(x):
                for f in dataclasses.fields(x):
                    _walk(getattr(x, f.name))

        _walk(stmts)
        nonneg_long: Dict[str, Tuple[int, int]] = {}
        nonneg_float: Set[str] = set()
        lim = self._I32_MAX

        for _ in range(6):
            new_long: Dict[str, Tuple[int, int]] = {}
            new_float: Set[str] = set()
            for nm, wlist in writes.items():
                if nm in bad or not wlist:
                    continue
                t = scope.get(nm)
                if t == "long":
                    lo, hi = 0, 0  # nilai awal hoist long = 0
                    ok = True
                    for op, val in wlist:
                        if op == "%=" and isinstance(val, A.IntLit):
                            k = int(val.value)
                            iv = (0, k - 1) if 1 <= k <= lim else None
                        elif op == "=":
                            iv = self._long_interval(val, nonneg_long, scope, aliases)
                        else:
                            iv = None
                        if iv is None:
                            ok = False
                            break
                        lo = min(lo, iv[0])
                        hi = max(hi, iv[1])
                    if ok and 0 <= lo <= hi <= lim:
                        new_long[nm] = (lo, hi)
                elif t == "double":
                    if all(
                        op == "=" and self._is_nonneg_float(val, nonneg_long, nonneg_float, scope, aliases)
                        for op, val in wlist
                    ):
                        new_float.add(nm)
            if new_long == nonneg_long and new_float == nonneg_float:
                break
            nonneg_long = new_long
            nonneg_float = new_float
        return nonneg_long, nonneg_float

    def _emit_imod(self, lhs_expr, lhs_c: str, rhs_expr, rhs_c: str, scope: Dict[str, str]) -> str:
        if isinstance(rhs_expr, A.IntLit):
            k = int(rhs_expr.value)
            if 1 <= k <= self._I32_MAX:
                if (k & (k - 1)) == 0:
                    return f"((long)((unsigned long)({lhs_c}) & {k - 1}UL))"
                if lhs_expr is not None:
                    nl = getattr(self, "_nonneg_long", {})
                    if self._long_interval(lhs_expr, nl, scope, self._aliases) is not None:
                        return f"(((long)({lhs_c})) % {k}L)"
        return f"niat_imod((long)({lhs_c}), {self._pembagi(rhs_expr, f'(long)({rhs_c})')})"

    def _bc_index_key(self, expr, rename: Dict[str, str]) -> Optional[Tuple[str, object]]:
        if isinstance(expr, A.IntLit):
            return ("lit", int(expr.value))
        if isinstance(expr, A.Var):
            nm = self._aliases.get(expr.name, expr.name)
            return ("var", rename.get(nm, nm))
        return None

    def _expr_safe_for_bc_cache(self, expr) -> bool:
        safe_nodes = ("BinOp", "UnaryOp", "Index", "Var", "IntLit", "FloatLit", "BoolLit", "Call")
        pure_fns = self._PURE_NUM_BUILTINS

        def _ok(x) -> bool:
            if x is None or isinstance(x, (int, float, bool, str)):
                return True
            if isinstance(x, (list, tuple)):
                return all(_ok(it) for it in x)
            if type(x).__name__ not in safe_nodes:
                return False
            if isinstance(x, A.Call):
                return x.name in pure_fns and all(_ok(a) for a in x.args)
            if dataclasses.is_dataclass(x):
                return all(_ok(getattr(x, f.name)) for f in dataclasses.fields(x))
            return False

        return _ok(expr)

    def _expr_uses_bc_index(self, expr, arr_nm: str, ikey: Tuple[str, object],
                            rename: Dict[str, str]) -> bool:
        if expr is None or isinstance(expr, (int, float, bool, str)):
            return False
        if isinstance(expr, (list, tuple)):
            return any(self._expr_uses_bc_index(it, arr_nm, ikey, rename) for it in expr)
        if isinstance(expr, A.Index) and isinstance(expr.target, A.Var):
            if self._aliases.get(expr.target.name, expr.target.name) == arr_nm:
                if self._bc_index_key(expr.index, rename) == ikey:
                    return True
        if dataclasses.is_dataclass(expr):
            return any(
                self._expr_uses_bc_index(getattr(expr, f.name), arr_nm, ikey, rename)
                for f in dataclasses.fields(expr)
            )
        return False

    def _has_outer_break(self, stmts: List[object]) -> bool:
        def _chk(x) -> bool:
            if x is None or isinstance(x, (int, float, bool, str)):
                return False
            if isinstance(x, (list, tuple)):
                return any(_chk(it) for it in x)
            if isinstance(x, A.Break):
                return True
            if isinstance(x, (A.While, A.Repeat, A.ForEach, A.FuncDef)):
                return False
            if dataclasses.is_dataclass(x):
                return any(_chk(getattr(x, f.name)) for f in dataclasses.fields(x))
            return False

        return _chk(stmts)

    def _extract_switch(self, node: A.If, scope: Dict[str, str],
                        promoted: Set[str], rename: Dict[str, str]):
        branches = [(node.cond, node.body)] + list(node.elifs)
        if len(branches) < 4:
            return None

        def _int_const(e) -> Optional[int]:
            if isinstance(e, A.IntLit):
                return int(e.value)
            if isinstance(e, A.UnaryOp) and e.op == "-" and isinstance(e.operand, A.IntLit):
                return -int(e.operand.value)
            return None

        target_anm = None
        target_var_node = None
        cases = []
        seen = set()
        for cond, body in branches:
            if not (isinstance(cond, A.BinOp) and cond.op == "=="):
                return None
            if isinstance(cond.left, A.Var) and _int_const(cond.right) is not None:
                vn, cv = cond.left, _int_const(cond.right)
            elif isinstance(cond.right, A.Var) and _int_const(cond.left) is not None:
                vn, cv = cond.right, _int_const(cond.left)
            else:
                return None
            if cv < -(1 << 62) or cv > (1 << 62) or cv in seen:
                return None
            if self._expr_type(vn, scope, rename) != "long":
                return None
            anm = self._aliases.get(vn.name, vn.name)
            if target_anm is None:
                target_anm = anm
                target_var_node = vn
            elif target_anm != anm:
                return None
            if self._has_outer_break(body):
                return None
            seen.add(cv)
            cases.append((cv, body))

        if node.else_body and self._has_outer_break(node.else_body):
            return None
        var_c = self._emit_expr(target_var_node, scope, promoted, rename)
        return (var_c, cases, node.else_body)

    def _extract_while_index_cse(self, node: A.While, scope: Dict[str, str],
                                 rename: Dict[str, str]):
        if not (self.safe and node.body):
            return None
        cond = node.cond
        if not (isinstance(cond, A.BinOp) and cond.op in ("!=", "==", "<", "<=", ">", ">=")):
            return None
        if isinstance(cond.left, A.Index):
            idx_node, other_side, side_is_left = cond.left, cond.right, True
        elif isinstance(cond.right, A.Index):
            idx_node, other_side, side_is_left = cond.right, cond.left, False
        else:
            return None
        if not (isinstance(idx_node.target, A.Var) and isinstance(idx_node.index, A.Var)):
            return None
        anm = self._aliases.get(idx_node.target.name, idx_node.target.name)
        if anm in rename:
            return None
        tt = self._expr_type(idx_node.target, scope, rename)
        if tt not in ("list_long", "list_double"):
            return None
        inm = self._aliases.get(idx_node.index.name, idx_node.index.name)
        if isinstance(other_side, (A.IntLit, A.FloatLit)):
            pass
        elif (isinstance(other_side, A.UnaryOp) and other_side.op == "-"
              and isinstance(other_side.operand, (A.IntLit, A.FloatLit))):
            pass
        elif (isinstance(other_side, A.Var)
              and self._expr_type(other_side, scope, rename) in ("long", "double")
              and self._aliases.get(other_side.name, other_side.name) not in (anm, inm)):
            pass
        else:
            return None

        first = node.body[0]
        if not (isinstance(first, A.Assign) and first.op == "=" and isinstance(first.value, A.Index)):
            return None
        if not (isinstance(first.value.target, A.Var) and isinstance(first.value.index, A.Var)):
            return None
        if self._aliases.get(first.value.target.name, first.value.target.name) != anm:
            return None
        if self._aliases.get(first.value.index.name, first.value.index.name) != inm:
            return None
        dst = first.name
        if dst in self._aliases or dst in rename or dst in (anm, inm):
            return None
        want_t = "long" if tt == "list_long" else "double"
        if scope.get(dst) != want_t:
            return None
        return (anm, idx_node, other_side, side_is_left, cond.op, dst, want_t, node.body[1:])

    def _emit_loop(self, header: str, body: List[object], out: List[str], scope, promoted, rename,
                   indent: str, ret_type: str, awal: Optional[List[str]] = None,
                   awal_needs_tmp: bool = True):
        """Loop dengan pelepasan temporary string di awal setiap putaran (dielisi bila murni numerik)."""
        mark = None
        if not self.wasm and self._loop_needs_tmp(body, scope, awal if awal_needs_tmp else None, ret_type):
            mark = self.next_id("tm")
            out.append(f"{indent}size_t {mark} = niat_tmp_mark();")
        out.append(f"{indent}{header} {{")
        if mark:
            out.append(f"{indent}    niat_tmp_lepas({mark});")
        out.extend(awal or [])
        self._emit_block(body, out, scope, promoted, rename, indent + "    ", ret_type)
        out.append(f"{indent}}}")
        if mark:
            out.append(f"{indent}niat_tmp_lepas({mark});")

    def _expr_type(self, expr, scope: Dict[str, str], rename: Dict[str, str]) -> str:
        if isinstance(expr, (A.Borrow, A.Move)):
            return self._expr_type(A.Var(name=expr.target, line=expr.line, col=expr.col), scope, rename)
        if isinstance(expr, A.Var):
            nm = self._aliases.get(expr.name, expr.name)
            if nm in rename:
                return "long"
            return scope.get(nm, "unknown")
        return _infer_expr_type(expr, scope, self.info.funcs)

    def _pembagi(self, expr, kode: str, scope: Optional[Dict[str, str]] = None) -> str:
        """Bungkus pembagi agar bagi nol jadi error saat jalan (native saja)."""
        if self.wasm or (isinstance(expr, (A.IntLit, A.FloatLit)) and float(expr.value) != 0.0):
            return kode
        if scope is not None and self._is_strictly_pos(expr, scope):
            return kode
        fn = "niat_nzd" if "double" in kode or isinstance(expr, A.FloatLit) else "niat_nz"
        return f"{fn}({kode})"

    def _tolak_wadah(self, t: str, node):
        """list/dict belum bisa diubah jadi teks di native; tanpa ini hasilnya alamat memori atau error gcc."""
        if t == "dict" or t.startswith("list_"):
            jenis = "dict" if t == "dict" else "list"
            raise SemanticError(
                f"Belum bisa menampilkan/menggabungkan {jenis} utuh di hasil build. Akses isinya satu per satu.",
                getattr(node, "line", 1), getattr(node, "col", 1), code="E0014",
            )

    def _fmt_to_printf(
        self, teks: str, scope: Dict[str, str], promoted: Set[str], rename: Dict[str, str], node=None
    ) -> Tuple[str, List[str]]:
        fmt_parts: List[str] = []
        args: List[str] = []
        pos = 0
        for m in re.finditer(r"\{(\w+)\}", teks):
            chunk = c_escape(teks[pos:m.start()]).replace("%", "%%")
            fmt_parts.append(chunk)
            v = m.group(1)
            if v in rename:
                fmt_parts.append("%ld")
                args.append(rename[v])
            else:
                t = scope.get(v, "long")
                self._tolak_wadah(t, node)
                if t == "double" and v in promoted:
                    fmt_parts.append("%s")
                    args.append(f"niat_str_auto({v})")
                elif t == "str":
                    fmt_parts.append("%s")
                    args.append(v)
                elif t == "double":
                    fmt_parts.append("%s")
                    args.append(f"niat_str_auto({v})")
                else:
                    fmt_parts.append("%ld")
                    args.append(v)
            pos = m.end()
        fmt_parts.append(c_escape(teks[pos:]).replace("%", "%%"))
        return "".join(fmt_parts), args

    def _emit_to_str(self, expr, scope: Dict[str, str], promoted: Set[str], rename: Dict[str, str]) -> str:
        if isinstance(expr, A.UnaryOp) and expr.op == "-":
            return f"niat_str_double((double)({self._emit_expr(expr, scope, promoted, rename)}))"
        t = self._expr_type(expr, scope, rename)
        self._tolak_wadah(t, expr)
        ce = self._emit_expr(expr, scope, promoted, rename)
        if t == "str":
            return ce
        if t == "double":
            if isinstance(expr, A.Var) and self._aliases.get(expr.name, expr.name) in promoted and self._aliases.get(expr.name, expr.name) not in rename:
                return f"niat_str_auto({ce})"
            return f"niat_str_double({ce})"
        return f"niat_str_long((long)({ce}))"

    def _emit_expr(self, expr, scope: Dict[str, str], promoted: Set[str], rename: Dict[str, str]) -> str:
        if isinstance(expr, A.IntLit):
            return str(expr.value)
        if isinstance(expr, A.FloatLit):
            return expr.raw or repr(expr.value)
        if isinstance(expr, A.BoolLit):
            return "1" if expr.value else "0"
        if isinstance(expr, A.StringLit):
            return f'"{c_escape(expr.value)}"'
        if isinstance(expr, (A.Borrow, A.Move)):
            return self._emit_expr(A.Var(name=expr.target, line=expr.line, col=expr.col), scope, promoted, rename)
        if isinstance(expr, A.Var):
            nm = self._aliases.get(expr.name, expr.name)
            if nm in rename:
                return rename[nm]
            if nm == "jumlah_arg":
                return "niat_jumlah_arg()"
            if nm in self._cur_list_ptr_params:
                return f"(*{nm})"
            return nm
        if isinstance(expr, A.SumList):
            if isinstance(expr.target, A.Var):
                nm = self._aliases.get(expr.target.name, expr.target.name)
                ld, ll = self._list_data(nm), self._list_len(nm)
                return f"((double)niat_jumlah_long_list({ld}, {ll}))" if scope.get(nm) == "list_long" else f"niat_jumlah_list({ld}, {ll})"
            raise RuntimeError("jumlah dari hanya mendukung nama variabel list")
        if isinstance(expr, A.UnaryOp):
            oe = self._emit_expr(expr.operand, scope, promoted, rename)
            if expr.op == "not":
                if self._expr_type(expr.operand, scope, rename) == "str":
                    return f"(!(({oe}) && ({oe})[0]))"
                return f"(!({oe}))"
            if expr.op == "-" and self._expr_type(expr.operand, scope, rename) == "str":
                oe = f"niat_str_to_double({oe})"
            return f"({expr.op}({oe}))"
        if isinstance(expr, A.BinOp):
            lt = self._expr_type(expr.left, scope, rename)
            rt = self._expr_type(expr.right, scope, rename)
            if expr.op == "and":
                le = self._emit_expr(expr.left, scope, promoted, rename)
                re_ = self._emit_expr(expr.right, scope, promoted, rename)
                return f"(({le}) && ({re_}))"
            if expr.op == "or":
                le = self._emit_expr(expr.left, scope, promoted, rename)
                re_ = self._emit_expr(expr.right, scope, promoted, rename)
                return f"(({le}) || ({re_}))"
            if expr.op in ("==", "!="):
                idx_node, empty_side = None, False
                if isinstance(expr.left, A.Index) and isinstance(expr.right, A.StringLit) and expr.right.value == "":
                    idx_node, empty_side = expr.left, True
                elif isinstance(expr.right, A.Index) and isinstance(expr.left, A.StringLit) and expr.left.value == "":
                    idx_node, empty_side = expr.right, True
                if empty_side and self._expr_type(idx_node.target, scope, rename) == "dict":
                    it = self._expr_type(idx_node.index, scope, rename)
                    if it not in ("str", "double"):
                        te = self._emit_expr(idx_node.target, scope, promoted, rename)
                        ie = self._emit_expr(idx_node.index, scope, promoted, rename)
                        call = f"niat_dict_has_int({self._dict_ptr(te)}, (long)({ie}))"
                        return call if expr.op == "!=" else f"(!{call})"
            if expr.op in ("==", "!=", "<", "<=", ">", ">=") and (lt == "str" or rt == "str"):
                le = self._emit_to_str(expr.left, scope, promoted, rename)
                re_ = self._emit_to_str(expr.right, scope, promoted, rename)
                return f"(strcmp({le}, {re_}) {expr.op} 0)"
            _l_di = isinstance(expr.left, A.Index) and self._expr_type(expr.left.target, scope, rename) == "dict"
            _r_di = isinstance(expr.right, A.Index) and self._expr_type(expr.right.target, scope, rename) == "dict"
            if expr.op == "+" and _l_di and _r_di:
                la_dp = self._dict_ptr(self._emit_expr(expr.left.target, scope, promoted, rename))
                la_it = self._expr_type(expr.left.index, scope, rename)
                if la_it not in ("str", "double"):
                    la_k, la_i, la_ki = '""', "1", f"(long)({self._emit_expr(expr.left.index, scope, promoted, rename)})"
                else:
                    la_k, la_i, la_ki = self._emit_to_str(expr.left.index, scope, promoted, rename), "0", "0L"
                ra_dp = self._dict_ptr(self._emit_expr(expr.right.target, scope, promoted, rename))
                ra_it = self._expr_type(expr.right.index, scope, rename)
                if ra_it not in ("str", "double"):
                    ra_k, ra_i, ra_ki = '""', "1", f"(long)({self._emit_expr(expr.right.index, scope, promoted, rename)})"
                else:
                    ra_k, ra_i, ra_ki = self._emit_to_str(expr.right.index, scope, promoted, rename), "0", "0L"
                return f"niat_dict_add_val({la_dp}, {la_k}, {la_i}, {la_ki}, {ra_dp}, {ra_k}, {ra_i}, {ra_ki})"
            _dict_num_add = expr.op == "+" and (
                (lt in ("long", "double") and _r_di) or (rt in ("long", "double") and _l_di)
            )
            if expr.op == "+" and not _dict_num_add and (lt == "str" or rt == "str"):
                le = self._emit_to_str(expr.left, scope, promoted, rename)
                re_ = self._emit_to_str(expr.right, scope, promoted, rename)
                return f"niat_concat_ss({le}, {re_})"
            if expr.op in ("&", "|", "^", "<<", ">>"):
                le = self._emit_expr(expr.left, scope, promoted, rename)
                re_ = self._emit_expr(expr.right, scope, promoted, rename)
                if lt == "str":
                    le = f"niat_str_to_double({le})"
                if rt == "str":
                    re_ = f"niat_str_to_double({re_})"
                _bit_fn = {
                    "&": "niat_bit_and",
                    "|": "niat_bit_or",
                    "^": "niat_bit_xor",
                    "<<": "niat_bit_shl",
                    ">>": "niat_bit_shr",
                }[expr.op]
                return f"{_bit_fn}((long)({le}), (long)({re_}))"
            le = self._emit_expr(expr.left, scope, promoted, rename)
            re_ = self._emit_expr(expr.right, scope, promoted, rename)
            if lt == "str" and expr.op in ("+", "-", "*", "/", "%"):
                le = f"niat_str_to_double({le})"
            if rt == "str" and expr.op in ("+", "-", "*", "/", "%"):
                re_ = f"niat_str_to_double({re_})"
            if expr.op == "*" and (isinstance(expr.left, A.StringLit) or isinstance(expr.right, A.StringLit)):
                raise SemanticError("Teks belum bisa dikali di hasil build.", expr.line, expr.col, code="E0015")
            if expr.op == "/":
                return f"((double)({le}) / {self._pembagi(expr.right, f'(double)({re_})', scope)})"
            if expr.op == "%":
                if lt in ("double", "str") or rt in ("double", "str"):
                    return f"niat_fmod((double)({le}), {self._pembagi(expr.right, f'(double)({re_})')})"
                return self._emit_imod(expr.left, le, expr.right, re_, scope)
            return f"(({le}) {expr.op} ({re_}))"
        if isinstance(expr, A.Index):
            tt = self._expr_type(expr.target, scope, rename)
            te = self._emit_expr(expr.target, scope, promoted, rename)
            ie = self._emit_expr(expr.index, scope, promoted, rename)
            if tt == "dict":
                dp = self._dict_ptr(te)
                it = self._expr_type(expr.index, scope, rename)
                if it not in ("str", "double"):
                    return f"niat_dict_get_int_str({dp}, (long)({ie}))"
                ke = self._emit_to_str(expr.index, scope, promoted, rename)
                return f"niat_dict_get_str({dp}, {ke})"
            anm_idx = self._aliases.get(expr.target.name, expr.target.name) if isinstance(expr.target, A.Var) else None
            is_ro_u8 = anm_idx is not None and anm_idx in getattr(self, "_cur_ro_u8_lists", ())
            if self.safe and tt in ("list_double", "list_long", "list_str") and anm_idx is not None and anm_idx not in rename:
                ln = getattr(expr, "line", 0)
                bc_cache = getattr(self, "_bc_cache", None)
                res_idx = None
                if bc_cache:
                    ikey = self._bc_index_key(expr.index, rename)
                    if ikey is not None and (anm_idx, ikey) in bc_cache:
                        res_idx = f"{te}[{bc_cache[(anm_idx, ikey)]}]"
                if res_idx is None:
                    res_idx = f"{te}[niat_bounds_check((long)({ie}), {self._list_len(anm_idx)}, {ln})]"
            else:
                res_idx = f"{te}[(long)({ie})]"
            return f"((long){res_idx})" if is_ro_u8 else res_idx
        if isinstance(expr, A.Call):
            nm = expr.name
            a = expr.args
            if nm in ("http_listen", "http_dengar"):
                return f"niat_http_listen((long)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm in ("http_accept", "http_terima"):
                return f"niat_http_accept((long)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "http_path":
                return f"niat_http_path((long)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "http_html":
                c0 = self._emit_expr(a[0], scope, promoted, rename)
                b1 = self._emit_to_str(a[1], scope, promoted, rename)
                return f"niat_http_send((long)({c0}), \"text/html\", {b1})"
            if nm == "http_json":
                c0 = self._emit_expr(a[0], scope, promoted, rename)
                b1 = self._emit_to_str(a[1], scope, promoted, rename)
                return f"niat_http_send((long)({c0}), \"application/json\", {b1})"
            if nm == "http_status":
                c0 = self._emit_expr(a[0], scope, promoted, rename)
                code1 = self._emit_expr(a[1], scope, promoted, rename)
                ct2 = self._emit_to_str(a[2], scope, promoted, rename)
                b3 = self._emit_to_str(a[3], scope, promoted, rename)
                return f"niat_http_send_full((long)({c0}), (long)({code1}), {ct2}, {b3}, \"\")"
            if nm == "http_header":
                c0 = self._emit_expr(a[0], scope, promoted, rename)
                code1 = self._emit_expr(a[1], scope, promoted, rename)
                ct2 = self._emit_to_str(a[2], scope, promoted, rename)
                b3 = self._emit_to_str(a[3], scope, promoted, rename)
                h4 = self._emit_to_str(a[4], scope, promoted, rename)
                return f"niat_http_send_full((long)({c0}), (long)({code1}), {ct2}, {b3}, {h4})"
            if nm == "http_404":
                c0 = self._emit_expr(a[0], scope, promoted, rename)
                b1 = self._emit_to_str(a[1], scope, promoted, rename)
                return f"niat_http_send_full((long)({c0}), 404, \"text/html\", {b1}, \"\")"
            if nm == "waktu_ms":
                return "niat_waktu_ms()"
            if nm == "sin":
                return f"sin((double)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "cos":
                return f"cos((double)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "round":
                return f"round((double)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "hypot":
                x0 = self._emit_expr(a[0], scope, promoted, rename)
                y1 = self._emit_expr(a[1], scope, promoted, rename)
                return f"hypot((double)({x0}), (double)({y1}))"
            if nm == "fmin":
                x0 = self._emit_expr(a[0], scope, promoted, rename)
                y1 = self._emit_expr(a[1], scope, promoted, rename)
                return f"fmin((double)({x0}), (double)({y1}))"
            if nm == "fmax":
                x0 = self._emit_expr(a[0], scope, promoted, rename)
                y1 = self._emit_expr(a[1], scope, promoted, rename)
                return f"fmax((double)({x0}), (double)({y1}))"
            if nm == "atan2":
                y0 = self._emit_expr(a[0], scope, promoted, rename)
                x1 = self._emit_expr(a[1], scope, promoted, rename)
                return f"atan2((double)({y0}), (double)({x1}))"
            if nm == "sqrt":
                return f"sqrt((double)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "fabs":
                return f"fabs((double)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "int_of":
                return f"((long)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "acak":
                return "niat_acak()"
            if nm == "acak_seed":
                return f"niat_acak_seed((long)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "clamp":
                v0 = self._emit_expr(a[0], scope, promoted, rename)
                lo1 = self._emit_expr(a[1], scope, promoted, rename)
                hi2 = self._emit_expr(a[2], scope, promoted, rename)
                return f"niat_clamp((double)({v0}), (double)({lo1}), (double)({hi2}))"
            if nm == "lerp":
                a0 = self._emit_expr(a[0], scope, promoted, rename)
                b1 = self._emit_expr(a[1], scope, promoted, rename)
                t2 = self._emit_expr(a[2], scope, promoted, rename)
                return f"niat_lerp((double)({a0}), (double)({b1}), (double)({t2}))"
            if nm == "smoothstep":
                e0 = self._emit_expr(a[0], scope, promoted, rename)
                e1 = self._emit_expr(a[1], scope, promoted, rename)
                x2 = self._emit_expr(a[2], scope, promoted, rename)
                return f"niat_smoothstep((double)({e0}), (double)({e1}), (double)({x2}))"
            if nm == "abs":
                return f"fabs((double)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "min":
                x0 = self._emit_expr(a[0], scope, promoted, rename)
                y1 = self._emit_expr(a[1], scope, promoted, rename)
                return f"fmin((double)({x0}), (double)({y1}))"
            if nm == "max":
                x0 = self._emit_expr(a[0], scope, promoted, rename)
                y1 = self._emit_expr(a[1], scope, promoted, rename)
                return f"fmax((double)({x0}), (double)({y1}))"
            if nm == "sign":
                return f"niat_sign((double)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "approach":
                c0 = self._emit_expr(a[0], scope, promoted, rename)
                t1 = self._emit_expr(a[1], scope, promoted, rename)
                s2 = self._emit_expr(a[2], scope, promoted, rename)
                return f"niat_approach((double)({c0}), (double)({t1}), (double)({s2}))"
            if nm == "alloc_f64":
                return f"alloc_f64((unsigned int)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "alloc_long":
                return f"alloc_long((unsigned int)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm == "free_f64":
                p0 = self._emit_expr(a[0], scope, promoted, rename)
                l1 = self._emit_expr(a[1], scope, promoted, rename)
                return f"niat_free_f64_ret({p0}, (unsigned int)({l1}))"
            if nm == "free_long":
                p0 = self._emit_expr(a[0], scope, promoted, rename)
                return f"niat_free_long_ret({p0})"
            if nm == "arena_mark":
                return "arena_mark()"
            if nm == "arena_reset":
                m0 = self._emit_expr(a[0], scope, promoted, rename)
                return f"niat_arena_reset_ret((unsigned int)({m0}))"
            if nm == "http_static":
                c0 = self._emit_expr(a[0], scope, promoted, rename)
                r1 = self._emit_to_str(a[1], scope, promoted, rename)
                p2 = self._emit_to_str(a[2], scope, promoted, rename)
                return f"niat_http_send_static((long)({c0}), {r1}, {p2})"
            if nm == "http_file":
                c0 = self._emit_expr(a[0], scope, promoted, rename)
                p1 = self._emit_to_str(a[1], scope, promoted, rename)
                ct2 = self._emit_to_str(a[2], scope, promoted, rename)
                return f"niat_http_send_file((long)({c0}), {p1}, {ct2})"
            if nm == "argumen":
                return f"niat_arg((long)({self._emit_expr(a[0], scope, promoted, rename)}))"
            if nm in ("rapikan", "trim"):
                return f"niat_str_trim({self._emit_to_str(a[0], scope, promoted, rename)})"
            if nm in ("besar", "upper"):
                return f"niat_str_upper({self._emit_to_str(a[0], scope, promoted, rename)})"
            if nm in ("kecil", "lower"):
                return f"niat_str_lower({self._emit_to_str(a[0], scope, promoted, rename)})"
            if nm in ("ganti", "replace"):
                s0 = self._emit_to_str(a[0], scope, promoted, rename)
                s1 = self._emit_to_str(a[1], scope, promoted, rename)
                s2 = self._emit_to_str(a[2], scope, promoted, rename)
                return f"niat_str_replace({s0}, {s1}, {s2})"
            if nm == "cari":
                return f"niat_cari({self._emit_to_str(a[0], scope, promoted, rename)}, {self._emit_to_str(a[1], scope, promoted, rename)})"
            if nm == "angka":
                return f"niat_angka({self._emit_to_str(a[0], scope, promoted, rename)})"
            if nm == "gabung":
                sep = self._emit_to_str(a[1], scope, promoted, rename)
                if isinstance(a[0], A.Call) and a[0].name == "pisah":
                    s0 = self._emit_to_str(a[0].args[0], scope, promoted, rename)
                    s1 = self._emit_to_str(a[0].args[1], scope, promoted, rename)
                    return f"niat_gabung_pisah({s0}, {s1}, {sep})"
                if isinstance(a[0], A.ListLit) and not a[0].items:
                    return '""'
                if isinstance(a[0], A.Var):
                    lname = self._aliases.get(a[0].name, a[0].name)
                    lt = scope.get(lname, "list_str")
                    if lt == "list_empty":
                        return '""'
                    ld, ll = self._list_data(lname), self._list_len(lname)
                    if lt == "list_long":
                        return f"niat_gabung_long({ld}, {ll}, {sep})"
                    if lt == "list_double":
                        return f"niat_gabung_double({ld}, {ll}, {sep})"
                    return f"niat_gabung_str({ld}, {ll}, {sep})"
                raise RuntimeError("Argumen pertama gabung() harus berupa variabel list atau hasil pisah().")
            if nm in ("baca", "read"):
                return f"niat_baca({self._emit_to_str(a[0], scope, promoted, rename)})"
            if nm in ("tanya", "input"):
                return f"niat_tanya({self._emit_to_str(a[0], scope, promoted, rename)})"
            if nm in LEN_BUILTINS:
                if a and isinstance(a[0], A.Var):
                    anm = self._aliases.get(a[0].name, a[0].name)
                    at = scope.get(anm)
                    if at in ("list_long", "list_double", "list_str", "list_empty"):
                        if self.wasm and anm not in getattr(self, "_cur_wasm_rebound_params", set()) and ((not self.safe and anm in self._cur_params) or (anm in self._cur_no_copy and anm not in self._cur_params)):
                            esz = "sizeof(long)" if at == "list_long" else ("sizeof(char*)" if at == "list_str" else "sizeof(double)")
                            return f"niat_wasm_ptr_len((const void*){anm}, (unsigned int){esz})"
                        return self._list_len(anm)
                return f"niat_str_len({self._emit_to_str(a[0], scope, promoted, rename)})"
            if not self.wasm and nm in self.info.funcs:
                fsig = self.info.funcs[nm]
                call_args = []
                for idx_a, arg in enumerate(a):
                    pt = fsig.param_types[fsig.params[idx_a]] if idx_a < len(fsig.params) else "unknown"
                    if pt in ("list_double", "list_long", "list_str"):
                        uarg = A.Var(name=arg.target, line=arg.line, col=arg.col) if isinstance(arg, (A.Borrow, A.Move)) else arg
                        if isinstance(uarg, A.Var):
                            anm = self._aliases.get(uarg.name, uarg.name)
                            call_args.extend([self._list_data_ptr(anm), self._list_len_ptr(anm), self._list_cap_ptr(anm)])
                        else:
                            from .typecheck import SemanticError
                            raise SemanticError(
                                f"argumen list untuk '{nm}' harus berupa variabel agar panjang & kapasitasnya dapat diteruskan. "
                                "Simpan dulu ke variabel, lalu kirim variabelnya.",
                                expr.line, expr.col, code="E0013",
                            )
                    elif pt == "dict":
                        uarg = A.Var(name=arg.target, line=arg.line, col=arg.col) if isinstance(arg, (A.Borrow, A.Move)) else arg
                        if isinstance(uarg, A.Var):
                            anm = self._aliases.get(uarg.name, uarg.name)
                            call_args.append(self._dict_ptr(anm))
                        else:
                            from .typecheck import SemanticError
                            raise SemanticError(
                                f"argumen dict untuk '{nm}' harus berupa variabel. "
                                "Simpan dulu ke variabel, lalu kirim variabelnya.",
                                expr.line, expr.col, code="E0013",
                            )
                    else:
                        if pt == "str" and self._expr_type(arg, scope, rename) in ("long", "double", "unknown"):
                            ce = self._emit_to_str(arg, scope, promoted, rename)
                        else:
                            ce = self._emit_expr(arg, scope, promoted, rename)
                            if isinstance(arg, (A.Index, A.Call)) and self._expr_type(arg, scope, rename) == "str":
                                ce = f"niat_tmp(niat_salin({ce}))"
                        call_args.append(ce)
                return f"{nm}({', '.join(call_args)})"
            if self.wasm and self.safe and nm in getattr(self, "_safe_len_funcs", set()):
                fsig = self.info.funcs[nm]
                call_args = []
                for idx_a, arg in enumerate(a):
                    ce = "0" if isinstance(arg, A.ListLit) else self._emit_expr(arg, scope, promoted, rename)
                    call_args.append(ce)
                    if idx_a < len(fsig.params):
                        pt = fsig.param_types[fsig.params[idx_a]]
                        if pt in ("list_double", "list_long", "list_str"):
                            if isinstance(arg, (A.Borrow, A.Move)):
                                arg = A.Var(name=arg.target, line=arg.line, col=arg.col)
                            if isinstance(arg, A.Var):
                                anm = self._aliases.get(arg.name, arg.name)
                                if anm in self._cur_no_copy and anm not in self._cur_params:
                                    esz = "sizeof(double)" if pt == "list_double" else ("sizeof(long)" if pt == "list_long" else "sizeof(char*)")
                                    call_args.append(f"niat_wasm_ptr_len((const void*){anm}, (unsigned int){esz})")
                                else:
                                    call_args.append(f"{anm}_len")
                            else:
                                from .typecheck import SemanticError
                                raise SemanticError(
                                    f"--safe: panjang argumen list untuk '{nm}' tidak diketahui. "
                                    "Simpan dulu ke variabel, lalu kirim variabelnya.",
                                    expr.line, expr.col, code="E0013",
                                )
                return f"_niat_safe_{nm}({', '.join(call_args)})"
            args_c = [self._emit_expr(arg, scope, promoted, rename) for arg in a]
            return f"{nm}({', '.join(args_c)})"
        raise RuntimeError(f"Ekspresi belum didukung oleh AST codegen: {type(expr).__name__}")

    def _detect_fast_loop(
        self, node: A.While, scope: Dict[str, str], promoted: Set[str], rename: Dict[str, str]
    ) -> Tuple[List[str], List[str]]:
        if rename or _has_unsafe_fast_loop_node(node.body):
            return [], []
        cond_vars: Set[str] = set()
        _walk_vars_in_expr(node.cond, cond_vars)
        assigned: Set[str] = set()
        used_in_mod: Set[str] = set()
        _collect_loop_info(node.body, assigned, used_in_mod)

        inv_vars = []
        for v in sorted(scope.keys()):
            if scope[v] != "double" or len(inv_vars) >= 4:
                continue
            if v in cond_vars or v in assigned:
                continue
            if v in used_in_mod:
                inv_vars.append(v)

        if not inv_vars:
            return [], []

        fast_accs = []
        for v in sorted(scope.keys()):
            if scope[v] != "double" or v not in promoted or v in inv_vars or v in cond_vars or len(fast_accs) >= 2:
                continue
            ok = True
            saw = False
            for st in node.body:
                if isinstance(st, A.Assign) and st.name == v:
                    if st.op != "=" or not isinstance(st.value, A.BinOp) or st.value.op != "%":
                        ok = False
                        break
                    rhs_vars: Set[str] = set()
                    _walk_vars_in_expr(st.value, rhs_vars)
                    if any(tok != v and tok not in inv_vars and scope.get(tok) != "long" for tok in rhs_vars):
                        ok = False
                        break
                    saw = True
                elif isinstance(st, A.Assign):
                    rv: Set[str] = set()
                    _walk_vars_in_expr(st.value, rv)
                    if v in rv:
                        ok = False
                        break
            if ok and saw:
                fast_accs.append(v)

        return inv_vars, fast_accs

    def _emit_block(
        self,
        stmts: List[object],
        out: List[str],
        scope: Dict[str, str],
        promoted: Set[str],
        rename: Dict[str, str],
        indent: str,
        ret_type: str,
    ):
        for node in stmts:
            if isinstance(node, A.Lunas):
                self._aliases.pop(node.target, None)
                continue
            if isinstance(node, A.Assign):
                if isinstance(node.value, A.Borrow) and node.op == "=":
                    self._aliases[node.name] = self._aliases.get(node.value.target, node.value.target)
                    continue
                if isinstance(node.value, A.Move) and node.op == "=":
                    src_nm = self._aliases.get(node.value.target, node.value.target)
                    dst_nm = self._aliases.get(node.name, node.name)
                    dt = scope.get(dst_nm, scope.get(src_nm, "long"))
                    if dst_nm != src_nm:
                        if dt in ("list_double", "list_long", "list_str"):
                            if dst_nm in self._cur_list_ptr_params:
                                if src_nm in self._cur_list_ptr_params:
                                    out.append(f"{indent}{dst_nm} = {src_nm}; {dst_nm}_len = {src_nm}_len; {dst_nm}_cap = {src_nm}_cap;")
                                else:
                                    if f"_loc_{dst_nm}" in self._cur_raii_set:
                                        out.append(self._emit_free_var(f"_loc_{dst_nm}", dt, indent))
                                    out.append(f"{indent}_loc_{dst_nm} = {src_nm}; _loc_{dst_nm}_len = {src_nm}_len; _loc_{dst_nm}_cap = {src_nm}_cap;")
                                    out.append(f"{indent}{dst_nm} = &_loc_{dst_nm}; {dst_nm}_len = &_loc_{dst_nm}_len; {dst_nm}_cap = &_loc_{dst_nm}_cap;")
                                    out.append(f"{indent}{src_nm} = NULL; {src_nm}_len = 0; {src_nm}_cap = 0;")
                            elif src_nm in self._cur_list_ptr_params:
                                if dst_nm in self._cur_raii_set:
                                    out.append(self._emit_free_var(dst_nm, dt, indent))
                                out.append(f"{indent}{dst_nm} = *{src_nm}; {dst_nm}_len = *{src_nm}_len; {dst_nm}_cap = *{src_nm}_cap;")
                            elif self.wasm and src_nm in self._cur_params:
                                if dst_nm in self._cur_raii_set:
                                    out.append(self._emit_free_var(dst_nm, dt, indent))
                                sl = f"{src_nm}_len" if self.safe else "0"
                                out.append(f"{indent}{dst_nm} = {src_nm}; {dst_nm}_len = {sl}; {dst_nm}_cap = 0;")
                            else:
                                if dst_nm in self._cur_raii_set:
                                    out.append(self._emit_free_var(dst_nm, dt, indent))
                                out.append(f"{indent}{dst_nm} = {src_nm}; {dst_nm}_len = {src_nm}_len; {dst_nm}_cap = {src_nm}_cap;")
                                out.append(f"{indent}{src_nm} = NULL; {src_nm}_len = 0; {src_nm}_cap = 0;")
                        elif dt == "dict":
                            if dst_nm in self._cur_dict_ptr_params:
                                if src_nm in self._cur_dict_ptr_params:
                                    out.append(f"{indent}{dst_nm} = {src_nm};")
                                else:
                                    if f"_loc_{dst_nm}" in self._cur_raii_set:
                                        out.append(self._emit_free_var(f"_loc_{dst_nm}", "dict", indent))
                                    out.append(f"{indent}_loc_{dst_nm} = {src_nm}; {dst_nm} = &_loc_{dst_nm};")
                                    out.append(f"{indent}{src_nm} = niat_dict_new();")
                            elif src_nm in self._cur_dict_ptr_params:
                                if dst_nm in self._cur_raii_set:
                                    out.append(self._emit_free_var(dst_nm, "dict", indent))
                                out.append(f"{indent}{dst_nm} = *{src_nm};")
                            else:
                                if dst_nm in self._cur_raii_set:
                                    out.append(self._emit_free_var(dst_nm, "dict", indent))
                                out.append(f"{indent}{dst_nm} = {src_nm};")
                                out.append(f"{indent}{src_nm} = niat_dict_new();")
                        elif dt == "str" and not self.wasm:
                            out.append(f"{indent}niat_str_set(&{dst_nm}, {src_nm});")
                        else:
                            out.append(f"{indent}{dst_nm} = {src_nm};")
                    continue
                name = self._aliases.get(node.name, node.name)
                lhs = rename.get(name, name)
                t = "long" if name in rename else scope.get(name, "long")
                if isinstance(node.value, A.ListLit) and node.op == "=":
                    if name in getattr(self, "_cur_static_lists", {}):
                        continue
                    elem_c = {"list_str": "char*", "list_long": "long"}.get(t, "double")
                    out.append(f"{indent}{{ {elem_c}* _nl = NULL; long _nl_len = 0; long _nl_cap = 0;")
                    for it in node.value.items:
                        if t == "list_str":
                            out.append(
                                f"{indent}    niat_str_list_push(&_nl, &_nl_len, &_nl_cap, {self._emit_to_str(it, scope, promoted, rename)});"
                            )
                        elif t == "list_long":
                            ve = self._emit_expr(it, scope, promoted, rename)
                            out.append(f"{indent}    niat_long_list_push(&_nl, &_nl_len, &_nl_cap, (long)({ve}));")
                        else:
                            ve = self._emit_expr(it, scope, promoted, rename)
                            if self._expr_type(it, scope, rename) == "str":
                                ve = f"niat_str_to_double({ve})"
                            out.append(f"{indent}    niat_list_push(&_nl, &_nl_len, &_nl_cap, (double)({ve}));")
                    if name in self._cur_list_ptr_params:
                        if f"_loc_{name}" in self._cur_raii_set:
                            out.append(self._emit_free_var(f"_loc_{name}", t, indent + "    "))
                        out.append(f"{indent}    _loc_{name} = _nl; _loc_{name}_len = _nl_len; _loc_{name}_cap = _nl_cap;")
                        out.append(f"{indent}    {name} = &_loc_{name}; {name}_len = &_loc_{name}_len; {name}_cap = &_loc_{name}_cap; }}")
                    elif self.wasm and name in getattr(self, "_cur_wasm_rebound_params", set()):
                        if f"_wloc_{name}" in self._cur_raii_set:
                            out.append(self._emit_free_var(f"_wloc_{name}", t, indent + "    "))
                        out.append(f"{indent}    _wloc_{name} = _nl; _wloc_{name}_len = _nl_len; _wloc_{name}_cap = _nl_cap;")
                        out.append(f"{indent}    {name} = _wloc_{name}; {name}_len = _wloc_{name}_len; {name}_cap = _wloc_{name}_cap; }}")
                    else:
                        if name in self._cur_raii_set and t in ("list_double", "list_long", "list_str"):
                            out.append(self._emit_free_var(name, t, indent + "    "))
                        out.append(f"{indent}    {self._list_data(name)} = _nl; {self._list_len(name)} = _nl_len; {self._list_cap(name)} = _nl_cap; }}")
                elif isinstance(node.value, A.Call) and node.value.name == "pisah" and node.op == "=":
                    s0 = self._emit_to_str(node.value.args[0], scope, promoted, rename)
                    s1 = self._emit_to_str(node.value.args[1], scope, promoted, rename)
                    if name in self._cur_list_ptr_params:
                        out.append(f"{indent}{{ long _npl = 0, _npc = 0; char** _npp = niat_pisah({s0}, {s1}, &_npl, &_npc);")
                        if f"_loc_{name}" in self._cur_raii_set:
                            out.append(self._emit_free_var(f"_loc_{name}", "list_str", indent + "    "))
                        out.append(f"{indent}    _loc_{name} = _npp; _loc_{name}_len = _npl; _loc_{name}_cap = _npc;")
                        out.append(f"{indent}    {name} = &_loc_{name}; {name}_len = &_loc_{name}_len; {name}_cap = &_loc_{name}_cap; }}")
                    elif name in self._cur_raii_set:
                        out.append(f"{indent}{{ long _npl = 0, _npc = 0; char** _npp = niat_pisah({s0}, {s1}, &_npl, &_npc);")
                        out.append(self._emit_free_var(name, "list_str", indent + "    "))
                        out.append(f"{indent}    {name} = _npp; {name}_len = _npl; {name}_cap = _npc; }}")
                    else:
                        out.append(f"{indent}{name} = niat_pisah({s0}, {s1}, &{name}_len, &{name}_cap);")
                elif isinstance(node.value, A.DictLit) and node.op == "=":
                    out.append(f"{indent}{{ NiatDict _nd_tmp = niat_dict_new();")
                    for k, v in node.value.pairs:
                        ke = self._emit_to_str(k, scope, promoted, rename)
                        vt = self._expr_type(v, scope, rename)
                        if vt == "str":
                            out.append(f"{indent}    niat_dict_set_str(&_nd_tmp, {ke}, {self._emit_expr(v, scope, promoted, rename)});")
                        else:
                            out.append(f"{indent}    niat_dict_set_num(&_nd_tmp, {ke}, (double)({self._emit_expr(v, scope, promoted, rename)}));")
                    if name in self._cur_dict_ptr_params:
                        if f"_loc_{name}" in self._cur_raii_set:
                            out.append(self._emit_free_var(f"_loc_{name}", "dict", indent + "    "))
                        out.append(f"{indent}    _loc_{name} = _nd_tmp; {name} = &_loc_{name}; }}")
                    else:
                        if name in self._cur_raii_set:
                            out.append(self._emit_free_var(name, "dict", indent + "    "))
                        out.append(f"{indent}    {name} = _nd_tmp; }}")
                elif node.op in ("=", "+=") and t == "str" and not self.wasm:
                    if self._expr_type(node.value, scope, rename) in ("long", "double"):
                        ve = self._emit_to_str(node.value, scope, promoted, rename)
                    else:
                        ve = self._emit_expr(node.value, scope, promoted, rename)
                    fn = "niat_str_set" if node.op == "=" else "niat_str_tambah"
                    out.append(f"{indent}{fn}(&{lhs}, {ve});")
                elif node.op == "+=" and t == "str":
                    out.append(f"{indent}{lhs} = niat_concat_ss({lhs}, {self._emit_to_str(node.value, scope, promoted, rename)});")
                elif node.op == "/=":
                    bagi = self._pembagi(node.value, f"(double)({self._emit_expr(node.value, scope, promoted, rename)})")
                    out.append(f"{indent}{lhs} = ((double)({lhs}) / {bagi});")
                elif node.op == "%=":
                    vt = self._expr_type(node.value, scope, rename)
                    ve = self._emit_expr(node.value, scope, promoted, rename)
                    if vt == "str":
                        ve = f"niat_str_to_double({ve})"
                    if t in ("double", "str") or vt in ("double", "str"):
                        out.append(f"{indent}{lhs} = niat_fmod((double)({lhs}), {self._pembagi(node.value, f'(double)({ve})')});")
                    else:
                        out.append(f"{indent}{lhs} = {self._emit_imod(A.Var(name=name, line=0, col=0), lhs, node.value, ve, scope)};")
                elif (
                    node.op == "="
                    and isinstance(node.value, A.Var)
                    and t in _RAII_HEAP_TYPES
                    and self._aliases.get(node.value.name, node.value.name) not in self._cur_no_copy
                ):
                    src_nm = self._aliases.get(node.value.name, node.value.name)
                    if name != src_nm:
                        if t in ("list_double", "list_long", "list_str"):
                            elem_c = {"list_str": "char*", "list_long": "long"}.get(t, "double")
                            sd, sl = self._list_data(src_nm), self._list_len(src_nm)
                            out.append(f"{indent}{{ {elem_c}* _nc = NULL; long _nc_len = 0; long _nc_cap = 0;")
                            if t == "list_str":
                                out.append(f"{indent}    for (long _nci = 0; _nci < {sl}; _nci++) niat_str_list_push(&_nc, &_nc_len, &_nc_cap, {sd}[_nci]);")
                            elif t == "list_long":
                                out.append(f"{indent}    for (long _nci = 0; _nci < {sl}; _nci++) niat_long_list_push(&_nc, &_nc_len, &_nc_cap, (long)({sd}[_nci]));")
                            else:
                                out.append(f"{indent}    for (long _nci = 0; _nci < {sl}; _nci++) niat_list_push(&_nc, &_nc_len, &_nc_cap, (double)({sd}[_nci]));")
                            if name in self._cur_list_ptr_params:
                                if f"_loc_{name}" in self._cur_raii_set:
                                    out.append(self._emit_free_var(f"_loc_{name}", t, indent + "    "))
                                out.append(f"{indent}    _loc_{name} = _nc; _loc_{name}_len = _nc_len; _loc_{name}_cap = _nc_cap;")
                                out.append(f"{indent}    {name} = &_loc_{name}; {name}_len = &_loc_{name}_len; {name}_cap = &_loc_{name}_cap; }}")
                            elif self.wasm and name in getattr(self, "_cur_wasm_rebound_params", set()):
                                if f"_wloc_{name}" in self._cur_raii_set:
                                    out.append(self._emit_free_var(f"_wloc_{name}", t, indent + "    "))
                                out.append(f"{indent}    _wloc_{name} = _nc; _wloc_{name}_len = _nc_len; _wloc_{name}_cap = _nc_cap;")
                                out.append(f"{indent}    {name} = _wloc_{name}; {name}_len = _wloc_{name}_len; {name}_cap = _wloc_{name}_cap; }}")
                            else:
                                if name in self._cur_raii_set:
                                    out.append(self._emit_free_var(name, t, indent + "    "))
                                out.append(f"{indent}    {self._list_data(name)} = _nc; {self._list_len(name)} = _nc_len; {self._list_cap(name)} = _nc_cap; }}")
                        elif t == "dict":
                            out.append(f"{indent}{{ NiatDict _nd_cp = niat_dict_clone({self._dict_ptr(src_nm)});")
                            if name in self._cur_dict_ptr_params:
                                if f"_loc_{name}" in self._cur_raii_set:
                                    out.append(self._emit_free_var(f"_loc_{name}", "dict", indent + "    "))
                                out.append(f"{indent}    _loc_{name} = _nd_cp; {name} = &_loc_{name}; }}")
                            else:
                                if name in self._cur_raii_set:
                                    out.append(self._emit_free_var(name, "dict", indent + "    "))
                                out.append(f"{indent}    {name} = _nd_cp; }}")
                else:
                    ve = self._emit_expr(node.value, scope, promoted, rename)
                    out.append(f"{indent}{lhs} {node.op} {ve};")

            elif isinstance(node, A.IndexAssign):
                tt = self._expr_type(node.target, scope, rename)
                te = self._emit_expr(node.target, scope, promoted, rename)
                ie = self._emit_expr(node.index, scope, promoted, rename)
                ve = self._emit_expr(node.value, scope, promoted, rename)
                if tt == "dict":
                    dp = self._dict_ptr(te)
                    it = self._expr_type(node.index, scope, rename)
                    vt = self._expr_type(node.value, scope, rename)
                    if vt != "str" and it not in ("str", "double"):
                        out.append(f"{indent}niat_dict_set_int_num({dp}, (long)({ie}), (double)({ve}));")
                    else:
                        ke = self._emit_to_str(node.index, scope, promoted, rename)
                        if vt == "str":
                            out.append(f"{indent}niat_dict_set_str({dp}, {ke}, {ve});")
                        else:
                            out.append(f"{indent}niat_dict_set_num({dp}, {ke}, (double)({ve}));")
                else:
                    if self.safe and tt in ("list_double", "list_long", "list_str") and isinstance(node.target, A.Var) and self._aliases.get(node.target.name, node.target.name) not in rename:
                        ln = getattr(node, "line", 0)
                        anm = self._aliases.get(node.target.name, node.target.name)
                        ikey = self._bc_index_key(node.index, rename)
                        use_bi = (
                            (node.op == "%=" and ikey is not None)
                            or (
                                node.op == "="
                                and tt in ("list_double", "list_long")
                                and ikey is not None
                                and self._expr_safe_for_bc_cache(node.value)
                                and self._expr_uses_bc_index(node.value, anm, ikey, rename)
                            )
                        )
                        if use_bi:
                            bi = self.next_id("bi")
                            slot = f"{te}[{bi}]"
                            if node.op == "=":
                                cache = getattr(self, "_bc_cache", None)
                                if cache is None:
                                    cache = {}
                                    self._bc_cache = cache
                                had = (anm, ikey) in cache
                                old_bi = cache.get((anm, ikey))
                                cache[(anm, ikey)] = bi
                                try:
                                    ve_cached = self._emit_expr(node.value, scope, promoted, rename)
                                finally:
                                    if had:
                                        cache[(anm, ikey)] = old_bi
                                    else:
                                        cache.pop((anm, ikey), None)
                                out.append(f"{indent}{{ long {bi} = niat_bounds_check((long)({ie}), {self._list_len(anm)}, {ln});")
                                out.append(f"{indent}    {slot} = {ve_cached}; }}")
                                continue
                            out.append(f"{indent}{{ long {bi} = niat_bounds_check((long)({ie}), {self._list_len(anm)}, {ln});")
                            vt = self._expr_type(node.value, scope, rename)
                            if tt == "list_double" or vt in ("double", "str"):
                                ve_n = f"niat_str_to_double({ve})" if vt == "str" else ve
                                out.append(f"{indent}    {slot} = niat_fmod((double)({slot}), (double)({ve_n})); }}")
                            else:
                                out.append(f"{indent}    {slot} = {self._emit_imod(None, slot, node.value, ve, scope)}; }}")
                            continue
                        slot = f"{te}[niat_bounds_check((long)({ie}), {self._list_len(anm)}, {ln})]"
                    else:
                        slot = f"{te}[(long)({ie})]"
                    if not self.wasm and tt == "list_str" and node.op in ("=", "+="):
                        fn = "niat_str_set" if node.op == "=" else "niat_str_tambah"
                        out.append(f"{indent}{fn}(&{slot}, {self._emit_to_str(node.value, scope, promoted, rename)});")
                    elif node.op == "%=":
                        vt = self._expr_type(node.value, scope, rename)
                        if tt == "list_double" or vt in ("double", "str"):
                            ve_n = f"niat_str_to_double({ve})" if vt == "str" else ve
                            out.append(f"{indent}{slot} = niat_fmod((double)({slot}), (double)({ve_n}));")
                        else:
                            out.append(f"{indent}{slot} = {self._emit_imod(None, slot, node.value, ve, scope)};")
                    else:
                        out.append(f"{indent}{slot} {node.op} {ve};")

            elif isinstance(node, A.Append):
                if isinstance(node.target, A.Var):
                    lname = self._aliases.get(node.target.name, node.target.name)
                    lt = scope.get(lname, "list_double")
                    ldp, llp, lcp = self._list_data_ptr(lname), self._list_len_ptr(lname), self._list_cap_ptr(lname)
                    if lt == "list_str":
                        ve = self._emit_to_str(node.value, scope, promoted, rename)
                        out.append(f"{indent}niat_str_list_push({ldp}, {llp}, {lcp}, {ve});")
                    elif lt == "list_long":
                        ve = self._emit_expr(node.value, scope, promoted, rename)
                        out.append(f"{indent}niat_long_list_push({ldp}, {llp}, {lcp}, (long)({ve}));")
                    else:
                        ve = self._emit_expr(node.value, scope, promoted, rename)
                        if self._expr_type(node.value, scope, rename) == "str":
                            ve = f"niat_str_to_double({ve})"
                        out.append(f"{indent}niat_list_push({ldp}, {llp}, {lcp}, (double)({ve}));")

            elif isinstance(node, A.Print):
                if not node.args:
                    out.append(f'{indent}puts("");')
                elif len(node.args) == 1 and isinstance(node.args[0], A.StringLit) and re.search(r"\{\w+\}", node.args[0].value):
                    fmt, args = self._fmt_to_printf(node.args[0].value, scope, promoted, rename, node.args[0])
                    if args:
                        out.append(f'{indent}printf("{fmt}\\n", {", ".join(args)});')
                    else:
                        out.append(f'{indent}printf("{fmt}\\n");')
                else:
                    fmts = []
                    args = []
                    for arg in node.args:
                        t = self._expr_type(arg, scope, rename)
                        self._tolak_wadah(t, arg)
                        ce = self._emit_expr(arg, scope, promoted, rename)
                        if isinstance(arg, A.UnaryOp) and arg.op == "-" and t == "str":
                            fmts.append("%s")
                            args.append(f"niat_str_auto((double)({ce}))")
                        elif t == "str":
                            fmts.append("%s")
                            args.append(ce)
                        elif t == "double":
                            if isinstance(arg, A.Var) and arg.name in promoted and arg.name not in rename:
                                fmts.append("%s")
                                args.append(f"niat_str_auto({ce})")
                            else:
                                fmts.append("%s")
                                args.append(f"niat_str_auto((double)({ce}))")
                        else:
                            fmts.append("%ld")
                            args.append(f"(long)({ce})")
                    out.append(f'{indent}printf("{" ".join(fmts)}\\n", {", ".join(args)});')

            elif isinstance(node, A.Save):
                pe = self._emit_to_str(node.path, scope, promoted, rename)
                if isinstance(node.value, A.StringLit) and re.search(r"\{\w+\}", node.value.value):
                    buf = self.next_id("sb")
                    fmt, args = self._fmt_to_printf(node.value.value, scope, promoted, rename, node.value)
                    out.append(f"{indent}{{")
                    out.append(f"{indent}    char {buf}[4096];")
                    out.append(f'{indent}    snprintf({buf}, sizeof({buf}), "{fmt}", {", ".join(args)});')
                    out.append(f"{indent}    niat_simpan({pe}, {buf});")
                    out.append(f"{indent}}}")
                else:
                    ve = self._emit_to_str(node.value, scope, promoted, rename)
                    out.append(f"{indent}niat_simpan({pe}, {ve});")

            elif isinstance(node, A.Exec):
                out.append(f"{indent}niat_exec_cmd({self._emit_to_str(node.cmd, scope, promoted, rename)});")

            elif isinstance(node, A.Return):
                if not self.wasm:
                    frees = self._emit_raii_frees(indent + "    ") + self._emit_str_frees(indent + "    ")
                    for _p, _s in reversed(self._cur_fe_scopes):
                        frees.append(f"{indent}    if ({_p}) _niat_scope_top = {_s}.prev;")
                    if self._cur_str_scope_active:
                        frees.append(f"{indent}    if (_niat_sc_pushed) _niat_scope_top = _niat_sc.prev;")
                    if self._cur_try_saves:
                        _pt, _ps, _pj = self._cur_try_saves[0]
                        frees.append(f"{indent}    _niat_in_try = {_pt}; _niat_try_sc_target = {_ps}; _niat_jmp_top = {_pj};")
                    if self._dalam_fungsi:
                        frees.append(f"{indent}    niat_tmp_lepas(_niat_fm);")
                    if node.value is None:
                        out.append(f"{indent}{{")
                        out.extend(frees)
                        out.append(f"{indent}    return; }}")
                    elif ret_type == "str":
                        rv = self._emit_to_str(node.value, scope, promoted, rename)
                        out.append(f"{indent}{{ char* _niat_ret = niat_salin({rv});")
                        out.extend(frees)
                        out.append(f"{indent}    return niat_tmp(_niat_ret); }}")
                    else:
                        ct = "double" if ret_type == "double" else "long"
                        rv = self._emit_expr(node.value, scope, promoted, rename)
                        out.append(f"{indent}{{ {ct} _niat_ret = ({ct})({rv});")
                        out.extend(frees)
                        out.append(f"{indent}    return _niat_ret; }}")
                elif not self._cur_raii_vars:
                    if node.value is None:
                        out.append(f"{indent}return;")
                    elif ret_type == "str":
                        rv = self._emit_to_str(node.value, scope, promoted, rename)
                        if not self.wasm and isinstance(node.value, A.Index):
                            rv = f"niat_salin({rv})"
                        out.append(f"{indent}return {rv};")
                    elif ret_type == "double":
                        out.append(f"{indent}return (double)({self._emit_expr(node.value, scope, promoted, rename)});")
                    else:
                        out.append(f"{indent}return (long)({self._emit_expr(node.value, scope, promoted, rename)});")
                else:
                    if node.value is None:
                        out.extend(self._emit_raii_frees(indent))
                        out.append(f"{indent}return;")
                    elif ret_type == "str":
                        rv = self._emit_to_str(node.value, scope, promoted, rename)
                        has_str_container = any(t in ("list_str", "dict") for _, t in self._cur_raii_vars)
                        out.append(f"{indent}{{ char* _niat_ret_raw = {rv};")
                        if has_str_container and not self.wasm:
                            out.append(f'{indent}    char* _niat_ret = (_niat_ret_raw && _niat_ret_raw[0]) ? strdup(_niat_ret_raw) : "";')
                        else:
                            out.append(f"{indent}    char* _niat_ret = _niat_ret_raw;")
                        out.extend(self._emit_raii_frees(indent + "    "))
                        out.append(f"{indent}    return _niat_ret; }}")
                    elif ret_type == "double":
                        rv = self._emit_expr(node.value, scope, promoted, rename)
                        out.append(f"{indent}{{ double _niat_ret = (double)({rv});")
                        out.extend(self._emit_raii_frees(indent + "    "))
                        out.append(f"{indent}    return _niat_ret; }}")
                    else:
                        rv = self._emit_expr(node.value, scope, promoted, rename)
                        out.append(f"{indent}{{ long _niat_ret = (long)({rv});")
                        out.extend(self._emit_raii_frees(indent + "    "))
                        out.append(f"{indent}    return _niat_ret; }}")

            elif isinstance(node, A.If):
                sw = self._extract_switch(node, scope, promoted, rename)
                if sw is not None:
                    var_c, cases, else_body = sw
                    out.append(f"{indent}switch ({var_c}) {{")
                    for cv, cbody in cases:
                        out.append(f"{indent}    case {cv}L: {{")
                        self._emit_block(cbody, out, scope, promoted, rename, indent + "        ", ret_type)
                        out.append(f"{indent}        break;")
                        out.append(f"{indent}    }}")
                    if else_body:
                        out.append(f"{indent}    default: {{")
                        self._emit_block(else_body, out, scope, promoted, rename, indent + "        ", ret_type)
                        out.append(f"{indent}        break;")
                        out.append(f"{indent}    }}")
                    out.append(f"{indent}}}")
                else:
                    out.append(f"{indent}if ({self._emit_expr(node.cond, scope, promoted, rename)}) {{")
                    self._emit_block(node.body, out, scope, promoted, rename, indent + "    ", ret_type)
                    for ec, eb in node.elifs:
                        out.append(f"{indent}}} else if ({self._emit_expr(ec, scope, promoted, rename)}) {{")
                        self._emit_block(eb, out, scope, promoted, rename, indent + "    ", ret_type)
                    if node.else_body:
                        out.append(f"{indent}}} else {{")
                        self._emit_block(node.else_body, out, scope, promoted, rename, indent + "    ", ret_type)
                    out.append(f"{indent}}}")

            elif isinstance(node, A.While):
                inv_vars, fast_accs = self._detect_fast_loop(node, scope, promoted, rename)
                cond_c = self._emit_expr(node.cond, scope, promoted, rename)
                if inv_vars:
                    all_chk = inv_vars + fast_accs
                    chk_expr = " && ".join(
                        f"({v} >= -9007199254740992.0 && {v} <= 9007199254740992.0 && {v} == (double)(long){v})"
                        for v in all_chk
                    )
                    out.append(f"{indent}if ({chk_expr}) {{")
                    fast_ren = dict(rename)
                    fast_scope = dict(scope)
                    for v in all_chk:
                        lv = f"_li_{v}"
                        out.append(f"{indent}    long {lv} = (long){v};")
                        fast_ren[v] = lv
                        fast_scope[v] = "long"
                    self._cur_loop_try_depth.append(len(self._cur_try_saves))
                    self._emit_loop(f"while ({cond_c})", node.body, out, fast_scope, promoted, fast_ren, indent + "    ", ret_type)
                    self._cur_loop_try_depth.pop()
                    for v in fast_accs:
                        out.append(f"{indent}    {v} = (double)_li_{v};")
                    out.append(f"{indent}}} else {{")
                    self._cur_loop_try_depth.append(len(self._cur_try_saves))
                    self._emit_loop(f"while ({cond_c})", node.body, out, scope, promoted, rename, indent + "    ", ret_type)
                    self._cur_loop_try_depth.pop()
                    out.append(f"{indent}}}")
                else:
                    wcse = self._extract_while_index_cse(node, scope, rename)
                    self._cur_loop_try_depth.append(len(self._cur_try_saves))
                    if wcse is not None:
                        anm, idx_node, other_side, side_is_left, cmp_op, dst, elem_c, rest_body = wcse
                        bi = self.next_id("bi")
                        el = self.next_id("el")
                        te = self._emit_expr(idx_node.target, scope, promoted, rename)
                        ie = self._emit_expr(idx_node.index, scope, promoted, rename)
                        oe = self._emit_expr(other_side, scope, promoted, rename)
                        ln = getattr(idx_node, "line", 0)
                        cmp_expr = f"(({el}) {cmp_op} ({oe}))" if side_is_left else f"(({oe}) {cmp_op} ({el}))"
                        awal_lines = [
                            f"{indent}    long {bi} = niat_bounds_check((long)({ie}), {self._list_len(anm)}, {ln});",
                            f"{indent}    {elem_c} {el} = {te}[{bi}];",
                            f"{indent}    if (!({cmp_expr})) break;",
                            f"{indent}    {dst} = {el};",
                        ]
                        self._emit_loop("for (;;)", rest_body, out, scope, promoted, rename, indent, ret_type,
                                        awal=awal_lines, awal_needs_tmp=False)
                    else:
                        self._emit_loop(f"while ({cond_c})", node.body, out, scope, promoted, rename, indent, ret_type)
                    self._cur_loop_try_depth.pop()

            elif isinstance(node, A.Repeat):
                ri = self.next_id("rp")
                ce = self._emit_expr(node.count, scope, promoted, rename)
                self._cur_loop_try_depth.append(len(self._cur_try_saves))
                self._emit_loop(f"for (long {ri} = 0; {ri} < (long)({ce}); {ri}++)", node.body, out, scope, promoted, rename, indent, ret_type)
                self._cur_loop_try_depth.pop()

            elif isinstance(node, A.ForEach):
                if isinstance(node.iterable, A.Var):
                    lname = self._aliases.get(node.iterable.name, node.iterable.name)
                    lt = scope.get(lname, "list_double")
                    fi = self.next_id("fi")
                    elem_t = "str" if lt == "list_str" else ("long" if lt == "list_long" else "double")
                    elem_c = "char*" if elem_t == "str" else ("long" if elem_t == "long" else "double")
                    mutasi_list = (
                        _menulis(node.body, lname, cek_call=True)
                        or (node.iterable.name != lname and _menulis(node.body, node.iterable.name, cek_call=True))
                    )
                    pakai_snap = mutasi_list and not (self.wasm and elem_t == "str")
                    snap = None
                    snap_sc = snap_pushed = None
                    if pakai_snap:
                        snap = self.next_id("sn")
                        sni = self.next_id("sni")
                        push_fn = (
                            "niat_str_list_push" if lt == "list_str"
                            else ("niat_long_list_push" if lt == "list_long" else "niat_list_push")
                        )
                        cast_e = "" if elem_t == "str" else f"({elem_c})"
                        out.append(f"{indent}{{ {elem_c}* {snap} = NULL; long {snap}_len = 0; long {snap}_cap = 0;")
                        out.append(
                            f"{indent}for (long {sni} = 0; {sni} < {self._list_len(lname)}; {sni}++) "
                            f"{push_fn}(&{snap}, &{snap}_len, &{snap}_cap, {cast_e}({self._list_data(lname)}[{sni}]));"
                        )
                        self._cur_raii_vars.append((snap, lt))
                        if not self.wasm:
                            snap_sc = self.next_id("sc")
                            snap_pushed = self.next_id("scp")
                            out.append(f"{indent}NiatRaiiSlot {snap_sc}_raii[] = {{ {self._emit_raii_slot(snap, lt)} }};")
                            out.append(f"{indent}NiatStrScope {snap_sc}; int {snap_pushed} = 0;")
                            out.append(
                                f"{indent}if (_niat_in_try) {{ {snap_sc}.slots = NULL; {snap_sc}.n = 0; "
                                f"{snap_sc}.raii = {snap_sc}_raii; {snap_sc}.raii_n = 1; "
                                f"{snap_sc}.prev = _niat_scope_top; _niat_scope_top = &{snap_sc}; {snap_pushed} = 1; }}"
                            )
                            self._cur_fe_scopes.append((snap_pushed, snap_sc))
                        src_len = f"{snap}_len"
                        src_data = snap
                    else:
                        src_len = self._list_len(lname)
                        src_data = self._list_data(lname)
                    header = f"for (long {fi} = 0; {fi} < {src_len}; {fi}++)"
                    elem = f"{src_data}[{fi}]"
                    loop_scope = dict(scope)
                    loop_scope[node.var] = elem_t
                    loop_ren = {k: v for k, v in rename.items() if k != node.var}
                    # Salinan milik sendiri jika elemen bisa dibebaskan di dalam loop,
                    # variabelnya diisi ulang, atau menutupi variabel milik di luar.
                    bayangan = node.var in self._str_milik
                    milik = not self.wasm and elem_t == "str" and (
                        bayangan
                        or _menulis(node.body, node.var)
                        or mutasi_list
                    )
                    if not milik:
                        self._cur_loop_try_depth.append(len(self._cur_try_saves))
                        self._emit_loop(header, node.body, out, loop_scope, promoted, loop_ren, indent, ret_type,
                                        awal=[f"{indent}    {elem_c} {node.var} = {elem};"])
                        self._cur_loop_try_depth.pop()
                    else:
                        simpan = list(self._str_milik)
                        out.append(f"{indent}{{")
                        if bayangan:
                            luar = self.next_id("luar")
                            out.append(f"{indent}char* {luar} = {node.var};")
                            self._str_milik.append(luar)
                        else:
                            self._str_milik.append(node.var)
                        out.append(f"{indent}{{ char* {node.var} = niat_kosong;")
                        fe_sc = fe_pushed = None
                        if not self.wasm:
                            fe_sc = self.next_id("sc")
                            fe_pushed = self.next_id("scp")
                            out.append(f"{indent}char** {fe_sc}_slots[] = {{ &{node.var} }};")
                            out.append(f"{indent}NiatStrScope {fe_sc}; int {fe_pushed} = 0;")
                            out.append(
                                f"{indent}if (_niat_in_try) {{ {fe_sc}.slots = {fe_sc}_slots; {fe_sc}.n = 1; "
                                f"{fe_sc}.raii = NULL; {fe_sc}.raii_n = 0; "
                                f"{fe_sc}.prev = _niat_scope_top; _niat_scope_top = &{fe_sc}; {fe_pushed} = 1; }}"
                            )
                            self._cur_fe_scopes.append((fe_pushed, fe_sc))
                        self._cur_loop_try_depth.append(len(self._cur_try_saves))
                        self._emit_loop(header, node.body, out, loop_scope, promoted, loop_ren, indent, ret_type,
                                        awal=[f"{indent}    niat_str_set(&{node.var}, {elem});"])
                        self._cur_loop_try_depth.pop()
                        if fe_pushed and fe_sc:
                            self._cur_fe_scopes.pop()
                            out.append(f"{indent}if ({fe_pushed}) _niat_scope_top = {fe_sc}.prev;")
                        out.append(f"{indent}niat_str_buang(&{node.var}); }} }}")
                        self._str_milik = simpan
                    if pakai_snap and snap:
                        if snap_pushed and snap_sc:
                            self._cur_fe_scopes.pop()
                            out.append(f"{indent}if ({snap_pushed}) _niat_scope_top = {snap_sc}.prev;")
                        self._cur_raii_vars.pop()
                        out.append(self._emit_free_var(snap, lt, indent))
                        out.append(f"{indent}}}")

            elif isinstance(node, A.TryCatch):
                if not self.wasm:
                    prev_try = self.next_id("ptry")
                    prev_sc = self.next_id("psc")
                    jb = self.next_id("jb")
                    prev_jb = self.next_id("pjb")
                    out.append(f"{indent}{{")
                    out.append(f"{indent}    size_t _niat_try_tm = niat_tmp_mark();")
                    out.append(f"{indent}    int {prev_try} = _niat_in_try;")
                    out.append(f"{indent}    NiatStrScope* {prev_sc} = _niat_try_sc_target;")
                    out.append(f"{indent}    jmp_buf {jb};")
                    out.append(f"{indent}    jmp_buf* {prev_jb} = _niat_jmp_top;")
                    out.append(f"{indent}    _niat_try_sc_target = _niat_scope_top;")
                    out.append(f"{indent}    _niat_jmp_top = &{jb};")
                    out.append(f"{indent}    _niat_in_try = 1;")
                    out.append(f"{indent}    if (setjmp({jb}) == 0) {{")
                    self._cur_try_saves.append((prev_try, prev_sc, prev_jb))
                    self._emit_block(node.try_body, out, scope, promoted, rename, indent + "        ", ret_type)
                    self._cur_try_saves.pop()
                    out.append(f"{indent}        _niat_in_try = {prev_try};")
                    out.append(f"{indent}        _niat_try_sc_target = {prev_sc};")
                    out.append(f"{indent}        _niat_jmp_top = {prev_jb};")
                    out.append(f"{indent}    }} else {{")
                    out.append(f"{indent}        _niat_in_try = {prev_try};")
                    out.append(f"{indent}        _niat_try_sc_target = {prev_sc};")
                    out.append(f"{indent}        _niat_jmp_top = {prev_jb};")
                    out.append(f"{indent}        niat_tmp_lepas(_niat_try_tm);")
                    self._emit_block(node.catch_body, out, scope, promoted, rename, indent + "        ", ret_type)
                    out.append(f"{indent}    }}")
                    out.append(f"{indent}}}")
                else:
                    out.append(f"{indent}_niat_in_try = 1;")
                    out.append(f"{indent}if (setjmp(_niat_jmp) == 0) {{")
                    self._emit_block(node.try_body, out, scope, promoted, rename, indent + "    ", ret_type)
                    out.append(f"{indent}    _niat_in_try = 0;")
                    out.append(f"{indent}}} else {{")
                    out.append(f"{indent}    _niat_in_try = 0;")
                    self._emit_block(node.catch_body, out, scope, promoted, rename, indent + "    ", ret_type)
                    out.append(f"{indent}}}")

            elif isinstance(node, A.Break):
                if not self.wasm and self._cur_loop_try_depth and len(self._cur_try_saves) > self._cur_loop_try_depth[-1]:
                    _pt, _ps, _pj = self._cur_try_saves[self._cur_loop_try_depth[-1]]
                    out.append(f"{indent}{{ _niat_in_try = {_pt}; _niat_try_sc_target = {_ps}; _niat_jmp_top = {_pj}; break; }}")
                else:
                    out.append(f"{indent}break;")
            elif isinstance(node, A.Continue):
                if not self.wasm and self._cur_loop_try_depth and len(self._cur_try_saves) > self._cur_loop_try_depth[-1]:
                    _pt, _ps, _pj = self._cur_try_saves[self._cur_loop_try_depth[-1]]
                    out.append(f"{indent}{{ _niat_in_try = {_pt}; _niat_try_sc_target = {_ps}; _niat_jmp_top = {_pj}; continue; }}")
                else:
                    out.append(f"{indent}continue;")
            elif isinstance(node, A.ExprStmt):
                out.append(f"{indent}{self._emit_expr(node.expr, scope, promoted, rename)};")


WASM_RUNTIME_C = '/* Niat freestanding WebAssembly runtime (no libc / no POSIX) */\n#ifndef NULL\n#define NULL ((void*)0)\n#endif\nextern unsigned char __heap_base;\n\ntypedef struct NiatBlock {\n    unsigned int size;\n    unsigned int used;\n    struct NiatBlock* next;\n    unsigned int _pad;\n} NiatBlock;\n\nstatic NiatBlock* _niat_heap_head = (NiatBlock*)0;\nstatic unsigned int _niat_heap_end = 0u;\n\nstatic void* niat_malloc(unsigned int bytes) {\n    if (bytes == 0u || bytes > 0xffff0000u) return (void*)0;\n    unsigned int aligned = (bytes + 7u) & ~7u;\n    if (_niat_heap_end == 0u) {\n        _niat_heap_end = ((unsigned int)(unsigned long)&__heap_base + 7u) & ~7u;\n    }\n    NiatBlock* cur = _niat_heap_head;\n    NiatBlock* prev = (NiatBlock*)0;\n    while (cur) {\n        if (!cur->used) {\n            /* Coalesce blok bebas bersebelahan */\n            while (cur->next && !cur->next->used &&\n                   ((unsigned int)(unsigned long)cur + sizeof(NiatBlock) + cur->size ==\n                    (unsigned int)(unsigned long)cur->next)) {\n                cur->size += sizeof(NiatBlock) + cur->next->size;\n                cur->next = cur->next->next;\n            }\n            if (cur->size >= aligned) {\n                if (cur->size >= aligned + sizeof(NiatBlock) + 16u) {\n                    NiatBlock* split = (NiatBlock*)((unsigned char*)(cur + 1) + aligned);\n                    split->size = cur->size - aligned - sizeof(NiatBlock);\n                    split->used = 0u;\n                    split->next = cur->next;\n                    split->_pad = 0u;\n                    cur->size = aligned;\n                    cur->next = split;\n                }\n                cur->used = 1u;\n                return (void*)(cur + 1);\n            }\n        }\n        prev = cur;\n        cur = cur->next;\n    }\n    unsigned int total = (unsigned int)sizeof(NiatBlock) + aligned;\n    if (total > 0xffffffffu - _niat_heap_end) return (void*)0;\n    unsigned int mem_bytes = (unsigned int)__builtin_wasm_memory_size(0) * 65536u;\n    if (_niat_heap_end + total > mem_bytes) {\n        unsigned int gap = _niat_heap_end + total - mem_bytes;\n        if (gap > 0xffff0000u) return (void*)0;\n        unsigned int need = (gap + 65535u) / 65536u;\n        if ((int)__builtin_wasm_memory_grow(0, need) < 0) return (void*)0;\n    }\n    NiatBlock* blk = (NiatBlock*)(unsigned long)_niat_heap_end;\n    _niat_heap_end += total;\n    blk->size = aligned;\n    blk->used = 1u;\n    blk->next = (NiatBlock*)0;\n    blk->_pad = 0u;\n    if (prev) prev->next = blk;\n    else _niat_heap_head = blk;\n    return (void*)(blk + 1);\n}\n\nstatic void niat_free(void* ptr) {\n    if (!ptr) return;\n    NiatBlock* blk = ((NiatBlock*)ptr) - 1;\n    blk->used = 0u;\n    if (blk->next && !blk->next->used &&\n        ((unsigned int)(unsigned long)blk + sizeof(NiatBlock) + blk->size ==\n         (unsigned int)(unsigned long)blk->next)) {\n        blk->size += sizeof(NiatBlock) + blk->next->size;\n        blk->next = blk->next->next;\n    }\n}\n\ndouble* alloc_f64(unsigned int len) {\n    if (len == 0u || len > (0xffff0000u / 8u)) return (double*)0;\n    double* p = (double*)niat_malloc(len * 8u);\n    if (p) {\n        for (unsigned int i = 0u; i < len; i++) p[i] = 0.0;\n    }\n    return p;\n}\n\nvoid free_f64(double* ptr, unsigned int len) {\n    if (!ptr || len == 0u) return;\n    niat_free((void*)ptr);\n}\n\nstatic long* alloc_long(unsigned int len) {\n    if (len == 0u || len > (0xffff0000u / (unsigned int)sizeof(long))) return (long*)0;\n    long* p = (long*)niat_malloc(len * (unsigned int)sizeof(long));\n    if (p) { for (unsigned int i = 0u; i < len; i++) p[i] = 0L; }\n    return p;\n}\nstatic long niat_free_f64_ret(double* ptr, unsigned int len) {\n    free_f64(ptr, len); return 0L;\n}\nstatic long niat_free_long_ret(long* ptr) {\n    if (ptr) niat_free((void*)ptr); return 0L;\n}\n\nunsigned int arena_mark(void) {\n    if (_niat_heap_end == 0u) {\n        _niat_heap_end = ((unsigned int)(unsigned long)&__heap_base + 7u) & ~7u;\n    }\n    return _niat_heap_end;\n}\nvoid arena_reset(unsigned int mark) {\n    unsigned int base = ((unsigned int)(unsigned long)&__heap_base + 7u) & ~7u;\n    if (mark < base) mark = base;\n    if (mark >= _niat_heap_end) return;\n    mark = (mark + 7u) & ~7u;\n    if (mark >= _niat_heap_end) return;\n    NiatBlock* cur = _niat_heap_head;\n    NiatBlock* prev = (NiatBlock*)0;\n    NiatBlock* prev_prev = (NiatBlock*)0;\n    while (cur && (unsigned int)(unsigned long)cur < mark) {\n        prev_prev = prev;\n        prev = cur;\n        cur = cur->next;\n    }\n    if (prev) {\n        prev->next = (NiatBlock*)0;\n        unsigned int prev_hdr_end = (unsigned int)(unsigned long)prev + (unsigned int)sizeof(NiatBlock);\n        unsigned int prev_end = prev_hdr_end + prev->size;\n        if (prev->used) {\n            if (prev_end > mark) mark = prev_end;\n        } else if (prev_end > mark) {\n            if (mark >= prev_hdr_end) {\n                prev->size = mark - prev_hdr_end;\n            } else {\n                if (prev_prev) prev_prev->next = (NiatBlock*)0;\n                else _niat_heap_head = (NiatBlock*)0;\n                mark = (unsigned int)(unsigned long)prev;\n            }\n        }\n    } else {\n        _niat_heap_head = (NiatBlock*)0;\n    }\n    _niat_heap_end = mark;\n}\nstatic long niat_arena_reset_ret(unsigned int mark) {\n    arena_reset(mark); return 0L;\n}\n\nstatic double fmin(double a, double b) { return a < b ? a : b; }\nstatic double fmax(double a, double b) { return a > b ? a : b; }\nstatic double fabs(double x) { return x < 0.0 ? -x : x; }\nstatic double sqrt(double x) { return __builtin_sqrt(x); }\nstatic double hypot(double x, double y) {\n    double ax = fabs(x), ay = fabs(y);\n    int inf_x = (ax == ax) && ((ax - ax) != 0.0);\n    int inf_y = (ay == ay) && ((ay - ay) != 0.0);\n    if (inf_x || inf_y) return inf_x ? ax : ay;\n    if (ax != ax || ay != ay) return ax + ay;\n    if (ax < ay) { double t = ax; ax = ay; ay = t; }\n    if (ax == 0.0) return 0.0;\n    double r = ay / ax;\n    return ax * sqrt(1.0 + r * r);\n}\nstatic double round(double x) {\n    return (x >= 0.0) ? __builtin_floor(x + 0.5) : __builtin_ceil(x - 0.5);\n}\nstatic double niat_sin_poly(double r) {\n    double r2 = r * r;\n    return r * (1.0 + r2 * (-1.0/6.0 + r2 * (1.0/120.0 + r2 * (-1.0/5040.0\n        + r2 * (1.0/362880.0 + r2 * (-1.0/39916800.0\n        + r2 * (1.0/6227020800.0 - r2 * (1.0/1307674368000.0))))))));\n}\nstatic double niat_cos_poly(double r) {\n    double r2 = r * r;\n    return 1.0 + r2 * (-0.5 + r2 * (1.0/24.0 + r2 * (-1.0/720.0\n        + r2 * (1.0/40320.0 + r2 * (-1.0/3628800.0 + r2 * (1.0/479001600.0\n        + r2 * (-1.0/87178291200.0 + r2 * (1.0/20922789888000.0))))))));\n}\nstatic double niat_trig_reduce(double x, int quad_offset) {\n    if (x - x != 0.0) return 0.0 / 0.0;\n    const double INV_PI_2 = 0.63661977236758134308;\n    const double PI_2_1   = 0x1.921e000000000p+0;\n    const double PI_2_2   = 0x1.b544000000000p-16;\n    const double PI_2_3   = 0x1.0b46000000000p-34;\n    const double PI_2_4   = 0x1.1a62633145c07p-54;\n    double kf = __builtin_rint(x * INV_PI_2);\n    double qf = kf - 4.0 * __builtin_floor(kf * 0.25);\n    double r = (((x - kf * PI_2_1) - kf * PI_2_2) - kf * PI_2_3) - kf * PI_2_4;\n    int q = ((int)qf + quad_offset) & 3;\n    if (q == 0) return niat_sin_poly(r);\n    if (q == 1) return niat_cos_poly(r);\n    if (q == 2) return -niat_sin_poly(r);\n    return -niat_cos_poly(r);\n}\nstatic double sin(double x) { return niat_trig_reduce(x, 0); }\nstatic double cos(double x) { return niat_trig_reduce(x, 1); }\nstatic double niat_atan_unit(double z) {\n    const double SQRT3 = 1.73205080756887729353;\n    const double TAN_PI_12 = 0.26794919243112270647;\n    const double PI_6 = 0.52359877559829887308;\n    int shifted = 0;\n    double t = z;\n    if (z > TAN_PI_12) {\n        t = (z * SQRT3 - 1.0) / (z + SQRT3);\n        shifted = 1;\n    }\n    double t2 = t * t;\n    double res = t * (1.0 + t2 * (-1.0/3.0 + t2 * (1.0/5.0 + t2 * (-1.0/7.0\n        + t2 * (1.0/9.0 + t2 * (-1.0/11.0 + t2 * (1.0/13.0 + t2 * (-1.0/15.0\n        + t2 * (1.0/17.0 + t2 * (-1.0/19.0 + t2 * (1.0/21.0 + t2 * (-1.0/23.0\n        + t2 * (1.0/25.0)))))))))))));\n    return shifted ? (PI_6 + res) : res;\n}\nstatic double atan2(double y, double x) {\n    const double PI = 3.14159265358979323846;\n    const double PI_2 = 1.57079632679489661923;\n    const double PI_4 = 0.78539816339744830962;\n    if (x != x || y != y) return x + y;\n    int inf_x = (x - x) != 0.0;\n    int inf_y = (y - y) != 0.0;\n    if (inf_x || inf_y) {\n        if (inf_x && inf_y) {\n            double a = (x < 0.0) ? (3.0 * PI_4) : PI_4;\n            return (y < 0.0) ? -a : a;\n        }\n        if (inf_y) return (y < 0.0) ? -PI_2 : PI_2;\n        return (x < 0.0) ? ((y < 0.0) ? -PI : PI) : 0.0;\n    }\n    if (x == 0.0) {\n        if (y > 0.0) return PI_2;\n        if (y < 0.0) return -PI_2;\n        return 0.0;\n    }\n    double ax = fabs(x), ay = fabs(y);\n    double a = (ay <= ax) ? niat_atan_unit(ay / ax) : (PI_2 - niat_atan_unit(ax / ay));\n    if (x < 0.0) a = PI - a;\n    return (y < 0.0) ? -a : a;\n}\nstatic double niat_ieee_fmod(double x, double y) {\n    union { double d; unsigned long long u; } ux = { x }, uy = { y };\n    int ex = (int)((ux.u >> 52) & 0x7ffULL);\n    int ey = (int)((uy.u >> 52) & 0x7ffULL);\n    unsigned long long sx = ux.u & (1ULL << 63);\n    unsigned long long my = uy.u & ((1ULL << 52) - 1ULL);\n    if ((uy.u << 1) == 0ULL || ex == 0x7ff || (ey == 0x7ff && my != 0ULL)) {\n        return 0.0 / 0.0;\n    }\n    if ((ux.u << 1) <= (uy.u << 1)) {\n        if ((ux.u << 1) == (uy.u << 1)) return sx ? -0.0 : 0.0;\n        return x;\n    }\n    unsigned long long uxi = ux.u & ((1ULL << 52) - 1ULL);\n    unsigned long long uyi = my;\n    if (ex == 0) {\n        ex = 1;\n        while ((uxi & (1ULL << 52)) == 0ULL) { uxi <<= 1; ex--; }\n    } else {\n        uxi |= (1ULL << 52);\n    }\n    if (ey == 0) {\n        ey = 1;\n        while ((uyi & (1ULL << 52)) == 0ULL) { uyi <<= 1; ey--; }\n    } else {\n        uyi |= (1ULL << 52);\n    }\n    for (; ex > ey; ex--) {\n        if (uxi >= uyi) {\n            uxi -= uyi;\n            if (uxi == 0ULL) return sx ? -0.0 : 0.0;\n        }\n        uxi <<= 1;\n    }\n    if (uxi >= uyi) {\n        uxi -= uyi;\n        if (uxi == 0ULL) return sx ? -0.0 : 0.0;\n    }\n    while ((uxi & (1ULL << 52)) == 0ULL) { uxi <<= 1; ey--; }\n    if (ey > 0) {\n        ux.u = sx | ((unsigned long long)ey << 52) | (uxi & ((1ULL << 52) - 1ULL));\n    } else {\n        int sh = 1 - ey;\n        ux.u = sx | ((sh < 64) ? (uxi >> sh) : 0ULL);\n    }\n    return ux.d;\n}\nstatic double niat_fmod(double a, double b) {\n    double r = niat_ieee_fmod(a, b);\n    if (r != 0.0 && ((r < 0.0) != (b < 0.0))) r += b;\n    return r;\n}\nstatic inline long niat_imod(long a, long b) {\n    if (b == 0L) return 0L;\n    long lmin = -(long)((~(unsigned long)0) >> 1) - 1L;\n    if (a == lmin && b == -1L) return 0L;\n    long r = a % b;\n    if (r != 0L && ((r < 0L) != (b < 0L))) r += b;\n    return r;\n}\nstatic void niat_list_push(double** arr, long* len, long* cap, double val) {\n    if (*len >= *cap) {\n        long ncap = (*cap == 0L) ? 8L : (*cap * 2L);\n        double* narr = (double*)niat_malloc((unsigned int)ncap * (unsigned int)sizeof(double));\n        if (!narr) __builtin_trap();\n        for (long i = 0L; i < *len; i++) narr[i] = (*arr)[i];\n        if (*arr) niat_free((void*)(*arr));\n        *arr = narr;\n        *cap = ncap;\n    }\n    (*arr)[(*len)++] = val;\n}\nstatic void niat_long_list_push(long** arr, long* len, long* cap, long val) {\n    if (*len >= *cap) {\n        long ncap = (*cap == 0L) ? 8L : (*cap * 2L);\n        long* narr = (long*)niat_malloc((unsigned int)ncap * (unsigned int)sizeof(long));\n        if (!narr) __builtin_trap();\n        for (long i = 0L; i < *len; i++) narr[i] = (*arr)[i];\n        if (*arr) niat_free((void*)(*arr));\n        *arr = narr;\n        *cap = ncap;\n    }\n    (*arr)[(*len)++] = val;\n}\nstatic double niat_waktu_ms(void) { return 0.0; }\nstatic unsigned long long _niat_rng_state = 88172645463325252ULL;\nstatic long niat_acak_seed(long s) {\n    unsigned long long v = (unsigned long long)s;\n    _niat_rng_state = (v == 0ULL) ? 88172645463325252ULL : v;\n    return 0L;\n}\nstatic double niat_acak(void) {\n    unsigned long long x = _niat_rng_state;\n    x ^= x << 13;\n    x ^= x >> 7;\n    x ^= x << 17;\n    _niat_rng_state = x;\n    return (double)(x >> 11) * (1.0 / 9007199254740992.0);\n}\nstatic double niat_clamp(double v, double lo, double hi) {\n    return v < lo ? lo : (v > hi ? hi : v);\n}\nstatic double niat_lerp(double a, double b, double t) {\n    return a + (b - a) * t;\n}\nstatic double niat_smoothstep(double e0, double e1, double x) {\n    if (e1 == e0) return x < e0 ? 0.0 : 1.0;\n    double t = niat_clamp((x - e0) / (e1 - e0), 0.0, 1.0);\n    return t * t * (3.0 - 2.0 * t);\n}\nstatic double niat_sign(double x) {\n    return x > 0.0 ? 1.0 : (x < 0.0 ? -1.0 : (x == 0.0 ? 0.0 : x));\n}\nstatic double niat_approach(double cur, double target, double step) {\n    double d = step < 0.0 ? -step : step;\n    if (cur < target) return (cur + d < target) ? (cur + d) : target;\n    if (cur > target) return (cur - d > target) ? (cur - d) : target;\n    return target;\n}\nstatic long niat_str_len(const char* s) {\n    if (!s) return 0L;\n    long n = 0L;\n    for (const unsigned char* p = (const unsigned char*)s; *p; p++)\n        if ((*p & 0xC0) != 0x80) n++;\n    return n;\n}\n'

def transpile_ast_to_c(source: str, wasm: bool = False, safe: bool = False) -> str:
    prog = parse(source)
    info = analyze(prog)
    if wasm:
        _tolak_di_wasm(prog)
    code = CCodeGen(prog, info, wasm=wasm, safe=safe).generate()
    if not wasm:
        tanda = "static char* niat_tanya("
        code = code.replace(tanda, _TEKS_C + _MILIK_STR_C + tanda, 1)
        tanda_scope = "static inline NiatDict niat_dict_clone(const NiatDict* src) {"
        assert tanda_scope in code, "Anchor niat_dict_clone tidak ditemukan di runtime C"
        code = code.replace(tanda_scope, _IMOD_C + _BITWISE_C + _TRY_SCOPE_C + _BAGI_NOL_C + (_BATAS_C if _PROTO_BATAS in code else '') + tanda_scope, 1)
        if "if (_niat_in_try) longjmp(_niat_jmp, 1);" in code:
            assert "#include <setjmp.h>" in code, "Header <setjmp.h> tidak ditemukan di runtime C"
            code = code.replace(
                "#include <setjmp.h>",
                "#include <setjmp.h>\n#if defined(__GNUC__) || defined(__clang__)\n__attribute__((cold, noinline, noreturn))\n#endif\nstatic void niat_throw(void);",
                1,
            )
            code = code.replace(
                "if (_niat_in_try) longjmp(_niat_jmp, 1);",
                "if (_niat_in_try) niat_throw();",
            )
        code = _pasang_pool(code)
    if wasm:
        code = _wasm_math_prelude(prog) + code
    return code


_PROTO_BATAS = (
    '#if defined(__GNUC__) || defined(__clang__)\n'
    '__attribute__((cold, noinline, noreturn))\n'
    '#endif\n'
    'static void niat_bounds_fail(long idx, long len, int line);\n'
    'static inline long niat_bounds_check(long idx, long len, int line);'
)

_BATAS_C = r'''#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline, noreturn))
#endif
static void niat_bounds_fail(long idx, long len, int line) {
    if (_niat_in_try) niat_throw();
    fprintf(stderr, "[NIAT Safe Mode] Index out of bounds (baris %d): index %ld di luar batas [0..%ld)\n", line, idx, len);
    exit(1);
}
static inline long niat_bounds_check(long idx, long len, int line) {
#if defined(__GNUC__) || defined(__clang__)
    if (__builtin_expect((unsigned long)idx >= (unsigned long)len, 0)) {
#else
    if (idx < 0 || idx >= len) {
#endif
        niat_bounds_fail(idx, len, line);
    }
    return idx;
}
'''

_BAGI_NOL_C = r'''static inline void niat_cek_nol(int nol) {
    if (!nol) return;
    if (_niat_in_try) niat_throw();
    fprintf(stderr, "[Niat Error] Tidak bisa membagi dengan nol.\n");
    exit(1);
}
static inline long niat_nz(long b) { niat_cek_nol(b == 0L); return b; }
static inline double niat_nzd(double b) { niat_cek_nol(b == 0.0); return b; }
'''

_POOL_C = r'''/* Temporary string: dicatat di sini, dibebaskan per putaran loop / akhir fungsi. */
static char niat_kosong[1];
static char** niat_tp = NULL;
static size_t niat_tn = 0, niat_tc = 0;

static inline char* niat_tmp(char* p) {
    if (niat_tn == niat_tc) {
        niat_tc = niat_tc ? niat_tc * 2 : 64;
        niat_tp = (char**)realloc(niat_tp, niat_tc * sizeof(char*));
        if (!niat_tp) exit(1);
    }
    return niat_tp[niat_tn++] = p;
}
static inline size_t niat_tmp_mark(void) { return niat_tn; }
static inline void niat_tmp_lepas(size_t m) { while (niat_tn > m) free(niat_tp[--niat_tn]); }

'''


def _pasang_pool(code: str) -> str:
    """Daftarkan setiap alokasi string sementara di runtime ke pool."""
    def ganti(lama: str, baru: str):
        nonlocal code
        if code.count(lama) != 1:
            raise RuntimeError(f"runtime C berubah, pola pool tidak cocok: {lama!r}")
        code = code.replace(lama, baru)

    ganti("static inline char* niat_str_alloc(size_t need) {", _POOL_C + "static inline char* niat_str_alloc(size_t need) {")
    ganti("return (char*)malloc(need);", "return niat_tmp((char*)malloc(need));")
    ganti("memcpy(res + la, b, lb + 1);\n    return res;", "memcpy(res + la, b, lb + 1);\n    return niat_tmp(res);")
    ganti("return _niat_fmt_long(buf, v, 0);", "return _niat_fmt_long(niat_tmp(buf), v, 0);")
    ganti("fclose(f);\n    return buf;", "fclose(f);\n    return niat_tmp(buf);")
    ganti("memcpy(res, tmp, len + 1);\n    return res;", "memcpy(res, tmp, len + 1);\n    return niat_tmp(res);")
    return code


_WASM_MATH = {
"floor": "static double floor(double x) { return __builtin_floor(x); }\n",
"ceil": "static double ceil(double x) { return __builtin_ceil(x); }\n",
"pow": r'''
static double niat_pw_log(double x) {
    union { double d; unsigned long long u; } v = { x };
    int e = 0;
    if (v.u < (1ULL << 52)) { v.d *= 0x1p54; e = -54; }
    e += (int)(v.u >> 52) - 1023;
    v.u = (v.u & ((1ULL << 52) - 1ULL)) | (1023ULL << 52);
    if (v.d > 1.41421356237309504880) { v.d *= 0.5; e++; }
    double s = (v.d - 1.0) / (v.d + 1.0), s2 = s * s, sum = 0.0;
    for (int k = 23; k >= 3; k -= 2) sum = (sum + 1.0 / k) * s2;
    return e * 6.93147180369123816490e-01
        + (2.0 * s + 2.0 * s * sum + e * 1.90821492927058770002e-10);
}
static double niat_pw_exp(double z) {
    if (z > 709.782712893384) return __builtin_inf();
    if (z < -745.2) return 0.0;
    double k = __builtin_rint(z * 1.44269504088896338700);
    double r = (z - k * 6.93147180369123816490e-01) - k * 1.90821492927058770002e-10;
    double p = 1.0;
    for (int i = 14; i >= 1; i--) p = 1.0 + p * r / i;
    int n = (int)k, h = n / 2;
    union { unsigned long long u; double d; } a, b;
    a.u = (unsigned long long)(1023 + h) << 52;
    b.u = (unsigned long long)(1023 + n - h) << 52;
    return p * a.d * b.d;
}
static double pow(double x, double y) {
    if (y == 0.0 || x == 1.0) return 1.0;
    if (x != x || y != y) return x + y;
    double ax = __builtin_fabs(x), ay = __builtin_fabs(y), inf = __builtin_inf();
    if (ay == inf) return ax == 1.0 ? 1.0 : (((ax > 1.0) == (y > 0.0)) ? inf : 0.0);
    int bulat = __builtin_floor(y) == y;
    int ganjil = bulat && __builtin_floor(y * 0.5) != y * 0.5;
    if (x == 0.0 || ax == inf) {
        double m = ((ax == inf) == (y > 0.0)) ? inf : 0.0;
        return ganjil ? __builtin_copysign(m, x) : m;
    }
    if (x < 0.0 && !bulat) return __builtin_nan("");
    if (bulat && ay <= 64.0) {
        double r = 1.0, b = x;
        for (int n = (int)ay; n; n >>= 1) { if (n & 1) r *= b; b *= b; }
        double ar = __builtin_fabs(r);
        if (ar > 1e-300 && ar < 1e300) return y < 0.0 ? 1.0 / r : r;
    }
    double r = niat_pw_exp(y * niat_pw_log(ax));
    return (x < 0.0 && ganjil) ? -r : r;
}
''',
}


def _wasm_math_prelude(prog):
    user, stack = set(), [prog]
    while stack:
        n = stack.pop()
        if isinstance(n, (list, tuple)):
            stack.extend(n)
        elif hasattr(n, "__dict__"):
            if isinstance(n, A.FuncDef):
                user.add(n.name)
            stack.extend(vars(n).values())
    return "".join(c for nama, c in _WASM_MATH.items() if nama not in user)


# Kepemilikan string: isi list_str/dict dimiliki wadahnya, jadi nilai yang keluar harus disalin.
_MILIK_STR_C = r'''static char* niat_salin(const char* s) {
    char* d = strdup(s ? s : "");
    if (!d) exit(1);
    return d;
}

static void niat_str_buang(char** slot) {
    if (*slot != niat_kosong) free(*slot);
    *slot = niat_kosong;
}

static void niat_str_set(char** slot, const char* v) {
    char* d = niat_salin(v);
    niat_str_buang(slot);
    *slot = d;
}

static void niat_str_tambah(char** slot, const char* v) {
    size_t la = strlen(*slot), lb = strlen(v);
    char* d = (char*)malloc(la + lb + 1);
    if (!d) exit(1);
    memcpy(d, *slot, la);
    memcpy(d + la, v, lb + 1);
    niat_str_buang(slot);
    *slot = d;
}

'''

_IMOD_C = r'''static inline long niat_imod(long a, long b) {
    if (b == 0L) return 0L;
    long lmin = -(long)((~(unsigned long)0) >> 1) - 1L;
    if (a == lmin && b == -1L) return 0L;
    long r = a % b;
    if (r != 0L && ((r < 0L) != (b < 0L))) r += b;
    return r;
}
'''

_BITWISE_C = r'''static inline long niat_bit_and(long a, long b) {
    return (long)((unsigned long)a & (unsigned long)b);
}
static inline long niat_bit_or(long a, long b) {
    return (long)((unsigned long)a | (unsigned long)b);
}
static inline long niat_bit_xor(long a, long b) {
    return (long)((unsigned long)a ^ (unsigned long)b);
}
static inline long niat_bit_shl(long a, long b) {
    long bits = (long)(sizeof(long) * 8u);
    if (b < 0L || b >= bits) return 0L;
    if (b == 0L) return a;
    return (long)((unsigned long)a << (unsigned long)b);
}
static inline long niat_bit_shr(long a, long b) {
    long bits = (long)(sizeof(long) * 8u);
    if (b < 0L) return 0L;
    if (b >= bits) return (a < 0L) ? -1L : 0L;
    if (b == 0L) return a;
    if (a < 0L) {
        unsigned long ua = (unsigned long)a;
        return -((long)((~ua) >> (unsigned long)b)) - 1L;
    }
    return (long)((unsigned long)a >> (unsigned long)b);
}
'''

_TRY_SCOPE_C = r'''enum {
    NIAT_RAII_DOUBLE_LIST = 0,
    NIAT_RAII_LONG_LIST = 1,
    NIAT_RAII_STR_LIST = 2,
    NIAT_RAII_DICT = 3
};

typedef struct NiatRaiiSlot {
    int kind;
    union {
        double** d;
        long** l;
        char*** s;
        NiatDict* dict;
    } u;
    long* len;
    long* cap;
} NiatRaiiSlot;

typedef struct NiatStrScope {
    char*** slots;
    size_t n;
    const NiatRaiiSlot* raii;
    size_t raii_n;
    struct NiatStrScope* prev;
} NiatStrScope;
static NiatStrScope* _niat_scope_top = NULL;

static NiatStrScope* _niat_try_sc_target = NULL;
static jmp_buf* _niat_jmp_top = NULL;

static inline void niat_scope_drain(NiatStrScope* target) {
    while (_niat_scope_top && _niat_scope_top != target) {
        NiatStrScope* sc = _niat_scope_top;
        _niat_scope_top = sc->prev;
        for (size_t i = 0; i < sc->n; i++) {
            niat_str_buang(sc->slots[i]);
        }
        for (size_t i = 0; i < sc->raii_n; i++) {
            const NiatRaiiSlot* r = &sc->raii[i];
            if (r->kind == NIAT_RAII_DOUBLE_LIST) {
                if (*r->u.d) { free(*r->u.d); *r->u.d = NULL; }
                *r->len = 0; *r->cap = 0;
            } else if (r->kind == NIAT_RAII_LONG_LIST) {
                if (*r->u.l) { free(*r->u.l); *r->u.l = NULL; }
                *r->len = 0; *r->cap = 0;
            } else if (r->kind == NIAT_RAII_STR_LIST) {
                if (*r->u.s) {
                    for (long _j = 0; _j < *r->len; _j++) free((*r->u.s)[_j]);
                    free(*r->u.s);
                    *r->u.s = NULL;
                }
                *r->len = 0; *r->cap = 0;
            } else if (r->kind == NIAT_RAII_DICT) {
                niat_dict_free(r->u.dict);
            }
        }
    }
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline, noreturn))
#endif
static void niat_throw(void) {
    niat_scope_drain(_niat_try_sc_target);
    _niat_try_sc_target = NULL;
    longjmp(_niat_jmp_top ? *_niat_jmp_top : _niat_jmp, 1);
}

'''

_TEKS_C = r'''static long niat_str_len(const char* s) {
    if (!s) return 0L;
    long n = 0;
    for (const unsigned char* p = (const unsigned char*)s; *p; p++)
        if ((*p & 0xC0) != 0x80) n++;
    return n;
}

static long niat_cari(const char* teks, const char* kata) {
    const char* p = strstr(teks, kata);
    if (!p) return -1L;
    long pos = 0;
    for (const char* q = teks; q < p; q++)
        if (((unsigned char)*q & 0xC0) != 0x80) pos++;
    return pos;
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((noinline))
#endif
static double niat_angka(const char* s) {
    const char* a = s;
    while (isspace((unsigned char)*a)) a++;
    size_t n = strspn(a, "0123456789+-.eE");
    char* akhir = (char*)a;
    double v = n ? strtod(a, &akhir) : 0.0;
    int sah = n && akhir == a + n;
    const char* sisa = a + n;
    while (isspace((unsigned char)*sisa)) sisa++;
    if (!sah || *sisa) {
        if (_niat_in_try) niat_throw();
        fprintf(stderr, "[Niat Error] '%s' bukan angka.\n", s);
        exit(1);
    }
    return v;
}

static void _niat_pisah_push(char*** arr, long* len, long* cap, const char* val) {
    if (*len >= *cap) {
        *cap = (*cap == 0) ? 8 : (*cap * 2);
        *arr = (char**)realloc(*arr, (size_t)(*cap) * sizeof(char*));
        if (!*arr) exit(1);
    }
    char* dup = strdup(val);
    if (!dup) exit(1);
    (*arr)[(*len)++] = dup;
}

static char** niat_pisah(const char* teks, const char* sep, long* out_len, long* out_cap) {
    char** arr = NULL;
    long len = 0, cap = 0;
    size_t slen = strlen(sep);
    if (slen == 0) {
        const char* p = teks;
        while (*p) {
            size_t clen = 1;
            while (p[clen] && ((unsigned char)p[clen] & 0xC0) == 0x80) clen++;
            char* part = (char*)malloc(clen + 1);
            if (!part) exit(1);
            memcpy(part, p, clen);
            part[clen] = '\0';
            _niat_pisah_push(&arr, &len, &cap, part);
            free(part);
            p += clen;
        }
    } else {
        const char* p = teks;
        const char* f;
        while ((f = strstr(p, sep)) != NULL) {
            size_t plen = (size_t)(f - p);
            char* part = (char*)malloc(plen + 1);
            if (!part) exit(1);
            memcpy(part, p, plen);
            part[plen] = '\0';
            _niat_pisah_push(&arr, &len, &cap, part);
            free(part);
            p = f + slen;
        }
        _niat_pisah_push(&arr, &len, &cap, p);
    }
    *out_len = len;
    *out_cap = cap;
    return arr;
}

static void _niat_buf_append(char** buf, size_t* len, size_t* cap, const char* s, size_t n) {
    if (*len + n + 1 > *cap) {
        size_t nc = (*cap == 0) ? 64 : *cap;
        while (nc < *len + n + 1) nc *= 2;
        *buf = (char*)realloc(*buf, nc);
        if (!*buf) exit(1);
        *cap = nc;
    }
    memcpy(*buf + *len, s, n);
    *len += n;
    (*buf)[*len] = '\0';
}

static char* niat_gabung_str(char** arr, long len, const char* sep) {
    char* out = (char*)malloc(1);
    if (!out) exit(1);
    out[0] = '\0';
    size_t olen = 0, ocap = 1, slen = strlen(sep);
    for (long i = 0; i < len; i++) {
        const char* s = arr[i] ? arr[i] : "";
        _niat_buf_append(&out, &olen, &ocap, s, strlen(s));
        if (i + 1 < len && slen > 0) _niat_buf_append(&out, &olen, &ocap, sep, slen);
    }
    return niat_tmp(out);
}

static char* niat_gabung_pisah(const char* teks, const char* psep, const char* gsep) {
    long len = 0, cap = 0;
    char** arr = niat_pisah(teks, psep, &len, &cap);
    char* res = niat_gabung_str(arr, len, gsep);
    for (long i = 0; i < len; i++) free(arr[i]);
    free(arr);
    return res;
}

static char* niat_gabung_long(long* arr, long len, const char* sep) {
    char* out = (char*)malloc(1);
    if (!out) exit(1);
    out[0] = '\0';
    size_t olen = 0, ocap = 1, slen = strlen(sep);
    char tmp[64];
    for (long i = 0; i < len; i++) {
        int n = snprintf(tmp, sizeof(tmp), "%ld", arr[i]);
        _niat_buf_append(&out, &olen, &ocap, tmp, (size_t)n);
        if (i + 1 < len && slen > 0) _niat_buf_append(&out, &olen, &ocap, sep, slen);
    }
    return niat_tmp(out);
}

static char* niat_gabung_double(double* arr, long len, const char* sep) {
    char* out = (char*)malloc(1);
    if (!out) exit(1);
    out[0] = '\0';
    size_t olen = 0, ocap = 1, slen = strlen(sep);
    char tmp[64];
    for (long i = 0; i < len; i++) {
        int n = snprintf(tmp, sizeof(tmp), "%.15g", arr[i]);
        if (isfinite(arr[i]) && !strchr(tmp, '.') && !strchr(tmp, 'e') && !strchr(tmp, 'E')) {
            tmp[n++] = '.';
            tmp[n++] = '0';
            tmp[n] = '\0';
        }
        _niat_buf_append(&out, &olen, &ocap, tmp, (size_t)n);
        if (i + 1 < len && slen > 0) _niat_buf_append(&out, &olen, &ocap, sep, slen);
    }
    return niat_tmp(out);
}

'''


def _tolak_di_wasm(prog):
    from .typecheck import SemanticError, _walk
    for n in _walk(prog):
        if isinstance(n, A.Call) and n.name in ("cari", "angka", "pisah", "gabung"):
            raise SemanticError(
                f"'{n.name}' belum didukung di target --wasm.",
                getattr(n, "line", 1), getattr(n, "col", 1), code="E0011",
            )
