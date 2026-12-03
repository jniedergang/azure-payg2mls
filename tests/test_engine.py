import tempfile
import unittest
from pathlib import Path
from payg2mls.engine import rollback, run_steps
from payg2mls.plan import Step
from payg2mls.state import Run


class RecExec:
    def __init__(self, fail_on=None):
        self.done, self.fail_on = [], fail_on

    def do(self, kind, args):
        if kind == self.fail_on:
            raise RuntimeError("boom")
        self.done.append((kind, args.get("n")))


STEPS = [Step("a", "k1", {"n": 1}, "u1", {"n": 1}), Step("b", "k2", {"n": 2}, "u2", {"n": 2}),
         Step("c", "k3", {"n": 3}, None, {})]


class EngineTest(unittest.TestCase):
    def run_(self):
        return Run(Path(tempfile.mkdtemp()), "s", "rg", "vm")

    def test_all_steps_with_confirmation(self):
        run, ex = self.run_(), RecExec()
        self.assertTrue(run_steps(run, STEPS, ex, confirm=lambda m: True))
        self.assertEqual(ex.done, [("k1", 1), ("k2", 2), ("k3", 3)])

    def test_refusal_stops_and_resume_skips_done(self):
        run, ex = self.run_(), RecExec()
        answers = iter([True, False])
        self.assertFalse(run_steps(run, STEPS, ex, confirm=lambda m: next(answers)))
        self.assertEqual(run.step("b"), {})
        ex2 = RecExec()
        self.assertTrue(run_steps(run, STEPS, ex2, confirm=lambda m: True))
        self.assertEqual(ex2.done, [("k2", 2), ("k3", 3)])

    def test_failure_is_recorded(self):
        run = self.run_()
        self.assertFalse(run_steps(run, STEPS, RecExec(fail_on="k2"), confirm=lambda m: True))
        self.assertEqual(run.step("b")["status"], "failed")
        self.assertIn("boom", run.step("b")["error"])

    def test_rollback_reverses_done_steps(self):
        run, ex = self.run_(), RecExec()
        run_steps(run, STEPS[:2], ex, confirm=lambda m: True)
        back = RecExec()
        self.assertTrue(rollback(run, STEPS, back, confirm=lambda m: True))
        self.assertEqual(back.done, [("u2", 2), ("u1", 1)])
        self.assertEqual(run.step("a")["status"], "undone")

    def test_rollback_marks_undoing_before_calling_executor(self):
        run, ex = self.run_(), RecExec()
        run_steps(run, STEPS[:2], ex, confirm=lambda m: True)
        seen = {}

        class Spy:
            def do(self, kind, args):
                name = {"u1": "a", "u2": "b"}[kind]
                seen[name] = run.step(name)["status"]

        self.assertTrue(rollback(run, STEPS, Spy(), confirm=lambda m: True))
        self.assertEqual(seen, {"a": "undoing", "b": "undoing"})

    def test_rollback_refusal_is_logged(self):
        run, ex = self.run_(), RecExec()
        run_steps(run, STEPS, ex, confirm=lambda m: True)
        self.assertFalse(rollback(run, STEPS, RecExec(), confirm=lambda m: False))
        journal = (run.dir / "journal.log").read_text()
        self.assertIn("refused", journal)

    def test_rollback_resumes_steps_stuck_in_undoing(self):
        run = self.run_()
        run.set_step("a", "undoing", kind="u1", args={"n": 1})
        back = RecExec()
        self.assertTrue(rollback(run, STEPS[:1], back, confirm=lambda m: True))
        self.assertEqual(back.done, [("u1", 1)])
        self.assertEqual(run.step("a")["status"], "undone")

    def test_interrupt_mid_step_is_recorded_and_reraised(self):
        class Interrupting:
            def do(self, kind, args):
                raise KeyboardInterrupt()

        run = self.run_()
        with self.assertRaises(KeyboardInterrupt):
            run_steps(run, STEPS, Interrupting(), confirm=lambda m: True)
        self.assertEqual(run.step("a")["status"], "failed")
        self.assertIn("interrupted", run.step("a")["error"])

    def test_rollback_undoes_steps_left_pending(self):
        # a process killed mid-step (SIGKILL, power loss) leaves it pending: its write may
        # have happened, so rollback must undo it (handlers are idempotent)
        run = self.run_()
        run.set_step("a", "pending", kind="k1", args={"n": 1})
        back = RecExec()
        self.assertTrue(rollback(run, STEPS, back, confirm=lambda m: True))
        self.assertEqual(back.done, [("u1", 1)])

    def test_failure_message_is_masked(self):
        class Leaky:
            def do(self, kind, args):
                raise RuntimeError("upload https://x/y?sig=SECRET&se=1 failed")

        run = self.run_()
        run_steps(run, STEPS, Leaky(), confirm=lambda m: True)
        self.assertNotIn("SECRET", run.step("a")["error"])


if __name__ == "__main__":
    unittest.main()
