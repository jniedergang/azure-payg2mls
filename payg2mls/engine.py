"""Run planned steps with confirmation and resume; roll back what was done."""
from payg2mls.state import mask

# 'pending' is a step whose write may have happened before the process died: undo it too
# (every handler reads the current state and skips a write already in the wanted state).
_TO_UNDO = ("done", "failed", "pending", "undoing")


def run_steps(run, steps, executor, confirm):
    for s in steps:
        if run.step(s.name).get("status") == "done":
            continue
        if not confirm("Run step %s (%s)?" % (s.name, s.kind)):
            run.log("step %s refused by operator" % s.name)
            return False
        run.set_step(s.name, "pending", kind=s.kind, args=s.args)
        try:
            executor.do(s.kind, s.args)
        except Exception as e:  # recorded for resume/rollback, then reported
            run.set_step(s.name, "failed", error=mask(str(e)))
            return False
        except BaseException:  # Ctrl-C or SIGTERM: never leave the step silently pending
            run.set_step(s.name, "failed", error="interrupted")
            raise
        run.set_step(s.name, "done")
    return True


def rollback(run, steps, executor, confirm):
    for s in reversed(steps):
        if run.step(s.name).get("status") not in _TO_UNDO or not s.undo_kind:
            continue
        if not confirm("Undo step %s (%s)?" % (s.name, s.undo_kind)):
            run.log("undo of step %s refused by operator" % s.name)
            return False
        run.set_step(s.name, "undoing", kind=s.undo_kind, args=s.undo_args)
        try:
            executor.do(s.undo_kind, s.undo_args)
        except Exception as e:
            run.set_step(s.name, "failed", error=mask("undo: %s" % e))
            return False
        run.set_step(s.name, "undone")
    return True
