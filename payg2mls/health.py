"""Health checks: tcp:<host>:<port> or http(s)://..., locally or from a probe VM."""
import socket
import time
import urllib.parse
import urllib.request


def validate(spec):
    """Return spec if it is tcp:<host>:<port> or an http(s) URL with a host, else raise ValueError."""
    if spec.startswith("tcp:"):
        parts = spec.split(":")
        if len(parts) == 3 and parts[1] and parts[2].isdigit() and 0 < int(parts[2]) < 65536:
            return spec
    elif spec.startswith(("http://", "https://")) and urllib.parse.urlparse(spec).netloc:
        return spec
    raise ValueError("health check must be tcp:<host>:<port> or an http(s) URL, got %r" % spec)


def _once_local(spec):
    try:
        if spec.startswith("tcp:"):
            _, host, port = spec.split(":")
            with socket.create_connection((host, int(port)), timeout=2):
                return True
        with urllib.request.urlopen(spec, timeout=3) as r:
            return 200 <= r.status < 400
    except OSError:
        return False


def _probe_script(spec):
    if spec.startswith("tcp:"):
        _, host, port = spec.split(":")
        return "timeout 2 bash -c '</dev/tcp/%s/%s' && echo UP || echo DOWN" % (host, port)
    return "curl -s -o /dev/null -m 3 -w '%%{http_code}' '%s' | grep -q '^[23]' && echo UP || echo DOWN" % spec


def check(spec, guest=None, probe_vm=None, timeout_s=300):
    validate(spec)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if probe_vm:
            if guest.run(probe_vm, _probe_script(spec)).strip().endswith("UP"):
                return True
        elif _once_local(spec):
            return True
        time.sleep(2)
    return False
