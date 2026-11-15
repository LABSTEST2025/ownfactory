import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone

from factory import tasks as T


def state_with(*task_list):
    s = T.new_state("goal.md")
    s["tasks"].extend(task_list)
    return s


class StateMachineTest(unittest.TestCase):
    def test_forbidden_transition_is_refused(self):
        t = T.new_task("x", "code", "d", "w", "goal.md")
        s = state_with(t)
        with self.assertRaises(T.TransitionError):
            T.move(s, t, T.MERGED, "agent")
        self.assertEqual(t["status"], T.TODO)

    def test_claim_respects_dependencies_and_kind(self):
        a = T.new_task("a", "code", "d", "w", "g")
        b = T.new_task("b", "code", "d", "w", "g", depends=["a"])
        p = T.new_task("p", "plan", "d", "w", "g")
        p["status"] = T.MERGED
        p["expanded"] = True
        s = state_with(p, b, a)
        self.assertEqual(T.claim_work(s, ("code",), "c1")["id"], "a")
        self.assertIsNone(T.claim_work(s, ("code",), "c2"))  # b waits for a
        a["status"] = T.MERGED
        self.assertEqual(T.claim_work(s, ("code",), "c2")["id"], "b")

    def test_reject_then_block_after_max_attempts(self):
        t = T.new_task("a", "code", "d", "w", "g")
        s = state_with(t)
        for _ in range(2):
            T.claim_work(s, ("code",), "c")
            T.reject(s, t, "r", "bad", max_attempts=2)
        self.assertEqual(t["status"], T.BLOCKED)
        self.assertEqual(len(t["feedback"]), 2)

    def test_expired_lease_is_released(self):
        t = T.new_task("a", "code", "d", "w", "g")
        s = state_with(t)
        T.claim_work(s, ("code",), "c")
        later = datetime.now(timezone.utc) + timedelta(minutes=61)
        self.assertEqual(T.release_expired(s, 60, now=later), ["a"])
        self.assertEqual(t["status"], T.TODO)
        self.assertIsNone(t["claimed_by"])


class PlanTest(unittest.TestCase):
    def test_valid_plan(self):
        items = T.validate_plan_items([{"id": "a", "desc": "x", "done_when": "y"},
                                       {"id": "b", "desc": "x", "done_when": "y", "depends": ["a"]}])
        self.assertEqual(items[1]["depends"], ["a"])

    def test_invalid_plans(self):
        bad = [
            [],
            [{"id": "A!", "desc": "x", "done_when": "y"}],
            [{"id": "a", "desc": "x", "done_when": "y"}, {"id": "a", "desc": "x", "done_when": "y"}],
            [{"id": "a", "desc": "x", "done_when": "y", "depends": ["zz"]}],
            [{"id": "a", "desc": "x", "done_when": "y", "depends": ["b"]},
             {"id": "b", "desc": "x", "done_when": "y", "depends": ["a"]}],
            [{"id": "a", "desc": "", "done_when": "y"}],
            [{"id": "a", "desc": "x", "done_when": "y", "checks": "  "}],
            [{"id": "a", "desc": "x", "done_when": "y", "checks": ["make", "test"]}],
            [{"id": "a", "desc": "x", "done_when": "y", "allow_protected": "Makefile"}],
            [{"id": "a", "desc": "x", "done_when": "y", "allow_protected": [""]}],
        ]
        for items in bad:
            with self.subTest(items=items), self.assertRaises(T.PlanError):
                T.validate_plan_items(items)

    def test_expand_requires_merged_plan_and_runs_once(self):
        p = T.new_task("P1", "plan", "d", "w", "g")
        p["output"] = T.validate_plan_items([{"id": "a", "desc": "x", "done_when": "y"},
                                             {"id": "b", "desc": "x", "done_when": "y", "depends": ["a"]}])
        s = state_with(p)
        with self.assertRaises(T.TransitionError):
            T.advance(s, p, "human")
        p["status"] = T.MERGED
        self.assertEqual(T.advance(s, p, "human"), ["P1-a", "P1-b"])
        self.assertEqual(T.get(s, "P1-b")["depends"], ["P1-a"])
        with self.assertRaises(T.TransitionError):
            T.advance(s, p, "human")

    def test_task_checks_override_global_ones(self):
        p = T.new_task("P1", "plan", "d", "w", "g")
        p["output"] = T.validate_plan_items([{"id": "a", "desc": "x", "done_when": "y", "checks": " true "},
                                             {"id": "b", "desc": "x", "done_when": "y"}])
        p["status"] = T.MERGED
        s = state_with(p)
        T.advance(s, p, "human")
        self.assertEqual(T.effective_checks(T.get(s, "P1-a"), "make test"), "true")
        self.assertEqual(T.effective_checks(T.get(s, "P1-b"), "make test"), "make test")
        self.assertEqual(T.effective_checks(p, "make test"), "")   # plans are never checked
        legacy = T.new_task("x", "code", "d", "w", "g")
        del legacy["checks"]                                      # state written before this field existed
        self.assertEqual(T.effective_checks(legacy, "make test"), "make test")


class GuardsTest(unittest.TestCase):
    def test_protected_violations(self):
        changed = ["Makefile", "src/a.py", ".github/workflows/ci.yml", "web/eslint.config.js"]
        protected = ("Makefile", ".github/**", "eslint.config.*")
        self.assertEqual(T.protected_violations(changed, protected, []),
                         ["Makefile", ".github/workflows/ci.yml", "web/eslint.config.js"])
        self.assertEqual(T.protected_violations(changed, protected, ["Makefile", ".github/**"]), ["web/eslint.config.js"])

    def test_paths_granted_to_one_task_are_protected_for_the_others(self):
        s = T.new_state("g")
        s["tasks"] += [T.new_task("tooling", "code", "d", "w", "g", allow_protected=["Makefile", "tools/lint.py"]),
                       T.new_task("cli", "code", "d", "w", "g")]
        prot = T.effective_protected(s, ("Makefile", ".github/**"))
        self.assertEqual(prot, ["Makefile", ".github/**", "tools/lint.py"])
        self.assertEqual(T.protected_violations(["tools/lint.py", "contacts/cli.py"], prot, []), ["tools/lint.py"])
        self.assertEqual(T.protected_violations(["tools/lint.py"], prot, T.get(s, "tooling")["allow_protected"]), [])

    def test_suppressions_ignore_docs_and_lookalikes(self):
        added = [("a.py", 3, "x = 1  # noqa"), ("README.md", 1, "add # noqa"), ("docs/factory/x.txt", 1, "# noqa"),
                 ("b.py", 1, "noqa_count = 0"), ("t.ts", 9, "test.only('x', f)")]
        found = T.find_suppressions(added, ("docs/factory",))
        self.assertEqual([(f["file"], f["marker"]) for f in found], [("a.py", "noqa"), ("t.ts", "focused test (.only)")])


class SuppressionStringsTest(unittest.TestCase):
    def test_markers_in_python_strings_and_docstrings_are_ignored(self):
        src = ('"""Runner.\n\nLines carrying ``# pragma: no cover`` are excluded.\n"""\n'
               'PRAGMA = "# pragma: no cover"\n'
               'x = 1  # noqa: E501\n'
               '@pytest.mark.skip(reason="flaky")\n'
               'def t(): pass\n')
        added = [("r.py", i + 1, l) for i, l in enumerate(src.splitlines())]
        found = T.find_suppressions(added, (), {"r.py": src})
        self.assertEqual([(f["line"], f["marker"]) for f in found], [(6, "noqa"), (7, "skipped test")])

    def test_markers_in_other_languages_strings_are_ignored(self):
        added = [("a.ts", 1, 'const s = "eslint-disable";'), ("a.ts", 2, "// eslint-disable-next-line"),
                 ("a.ts", 3, "const t = `@ts-ignore`;")]
        self.assertEqual([f["line"] for f in T.find_suppressions(added)], [2])

    def test_untokenizable_python_falls_back_to_the_line(self):
        found = T.find_suppressions([("b.py", 1, "x = (  # noqa")], (), {"b.py": "x = (  # noqa\n"})
        self.assertEqual([f["marker"] for f in found], ["noqa"])


class RateLimitTest(unittest.TestCase):
    def test_detects_provider_limits_in_the_last_output_lines_only(self):
        import tempfile
        from factory.supervisor import rate_limit_message
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "a.log"
            log.write_text("=== PROMPT ===\nimplement a rate limiter\n=== OUTPUT ===\nYou've hit your 5-hour limit\n")
            self.assertEqual(rate_limit_message(log), "You've hit your 5-hour limit")
            log.write_text("=== PROMPT ===\nhandle HTTP 429 rate limit\n=== OUTPUT ===\nTraceback: KeyError\n")
            self.assertIsNone(rate_limit_message(log))      # the prompt talking about limits does not count
            self.assertIsNone(rate_limit_message(Path(d) / "missing.log"))
            # OpenRouter (via opencode) out of credits
            msg = ("Error: This request requires more credits, or fewer max_tokens. You requested up to 128000 "
                   "tokens, but can only afford 123370.")
            log.write_text(f"=== PROMPT ===\nx\n=== OUTPUT ===\n> build · anthropic/claude-opus-5.5\n{msg}\n")
            self.assertEqual(rate_limit_message(log), msg)
            # colour codes of the CLI are dropped
            log.write_text("=== PROMPT ===\nx\n=== OUTPUT ===\n\x1b[91m\x1b[1mError: \x1b[0mYou've hit your 5-hour limit\n")
            self.assertEqual(rate_limit_message(log), "Error: You've hit your 5-hour limit")

    def test_reset_time_announced_by_the_provider(self):
        from factory.supervisor import pause_end, provider_reset_at
        now = datetime(2026, 11, 13, 10, 5, tzinfo=timezone.utc)
        claude = "Error: You've hit your 5-hour limit · resets 1:30pm (UTC) Resets at 2026-11-13T13:30:00.000Z."
        self.assertEqual(provider_reset_at(claude, now), datetime(2026, 11, 13, 13, 30, tzinfo=timezone.utc))
        self.assertEqual(provider_reset_at("resets 1:30pm (UTC)", now), datetime(2026, 11, 13, 13, 30, tzinfo=timezone.utc))
        self.assertEqual(provider_reset_at("resets 9am (UTC)", now), datetime(2026, 11, 14, 9, 0, tzinfo=timezone.utc))
        self.assertEqual(provider_reset_at("resets 3pm (Europe/Paris)", now), datetime(2026, 11, 13, 14, 0, tzinfo=timezone.utc))
        for unknown in ("rate limit exceeded", "resets 1:30pm (Mars/Olympus)", "resets 13pm (UTC)"):
            self.assertIsNone(provider_reset_at(unknown, now), unknown)
        self.assertEqual(pause_end(claude, now, 15), datetime(2026, 11, 13, 13, 31, tzinfo=timezone.utc))
        self.assertEqual(pause_end("429 too many requests", now, 15), now + timedelta(minutes=15))
        self.assertEqual(pause_end("Resets at 2026-11-13T09:00:00Z", now, 15), now + timedelta(minutes=15))  # past
        self.assertEqual(pause_end("Resets at 2026-11-20T09:00:00Z", now, 15), now + timedelta(hours=12))    # capped

    def test_provider_pause_keeps_the_latest_end(self):
        s = T.new_state("g")
        now = datetime(2026, 11, 13, 10, 0, tzinfo=timezone.utc)
        self.assertIsNone(T.provider_paused_until(s, "claude", now))
        T.pause_provider(s, "claude", now + timedelta(hours=3))
        self.assertEqual(T.pause_provider(s, "claude", now + timedelta(hours=1)), now + timedelta(hours=3))
        self.assertEqual(T.provider_paused_until(s, "claude", now), now + timedelta(hours=3))
        self.assertIsNone(T.provider_paused_until(s, "claude", now + timedelta(hours=4)))   # over
        self.assertEqual(T.active_pauses(s, now), {"claude": now + timedelta(hours=3)})
        self.assertIsNone(T.provider_paused_until({"tasks": []}, "claude", now))          # older states


class FinalChecksTest(unittest.TestCase):
    def test_fixes_are_capped_then_human_rechecks(self):
        s = T.new_state("g", final_checks=True)
        s["tasks"].append(T.new_task("a", "code", "d", "w", "g"))
        self.assertFalse(T.final_due(s))
        s["tasks"][0]["status"] = T.MERGED
        self.assertTrue(T.final_due(s))
        self.assertFalse(T.goal_complete(s))
        self.assertEqual(T.record_final(s, False, "boom", "make e2e", max_fixes=1, actor="x"), "final-1")
        self.assertIn("boom", T.get(s, "final-1")["desc"])
        self.assertFalse(T.final_due(s))                    # waits for the fix task
        T.get(s, "final-1")["status"] = T.MERGED
        self.assertIsNone(T.record_final(s, False, "boom", "make e2e", max_fixes=1, actor="x"))
        self.assertEqual(s["final"]["status"], T.FAILED)    # cap reached: no more fix tasks
        self.assertFalse(T.final_due(s))
        T.recheck(s, "human")
        self.assertTrue(T.final_due(s))
        T.record_final(s, True, "ok", "make e2e", max_fixes=1, actor="x")
        self.assertTrue(T.goal_complete(s))

    def test_no_final_checks_and_legacy_state(self):
        s = T.new_state("g")
        s["tasks"].append(T.new_task("a", "code", "d", "w", "g"))
        s["tasks"][0]["status"] = T.MERGED
        self.assertTrue(T.goal_complete(s))
        del s["final"]                                      # state written before final checks existed
        self.assertTrue(T.goal_complete(s))
        with self.assertRaises(T.TransitionError):
            T.recheck(s, "human")

    def test_integration_checks_follow_task_override(self):
        code = T.new_task("a", "code", "d", "w", "g", checks="true")
        self.assertEqual(T.integration_checks(code, "make check"), "true")
        code["checks"] = None
        self.assertEqual(T.integration_checks(code, "make check"), "make check")
        self.assertEqual(T.integration_checks(T.new_task("p", "plan", "d", "w", "g"), "make check"), "")


PHASES = [{"name": n, "artifact": f"docs/{n}.md", "desc": "d", "done_when": "w"} for n in ("prd", "ux")]


class PhaseTest(unittest.TestCase):
    def merged(self, t):
        t["status"] = T.MERGED
        return t

    def test_first_task_is_first_phase_or_plan(self):
        self.assertEqual(T.first_task(T.new_state("g", PHASES))["id"], "prd")
        self.assertEqual(T.first_task(T.new_state("g"))["id"], T.INITIAL_PLAN_ID)

    def test_advance_chains_phases_then_plan_with_cumulated_inputs(self):
        s = T.new_state("g", PHASES)
        prd = T.first_task(s)
        s["tasks"].append(prd)
        with self.assertRaises(T.TransitionError):
            T.advance(s, prd, "human")              # not merged yet
        self.assertEqual(T.advance(s, self.merged(prd), "human"), ["ux"])
        ux = T.get(s, "ux")
        self.assertEqual((ux["kind"], ux["artifact"], ux["inputs"]), ("ux", "docs/ux.md", ["docs/prd.md"]))
        self.assertEqual(T.advance(s, self.merged(ux), "human"), ["P1"])
        self.assertEqual(T.get(s, "P1")["inputs"], ["docs/prd.md", "docs/ux.md"])
        with self.assertRaises(T.TransitionError):
            T.advance(s, ux, "human")               # already advanced
        self.assertEqual(T.pending_gates(s), [])

    def test_revise_only_at_a_pending_gate(self):
        s = T.new_state("g", PHASES)
        prd = self.merged(T.first_task(s))
        prd["attempt"] = 2
        s["tasks"].append(prd)
        self.assertEqual(T.pending_gates(s), [prd])
        T.revise(s, prd, "human", "more detail")
        self.assertEqual((prd["status"], prd["attempt"], prd["feedback"][-1]["by"]), (T.TODO, 0, "human"))
        code = self.merged(T.new_task("c", "code", "d", "w", "g"))
        s["tasks"].append(code)
        with self.assertRaises(T.TransitionError):
            T.revise(s, code, "human", "no")        # code has no gate


if __name__ == "__main__":
    unittest.main()


class RunShellTest(unittest.TestCase):
    def test_interactive_prompt_fails_at_once_instead_of_waiting(self):
        import tempfile
        from factory.supervisor import run_shell
        with tempfile.TemporaryDirectory() as d:
            ok, _ = run_shell("read -r answer", Path(d), timeout_s=5)   # stdin closed: read fails, no timeout
            self.assertFalse(ok)


class FindingNumbersTest(unittest.TestCase):
    """FE-027: a task merged out of plan order must not renumber or reassign earlier findings."""

    @staticmethod
    def reviewed(tid, *issues):
        t = T.new_task(tid, "code", "d", "w", "g")
        t["status"], t["attempt"] = T.APPROVED, 1
        t["reviews"] = [{"attempt": 1, "role": "reviewer",
                         "findings": [{"severity": "minor", "file": f"{tid}.py", "issue": i} for i in issues]}]
        return t

    def test_merge_out_of_plan_order_keeps_numbers_and_decisions(self):
        early, late = self.reviewed("early", "e1", "e2"), self.reviewed("late", "l1", "l2")
        s = state_with(early, late)                    # `early` comes first in the plan…
        T.move(s, late, T.MERGED, "sup")               # …but `late` merges first
        self.assertEqual([(f["n"], f["issue"]) for f in T.minor_findings(s)], [(1, "l1"), (2, "l2")])
        T.dismiss_findings(s, [2], "nope", "human")
        tid = T.create_followup(s, [1], "", "human")
        T.move(s, early, T.MERGED, "sup")
        found = {f["n"]: f for f in T.minor_findings(s)}
        self.assertEqual({n: f["issue"] for n, f in found.items()}, {1: "l1", 2: "l2", 3: "e1", 4: "e2"})
        self.assertEqual((found[1]["followup"], found[2]["dismissed"]), (tid, "nope"))
        self.assertTrue(T.is_open(found[3]) and T.is_open(found[4]))

    def test_readers_number_new_findings_after_the_stored_ones(self):
        a, b = self.reviewed("a", "a1"), self.reviewed("b", "b1")
        s = state_with(b, a)
        T.move(s, a, T.MERGED, "sup")
        b["status"] = T.MERGED                         # merged without `move` (not numbered yet)
        self.assertEqual([(f["n"], f["issue"]) for f in T.minor_findings(s)], [(1, "a1"), (2, "b1")])

    def test_legacy_decisions_are_replayed_against_the_numbers_shown_then(self):
        early, late = self.reviewed("early", "e1"), self.reviewed("late", "l1")
        s = state_with(early, late)
        T.move(s, late, T.MERGED, "sup")
        T.dismiss_findings(s, [1], "about l1", "human")
        T.move(s, early, T.MERGED, "sup")
        for d in s["dismissed"]:                       # what the former code stored
            del d["keys"]
        del s["finding_numbers"]
        s["events"] = [e for e in s["events"] if "FE-027" not in (e.get("note") or "")]
        found = T.minor_findings(s)                    # former numbering now: e1 = #1, l1 = #2
        self.assertEqual([(f["n"], f["issue"], f["dismissed"]) for f in found],
                         [(1, "e1", None), (2, "l1", "about l1")])
        T.number_findings(s)
        self.assertIn("rouvertes : #1", s["events"][-1]["note"])
        self.assertIn("refermées : #2", s["events"][-1]["note"])
