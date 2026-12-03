"""Run one CLI command at a time in a worker thread, for the web assistant.

The command is the CLI itself (main(argv, confirm, ask)): the UI never re-implements a
step. Its confirmations and questions block on a prompt that the browser answers; its
output is captured for the page, other threads keep their own streams.
"""
import secrets
import sys
import threading
import time
import traceback


class Busy(Exception):
    pass


class _Router:
    """sys.stdout/sys.stderr replacement: writes from a job thread go to that job's log,
    every other thread writes to the stream that was there before."""

    def __init__(self, fallback):
        self.fallback, self.local = fallback, threading.local()

    def write(self, s):
        sink = getattr(self.local, "sink", None)
        if sink is not None:
            sink(s)
            return len(s)
        return self.fallback.write(s)

    def flush(self):
        if getattr(self.local, "sink", None) is None:
            self.fallback.flush()

    def isatty(self):
        return False

    def __getattr__(self, name):
        return getattr(self.fallback, name)


def _router(name):
    cur = getattr(sys, name)
    if not isinstance(cur, _Router):
        cur = _Router(cur)
        setattr(sys, name, cur)
    return cur


class Jobs:
    def __init__(self, main):
        self.main = main
        self.lock = threading.Condition()
        self.job = None
        self.answer_value = None

    def start(self, argv):
        with self.lock:
            if self.job and self.job["status"] == "running":
                raise Busy()
            self.job = {"id": secrets.token_hex(4), "argv": list(argv), "status": "running", "rc": None,
                        "log": [], "prompt": None, "started": time.time(), "ended": None}
            job = self.job
        threading.Thread(target=self._run, args=(job,), daemon=True).start()
        return dict(job)

    def current(self):
        with self.lock:
            if not self.job:
                return None
            return dict(self.job, log=list(self.job["log"]))

    def _ask_browser(self, job, kind, text):
        with self.lock:
            pid = secrets.token_hex(4)
            job["prompt"] = {"id": pid, "kind": kind, "text": text}
            self.answer_value = None
            while job["prompt"] and job["prompt"]["id"] == pid:
                self.lock.wait()
            return self.answer_value

    def answer(self, prompt_id, value):
        with self.lock:
            p = self.job and self.job["prompt"]
            if not p or p["id"] != prompt_id:
                return False
            self.answer_value = bool(value) if p["kind"] == "confirm" else str(value or "")
            self.job["prompt"] = None
            self.lock.notify_all()
            return True

    def _run(self, job):
        out, err = _router("stdout"), _router("stderr")

        def sink(s):
            with self.lock:
                job["log"].append(s)
        out.local.sink = err.local.sink = sink
        try:
            rc = self.main(job["argv"], lambda text: self._ask_browser(job, "confirm", text),
                           lambda text: self._ask_browser(job, "ask", text))
            status = "done" if rc == 0 else "failed"
        except BaseException:  # the page must show why; the server keeps running
            sink(traceback.format_exc())
            rc, status = 1, "failed"
        finally:
            out.local.sink = err.local.sink = None
        with self.lock:
            job.update(status=status, rc=rc, ended=time.time(), prompt=None)
