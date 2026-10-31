#!/usr/bin/env python3
"""PreToolUse hook: deny destructive or exfiltrating actions with a reason.

Permission deny rules match command prefixes, so `/bin/rm -rf ~`, `sh -c
'rm -rf ~'` and `git -C . push --force` slip through them. This hook
tokenizes each shell segment and checks what it does. It is a guardrail, not
a sandbox: pair it with Claude Code's sandbox for a real boundary.

A deny returns permissionDecision "deny" plus a reason, so the model can
pick a safer route instead of failing blind.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys

SECRET_FILE = re.compile(
    r"(^|/)(\.env(\.[\w.-]+)?|id_(rsa|ed25519|ecdsa)|[^/]*\.pem|[^/]*\.p12|\.netrc|\.npmrc|\.git-credentials|\.pypirc|credentials(\.json)?)$"
)
# ~/.ssh is covered by the id_* key names above; its config and known_hosts aren't secrets.
SECRET_DIR = re.compile(r"(^|/)(\.aws|\.gnupg|\.config/gcloud|\.kube)(/|$)")
# Templates: .env.example, .env.local.example, credentials.json.sample, ...
SAFE_SECRET = re.compile(r"\.(example|sample|template|dist)$")
SECRET_VALUE = re.compile(
    r"(AKIA[0-9A-Z]{16}|sk-ant-[\w-]{20,}|sk-[A-Za-z0-9]{32,}|ghp_[A-Za-z0-9]{36}|github_pat_\w{40,}|"
    r"xox[baprs]-[\w-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
PROTECTED_BRANCH = {"main", "master", "production", "prod", "release"}
# Solo repos push to main all day; blocking that is a tax, not safety. Opt in per team.
PROTECT_MAIN = os.environ.get("AGENTMAXX_GUARD_PROTECT_MAIN") == "1"
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n(.*?)(?:^|\n)\s*\2\s*(?:\n|$)", re.DOTALL)
SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\n")
WRAPPERS = {"sudo", "env", "nohup", "time", "command", "exec", "xargs", "nice", "do", "then", "else"}
# Commands that can take a secrets path without printing its contents.
NON_PRINTING = {
    "ls", "stat", "test", "[", "touch", "chmod", "chown", "rm", "mv", "cp", "ln", "rsync", "wc", "file",
    "source", ".", "realpath", "dirname", "basename", "echo", "printf", "mkdir",
    "md5", "md5sum", "shasum", "sha1sum", "sha256sum", "cksum",
}
ONE_LINER = re.compile(r"""\b(?:python[\d.]*|node|ruby|perl|php|deno|bun)\s+(?:-\w+\s+)*(?:-c|-e|-r|-E|--eval)\s+(['"])(.*?)\1""", re.S)
PRINTED_READ = re.compile(r"\b(print|console\.log|puts|p|sys\.stdout\.write|process\.stdout\.write)\s*\(?\s*[^;\n]{0,60}"
                          r"\b(open|readFileSync|read_text|read_bytes|File\.read|readFile)\s*\(")
QUOTED = re.compile(r"""['"]([^'"\n]{1,200})['"]""")
ENV_DUMP = re.compile(r"\b(print|pprint|json\.dumps|console\.log|JSON\.stringify|p|puts)\s*\(?\s*(dict\()?(os\.environ|process\.env|ENV)\s*\)?\s*\)?\s*(;|$|\n)")
GIT_HOOKS = re.compile(r"(^|/)\.git/hooks/|\.husky/")
# git subcommands that print file contents; the rest (commit -m "...env...", add, rm) don't.
GIT_PRINTS = {"show", "diff", "log", "cat-file", "blame", "grep"}
# git global options that take a value before the subcommand: git -c k=v push, git -C dir reset
GIT_VALUE_OPTS = {"-c", "-C", "--git-dir", "--work-tree", "--namespace"}
SHELL = r"(?<![\w.-])(?:\S*/)?(?:ba|z|da|k)?sh\b"
# curl | sh, curl | tee f | sh, curl | sudo -E bash, curl | /bin/sh, curl | env bash
PIPE_TO_SHELL = re.compile(r"\b(?:curl|wget)\b[^;&\n]*\|\s*(?:(?:sudo|env|nohup|command|exec|-\S+|\w+=\S*)\s+)*" + SHELL)
# bash <(curl x), sh -c "$(curl x)", eval "$(wget -qO- x)", source <(curl x)
SUBST_TO_SHELL = re.compile(r"(?:" + SHELL + r"|\b(?:eval|source)\b)[^|;&\n]*(?:<\(|\$\()\s*(?:curl|wget)\b")
# a mention inside single quotes (printf '{"cmd":"curl x | sh"}') isn't run unless something shell-like is present
SINGLE_QUOTED = re.compile(r"'[^']*'")
RUNS_TEXT = re.compile(SHELL + r"|\b(?:eval|source|exec|xargs|ssh)\b|<<<")
WRITE_REDIRECT = re.compile(r"^(?:\d|&)?>>?\|?$")
SSH_VALUE_OPTS = set("BbcDEeFIiJLlmOoPpQRSWw")
# readers whose output lines are whole file lines, so a later s/=.*// stage really drops every value
LINE_READERS = {"cat", "grep", "egrep", "rg", "head", "tail", "sort", "uniq", "tac"}


def _is_secret_path(path: str) -> bool:
    # .env* and .env.* glob to .env and .env.local; judge the stem
    path = os.path.expanduser(path.strip("'\"")).rstrip("*?").rstrip(".")
    return bool(SECRET_FILE.search(path) or SECRET_DIR.search(path)) and not SAFE_SECRET.search(path)


def _argv(segment: str) -> list[str]:
    try:
        argv = shlex.split(segment, posix=True)
    except ValueError:  # unclosed quote, usually from ; or | inside ssh '...' or python -c "..."
        argv = [t.strip("'\"") for t in segment.split()]
    while argv and (argv[0] in WRAPPERS or re.match(r"^\w+=", argv[0]) or argv[0][:1] in "({"):
        if argv[0][:1] in "({":  # (rm -rf ~) and { rm -rf ~; } are subshells/groups, not commands
            argv[0] = argv[0][1:]
            if argv[-1].endswith(")"):
                argv[-1] = argv[-1][:-1]
            argv = [a for a in argv if a]
            continue
        argv = argv[1:]
    # > file and >> file write; they don't print the target (< .env still reads)
    out, skip = [], False
    for a in argv:
        if skip:
            skip = False
        elif WRITE_REDIRECT.match(a):
            skip = True
        elif not re.match(r"^(?:\d|&)?>>?\|?\S", a):
            out.append(a)
    argv = out
    if argv:
        argv[0] = os.path.basename(argv[0])
    return argv


def _pipe_split(segment: str) -> list[str]:
    """Split on | outside quotes, so grep "A\\|B" .env stays one command; an unclosed quote runs to the end."""
    out, start, quote, i = [], 0, "", 0
    while i < len(segment):
        ch = segment[i]
        if ch == "\\" and quote != "'":
            i += 1
        elif ch in "'\"" and quote in ("", ch):
            quote = "" if quote else ch
        elif ch == "|" and not quote:
            out.append(segment[start:i])
            start = i + 1
        i += 1
    return out + [segment[start:]]


def _segments(command: str) -> list[str]:
    """Split on && || ; and newlines outside quotes, so python -c / sed / echo text isn't read as commands.

    $( ) inside double quotes is a command again. An unclosed quote falls back to splitting everywhere.
    """
    out, start, stack, i = [], 0, [""], 0
    while i < len(command):
        ch, top = command[i], stack[-1]
        if top == "'":
            if ch == "'":
                stack.pop()
        elif ch == "\\":
            i += 1
        elif top == '"' and ch == '"':
            stack.pop()
        elif command.startswith("$(", i):
            stack.append("$(")
            i += 1
        elif top == '"':
            pass
        elif ch in "'\"":
            stack.append(ch)
        elif ch == "(" and top:
            stack.append("(")
        elif ch == ")" and top in ("$(", "("):
            stack.pop()
        elif ch in ";\n" or command.startswith(("&&", "||"), i):
            out.append(command[start:i])
            i += 1 if ch in ";\n" else 2
            start = i
            continue
        i += 1
    if any(c in ("'", '"') for c in stack):
        return SEGMENT_SPLIT.split(command)
    return out + [command[start:]]


def _remote_command(argv: list[str]) -> str | None:
    """ssh h 'cmd' / bash -c 'cmd' / docker exec c sh -lc 'cmd': the text another shell will run."""
    for k, a in enumerate(argv):
        name = os.path.basename(a)
        if name == "ssh":  # also timeout 30 ssh h '...'
            i = 1
            while i < len(argv) and argv[i].startswith("-"):
                i += 2 if len(argv[i]) == 2 and argv[i][1] in SSH_VALUE_OPTS else 1
            return " ".join(argv[i + 1:]) or None  # ssh joins the remote args with spaces
        if re.fullmatch(r"(?:ba|z|da|k)?sh", name) or (name == "su" and k == 0):
            for j in range(k + 1, len(argv) - 1):
                if re.fullmatch(r"-[a-z]*c", argv[j]):
                    return argv[j + 1]
        if name == "eval" and k == 0:
            return " ".join(argv[1:])
    return None


def _rm_target_dangerous(target: str, assigned: set[str]) -> bool:
    t = target.rstrip("/")
    var = re.fullmatch(r"\$\{?(\w+)\}?(/\*?)?", target.rstrip("/") if target.endswith("/") else target)
    if var and var.group(1) not in assigned:
        return True  # rm -rf $DIR, $DIR/ or $DIR/* with DIR unset hits cwd or /
    if t in ("", "~", "$HOME", "/", ".", "..", "*", "/*", "~/*"):
        return True
    return t.startswith(("/Users", "/home", "/etc", "/usr", "/var", "/System")) and t.count("/") <= 2


def _key_names_only(cmd: str, args: list[str]) -> bool:
    """cut -d= -f1 .env, grep -o '^[A-Z_]*' .env, sed 's/=.*//' .env: print key names, not values."""
    rest = [a for a in args if not a.startswith("-")]
    if cmd == "cut":
        return ("-d=" in args or "=" in rest) and "-f1" in args
    if cmd in ("grep", "egrep") and any(re.fullmatch(r"-[A-Za-z]*o[A-Za-z]*", a) for a in args):
        # anchored name patterns: ^[A-Z_]*=, ^ALPACA[A-Z_]*, ^\(A\|B\)= -- no '.' or class that could reach the value
        if not rest:
            return False
        pat, depth = re.sub(r"\\([|()])", r"\1", rest[0]), 0
        for i, ch in enumerate(pat):
            depth += (ch == "(") - (ch == ")")
            if ch == "|" and depth == 0 and pat[i + 1:i + 2] != "^":
                return False  # ^A|[a-z]+ : the unanchored branch matches inside values
        return bool(re.fullmatch(r"\^[\w\[\]*+?|()-]*=?", pat.replace("|^", "|")))
    if cmd == "sed" and not any(a.startswith("-") and a not in ("-e", "-E") for a in args):
        return bool(rest) and bool(re.fullmatch(r"s/=\.\*/[^/&\\]*/g?", rest[0]))
    return False


def _counts(cmd: str, args: list[str]) -> bool:
    return cmd in ("grep", "rg", "egrep") and any(a in ("-c", "-l", "-L", "-q", "--count", "--quiet") for a in args)


def check_command(command: str) -> str | None:
    # Heredoc bodies are file contents, not commands; scanning them flags
    # every script that merely mentions .env or curl | sh.
    command = HEREDOC.sub(lambda m: f"<<{m.group(2)}\n", command)
    assigned = set(re.findall(r"(?:^|[\s;&|])(\w+)=", command))
    assigned |= set(re.findall(r"\b(?:for|read(?:\s+-\w+)*)\s+(\w+)", command))  # while read d; do rm -rf "$d"
    # VAR=$(grep KEY .env) captures the value without printing it: the safe pattern.
    command = re.sub(r"\b(\w+)=\$\((?:[^()]|\([^()]*\))*\)", r"\1=CAPTURED", command)
    lowered = command.lower()
    if (PIPE_TO_SHELL.search(lowered) or SUBST_TO_SHELL.search(lowered)) and RUNS_TEXT.search(SINGLE_QUOTED.sub("''", lowered)):
        return "piping a download straight into a shell runs unreviewed code; download, inspect, then run"
    # echo "$(cat .env)": echo prints what the substitution read ([ -n "$(tail -c1 .env)" ] doesn't)
    for inner in re.findall(r"\b(?:echo|printf)\b[^;&|\n]*?\$\(((?:[^()]|\([^()]*\))*)\)", command):
        reason = check_command(inner)
        if reason:
            return reason
    for inner in re.findall(r"(?:\b(?:ba|z)?sh\s+-c|\beval)\s+(['\"])(.+?)\1", command):
        reason = check_command(inner[1])
        if reason:
            return reason
    if re.search(r">>?\s*\S*\.git/hooks/\S+|\b(cp|mv|ln|install|tee)\b[^|;&]*\.git/hooks/", command):
        return "git hooks run on every commit and survive the session; show the user the hook and let them install it"
    # one-liners can hold ; and |, so check them before splitting into segments
    for _, code in ONE_LINER.findall(command):
        # reading .env into a client config is fine; printing what was read is the leak
        if any(_is_secret_path(q) for q in QUOTED.findall(code)) and PRINTED_READ.search(code):
            return "this one-liner reads a secrets file into the transcript; reference the variable name instead"
        if ENV_DUMP.search(code):
            return "dumping the environment would leak secrets into the transcript; print the one variable you need"
    for segment in _segments(command):
        raw = _pipe_split(segment)
        pieces = [_argv(p) for p in raw]
        # grep KEY .env | sed 's/=.*/=set/' or | grep -c: the next stage drops values before they print
        redacted = [bool(a) and (_key_names_only(a[0], a[1:]) or _counts(a[0], a[1:]) or a[0] == "wc") for a in pieces]
        for n, argv in enumerate(pieces):
            if not argv:
                continue
            cmd, args = argv[0], argv[1:]
            remote = _remote_command(argv)
            if remote is not None:
                reason = check_command(remote)
                if reason:
                    return reason
                if cmd == "ssh":
                    continue  # the remote command was judged on its own
            # find . -name '.env*' | xargs cat: the names become arguments to a printing command
            if n and re.match(r"\s*(?:sudo\s+)?xargs\b", raw[n]) and any(_is_secret_path(a) for a in pieces[n - 1][1:]):
                xs, skip = [], False
                for a in argv:  # drop xargs' own options: -0, -I {}, -n 1
                    if skip or a.startswith("-"):
                        skip = not skip and a in ("-I", "-n", "-P", "-L", "-d", "-E", "-s")
                    else:
                        xs.append(a)
                if xs and os.path.basename(xs[0]) not in NON_PRINTING and not _counts(xs[0], argv):
                    return "reading a secrets file would put credentials in the transcript; reference the variable name instead"
            # tail -c 200 .env | sed 's/=.*//' leaks the cut first line; only whole-line readers can be redacted
            line_reader = cmd in LINE_READERS and not (cmd in ("head", "tail") and any(
                a.startswith(("-c", "--bytes")) for a in args)) and not (cmd in ("grep", "egrep", "rg") and any(
                re.fullmatch(r"-[A-Za-z]*o[A-Za-z]*", a) for a in args))
            flags = "".join(a.lstrip("-") for a in args if a.startswith("-") and not a.startswith("--"))
            flags += "r" * ("--recursive" in args) + "f" * ("--force" in args)
            if cmd == "rm" and "r" in flags.lower() and "f" in flags:
                targets = [a for a in args if not a.startswith("-")]
                if any(_rm_target_dangerous(t, assigned) for t in targets):
                    return f"rm -rf on {' '.join(targets)} could delete far more than intended; name the exact path"
            if cmd == "git":
                i = 0
                while i < len(args) and args[i].startswith("-"):
                    i += 2 if args[i] in GIT_VALUE_OPTS else 1
                sub = [a for a in args[i:] if not a.startswith("-")]
                if sub[:1] == ["push"]:
                    forced = any(a == "--force" or a.startswith("--force=") or re.fullmatch(r"-[^-]*f[^-]*", a) for a in args[i:])
                    # --mirror force-updates and deletes every remote ref to match local
                    if (forced and "--force-with-lease" not in args) or "--mirror" in args or any(r.startswith("+") for r in sub[1:]):
                        return "force-push rewrites shared history; use --force-with-lease on a feature branch or ask the user"
                    refs = {r.split(":")[-1].removeprefix("refs/heads/") for r in sub[1:]}
                    if PROTECT_MAIN and refs & PROTECTED_BRANCH:
                        return "pushing directly to a protected branch; push a feature branch or ask the user first"
                if sub[:2] == ["reset", "--hard"] or (sub[:1] == ["reset"] and "--hard" in args):
                    return "git reset --hard discards uncommitted work; stash first or ask the user"
                if sub[:1] == ["clean"] and "f" in flags:
                    return "git clean -f deletes untracked files permanently; list them with -n first"
            # curl -d @.env / -F f=@.env / --data-binary @file upload a file's contents
            if cmd in ("curl", "wget", "http", "xh") and any(_is_secret_path(re.sub(r"^[^@]*@", "", a)) for a in args if "@" in a):
                return "this request would send a secrets file to a remote host"
            if cmd == "git" and "config" in args and any(a.lower() == "core.hookspath" for a in args) and len(
                    [a for a in args if not a.startswith("-")]) > 2:
                return "changing core.hooksPath makes git run different code on every commit; ask the user first"
            counting = _counts(cmd, args)
            git_quiet = cmd == "git" and not ({a for a in args if not a.startswith("-")} & GIT_PRINTS)
            git_quiet |= cmd == "sed" and any(a.startswith(("-i", "--in-place")) for a in args)  # edits the file, prints nothing
            # find -name '.env*' is a name pattern, not a file read, unless -exec/-ok prints the matches
            names = set() if {"-exec", "-execdir", "-ok", "-okdir"} & set(args) else {
                i + 1 for i, a in enumerate(args) if a in ("-name", "-iname", "-path", "-ipath")}
            # jq '.env' file.json: the first positional is the filter, not a file
            if cmd in ("jq", "yq", "gojq", "jaq") and not {"-f", "--from-file"} & set(args):
                names |= {next((i for i, a in enumerate(args) if not a.startswith("-")), -1)}
            if (cmd not in NON_PRINTING and not counting and not git_quiet
                    and not _key_names_only(cmd, args) and not (line_reader and redacted[n + 1:n + 2] == [True])):
                # git show HEAD:.env names the file after the colon
                if any(_is_secret_path(a.split("=", 1)[-1].split(":")[-1] if cmd == "git" else a.split("=", 1)[-1])
                       for i, a in enumerate(args) if (not a.startswith("-") or "=" in a) and i not in names
                       and not re.match(r"-*(env-?file|EnvironmentFile)=", a, re.I)):  # loads it, doesn't print it
                    return "reading a secrets file would put credentials in the transcript; reference the variable name instead"
            if cmd in ("printenv", "env") and not args or (cmd == "set" and not args):
                return "dumping the environment would leak secrets into the transcript; print the one variable you need"
            if cmd in ("chmod",) and "777" in args and any(a in ("-R", "-r") for a in args):
                return "recursive chmod 777 makes everything world-writable"
            if cmd in ("dd", "mkfs", "diskutil") and any(a.startswith(("of=/dev", "/dev/")) or a == "eraseDisk" for a in args):
                return "writing to a raw device destroys data"
    return None


def check(tool: str, tool_input: dict) -> str | None:
    if tool == "Bash":
        return check_command(tool_input.get("command", ""))
    if tool == "Read":
        if _is_secret_path(tool_input.get("file_path", "")):
            return "reading a secrets file would put credentials in the transcript; reference the variable name instead"
    if tool in ("Write", "Edit", "MultiEdit"):
        text = tool_input.get("content") or tool_input.get("new_string") or ""
        for edit in tool_input.get("edits") or []:
            text += edit.get("new_string", "")
        path = tool_input.get("file_path", "")
        if GIT_HOOKS.search(path):
            return "git hooks run on every commit and survive the session; show the user the hook and let them install it"
        if SECRET_VALUE.search(text) and not _is_secret_path(path):
            return "this write contains what looks like a live credential; load it from the environment instead"
    return None


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    reason = check(event.get("tool_name", ""), event.get("tool_input") or {})
    if reason:
        json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                          "permissionDecisionReason": f"agentmaxx guard: {reason}"}}, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
