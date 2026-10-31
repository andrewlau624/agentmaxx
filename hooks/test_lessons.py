import importlib.util
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

HERE = pathlib.Path(__file__).parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lessons = load("lessons")


def run_hook(mode, event):
    out = io.StringIO()
    with mock.patch("sys.stdin", io.StringIO(json.dumps(event))), redirect_stdout(out):
        lessons.hook(mode)
    return out.getvalue()


class TestCorrectionRegex(unittest.TestCase):
    def test_openers_need_a_correction_shape(self):
        for p in ["no i meant the btc one", "No. Use pnpm here", "nope, the other file", "wait but youre forgetting the fee",
                  "actually - i want the 15m version", "still not a fan of the footer", "its not loading",
                  "undo all changes", "shorter please", "this is not for the test", "just do verifications",
                  "i meant the current strategy", "im not a big fan of this", "stop asking me and run it"]:
            self.assertTrue(lessons.CORRECTION.search(p), p)
        for p in ["no", "no riscv?", "no 169 today?", "no Jev https://example.com/post", "no other way to dig deeper?",
                  "wait yesterday i was sick", "wait for the build to finish", "still waiting on the deploy",
                  "i asked chatgpt about it", "known issue: noise in logs", "just checking in"]:
            self.assertFalse(lessons.CORRECTION.search(p), p)


class TestEvidence(unittest.TestCase):
    def setUp(self):
        self.path = pathlib.Path(tempfile.mkdtemp()) / "l.md"

    def test_old_and_new_lines_parse(self):
        self.path.write_text(
            "- [L1 h=0 x=0 2026-10-06] Use pnpm, never npm, in this repo\n"
            "- [L2 h=1 x=0 2026-10-07] Keep commit messages short\n"
            "  evidence: I ran npm install and wrote a four-paragraph commit message\n"
            "- [L3 h=0 x=0 2026-10-08] Deliver decks as .pptx\n")
        items = lessons.load(self.path)
        self.assertEqual([i["id"] for i in items], ["L1", "L2", "L3"])
        self.assertNotIn("evidence", items[0])
        self.assertEqual(items[1]["evidence"], "I ran npm install and wrote a four-paragraph commit message")
        self.assertEqual(items[2]["text"], "Deliver decks as .pptx")
        lessons.save(self.path, items)
        self.assertEqual(lessons.load(self.path), items)

    def test_add_stores_and_updates_evidence(self):
        self.assertEqual(lessons.add(self.path, "Use pnpm, never npm", "I ran `npm install`\nto set up"), "added L1")
        self.assertEqual(lessons.load(self.path)[0]["evidence"], "I ran `npm install` to set up")
        self.assertEqual(lessons.add(self.path, "Use pnpm never npm!"), "updated L1")
        self.assertEqual(lessons.load(self.path)[0]["evidence"], "I ran `npm install` to set up")
        self.assertEqual(lessons.add(self.path, "No npm here", "x" * 500), "added L2")
        self.assertEqual(len(lessons.load(self.path)[1]["evidence"]), lessons.EVIDENCE_CHARS)

    def test_last_assistant_text_skips_tool_only_turns(self):
        transcript = self.path.with_suffix(".jsonl")
        transcript.write_text("\n".join([
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "I will switch to npm now."}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hmm"},
                                                                       {"type": "tool_use", "name": "Bash", "input": {}}]}}),
            json.dumps({"type": "user", "message": {"content": "no, pnpm"}}),
        ]))
        self.assertEqual(lessons.last_assistant_text(str(transcript)), "I will switch to npm now.")
        self.assertEqual(lessons.last_assistant_text(str(transcript) + ".missing"), "")

    def test_prompt_hook_quotes_the_evidence(self):
        transcript = self.path.with_suffix(".jsonl")
        transcript.write_text(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Done: I ran npm install; it's \"fast\" enough."}]}}) + "\n")
        out = run_hook("prompt", {"prompt": "no, use pnpm", "cwd": str(self.path.parent), "transcript_path": str(transcript)})
        self.assertIn("--evidence 'Done: I ran npm install; it'\"'\"'s \"fast\" enough.'", out)
        self.assertEqual(run_hook("prompt", {"prompt": "add csv export", "cwd": str(self.path.parent)}), "")


class TestFailureHook(unittest.TestCase):
    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp())
        self.repo = tempfile.mkdtemp()
        subprocess.run("git init -q && git commit -q --allow-empty -m init", shell=True, cwd=self.repo, check=True)
        self.old_home, lessons.HOME = lessons.HOME, self.home / "lessons"
        lessons.add(lessons.path_for(self.repo, False), "Use pnpm, never npm, in this repo")
        lessons.add(lessons.path_for(self.repo, False), "Run the migration tests before touching models")
        lessons.add(lessons.path_for(self.repo, True), "Never retry a failing deploy more than once")

    def tearDown(self):
        lessons.HOME = self.old_home

    def test_render_leaves_evidence_out(self):
        lessons.add(lessons.path_for(self.repo, False), "Prefer uv over pip", "I ran pip install SECRETWORD")
        out = lessons.render(self.repo)
        self.assertIn("Prefer uv over pip", out)
        self.assertNotIn("SECRETWORD", out)
        self.assertNotIn("evidence", out)

    def test_matches_error_and_command_once_per_session(self):
        event = {"tool_name": "Bash", "tool_input": {"command": "npm install"}, "session_id": "s1", "cwd": self.repo,
                 "error": "npm ERR! code ERESOLVE\nnpm ERR! could not resolve dependency"}
        out = json.loads(run_hook("failure", event))
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUseFailure")
        self.assertTrue(ctx.startswith("Lessons that match this failure:\n- (this repo, L1) Use pnpm"), ctx)
        self.assertNotIn("migration", ctx)
        self.assertNotIn("deploy", ctx)
        self.assertEqual(run_hook("failure", event), "")  # same session: already injected
        self.assertIn("Use pnpm", run_hook("failure", dict(event, session_id="s2")))
        self.assertTrue((self.home / "lessons" / "fired" / "s1.json").exists())

    def test_no_overlap_means_silence(self):
        self.assertEqual(run_hook("failure", {"tool_name": "Edit", "tool_input": {"file_path": "/x/y.go"},
                                              "session_id": "s3", "cwd": self.repo, "error": "String not found"}), "")
        self.assertEqual(run_hook("failure", {"tool_name": "Bash", "tool_input": "weird", "session_id": "s3",
                                              "cwd": self.repo, "error": None}), "")

    def test_one_shared_word_is_not_a_match(self):
        lessons.add(lessons.path_for(self.repo, False), "Scope new CSS to the component, never global selectors")
        lessons.add(lessons.path_for(self.repo, False), "Stop the /loop when the session scope changes")
        for error in ["KeyError: 'scope' in config loader", "Cannot get new css module"]:
            self.assertEqual(run_hook("failure", {"tool_name": "Bash", "tool_input": {"command": "pytest -q"},
                                                  "session_id": "s5", "cwd": self.repo, "error": error}), "", error)

    def test_two_shared_words_match(self):
        lessons.add(lessons.path_for(self.repo, False), "Regenerate the protobuf stubs after editing schema files")
        ctx = run_hook("failure", {"tool_name": "Bash", "tool_input": {"command": "make build"}, "session_id": "s6",
                                   "cwd": self.repo, "error": "protobuf stubs out of date with schema"})
        self.assertIn("Regenerate the protobuf stubs", ctx)

    def test_caps_at_three_best_matches(self):
        for rule in ["Check the deploy logs before retrying", "Deploy only from main after the tests pass",
                     "A deploy that fails twice needs a human, stop retrying", "Roll back the deploy before debugging logs",
                     "Deploy logs live in fly logs, read them before retrying"]:
            lessons.add(lessons.path_for(self.repo, True), rule)
        ctx = json.loads(run_hook("failure", {"tool_name": "Bash", "tool_input": {"command": "./deploy.sh"},
                                              "session_id": "s4", "cwd": self.repo,
                                              "error": "deploy failed: retrying is pointless, check logs"}))
        self.assertEqual(ctx["hookSpecificOutput"]["additionalContext"].count("\n- "), 3)


ASK_CHECK = {"final": r"(?:want me to|should i)\b(?:(?!\bor\b)[^?\n])*\?\s*$", "autonomous": True}


def write_transcript(path, turns):
    """turns: [(prompt, origin, assistant_text, [(tool, input)])]"""
    lines = []
    for prompt, origin, text, tools in turns:
        lines.append({"type": "user", "turnOrigin": origin, "message": {"content": prompt}})
        for name, inp in tools:
            lines.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}})
            lines.append({"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}})
        lines.append({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
    path.write_text("".join(json.dumps(r) + "\n" for r in lines))


class TestChecks(unittest.TestCase):
    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp())
        self.repo = tempfile.mkdtemp()
        subprocess.run("git init -q && git commit -q --allow-empty -m init", shell=True, cwd=self.repo, check=True)
        self.old_home, lessons.HOME = lessons.HOME, self.home / "lessons"
        self.transcript = self.home / "t.jsonl"
        lessons.add(lessons.path_for(self.repo, True), "In autonomous /loop work, start the next steps instead of proposing")
        lessons.add(lessons.path_for(self.repo, True), "Commit messages carry no Claude attribution")
        items = lessons.load(lessons.path_for(self.repo, True))
        items[0]["check"] = ASK_CHECK
        lessons.save(lessons.path_for(self.repo, True), items)

    def tearDown(self):
        lessons.HOME = self.old_home

    def stop(self, sid="s1", **extra):
        out = run_hook("stop", dict({"session_id": sid, "cwd": self.repo, "transcript_path": str(self.transcript)}, **extra))
        return json.loads(out) if out else None

    def test_check_round_trips_and_validates(self):
        items = lessons.load(lessons.path_for(self.repo, True))
        self.assertEqual(items[0]["check"], ASK_CHECK)
        self.assertNotIn("check", items[1])
        self.assertEqual(lessons.validate_check(ASK_CHECK), "")
        for bad in [{}, {"autonomous": True}, {"final_not": "x"}, {"input": "x"}, {"final": "("}, {"final": "x", "foo": 1}, []]:
            self.assertTrue(lessons.validate_check(bad), bad)

    def test_cli_sets_and_clears_check(self):
        env = dict(os.environ, AGENTMAXX_HOME=str(self.home))
        cli = lambda *a: subprocess.run(["python3", str(HERE / "lessons.py"), *a], cwd=self.repo, env=env,
                                        capture_output=True, text=True)
        self.assertEqual(cli("check", "L2", "--global", '{"tool": "Bash", "input": "git commit.*Co-Authored-By: Claude"}').returncode, 0)
        self.assertEqual(lessons.load(lessons.path_for(self.repo, True))[1]["check"]["tool"], "Bash")
        self.assertIn("needs final or tool", cli("check", "L2", "--global", '{"autonomous": true}').stdout)
        self.assertEqual(cli("check", "L2", "--global", "none").returncode, 0)
        self.assertNotIn("check", lessons.load(lessons.path_for(self.repo, True))[1])

    def test_ask_in_loop_blocks_once_per_session(self):
        write_transcript(self.transcript, [
            ("<command-name>/loop</command-name> keep fixing builds", "human", "Scheduled.", [("ScheduleWakeup", {"delaySeconds": 900})]),
            ("how is it going?", "human", "Steps 1 and 2 are next. Want me to go ahead?", [])])
        out = self.stop()
        self.assertEqual(out["decision"], "block")
        self.assertIn("start the next steps instead of proposing", out["reason"])
        self.assertNotIn("attribution", out["reason"])
        self.assertIsNone(self.stop())  # once per lesson per session
        self.assertIsNotNone(self.stop(sid="s2"))
        self.assertIsNone(self.stop(sid="s3", stop_hook_active=True))

    def test_narrow_misses(self):
        # no loop: an ask in an interactive session is fine
        write_transcript(self.transcript, [("so what now", "human", "Want me to go ahead?", [])])
        self.assertIsNone(self.stop())
        # a background agent finishing doesn't make the session autonomous
        write_transcript(self.transcript, [("<task-notification>done</task-notification>", "task_notification",
                                            "Want me to build that?", [])])
        self.assertIsNone(self.stop())
        # a genuine choice ("or") inside a loop is allowed
        write_transcript(self.transcript, [
            ("<command-name>/loop</command-name> go", "human", "ok", [("ScheduleWakeup", {})]),
            ("status?", "human", "Want me to deploy b9 now, or keep going for a stronger batch?", [])])
        self.assertIsNone(self.stop())
        # the loop window closes after a few prompts without another wakeup
        write_transcript(self.transcript, [("<command-name>/loop</command-name> go", "human", "ok", [])] +
                         [(f"q{i}", "human", "done", []) for i in range(lessons.AUTONOMOUS_WINDOW)] +
                         [("next?", "human", "Want me to start?", [])])
        self.assertIsNone(self.stop())

    def test_scheduled_turn_and_last_assistant_message(self):
        write_transcript(self.transcript, [("keep going", "scheduled", "All done.", [])])
        self.assertIsNone(self.stop())
        out = self.stop(last_assistant_message="Two fixes left. Should I start them?")
        self.assertEqual(out["decision"], "block")

    def test_tool_check(self):
        items = lessons.load(lessons.path_for(self.repo, True))
        items[1]["check"] = {"tool": "Bash", "input": r"(?s)git commit.*Co-Authored-By: Claude"}
        lessons.save(lessons.path_for(self.repo, True), items)
        write_transcript(self.transcript, [("commit it", "human", "Committed.",
                                            [("Bash", {"command": "git status"}), ("Read", {"file_path": "/x/git commit"})])])
        self.assertIsNone(self.stop())
        write_transcript(self.transcript, [("commit it", "human", "Committed.",
                                            [("Bash", {"command": 'git commit -m "fix\n\nCo-Authored-By: Claude <x>"'})])])
        self.assertIn("no Claude attribution", self.stop()["reason"])

    def test_no_checks_means_no_transcript_read(self):
        lessons.save(lessons.path_for(self.repo, True), lessons.load(lessons.path_for(self.repo, True))[1:])
        with mock.patch.object(lessons, "read_records", side_effect=AssertionError("read")):
            self.assertIsNone(self.stop())


if __name__ == "__main__":
    unittest.main()
