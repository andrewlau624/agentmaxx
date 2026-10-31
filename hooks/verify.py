#!/usr/bin/env python3
"""Stop hook: before the agent declares done, run the project's tests.

Self-review without an external signal doesn't improve results (Huang et al.,
ICLR 2024); test feedback does (Reflexion). So this gate only fires when
the session edited files and a test command is known, and it blocks at most
once per stop: the second stop (stop_hook_active) always goes through, so
a pre-existing failure can't trap the agent in a loop.

Pre-existing failures don't count: at SessionStart a baseline run starts in
the background, and the gate blocks only on failures that baseline didn't
have. If the baseline isn't ready (or the runner's output can't be parsed
into test ids), any failure blocks, once.

Before the tests, a ratchet over the lines this session added: new skips
without a ticket, new lint/type suppressions, swallowed exceptions, vacuous
asserts, and deleted assertions in tests. Lines that already matched in the
uncommitted diff at SessionStart don't count, so legacy code never blocks.

A gate that couldn't run is not a pass: a timeout or a runner that was
already broken at SessionStart goes through, but says so to the user.

Test command, first match wins:
  1. $AGENTMAXX_VERIFY_CMD
  2. first line of .agentmaxx/verify in the repo
  3. autodetect: pytest / unittest / npm test / cargo test / go test
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
TIMEOUT = int(os.environ.get("AGENTMAXX_VERIFY_TIMEOUT", "120"))
TAIL_LINES = 40
STATE = os.path.join(os.environ.get("AGENTMAXX_HOME", os.path.expanduser("~/.local/share/agentmaxx")), "verify")
FAILED_ID = re.compile(
    r"^(?:FAIL|ERROR): (\S+ \(\S+\))"          # unittest
    r"|^(?:FAILED|ERROR) (\S+)"                   # pytest -q / -rf
    r"|^--- FAIL: (\S+)"                          # go test
    r"|^test (\S+) \.\.\. FAILED"                  # cargo test
    r"|^\s+[✕×] (.+?)(?: \(\d+ m?s\))?$",           # jest / vitest
    re.MULTILINE,
)

TICKET = re.compile(r"#\d+|\b[A-Z][A-Z0-9]+-\d+\b|https?://")
CHEATS = [
    ("skip without a ticket", re.compile(
        r"pytest\.mark\.(skip|xfail)|pytest\.(skip|xfail)\(|unittest\.skip|\.skipTest\(|@skip\b"
        r"|\b(it|test|describe)\.skip\(|\bx(it|describe|test)\(|\bt\.Skip(Now|f)?\(|#\[ignore\]"), True),
    # Blanket forms only: a suppression naming its rule (`noqa: E402`) is usually deliberate.
    ("blanket suppression", re.compile(
        r"#\s*noqa(?!:)|#\s*type:\s*ignore(?!\[)|eslint-disable(-next-line|-line)?\s*(\*/)?\s*$|@ts-(ignore|nocheck)"
        r"|nosemgrep\s*$|//\s*nolint\s*$|NOSONAR"), False),
    ("swallowed exception", re.compile(
        r"^\s*except\s*(\(?\s*(Base)?Exception\b[^:]*)?:\s*(pass|\.\.\.)\s*$|catch\s*(\(\w*\))?\s*\{\s*\}"), False),
    ("vacuous assert", re.compile(r"^\s*assert\s+True\b|self\.assertTrue\(True\)|expect\(true\)\.toBe\(true\)"), False),
]
ASSERTION = re.compile(r"^\s*(assert\b|self\.assert\w*\(|expect\(|t\.(Error|Fatal)|assert_eq!|assert!)")
# Patterns quoted in a string (fixtures, regexes, docs) aren't the real thing.
STRING_LITERAL = re.compile(r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)""")
CODE_FILE = re.compile(r"\.(py|pyi|js|jsx|ts|tsx|mjs|cjs|go|rs|java|kt|rb|php|cs|swift|c|cc|cpp|h|hpp)$")
TEST_FILE = re.compile(r"(^|/)(tests?/|test_[^/]*$|[^/]*_test\.\w+$|[^/]*\.(test|spec)\.\w+$)")

# Coverage note: a passing suite that never reaches the changed code is the usual shape of a
# false "done" (2 of 2 in the last 30 days), so after the gate we name changed symbols that have
# callers but no test file mentioning them. Cheap regexes, one git grep per symbol, time-boxed.
COVERAGE_BUDGET = float(os.environ.get("AGENTMAXX_VERIFY_COVERAGE_BUDGET", "3"))
COVERAGE_MAX_SYMBOLS, COVERAGE_MAX_HITS, COVERAGE_MAX_FILE_LINES = 15, 20, 400
COVERAGE_STOPWORDS = {
    "main", "test", "tests", "run", "get", "set", "init", "new", "self", "this", "setup", "teardown",
    "render", "handler", "handle", "update", "create", "delete", "index", "default", "constructor",
    "if", "for", "while", "switch", "catch", "return", "function", "else", "match", "loop",
}
SPEC_FILE = re.compile(r"(^|/)(__tests__|spec|__mocks__|fixtures?)/")
SYMBOL_DEF = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?"
    r"(?:(?:def|class|function\*?|fn|struct|enum|trait|interface|module)\s+(?:self\.)?([A-Za-z_]\w*)"      # py/js/ts/rs/rb
    r"|func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"                                                               # go
    r"|type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b"                                                       # go types
    r"|(?:const|let|var)\s+([A-Za-z_]\w*)\s*(?::[^=]*)?=\s*(?:async\s*)?(?:\([^)]*\)\s*(?::\s*[^=]+)?\s*=>|[A-Za-z_]\w*\s*=>|function\b)"  # arrows
    r"|(?:(?:public|private|protected|static|async|override|readonly)\s+)*([A-Za-z_]\w*)\s*\([^)]*\)\s*(?::\s*[^{=;]+)?\{\s*$)"  # ts/java methods
)


def diff_lines(cwd: str, paths: list[str] | None = None) -> tuple[list[tuple[str, int, str]], dict[str, int]] | None:
    """Added (file, line, text) in the uncommitted tree, untracked files included,
    plus the net count of assertion lines removed per test file. `paths` limits both
    to those files (session_paths()); None means the whole tree."""
    if paths is not None and not paths:
        return [], {}
    spec = ["--", *paths] if paths else []
    try:
        diff = subprocess.run(["git", "--literal-pathspecs", "diff", "HEAD", "-U0", "--no-color", "--no-ext-diff", *spec],
                              cwd=cwd, capture_output=True, text=True, errors="replace", timeout=10)
        untracked = subprocess.run(["git", "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", *spec],
                                   cwd=cwd, capture_output=True, text=True, errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if diff.returncode != 0:
        return None
    added: list[tuple[str, int, str]] = []
    removed_asserts: dict[str, int] = {}
    old_path, path, line_no = "", "", 0
    for line in diff.stdout.splitlines():
        if line.startswith("--- "):
            old_path = line[6:] if line.startswith("--- a/") else ""
        elif line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else ""
        elif line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            line_no = int(m.group(1)) if m else 0
        elif line.startswith("+") and path:
            added.append((path, line_no, line[1:]))
            if TEST_FILE.search(path) and CODE_FILE.search(path) and ASSERTION.search(line[1:]):
                removed_asserts[path] = removed_asserts.get(path, 0) - 1
            line_no += 1
        elif line.startswith("-") and TEST_FILE.search(path or old_path) and CODE_FILE.search(path or old_path) and ASSERTION.search(line[1:]):
            removed_asserts[path or old_path] = removed_asserts.get(path or old_path, 0) + 1
    for rel in filter(None, untracked.stdout.split("\0")):
        try:
            with open(os.path.join(cwd, rel), errors="replace") as fh:
                for i, text in enumerate(fh.read(200_000).splitlines(), 1):
                    added.append((rel, i, text))
        except (OSError, IsADirectoryError):
            continue
    return added, {k: v for k, v in removed_asserts.items() if v > 0}


def cheat_findings(cwd: str, baseline: set[str] | None = None, paths: list[str] | None = None) -> list[str] | None:
    """Ratchet findings on added lines, minus any that matched at SessionStart."""
    lines = diff_lines(cwd, paths)
    if lines is None:
        return None
    added, removed_asserts = lines
    found = []
    prev = ("", 0, "")
    for path, no, text in added:
        if not CODE_FILE.search(path):
            continue
        if prev[0] == path and prev[1] == no - 1 and re.match(r"\s*except\b[^:]*:\s*$", prev[2]) and re.fullmatch(r"\s*(pass|\.\.\.)\s*", text):
            text = f"{prev[2].strip()} {text.strip()}"  # two-line `except:` / `pass`
        prev = (path, no, text)
        code = STRING_LITERAL.sub('""', text)
        for label, pattern, ticket_ok in CHEATS:
            if pattern.search(code) and not (ticket_ok and TICKET.search(text)):
                key = f"{path}: {label}: {text.strip()[:120]}"  # cheat_keys() form
                if baseline is None or key not in baseline:
                    found.append(f"{path}:{no} {label}: {text.strip()[:120]}")
                break
    for path, n in removed_asserts.items():
        key = f"{path}: removed {n} assertion(s)"
        if baseline is None or key not in baseline:
            found.append(key)
    return found


def cheat_keys(findings: list[str]) -> list[str]:
    """Line-number-free keys, so a baseline still matches after lines shift."""
    return [re.sub(r"^([^:]+):\d+ ", r"\1: ", f) for f in findings]


def symbols_at(text: str, lines: set[int]) -> list[str]:
    """Names of the definitions (function, method, class) whose body contains any of `lines`,
    by indentation: a definition encloses what follows until a non-blank line at or left of it."""
    stack: list[tuple[int, str]] = []
    found: list[str] = []
    for no, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        while stack and stack[-1][0] >= indent:
            stack.pop()
        m = SYMBOL_DEF.match(line)
        if m:
            name = next(g for g in m.groups() if g).rstrip("?!")
            if len(name) >= 4 and name.lower() not in COVERAGE_STOPWORDS:
                stack.append((indent, name))
        if no in lines:
            for _, name in stack:
                if name not in found:
                    found.append(name)
    return found


def changed_symbols(cwd: str, added: list[tuple[str, int, str]]) -> dict[str, set[str]]:
    """symbol -> files defining it, for non-test code files with under COVERAGE_MAX_FILE_LINES changes."""
    by_file: dict[str, set[int]] = {}
    for path, no, _ in added:
        if CODE_FILE.search(path) and not TEST_FILE.search(path) and not SPEC_FILE.search(path):
            by_file.setdefault(path, set()).add(no)
    out: dict[str, set[str]] = {}
    for path, nos in by_file.items():
        if len(nos) >= COVERAGE_MAX_FILE_LINES:
            continue
        try:
            with open(os.path.join(cwd, path), errors="replace") as fh:
                text = fh.read(400_000)
        except OSError:
            continue
        for name in symbols_at(text, nos):
            out.setdefault(name, set()).add(path)
            if len(out) >= COVERAGE_MAX_SYMBOLS:
                return out
    return out


def caller_syntax(name: str) -> re.Pattern:
    """A use of `name` as code: a call (`name(`, `obj.name(`, `new Name(`) or an import
    (`import name`, `from m import a, name`, `import { name }`, `use a::name`). A bare word
    in prose or a docstring ("keyword matching") is neither."""
    n = re.escape(name)
    return re.compile(rf"\b{n}\s*\(|^\s*(?:from\s+\S+\s+)?import\b.*\b{n}\b|^\s*(?:pub\s+)?use\s+.*\b{n}\b"
                      rf"|\brequire\s*\(.*\b{n}\b|^\s*(?:const|let|var)\s*\{{[^}}]*\b{n}\b[^}}]*\}}\s*=")


def docstring_lines(cwd: str, path: str) -> set[int]:
    """1-based line numbers inside Python triple-quoted strings (docstrings), by a quote-state scan."""
    if not path.endswith((".py", ".pyi")):
        return set()
    try:
        with open(os.path.join(cwd, path), errors="replace") as fh:
            text = fh.read(400_000)
    except OSError:
        return set()
    inside: set[int] = set()
    quote = None
    for no, line in enumerate(text.splitlines(), 1):
        start_inside = quote is not None
        for m in re.finditer(r'"""|\'\'\'', line):
            if quote is None:
                quote = m.group()
            elif m.group() == quote:
                quote = None
        if start_inside or quote is not None:
            inside.add(no)
    return inside


def tested_modules(cwd: str) -> set[str] | None:
    """Module stems that have a test file of their own anywhere in the repo (test_x.py, x_test.go,
    x.test.ts, x.spec.js, tests/x.rs), tracked or untracked."""
    try:
        proc = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                              cwd=cwd, capture_output=True, text=True, errors="replace", timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    stems = set()
    for rel in filter(None, proc.stdout.split("\0")):
        if not CODE_FILE.search(rel) or not (TEST_FILE.search(rel) or SPEC_FILE.search(rel)):
            continue
        base = re.sub(r"\.[^.]*$", "", os.path.basename(rel))
        stems.add(re.sub(r"^test_|_test$|\.(test|spec)$|_spec$", "", base))
    return stems


def coverage_gaps(cwd: str, budget: float = COVERAGE_BUDGET, paths: list[str] | None = None) -> list[str]:
    """Changed symbols with callers outside the edited files and no test naming them (or no test
    file for their module), as "sym (called from a.py:12, b.py:40)". `paths` scopes the changes to
    this session's files (session_paths()); None means the whole tree. Each git grep gets what is
    left of `budget`."""
    lines = diff_lines(cwd, paths)
    if lines is None:
        return []
    added, _ = lines
    edited = {path for path, _, _ in added}
    deadline = time.monotonic() + budget
    symbols = changed_symbols(cwd, added)
    stems = tested_modules(cwd) if symbols else set()
    gaps = []
    docstrings: dict[str, set[int]] = {}
    for name, defs in symbols.items():
        if stems and any(re.sub(r"\.[^.]*$", "", os.path.basename(p)) in stems for p in defs):
            continue  # its module has a test file, which may exercise it without naming it
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            proc = subprocess.run(["git", "grep", "-n", "-w", "-I", "--untracked", "-e", name, "--", "."],
                                  cwd=cwd, capture_output=True, text=True, errors="replace", timeout=left)
        except (OSError, subprocess.TimeoutExpired):
            break
        callers, tested = [], False
        use = caller_syntax(name)
        for hit in proc.stdout.splitlines():
            path, _, rest = hit.partition(":")
            line_no, _, text = rest.partition(":")
            if not CODE_FILE.search(path):
                continue
            if TEST_FILE.search(path) or SPEC_FILE.search(path):
                tested = True
                break
            if path in edited or path in defs or SYMBOL_DEF.match(text):
                continue
            code = re.sub(r"\s(#|//).*$", "", STRING_LITERAL.sub('""', text))
            if re.match(r"\s*(#|//|/?\*)", text) or not use.search(code):
                continue  # named in a comment, a string or prose, not called or imported
            if path not in docstrings:
                docstrings[path] = docstring_lines(cwd, path)
            if line_no.isdigit() and int(line_no) in docstrings[path]:
                continue
            if len(callers) < COVERAGE_MAX_HITS:
                callers.append(f"{path}:{line_no}")
        if callers and not tested:
            shown = ", ".join(callers[:3]) + (f", +{len(callers) - 3} more" if len(callers) > 3 else "")
            gaps.append(f"{name} (called from {shown})")
    return gaps


def coverage_note(cwd: str, sid: str, paths: list[str] | None = None) -> str | None:
    """One note per session, or None. Disabled with AGENTMAXX_VERIFY_COVERAGE=0."""
    if os.environ.get("AGENTMAXX_VERIFY_COVERAGE") == "0":
        return None
    marker = baseline_path(sid) + ".coverage"
    if os.path.exists(marker):
        return None
    gaps = coverage_gaps(cwd, paths=paths)
    if not gaps:
        return None
    os.makedirs(STATE, exist_ok=True)
    open(marker, "w").close()
    return ("agentmaxx verify: changed symbols with callers but no test coverage: " + "; ".join(gaps)
            + ". Say explicitly which of these you exercised and which you did not.")


def tool_uses(transcript_path: str):
    """(entry, tool_use block) for every tool call in the transcript and its subagents'
    transcripts (<session>/subagents/*.jsonl): a subagent's edits are this session's work."""
    base = transcript_path[:-6] if transcript_path.endswith(".jsonl") else transcript_path
    subagents = sorted(glob.glob(os.path.join(glob.escape(base), "subagents", "*.jsonl"))) if transcript_path else []
    for transcript in [transcript_path, *subagents]:
        try:
            fh = open(transcript, errors="ignore")
        except OSError:
            continue
        with fh:
            for line in fh:
                if '"tool_use"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                content = (entry.get("message") or {}).get("content") or []
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        yield entry, block


def edited_this_session(transcript_path: str) -> bool:
    for _, block in tool_uses(transcript_path):
        command = (block.get("input") or {}).get("command", "")
        if block.get("name", "") in EDIT_TOOLS or (isinstance(command, str) and re.search(
                r"\bsed -i|\bpatch\b|>\s*\S+\.(py|ts|js|go|rs)\b", command)):
            return True
    return False


HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?")
QUOTED = re.compile(r"\"(?:\\.|[^\"\\])*\"|'[^']*'")
# Commands that write files whose names aren't in the command line: the scan can't scope them.
# (git checkout/stash/merge also write, but what they bring in isn't this session's own code.)
OPAQUE_WRITE = re.compile(r"^(?:\S+/)?patch\b|^git\s+(?:-\S+\s+)*(?:apply|am)\b")


def bash_targets(command: str, cwd: str) -> list[str] | None:
    """Files a Bash command writes by name: `> f`, `>> f`, `tee [-a] f`, `sed -i ... f`, with any
    `cd` before them applied. Heredoc bodies and quoted strings (code passed to python -c) are
    skipped. None when it runs a writer whose targets aren't named (patch, git apply/checkout)."""
    lines, kept, delim = command.splitlines(), [], None
    for line in lines:
        if delim is not None:
            if line.strip() == delim:
                delim = None
            continue
        m = HEREDOC.search(line)
        if m:
            delim = m.group(1)
        kept.append(line)
    text = "\n".join(kept)
    # Keep a quoted string right after > or tee (a quoted file name); blank out the rest.
    text = QUOTED.sub(lambda m: m.group() if re.search(r"(>|\btee(\s+-a)?)\s*$", text[:m.start()]) else '""', text)
    out, here = [], cwd
    for seg in re.split(r"&&|\|\||;|\n|\|", text):
        seg = seg.strip()
        if OPAQUE_WRITE.match(seg):
            return None
        m = re.match(r"cd\s+(\"[^\"]+\"|'[^']+'|\S+)\s*$", seg)
        if m:
            here = os.path.join(here, os.path.expanduser(m.group(1).strip("\"'")))
            continue
        found = re.findall(r"(?<![\d&>])>>?\s*(\"[^\"]+\"|'[^']+'|[^\s;&|<>()]+)", seg)
        found += re.findall(r"\btee\s+(?:-a\s+)?(\"[^\"]+\"|'[^']+'|[^\s;&|<>()-][^\s;&|<>()]*)", seg)
        m = re.match(r"(?:\S+/)?sed\s+(?:-\w*\s+)*-i\S*\s+.*\s(\S+)$", seg) or re.match(r"(?:\S+/)?sed\s+-i\S*\s+.*\s(\S+)$", seg)
        if m:
            found.append(m.group(1))
        for target in found:
            target = target.strip("\"'")
            if target and not target.startswith(("/dev/", "$", "&")) and not re.search(r"[*?$`]", target):
                out.append(os.path.join(here, os.path.expanduser(target)))
    return out


def session_paths(transcript_path: str, cwd: str) -> list[str] | None:
    """Paths under cwd (relative to it) that this session's Edit/Write/MultiEdit/NotebookEdit
    calls wrote, so the scans skip files the session never touched. Subagents' transcripts
    (<session>/subagents/*.jsonl) count: their edits are this session's work. None when the
    transcript can't be read or names no written file; callers then fall back to the whole tree.
    [] when every named file is outside cwd."""
    paths: set[str] = set()
    named = False  # wrote some file by name, maybe outside cwd
    try:
        open(transcript_path).close()
    except OSError:
        return None
    for entry, block in tool_uses(transcript_path):
        inp = block.get("input") or {}
        if block.get("name") in EDIT_TOOLS:
            targets = [inp.get("file_path") or inp.get("notebook_path")]
        elif block.get("name") == "Bash" and isinstance(inp.get("command"), str):
            targets = bash_targets(inp["command"], entry.get("cwd") or cwd)
            if targets is None:
                return None  # wrote files it doesn't name: scan the whole tree
        else:
            continue
        for target in targets:
            if isinstance(target, str) and target:
                named = True
                rel = os.path.relpath(os.path.realpath(os.path.join(cwd, target)), os.path.realpath(cwd))
                if not rel.startswith(".."):
                    paths.add(rel)
    # Named files, none here: this repo isn't what the session edited. Nothing named: it wrote
    # files some other way (a script, a generator), so scan the whole tree.
    return sorted(paths) if paths or named else None


def detect(cwd: str) -> str | None:
    if os.environ.get("AGENTMAXX_VERIFY_CMD"):
        return os.environ["AGENTMAXX_VERIFY_CMD"]
    pinned = os.path.join(cwd, ".agentmaxx", "verify")
    if os.path.isfile(pinned):
        first = open(pinned).readline().strip()
        return first or None
    has = lambda *p: os.path.exists(os.path.join(cwd, *p))
    if has("package.json"):
        try:
            scripts = json.load(open(os.path.join(cwd, "package.json"))).get("scripts", {})
        except (OSError, json.JSONDecodeError):
            scripts = {}
        test = scripts.get("test", "")
        if test and "no test specified" not in test:
            return "npm test --silent"
    if has("Cargo.toml") and shutil.which("cargo"):
        return "cargo test -q"
    if has("go.mod") and shutil.which("go"):
        return "go test ./..."
    if has("tests") or has("test"):
        start = "tests" if has("tests") else "test"
        configured = has("pytest.ini") or has("pyproject.toml") and "pytest" in open(os.path.join(cwd, "pyproject.toml")).read()
        if configured or has("conftest.py"):
            return "python3 -m pytest -q -x"
        if has(start, "conftest.py"):
            return f"python3 -m pytest -q -x {start}"  # no testpaths config: don't collect stray *_test.py elsewhere
        if any(f.startswith("test") and f.endswith(".py") for f in os.listdir(os.path.join(cwd, start))):
            # -t . needs the start dir to be a package; without __init__.py, discovery imports it as top level.
            top = " -t ." if has(start, "__init__.py") else ""
            return f"python3 -m unittest discover -s {start}{top} -q"
    return None


def failing_ids(output: str) -> set[str]:
    return {next(g for g in m.groups() if g) for m in FAILED_ID.finditer(output)}


def run_tests(command: str, cwd: str) -> tuple[int, str] | None:
    """(exit code, output), or None on timeout. The command gets its own process group so a
    timeout kills the whole tree, not just the shell (which would leak the test runner)."""
    proc = subprocess.Popen(command, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True)
    try:
        out, err = proc.communicate(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.communicate(timeout=5)  # reap; a grandchild that left the group could hold the pipes
        except subprocess.TimeoutExpired:
            pass
        return None
    return proc.returncode, out + err


def tree_fingerprint(cwd: str) -> str | None:
    """Hash of the working tree's changes, so an unchanged tree isn't re-tested every stop."""
    try:
        diff = subprocess.run("git diff HEAD; git ls-files --others --exclude-standard", shell=True, cwd=cwd,
                              capture_output=True, text=True, errors="replace", timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    # Test runs create caches; counting them would make every stop look changed.
    kept = [line for line in diff.splitlines() if not re.search(r"__pycache__|\.pyc$|\.pytest_cache|node_modules/|\.cache/", line)]
    return hashlib.sha1("\n".join(kept).encode()).hexdigest()


def baseline_path(session_id: str) -> str:
    return os.path.join(STATE, re.sub(r"[^\w-]", "", session_id or "none") + ".json")


def start_baseline(event: dict) -> int:
    """SessionStart: record which tests already fail, without blocking startup."""
    cwd = event.get("cwd") or os.getcwd()
    command = detect(cwd)
    if not command or os.environ.get("AGENTMAXX_VERIFY") == "0" or event.get("source") not in (None, "startup", "clear"):
        return 0
    os.makedirs(STATE, exist_ok=True)
    existing = cheat_findings(cwd)
    if existing is not None:
        with open(baseline_path(event.get("session_id", "")) + ".ratchet", "w") as fh:
            json.dump(cheat_keys(existing), fh)
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "baseline-worker", baseline_path(event.get("session_id", "")), cwd, command],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    return 0


def baseline_worker(path: str, cwd: str, command: str) -> int:
    result = run_tests(command, cwd)
    if result is not None:
        code, output = result
        with open(path, "w") as fh:
            json.dump({"code": code, "failing": sorted(failing_ids(output))}, fh)
    return 0


def main() -> int:
    if sys.argv[1:2] == ["baseline-worker"]:
        return baseline_worker(*sys.argv[2:5])
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if event.get("hook_event_name") == "SessionStart":
        return start_baseline(event)
    if event.get("stop_hook_active") or os.environ.get("AGENTMAXX_VERIFY") == "0":
        return 0
    cwd = event.get("cwd") or os.getcwd()
    if not edited_this_session(event.get("transcript_path", "")):
        return 0
    command = detect(cwd)
    sid = event.get("session_id", "")
    fingerprint = tree_fingerprint(cwd)
    seen_path = baseline_path(sid) + ".verified"
    try:
        if fingerprint and open(seen_path).read() == fingerprint:
            return 0  # nothing changed since the last stop we verified
    except OSError:
        pass
    try:
        with open(baseline_path(sid) + ".ratchet") as fh:
            ratchet_base: set[str] | None = set(json.load(fh))
    except (OSError, json.JSONDecodeError):
        ratchet_base = None
    paths = session_paths(event.get("transcript_path", ""), cwd)
    cheats = cheat_findings(cwd, ratchet_base, paths) or []
    result = run_tests(command, cwd) if command else None
    if fingerprint and (result is not None or not command):  # a timeout stays unverified next stop
        os.makedirs(STATE, exist_ok=True)
        with open(seen_path, "w") as fh:
            fh.write(fingerprint)
    problems, notices = [], []
    if cheats:
        problems.append(
            "agentmaxx verify: your edits add patterns that make checks pass without fixing anything:\n"
            + "\n".join(f"  - {c}" for c in cheats[:15])
            + "\nRemove them and fix the cause. If one is genuinely right (e.g. a test that was wrong), "
            "keep it and say why in your final answer."
        )
    if command and result is None:
        notices.append(f"agentmaxx verify: `{command}` timed out after {TIMEOUT}s; this stop is unverified.")
    elif result is not None and result[0] != 0:
        test_problem, notice = judge_failure(command, result, sid)
        if test_problem:
            problems.append(test_problem)
        if notice:
            notices.append(notice)
    note = coverage_note(cwd, sid, paths) if (not command or (result is not None and result[0] == 0)) else None
    out: dict = {}
    if problems:
        out = {"decision": "block", "reason": "\n\n".join(problems + ([note] if note else []))}
    elif note:
        out["hookSpecificOutput"] = {"hookEventName": "Stop", "additionalContext": note}
    if notices:
        out["systemMessage"] = " ".join(notices)
    if out:
        json.dump(out, sys.stdout)
    return 0


def judge_failure(command: str, result: tuple[int, str], sid: str) -> tuple[str | None, str | None]:
    """(block reason, user notice) for a failing test run, given the SessionStart baseline."""
    code, output = result
    now = failing_ids(output)
    try:
        with open(baseline_path(sid)) as fh:
            before = json.load(fh)
    except (OSError, json.JSONDecodeError):
        before = None
    if before is not None and now and before["failing"] and now <= set(before["failing"]):
        return None, None  # only failures that were already there before this session
    if before is not None and not now and not before["failing"] and before.get("code") == code:
        return None, f"agentmaxx verify: `{command}` was already failing to run before this session (exit {code}); this stop is unverified."
    new = sorted(now - set(before["failing"])) if before and now else []
    tail = "\n".join(output.strip().splitlines()[-TAIL_LINES:])
    return (
        f"agentmaxx verify: `{command}` fails after your edits (exit {code})"
        + (f"; newly failing: {', '.join(new[:10])}" if new else "")
        + ". Fix it if your change caused it; if it's unrelated and pre-existing, say so in your final answer."
        + f"\n\n{tail}"
    ), None


if __name__ == "__main__":
    sys.exit(main())
