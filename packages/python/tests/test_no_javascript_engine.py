# SPDX-License-Identifier: MIT OR Apache-2.0
"""Truss runs no JavaScript: no JavaScript engine in its dependency closure or its shipped code."""
import ast
from importlib.metadata import PackageNotFoundError, requires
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
})
FORBIDDEN_MODULES = frozenset({
    'py_mini_racer', 'quickjs', 'dukpy', 'js2py', 'pythonmonkey', 'PyV8', 'STPyV8', 'execjs',
    'javascript', 'pyduktape', 'pyduktape2', 'nodejs', 'nodejs_wheel',
})
JAVASCRIPT_EXECUTABLES = frozenset({'node', 'nodejs', 'npx', 'npm', 'pnpm', 'yarn', 'bun', 'bunx', 'deno'})
JAVASCRIPT_SUFFIXES = frozenset({'.js', '.mjs', '.cjs', '.jsx', '.ts', '.mts', '.cts', '.tsx'})
PROCESS_CALLS = frozenset({
    'subprocess.run', 'subprocess.Popen', 'subprocess.call', 'subprocess.check_call', 'subprocess.check_output',
    'asyncio.create_subprocess_exec', 'asyncio.create_subprocess_shell', 'os.system', 'os.popen',
    'os.execv', 'os.execve', 'os.execvp', 'os.execvpe', 'os.execl', 'os.execlp', 'os.execle', 'os.execlpe',
    'os.spawnv', 'os.spawnve', 'os.spawnvp', 'os.spawnvpe', 'os.spawnl', 'os.spawnlp', 'os.posix_spawn',
    'os.posix_spawnp', 'shutil.which', 'Popen', 'run', 'check_output', 'check_call',
})


def _name(requirement):
    match = re.match(r'\s*([A-Za-z0-9][A-Za-z0-9._-]*)', requirement)
    return re.sub(r'[-_.]+', '-', match.group(1)).lower()


def _dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else base + '.' + node.attr
    return None


def _program(argument):
    if isinstance(argument, (ast.List, ast.Tuple)) and argument.elts:
        argument = argument.elts[0]
    if isinstance(argument, ast.Constant) and isinstance(argument.value, str) and argument.value.strip():
        word = argument.value.split()[0]
        return word.replace('\\', '/').rsplit('/', 1)[-1].lower().removesuffix('.exe')
    return None


def javascript_findings(path, text):
    """Imports of JavaScript engines and processes that start a JavaScript runtime, as (path, line, reason)."""
    findings = []
    tree = ast.parse(text, filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split('.')[0] in FORBIDDEN_MODULES:
                    findings.append((path, node.lineno, 'imports ' + alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split('.')[0] in FORBIDDEN_MODULES:
                findings.append((path, node.lineno, 'imports ' + node.module))
        elif isinstance(node, ast.Call):
            callee = _dotted(node.func)
            if callee in ('importlib.import_module', '__import__') and node.args:
                target = node.args[0]
                if isinstance(target, ast.Constant) and str(target.value).split('.')[0] in FORBIDDEN_MODULES:
                    findings.append((path, node.lineno, 'imports ' + str(target.value)))
            if callee in PROCESS_CALLS or (callee or '').endswith(('.Popen', '.create_subprocess_exec')):
                candidates = node.args[:1] + [k.value for k in node.keywords if k.arg in ('args', 'cmd', 'executable')]
                for argument in candidates:
                    program = _program(argument)
                    if program in JAVASCRIPT_EXECUTABLES:
                        findings.append((path, node.lineno, f'{callee} starts {program}'))
    return findings


class NoJavaScriptEngineTests(unittest.TestCase):
    def test_declared_dependencies_name_no_javascript_engine(self):
        project = tomllib.loads((PACKAGE / 'pyproject.toml').read_text())['project']
        declared = list(project.get('dependencies', ()))
        for extra in project.get('optional-dependencies', {}).values():
            declared.extend(extra)
        self.assertEqual(sorted(_name(r) for r in declared if _name(r) in FORBIDDEN_DISTRIBUTIONS), [])

    def test_installed_dependency_closure_has_no_javascript_engine(self):
        seen, pending, offending = set(), ['umf-truss'], []
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            if name in FORBIDDEN_DISTRIBUTIONS:
                offending.append(name)
            try:
                needed = requires(name) or ()
            except PackageNotFoundError:
                continue
            pending.extend(_name(requirement) for requirement in needed
                           if name == 'umf-truss' or not re.search(r'\bextra\s*==', requirement))
        self.assertIn('umf-core', seen)
        self.assertEqual(offending, [])

    def test_shipped_package_contains_no_javascript(self):
        files = sorted(str(p.relative_to(SOURCE)) for p in SOURCE.rglob('*')
                       if p.is_file() and p.suffix.lower() in JAVASCRIPT_SUFFIXES)
        self.assertEqual(files, [])

    def test_shipped_code_neither_imports_an_engine_nor_starts_a_javascript_runtime(self):
        findings = []
        for path in sorted(SOURCE.rglob('*.py')):
            findings.extend(javascript_findings(path.relative_to(SOURCE), path.read_text()))
        self.assertEqual(findings, [])

    def test_guard_detects_each_forbidden_form(self):
        cases = {
            'import py_mini_racer': 'imports py_mini_racer',
            'from quickjs import Context': 'imports quickjs',
            'import importlib\nimportlib.import_module("dukpy")': 'imports dukpy',
            'import subprocess\nsubprocess.run(["node", "x.js"])': 'subprocess.run starts node',
            'import subprocess\nsubprocess.Popen(("/usr/local/bin/npx", "tsx"))': 'subprocess.Popen starts npx',
            'import subprocess\nsubprocess.check_output("bun run x.ts", shell=True)': 'subprocess.check_output starts bun',
            'import shutil\nshutil.which("deno")': 'shutil.which starts deno',
        }
        for source, reason in cases.items():
            with self.subTest(source=source):
                self.assertEqual([f[2] for f in javascript_findings(Path('case.py'), source)], [reason])
        self.assertEqual(javascript_findings(Path('case.py'), 'import subprocess\nsubprocess.run(["pg_ctl", "start"])'), [])


if __name__ == '__main__':
    unittest.main()
