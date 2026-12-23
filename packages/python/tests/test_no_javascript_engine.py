# SPDX-License-Identifier: MIT OR Apache-2.0
"""Truss runs no JavaScript: no JavaScript or Wasm engine in its dependency closure or its shipped code (ADR-003)."""
import ast
from importlib.metadata import PackageNotFoundError, files, requires
from pathlib import Path
import re
import tomllib
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
SOURCE = PACKAGE / 'src' / 'truss'

FORBIDDEN_DISTRIBUTIONS = frozenset({
    'mini-racer', 'py-mini-racer', 'quickjs', 'py-quickjs', 'dukpy', 'js2py', 'pythonmonkey',
    'pyv8', 'stpyv8', 'pyexecjs', 'execjs', 'javascript', 'pyduktape', 'pyduktape2',
    'nodejs-bin', 'nodejs-wheel', 'nodejs-wheel-binaries', 'node-bin', 'deno', 'bun',
    'wasmtime', 'wasmer', 'wasmer-compiler-cranelift', 'wasmer-compiler-llvm', 'wasmer-compiler-singlepass',
    'pywasm', 'pywasm3', 'wasm3', 'extism', 'wasmedge', 'wasmedge-sdk', 'pyodide', 'pyodide-py',
})
FORBIDDEN_MODULES = frozenset({
    'py_mini_racer', 'quickjs', 'dukpy', 'js2py', 'pythonmonkey', 'PyV8', 'STPyV8', 'execjs',
    'javascript', 'pyduktape', 'pyduktape2', 'nodejs', 'nodejs_wheel',
    'wasmtime', 'wasmer', 'wasmer_compiler_cranelift', 'wasmer_compiler_llvm', 'wasmer_compiler_singlepass',
    'pywasm', 'wasm3', 'extism', 'wasmedge', 'pyodide',
    'ctypes', '_ctypes', 'cffi', '_cffi_backend',
})
PROCESS_MODULES = frozenset({'subprocess', 'pty', '_posixsubprocess'})
JAVASCRIPT_EXECUTABLES = frozenset({'node', 'nodejs', 'npx', 'npm', 'pnpm', 'yarn', 'bun', 'bunx', 'deno'})
JAVASCRIPT_SUFFIXES = frozenset({'.js', '.mjs', '.cjs', '.jsx', '.ts', '.mts', '.cts', '.tsx', '.wasm'})
ENGINE_FILE = re.compile(r'(^|/)(lib|_)?(node|v8|quickjs|mini_racer|duktape|wasmtime|wasmer|wasm3)([._-][^/]*)?$'
                         r'|(^|/)(npx|deno|bun|bunx)(\.exe)?$|\.wasm$')
SPAWN_APIS = frozenset({
    'subprocess.run', 'subprocess.Popen', 'subprocess.call', 'subprocess.check_call', 'subprocess.check_output',
    'subprocess.getoutput', 'subprocess.getstatusoutput', 'pty.spawn', 'pty.fork', '_posixsubprocess.fork_exec',
    'asyncio.create_subprocess_exec', 'asyncio.create_subprocess_shell',
    'asyncio.subprocess.create_subprocess_exec', 'asyncio.subprocess.create_subprocess_shell',
    'os.system', 'os.popen', 'os.fork', 'os.forkpty', 'os.posix_spawn', 'os.posix_spawnp',
    'os.execv', 'os.execve', 'os.execvp', 'os.execvpe', 'os.execl', 'os.execle', 'os.execlp', 'os.execlpe',
    'os.spawnv', 'os.spawnve', 'os.spawnvp', 'os.spawnvpe', 'os.spawnl', 'os.spawnle', 'os.spawnlp', 'os.spawnlpe',
})
SPAWN_METHODS = frozenset({'subprocess_exec', 'subprocess_shell'})
DYNAMIC_ATTRIBUTE_MODULES = PROCESS_MODULES | {'os', 'asyncio', 'importlib', 'builtins'}
LOOKUP_CALLS = frozenset({'shutil.which'})
ALLOWED_SPAWNS = {
    ('local_runtime.py', 'LocalPostgres._run', 'subprocess.run'): 'pinned PostgreSQL binary directory',
    ('_bulk_load_process.py', 'run_loader_canary', 'subprocess.Popen'): 'resolved bulk loader binary',
    ('_bulk_load_process.py', 'LoaderRun.segments', 'subprocess.Popen'): 'resolved bulk loader binary',
    ('_preparation_compiler_replay.py', 'replay_preparation_program', 'subprocess.run'): 'sys.executable -I',
}
PROCESS_IMPORTERS = frozenset(path for path, _, _ in ALLOWED_SPAWNS)


def _name(requirement):
    match = re.match(r'\s*([A-Za-z0-9][A-Za-z0-9._-]*)', requirement)
    return re.sub(r'[-_.]+', '-', match.group(1)).lower()


def _program(argument):
    if isinstance(argument, (ast.List, ast.Tuple)) and argument.elts:
        argument = argument.elts[0]
    if isinstance(argument, ast.Constant) and isinstance(argument.value, str) and argument.value.strip():
        word = argument.value.split()[0]
        return word.replace('\\', '/').rsplit('/', 1)[-1].lower().removesuffix('.exe')
    return None


class _Scan(ast.NodeVisitor):
    def __init__(self, path):
        self.path, self.aliases, self.scope, self.findings, self.spawns = path, {}, [], [], []

    def add(self, node, reason):
        self.findings.append((self.path, node.lineno, reason))

    def resolve(self, node):
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            base = self.resolve(node.value)
            return None if base is None else base + '.' + node.attr
        return None

    def imported(self, node, module):
        root = module.split('.')[0]
        if root in FORBIDDEN_MODULES:
            self.add(node, 'imports ' + module)
        if root in PROCESS_MODULES and str(self.path) not in PROCESS_IMPORTERS:
            self.add(node, 'imports ' + module + ' outside an allowed spawn site')

    def visit_Import(self, node):
        for alias in node.names:
            self.imported(node, alias.name)
            self.aliases[alias.asname or alias.name.split('.')[0]] = alias.name if alias.asname else alias.name.split('.')[0]
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        if node.level == 0 and node.module:
            self.imported(node, node.module)
            for alias in node.names:
                if alias.name == '*':
                    if node.module.split('.')[0] in PROCESS_MODULES | {'os', 'asyncio'}:
                        self.add(node, 'star-imports ' + node.module)
                    continue
                self.imported(node, node.module + '.' + alias.name)
                self.aliases[alias.asname or alias.name] = node.module + '.' + alias.name
        self.generic_visit(node)

    def visit_scope(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = visit_scope

    def reference(self, node):
        target = self.resolve(node)
        if target in SPAWN_APIS:
            self.spawns.append((str(self.path), '.'.join(self.scope), target, node.lineno))
            return True
        return False

    def visit_Name(self, node):
        self.reference(node)

    def visit_Attribute(self, node):
        if self.reference(node):
            return
        if node.attr in SPAWN_METHODS:
            self.add(node, 'starts a process through ' + node.attr)
        self.generic_visit(node)

    def visit_Call(self, node):
        callee = self.resolve(node.func)
        if callee in ('importlib.import_module', '__import__', 'builtins.__import__') and node.args:
            target = node.args[0]
            if isinstance(target, ast.Constant) and isinstance(target.value, str):
                self.imported(node, target.value)
            else:
                self.add(node, 'imports a computed module name')
        if callee in ('getattr', 'builtins.getattr') and node.args:
            owner = self.resolve(node.args[0])
            if owner is not None and owner.split('.')[0] in DYNAMIC_ATTRIBUTE_MODULES:
                self.add(node, 'looks up an attribute of ' + owner + ' dynamically')
        if callee in SPAWN_APIS or callee in LOOKUP_CALLS or (isinstance(node.func, ast.Attribute)
                                                              and node.func.attr in SPAWN_METHODS):
            candidates = node.args[:2] + [k.value for k in node.keywords if k.arg in ('args', 'cmd', 'executable', 'file', 'path', 'argv')]
            for argument in candidates:
                program = _program(argument)
                if program in JAVASCRIPT_EXECUTABLES:
                    self.add(node, f'{callee or node.func.attr} starts {program}')
        if callee == 'ctypes.util.find_library' or (callee or '').startswith(('ctypes.', 'cffi.')):
            self.add(node, 'loads a native library through ' + callee)
        self.generic_visit(node)


def scan(path, text):
    """Findings as (path, line, reason) and process spawn sites as (path, scope, api, line)."""
    visitor = _Scan(path)
    visitor.visit(ast.parse(text, filename=str(path)))
    return visitor.findings, visitor.spawns


def javascript_findings(path, text):
    findings, spawns = scan(path, text)
    for file, scope, api, line in spawns:
        if (file, scope, api) not in ALLOWED_SPAWNS:
            findings.append((Path(file), line, f'{api} outside an allowed spawn site'))
    return findings


def _closure():
    seen, pending = set(), ['umf-truss']
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        try:
            needed = requires(name) or ()
        except PackageNotFoundError:
            continue
        pending.extend(_name(requirement) for requirement in needed
                       if name == 'umf-truss' or not re.search(r'\bextra\s*==', requirement))
    return seen


class NoJavaScriptEngineTests(unittest.TestCase):
    def test_declared_dependencies_name_no_javascript_engine(self):
        project = tomllib.loads((PACKAGE / 'pyproject.toml').read_text())['project']
        declared = list(project.get('dependencies', ()))
        for extra in project.get('optional-dependencies', {}).values():
            declared.extend(extra)
        self.assertEqual(sorted(_name(r) for r in declared if _name(r) in FORBIDDEN_DISTRIBUTIONS), [])

    def test_installed_dependency_closure_has_no_javascript_engine(self):
        closure = _closure()
        self.assertIn('umf-core', closure)
        self.assertEqual(sorted(closure & FORBIDDEN_DISTRIBUTIONS), [])

    def test_installed_closure_ships_no_engine_library_or_wasm_module(self):
        offending = []
        for name in sorted(_closure()):
            try:
                listed = files(name) or ()
            except PackageNotFoundError:
                continue
            offending.extend(f'{name}: {entry}' for entry in listed if ENGINE_FILE.search(str(entry).lower()))
        self.assertEqual(offending, [])

    def test_shipped_package_contains_no_javascript_or_wasm(self):
        found = sorted(str(p.relative_to(SOURCE)) for p in SOURCE.rglob('*')
                       if p.is_file() and p.suffix.lower() in JAVASCRIPT_SUFFIXES)
        self.assertEqual(found, [])

    def test_shipped_code_neither_imports_an_engine_nor_starts_an_unlisted_process(self):
        findings, sites = [], set()
        for path in sorted(SOURCE.rglob('*.py')):
            relative = path.relative_to(SOURCE)
            findings.extend(javascript_findings(relative, path.read_text()))
            sites.update((file, scope, api) for file, scope, api, _ in scan(relative, path.read_text())[1])
        self.assertEqual(findings, [])
        self.assertEqual(sites, set(ALLOWED_SPAWNS), 'every allowed spawn site must still exist')

    def test_guard_detects_each_forbidden_form(self):
        cases = {
            'import py_mini_racer': ['imports py_mini_racer'],
            'from quickjs import Context': ['imports quickjs', 'imports quickjs.Context'],
            'import importlib\nimportlib.import_module("dukpy")': ['imports dukpy'],
            'import importlib\nname = "dukpy"\nimportlib.import_module(name)': ['imports a computed module name'],
            '__import__("py_mini_racer")': ['imports py_mini_racer'],
            'import wasmtime': ['imports wasmtime'],
            'from wasmer import Store': ['imports wasmer', 'imports wasmer.Store'],
            'import ctypes': ['imports ctypes'],
            'import ctypes.util': ['imports ctypes.util'],
            'from ctypes import CDLL\nCDLL("libnode.so")': ['imports ctypes', 'imports ctypes.CDLL',
                                                         'loads a native library through ctypes.CDLL'],
            'import cffi': ['imports cffi'],
            'import subprocess\nsubprocess.run(["node", "x.js"])': [
                'imports subprocess outside an allowed spawn site', 'subprocess.run starts node',
                'subprocess.run outside an allowed spawn site'],
            'import subprocess as sp\nargv = ["node"]\nsp.run(argv)': [
                'imports subprocess outside an allowed spawn site', 'subprocess.run outside an allowed spawn site'],
            'from subprocess import Popen as P\nP(cmd)': [
                'imports subprocess outside an allowed spawn site', 'imports subprocess.Popen outside an allowed spawn site',
                'subprocess.Popen outside an allowed spawn site'],
            'from subprocess import *\nrun(argv)': [
                'imports subprocess outside an allowed spawn site', 'star-imports subprocess'],
            'import pty\npty.spawn(argv)': [
                'imports pty outside an allowed spawn site', 'pty.spawn outside an allowed spawn site'],
            'import os\nos.execvp(program, argv)': ['os.execvp outside an allowed spawn site'],
            'import os as o\nspawn = o.posix_spawn': ['os.posix_spawn outside an allowed spawn site'],
            'from os import system\nsystem(command)': ['os.system outside an allowed spawn site'],
            'import os\ngetattr(os, "sys" + "tem")(command)': ['looks up an attribute of os dynamically'],
            'import asyncio\nasyncio.create_subprocess_exec(*argv)': [
                'asyncio.create_subprocess_exec outside an allowed spawn site'],
            'loop.subprocess_exec(factory, *argv)': ['starts a process through subprocess_exec'],
            'import shutil\nshutil.which("deno")': ['shutil.which starts deno'],
        }
        for source, reasons in cases.items():
            with self.subTest(source=source):
                self.assertEqual(sorted(f[2] for f in javascript_findings(Path('case.py'), source)), sorted(reasons))

    def test_allowed_spawn_sites_are_exact(self):
        allowed = 'import subprocess\nclass LocalPostgres:\n    def _run(self, argv):\n        return subprocess.run(argv)\n'
        self.assertEqual(javascript_findings(Path('local_runtime.py'), allowed), [])
        moved = allowed.replace('def _run', 'def _start')
        self.assertEqual([f[2] for f in javascript_findings(Path('local_runtime.py'), moved)],
                         ['subprocess.run outside an allowed spawn site'])
        literal = allowed.replace('subprocess.run(argv)', 'subprocess.run(["npx", "tsx"])')
        self.assertEqual([f[2] for f in javascript_findings(Path('local_runtime.py'), literal)],
                         ['subprocess.run starts npx'])

    def test_engine_file_pattern(self):
        for entry in ('mini_racer/libmini_racer.dylib', 'nodejs_wheel/bin/node', 'pkg/libnode.so.115',
                      'x/module.wasm', 'deno/bin/deno.exe', 'lib/libv8.so', 'quickjs/_quickjs.so'):
            with self.subTest(entry=entry):
                self.assertIsNotNone(ENGINE_FILE.search(entry))
        for entry in ('umf/_rust_core.abi3.so', 'psycopg/pq.py', 'pgserver/pginstall/bin/postgres',
                      'pgserver/pginstall/share/timezone/America/Noronha', 'weft/__init__.py'):
            with self.subTest(entry=entry):
                self.assertIsNone(ENGINE_FILE.search(entry))


if __name__ == '__main__':
    unittest.main()
