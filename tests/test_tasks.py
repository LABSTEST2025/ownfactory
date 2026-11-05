import unittest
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
            T.expand_plan(s, p, "human")
        p["status"] = T.MERGED
        self.assertEqual(T.expand_plan(s, p, "human"), ["P1-a", "P1-b"])
        self.assertEqual(T.get(s, "P1-b")["depends"], ["P1-a"])
        with self.assertRaises(T.TransitionError):
            T.expand_plan(s, p, "human")

    def test_task_checks_override_global_ones(self):
        p = T.new_task("P1", "plan", "d", "w", "g")
        p["output"] = T.validate_plan_items([{"id": "a", "desc": "x", "done_when": "y", "checks": " true "},
                                             {"id": "b", "desc": "x", "done_when": "y"}])
        p["status"] = T.MERGED
        s = state_with(p)
        T.expand_plan(s, p, "human")
        self.assertEqual(T.effective_checks(T.get(s, "P1-a"), "make test"), "true")
        self.assertEqual(T.effective_checks(T.get(s, "P1-b"), "make test"), "make test")
        self.assertEqual(T.effective_checks(p, "make test"), "")   # plans are never checked
        legacy = T.new_task("x", "code", "d", "w", "g")
        del legacy["checks"]                                      # state written before this field existed
        self.assertEqual(T.effective_checks(legacy, "make test"), "make test")


if __name__ == "__main__":
    unittest.main()
