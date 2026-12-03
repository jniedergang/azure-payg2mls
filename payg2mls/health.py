"""Health checks: tcp:<host>:<port> or http(s)://..., locally or from a probe VM."""
import ipaddress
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


def _direct(host):
    """Private, loopback and link-local addresses never go through HTTP(S)_PROXY: on an
    operator host without internet, the proxy reaches Azure, not the application's VNet."""
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _opener(spec):
    if _direct(urllib.parse.urlparse(spec).hostname or ""):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()  # environment proxies and NO_PROXY apply


def _once_local(spec):
    try:
        if spec.startswith("tcp:"):
            _, host, port = spec.split(":")
            with socket.create_connection((host, int(port)), timeout=2):
                return True
        with _opener(spec).open(spec, timeout=3) as r:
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
