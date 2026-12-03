import json


class FakeRunner:
    """Replays az responses. Each response is (substring, rc, stdout, stderr);
    the first unused response whose substring is in the joined command wins."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        line = " ".join(args)
        for i, (needle, rc, out, err) in enumerate(self.responses):
            if needle in line:
                del self.responses[i]
                return rc, out, err
        raise AssertionError("unexpected az call: " + line)


def ok(needle, payload):
    return (needle, 0, json.dumps(payload), "")


def fail(needle, code, message):
    return (needle, 1, "", "ERROR: (%s) %s\nCode: %s\nMessage: %s" % (code, message, code, message))
