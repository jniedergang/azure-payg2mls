import time
import unittest

from payg2mls.ui.jobs import Busy, Jobs


def wait(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(0.01)
    raise AssertionError("timeout")


class JobsTest(unittest.TestCase):
    def test_confirmation_round_trip(self):
        def main(argv, confirm, ask):
            print("starting %s" % argv[0])
            ok = confirm("Run step x (kind)?")
            print("answer %s" % ok)
            return 0
        jobs = Jobs(main)
        jobs.start(["prepare"])
        prompt = wait(lambda: (jobs.current() or {}).get("prompt"))
        self.assertEqual(prompt["kind"], "confirm")
        self.assertIn("Run step x", prompt["text"])
        self.assertTrue(jobs.answer(prompt["id"], True))
        job = wait(lambda: jobs.current()["status"] == "done" and jobs.current())
        self.assertEqual(job["rc"], 0)
        self.assertIn("starting prepare", "".join(job["log"]))
        self.assertIn("answer True", "".join(job["log"]))
        self.assertIsNone(job["prompt"])

    def test_ask_returns_text(self):
        got = []
        jobs = Jobs(lambda argv, confirm, ask: got.append(ask("Number?")) or 0)
        jobs.start(["doctor"])
        p = wait(lambda: (jobs.current() or {}).get("prompt"))
        self.assertEqual(p["kind"], "ask")
        jobs.answer(p["id"], "2")
        wait(lambda: jobs.current()["status"] == "done")
        self.assertEqual(got, ["2"])

    def test_one_job_at_a_time(self):
        jobs = Jobs(lambda argv, confirm, ask: confirm("wait") and 0)
        jobs.start(["prepare"])
        with self.assertRaises(Busy):
            jobs.start(["assess"])
        p = wait(lambda: jobs.current().get("prompt"))
        self.assertFalse(jobs.answer("stale-id", True))
        jobs.answer(p["id"], False)
        wait(lambda: jobs.current()["status"] != "running")
        jobs.start(["assess"])  # free again

    def test_exception_marks_failed(self):
        def main(argv, confirm, ask):
            raise RuntimeError("boom")
        jobs = Jobs(main)
        jobs.start(["assess"])
        job = wait(lambda: jobs.current()["status"] == "failed" and jobs.current())
        self.assertIn("boom", "".join(job["log"]))

    def test_other_threads_output_not_captured(self):
        import io, contextlib, sys
        jobs = Jobs(lambda argv, confirm, ask: print("in job") or 0)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            jobs.start(["assess"])
            wait(lambda: jobs.current()["status"] == "done")
            print("outside")
        self.assertNotIn("outside", "".join(jobs.current()["log"]))
        self.assertIn("in job", "".join(jobs.current()["log"]))


if __name__ == "__main__":
    unittest.main()
