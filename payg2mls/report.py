"""Self-contained HTML (no external assets) and JSON reports.

A section is (heading, body) or (heading, body, kind). The body is a str, a dict, a list of
dicts or a list. The kind changes the rendering only:
- "danger" / "warning": list of issues, emphasized; an empty list reads "No <heading>"
- "details": collapsed by default
- "steps": list of {step, status, at, error} rendered as a timeline with durations
- "checks": list of {status: ok|warn|fail|skip, check, detail, fix}, the fix kept line by line
The optional summary is a verdict card: {"status": ok|bad|warn|info, "label": str,
"facts": [(name, value), ...], "pill": optional badge text}. The JSON file keeps the raw values.
"""
import html
import json
import time
from datetime import datetime
from pathlib import Path

CSS = """
:root{--ink:#1c2226;--muted:#5b656c;--line:#dfe3e6;--soft:#f5f7f8;--accent:#0b6e4f;
--ok:#0b6e4f;--ok-bg:#e3f3ec;--bad:#b42318;--bad-bg:#fdecea;--warn:#8a5300;--warn-bg:#fdf3dc;
--info:#3d4f5c;--info-bg:#e9eef2}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:#fff;color:var(--ink);font:15px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
::selection{background:#cdeadf}
main{max-width:1040px;margin:0 auto;padding:40px 28px 64px}
header{margin-bottom:28px}
.brand{font-weight:600;color:var(--accent);letter-spacing:.01em}
h1{font-size:28px;line-height:1.2;margin:6px 0 6px;font-weight:650;letter-spacing:-.01em}
.meta{color:var(--muted);margin:0}
h2{font-size:17px;margin:36px 0 12px;font-weight:620}
.card{border:1px solid var(--line);border-radius:10px;padding:20px 22px;display:grid;gap:16px;
grid-template-columns:auto 1fr;align-items:start;background:var(--soft)}
.card .headline{font-size:20px;font-weight:620;margin:0;align-self:center}
.card dl{grid-column:1/-1;display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px 24px;margin:0}
.card dt{color:var(--muted);font-size:13px}
.card dd{margin:2px 0 0;font-weight:560;font-variant-numeric:tabular-nums}
.pill{display:inline-block;border-radius:999px;padding:2px 10px;font-size:12.5px;font-weight:600;
white-space:nowrap;line-height:1.6}
.card>.pill{font-size:14px;padding:4px 14px}
.ok{color:var(--ok);background:var(--ok-bg)}.bad{color:var(--bad);background:var(--bad-bg)}
.warn{color:var(--warn);background:var(--warn-bg)}.info{color:var(--info);background:var(--info-bg)}
.issues{list-style:none;padding:0;margin:0;display:grid;gap:8px}
.issues li{border-radius:8px;padding:10px 14px 10px 34px;position:relative}
.issues li::before{content:"";position:absolute;left:14px;top:18px;width:8px;height:8px;border-radius:50%;background:currentColor}
.issues.danger li{background:var(--bad-bg);color:var(--bad)}
.issues.warning li{background:var(--warn-bg);color:var(--warn)}
.quiet{color:var(--muted);margin:0}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{text-align:left;vertical-align:top;padding:8px 12px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
th{font-size:13px;color:var(--muted);font-weight:600}
table.kv th{width:30%}
.none{color:var(--muted)}
span[title]{text-decoration:underline dotted var(--muted);text-underline-offset:3px;cursor:help}
ul.plain{margin:0;padding-left:20px}ul.plain li{margin:3px 0}
details{border:1px solid var(--line);border-radius:10px;margin:12px 0}
details>summary{cursor:pointer;padding:12px 16px;font-weight:600;list-style-position:inside}
details>summary:focus-visible,a:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
details[open]>summary{border-bottom:1px solid var(--line)}
details>:not(summary){margin:0}
details>table th,details>table td{padding-left:16px}
details>p,details>ul{padding:12px 16px}
.count{color:var(--muted);font-weight:500;margin-left:6px;font-variant-numeric:tabular-nums}
ol.steps{list-style:none;margin:0;padding:0;border-left:2px solid var(--line);margin-left:7px}
ol.steps li{position:relative;padding:4px 0 18px 26px}
ol.steps li::before{content:"";position:absolute;left:-7px;top:9px;width:12px;height:12px;border-radius:50%;
background:#fff;border:2px solid var(--line)}
ol.steps li.ok::before{border-color:var(--ok);background:var(--ok)}
ol.steps li.bad::before{border-color:var(--bad);background:var(--bad)}
ol.steps li.warn::before{border-color:var(--warn);background:#fff}
ol.steps li.ok,ol.steps li.bad,ol.steps li.warn,ol.steps li.info{background:none;color:inherit}
.step{display:flex;flex-wrap:wrap;gap:6px 12px;align-items:baseline}
.step code{font:600 14px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.when{color:var(--muted);font-size:13px;font-variant-numeric:tabular-nums}
.err{margin:6px 0 0;color:var(--bad);font-size:14px}
.total{margin:4px 0 0 0;color:var(--muted);font-variant-numeric:tabular-nums}
ul.checks{list-style:none;margin:0;padding:0;border-top:1px solid var(--line)}
ul.checks li{display:grid;grid-template-columns:64px 1fr;gap:4px 14px;padding:12px 0;border-bottom:1px solid var(--line)}
ul.checks .pill{justify-self:start;align-self:start;margin-top:1px}
ul.checks .what{font-weight:600}ul.checks .detail{color:var(--muted);font-weight:400}
ul.checks pre{grid-column:2;margin:4px 0 0;padding:10px 12px;background:var(--soft);border-radius:8px;
font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
footer{margin-top:48px;color:var(--muted);font-size:13px}
@media (max-width:600px){main{padding:24px 16px 48px}h1{font-size:23px}.card{padding:16px}}
@media print{details{border:0}details>summary{display:none}}
"""

STATUS = {"done": "ok", "undone": "info", "pending": "warn", "undoing": "warn", "failed": "bad"}


def _short(v):
    """A cell value as HTML: ARM IDs shortened to their last segment, the full ID on hover."""
    e = html.escape
    if v is None or v == "" or v == []:
        return "<span class='none'>none</span>"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, list):
        return ", ".join(_short(x) for x in v)
    s = str(v)
    if s.startswith("/subscriptions/"):
        p = s.rstrip("/").split("/")
        short = "%s/%s" % (p[8], p[-1]) if len(p) >= 11 else p[-1]  # child resource: parent/child
        return '<span title="%s">%s</span>' % (e(s), e(short))
    return e(s)


def _render(body):
    e = html.escape
    if isinstance(body, str):
        return "<p>%s</p>" % e(body)
    if isinstance(body, dict):
        return "<table class='kv'>%s</table>" % "".join(
            "<tr><th>%s</th><td>%s</td></tr>" % (_label(k), _short(v)) for k, v in body.items())
    if not body:
        return "<p class='quiet'>None.</p>"
    if isinstance(body[0], dict):
        cols = list(dict.fromkeys(c for r in body for c in r))
        head = "".join("<th>%s</th>" % _label(c) for c in cols)
        rows = "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % _short(r.get(c)) for c in cols) for r in body)
        return "<table><tr>%s</tr>%s</table>" % (head, rows)
    return "<ul class='plain'>%s</ul>" % "".join("<li>%s</li>" % _short(x) for x in body)


def _label(key):
    return html.escape(str(key).replace("_", " "))


def _when(at):
    try:
        return datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


def _dur(seconds):
    m, s = divmod(int(seconds), 60)
    return "%d min %d s" % (m, s) if m else "%d s" % s


def _steps(rows):
    e = html.escape
    items, prev, times = [], None, []
    for r in rows:
        status = r.get("status") or "pending"
        cls = STATUS.get(status, "info")
        t = _when(r.get("at"))
        when = ""
        if t:
            times.append(t)
            when = t.strftime("%H:%M:%S")
            if prev:
                when += ", +%s" % _dur((t - prev).total_seconds())
            prev = t
        err = "<p class='err'>%s</p>" % e(str(r["error"])) if r.get("error") else ""
        items.append("<li class='%s'><div class='step'><code>%s</code><span class='pill %s'>%s</span>"
                     "<span class='when'>%s</span></div>%s</li>"
                     % (cls, e(str(r.get("step", ""))), cls, e(status), when, err))
    total = ("<p class='total'>%d steps, %s from the first to the last recorded step.</p>"
             % (len(rows), _dur((times[-1] - times[0]).total_seconds()))) if len(times) > 1 else ""
    return "<ol class='steps'>%s</ol>%s" % ("".join(items), total)


CHECK = {"ok": ("ok", "OK"), "warn": ("warn", "Warn"), "fail": ("bad", "Fail"), "skip": ("info", "Skip")}


def _checks(rows):
    e = html.escape
    items = []
    for r in rows:
        cls, word = CHECK.get(r.get("status"), ("info", str(r.get("status"))))
        detail = " <span class='detail'>%s</span>" % e(str(r["detail"])) if r.get("detail") else ""
        fix = "<pre>%s</pre>" % e(str(r["fix"])) if r.get("fix") else ""
        items.append("<li><span class='pill %s'>%s</span><div class='what'>%s%s</div>%s</li>"
                     % (cls, word, e(str(r.get("check", ""))), detail, fix))
    return "<ul class='checks'>%s</ul>" % "".join(items)


def _section(heading, body, kind=None):
    e = html.escape
    if kind == "checks":
        return "<h2>%s</h2>%s" % (e(heading), _checks(body))
    if kind in ("danger", "warning"):
        if not body:
            return "<h2>%s</h2><p class='quiet'>No %s.</p>" % (e(heading), e(heading.lower()))
        return "<h2>%s <span class='count'>%d</span></h2><ul class='issues %s'>%s</ul>" % (
            e(heading), len(body), kind, "".join("<li>%s</li>" % e(str(x)) for x in body))
    if kind == "steps":
        return "<h2>%s</h2>%s" % (e(heading), _steps(body) if body else "<p class='quiet'>No steps recorded.</p>")
    if kind == "details":
        count = "<span class='count'>%d</span>" % len(body) if isinstance(body, (list, dict)) else ""
        return "<details><summary>%s %s</summary>%s</details>" % (e(heading), count, _render(body))
    return "<h2>%s</h2>%s" % (e(heading), _render(body))


def _card(summary):
    e = html.escape
    facts = "".join("<div><dt>%s</dt><dd>%s</dd></div>" % (e(str(k)), _short(v)) for k, v in summary.get("facts", []))
    status = summary.get("status", "info")
    pill = summary.get("pill") or {"ok": "Ready", "bad": "Blocked", "warn": "Attention", "info": "Info"}.get(status, status)
    return ("<section class='card' aria-label='Verdict'><span class='pill %s'>%s</span>"
            "<p class='headline'>%s</p><dl>%s</dl></section>"
            % (status, e(pill),
               e(summary.get("label", "")), facts))


def write(run_dir, name, title, sections, summary=None, meta=None):
    run_dir = Path(run_dir)
    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    e = html.escape
    sections = [s if len(s) == 3 else (s[0], s[1], None) for s in sections]
    line = " &middot; ".join([e(m) for m in (meta or [])] + ["generated %s" % stamp])
    parts = ["<!doctype html><html lang='en'><head><meta charset='utf-8'>"
             "<meta name='viewport' content='width=device-width,initial-scale=1'>"
             "<title>%s</title><style>%s</style></head><body><main>" % (e(title), CSS),
             "<header><div class='brand'>payg2mls</div><h1>%s</h1><p class='meta'>%s</p></header>" % (e(title), line)]
    if summary:
        parts.append(_card(summary))
    parts += [_section(*s) for s in sections]
    parts.append("<footer>Generated by payg2mls. The JSON file next to this page holds the raw values.</footer>"
                 "</main></body></html>")
    h = run_dir / ("%s.html" % name)
    h.write_text("".join(parts), encoding="utf-8")
    j = run_dir / ("%s.json" % name)
    data = {"title": title, "generated": stamp, "sections": {s[0]: s[1] for s in sections}}
    if summary:
        data["summary"] = summary
    j.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    return h, j
