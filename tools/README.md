# Tools

Twenty-one `better-*` CLI tools: ranked search (`better-grep`, `better-explore`), bounded reads
(`better-cat`, `better-context`), batched edits (`better-edit`), code structure (`better-symbol`,
`better-trace`, `better-related`, `better-structure`, `better-types`, `better-contract`), git
(`better-git`, `better-diff`, `better-blame`), checks (`better-test`, `better-lint`,
`better-check`, `better-error`), listings (`better-find`, `better-tree`) and output compression
(`better-compress`). Each bounds its output and takes several inputs in one call.

## Usage

Installed at `~/.claude/agentmaxx/tools` (Codex: `~/.codex/agentmaxx/tools`, opencode: `~/.config/opencode/agentmaxx/tools`); `<tools>` below is that directory. Signatures below; never call `--help`.

| Tool | Purpose | Invocation |
|---|---|---|
| better-explore | Rank search results to start exploration | `python3 <tools>/better-explore/better_explore.py TASK [--path P] [--num-candidates N] [--max-searches N]` |
| better-context | Search + surrounding source in one call | `python3 <tools>/better-context/better_context.py QUERY... [--path P] [--type EXT] [--max-hits N] [--context-lines N] [--max-output-chars N]` |
| better-grep | Ranked repo code search | `python3 <tools>/better-grep/better_grep.py QUERY... [--path P] [--type EXT] [--max-results N]` |
| better-cat | Bounded file ranges (`path`, `path:12-40`, `path:12`) | `python3 <tools>/better-cat/better_cat.py SPEC... [--max-output-chars N]` |
| better-edit | Batch exact-string edits, atomic | `python3 <tools>/better-edit/better_edit.py [EDITS_JSON]`: JSON array of `{path, old, new, replace_all?}` or stdin |
| better-find | Find files, bounded results | `python3 <tools>/better-find/better_find.py [PATH] [--name GLOB] [--type f\|d]` |
| better-tree | Bounded directory tree | `python3 <tools>/better-tree/better_tree.py [PATH] [--depth N] [--max-entries N] [--hidden]` |
| better-blame | Compact git blame | `python3 <tools>/better-blame/better_blame.py PATH [-L START,END] [-r REV]` |
| better-git | Repo state, history, diffs, branches, PRs | `python3 <tools>/better-git/better_git.py COMMAND [ARGS...]` |
| better-check | Test/lint/typecheck/build in parallel | `python3 <tools>/better-check/better_check.py [--test CMD...] [--lint CMD...] [--typecheck CMD...] [--build CMD...] [--timeout N] [--stop-on-failure]` |
| better-lint | Lint with auto-detection | `python3 <tools>/better-lint/better_lint.py [--linter NAME] [--quiet] [COMMAND...]` |
| better-test | Tests with bounded structured output | `python3 <tools>/better-test/better_test.py [--framework pytest\|unittest\|npm] [--command CMD] [--quiet]` |
| better-symbol | Definitions, usages, implementations | `python3 <tools>/better-symbol/better_symbol.py SYMBOL [--kind definition\|usage\|implementation]` |
| better-trace | Call graph callers/callees | `python3 <tools>/better-trace/better_trace.py FUNCTION [--direction callers\|callees\|both] [--depth N]` |
| better-related | Imports, imported-by, tests, dependents | `python3 <tools>/better-related/better_related.py FILE [--kind all\|imports\|imported_by\|tests\|dependents]` |
| better-types | Type/interface signatures | `python3 <tools>/better-types/better_types.py TYPENAME [--kind all\|class\|interface\|type\|struct]` |
| better-error | Exception → actionable context | `python3 <tools>/better-error/better_error.py [--file PATH \| --content TEXT]` |
| better-diff | Ranked diffs, bounded output | `python3 <tools>/better-diff/better_diff.py PATH [--since TIME \| --commits N]` |
| better-contract | Routes, schemas, handlers | `python3 <tools>/better-contract/better_contract.py PATH [--format json\|openapi]` |
| better-structure | Architecture graph, dependency tree | `python3 <tools>/better-structure/better_structure.py [--path P] [--max-depth N] [--show-cycles]` |
| better-compress | Compress text via best engine for its shape | `python3 <tools>/better-compress/better_compress.py [--file P] [--command CMD] [--budget N] [--backend auto\|headroom\|builtin] [--json]` or `--run CMD...` |

Workflow: known area → `better-context` keywords, read top results, follow imports/callers, implement. Unknown area → `better-explore "task"`, then switch to `better-context` on the top candidate. Multiple unrelated patterns → one `better-grep` call with several queries. Edits → one batched `better-edit` call (atomic validation). Verification → `better-check`; history → `better-git`/`better-blame`. Once a file is identified, stop using `better-explore`.

These save round trips, not cleverness: one call returning three results beats three calls. Native Grep/Read/Edit are fine for single targeted lookups.

## What the measurements say

- In the live A/B bench ([evals/RESULTS.md](../evals/RESULTS.md)), the model never called a
  single `better-*` tool when it had native Grep, Read and Edit, and the MCP server connecting
  after the first request changed the tool list and forced full cache rewrites. The arm that
  shipped them as MCP tools cost +89% per task. Claude Code therefore no longer registers them;
  they are listed under [Usage](#usage) below and remain native tools in opencode and
  Codex.
- Over 30 days of real sessions, discovery before the first edit took a median of 1 tool call
  (p90 7; 6% of 819 task episodes needed 10 or more), so a better search tool has little to
  save on the typical task.
- No tool is benchmarked on its own. The per-tool READMEs describe what each returns, not a
  measured saving.

`registry.yaml` is the source of truth for the tool list — every tool directory must have a
matching entry (enforced by `test_registry.py`). It's also where `agentmaxx init` reads the
signatures it injects into a repo's contract, so an agent never has to run `--help` to learn
an interface.

## Requirements

Every tool must:

- Minimize returned context without removing information required for correctness.
- Prefer structured output over raw command output.
- Bound output size.
- Accept multiple inputs (files, ranges, patterns) in one call rather than requiring one call
  per input — a round trip costs more than the bytes it returns.
- Reuse existing repository capabilities.
- Avoid duplicating functionality already available elsewhere.
- Fail explicitly when required dependencies are unavailable.
- Have deterministic behavior where practical.
- Be independently testable.
- Avoid third-party dependencies unless they provide substantial value.
- Have a `README.md`, a `test_<module>.py`, and a `registry.yaml` entry.

## Design principle

A tool should replace multiple lower-level operations or materially reduce the context required for an agent to complete a task.

Do not add features or options without a concrete use case.
