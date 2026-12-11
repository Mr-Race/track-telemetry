#!/usr/bin/env python3
"""Plan and verify a production deploy. Used by `.github/workflows/deploy.yml`.

Issue #28: the checks that matter after a deploy were real and hard-won,
but they lived in the backlog's Done log and in memory, which is where
they get skipped. This file is where they live now.

    python scripts/verify_deploy.py routes [--count]
    python scripts/verify_deploy.py plan --changed-files FILE ...
    python scripts/verify_deploy.py api --base https://<function-host>/api
    python scripts/verify_deploy.py mcp --base https://mcp.mr-race.com
    python scripts/verify_deploy.py dashboard --url https://www.mr-race.com \
        --commit abc1234 --version 1.0.0

Stdlib only, so it runs on a bare runner. Everything it checks from
outside is an unauthenticated request against a host that is already
public; it never needs a credential and prints no response bodies.
"""

import argparse
import ast
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# --------------------------------------------------------------------------
# What a change to each path means for the deploy.
#
# `ingest/` is in both backends: the Function App imports it, and the
# MCP image COPYs it (see the Dockerfile). `VERSION` reaches the
# dashboard because the footer renders it. Anything not listed (docs,
# tests, scripts, workflows) deploys nothing.
# --------------------------------------------------------------------------
COMPONENT_PATHS = {
    "function": ("function_app.py", "host.json", "requirements.txt",
                 ".funcignore", "ingest/"),
    "mcp": ("Dockerfile", "mcp_server/", "ingest/"),
    "dashboard": ("dashboard/", "VERSION"),
}
COMPONENTS = tuple(COMPONENT_PATHS)

# Both backends read the database; the dashboard does not.
DB_CONSUMERS = ("function", "mcp")


def _touches(path, prefixes):
    return any(path == p or (p.endswith("/") and path.startswith(p))
               for p in prefixes)


def is_migration(path):
    return path.startswith("sql/") and path.endswith(".sql")


def plan(changed_files, requested="changed", migrations_applied=False,
         have_base=True):
    """Decide what to deploy.

    Returns (components, error). `error` is a reason to stop, or None.

    `have_base` is False when there is no verified deploy to diff
    against (first run, or history that no longer contains it): then
    everything ships, because "nothing changed" cannot be proven.
    """
    if requested == "all" or (requested == "changed" and not have_base):
        chosen = set(COMPONENTS)
    elif requested == "changed":
        chosen = {c for c, prefixes in COMPONENT_PATHS.items()
                  if any(_touches(f, prefixes) for f in changed_files)}
    elif requested in COMPONENTS:
        chosen = {requested}
    else:
        raise ValueError(f"unknown component: {requested}")

    # The migration drift check needs the database, which CI cannot reach
    # (see ci.yml). So code that could depend on a new migration does
    # not ship until a person has said the migration is applied.
    migrations = sorted(f for f in changed_files if is_migration(f))
    if (migrations and not migrations_applied
            and chosen & set(DB_CONSUMERS)):
        return sorted(chosen), (
            "This deploy includes database migrations "
            f"({', '.join(migrations)}). Apply them with "
            "`python sql/migrate.py --apply`, then run the Deploy workflow "
            "by hand with 'migrations applied' ticked.")
    return sorted(chosen), None


# --------------------------------------------------------------------------
# The Function App's routes, read from source rather than restated.
# --------------------------------------------------------------------------
def routes(path=os.path.join(REPO_ROOT, "function_app.py")):
    """Every function `function_app.py` registers, as dicts.

    Parsed with `ast` so this needs none of the app's dependencies. A
    decorator that is not `@app.route` still counts as a function (the
    count must match what Azure lists), it just has no URL to probe.
    """
    with open(path) as fh:
        tree = ast.parse(fh.read())

    found = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not (isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and isinstance(dec.func.value, ast.Name)
                    and dec.func.value.id == "app"):
                continue
            kw = {k.arg: k.value for k in dec.keywords}
            entry = {"name": node.name, "kind": dec.func.attr}
            if dec.func.attr == "route":
                entry["route"] = ast.literal_eval(kw["route"])
                methods = kw.get("methods")
                entry["methods"] = (ast.literal_eval(methods)
                                    if methods is not None else ["GET"])
                level = kw.get("auth_level")
                entry["auth_level"] = (level.attr if isinstance(
                    level, ast.Attribute) else None)
            found.append(entry)
            break
    return found


def concrete_path(route):
    """`sessions/{session_id:int}/summary` -> `sessions/1/summary`."""
    return re.sub(r"\{[^}:]+:int\}", "1",
                  re.sub(r"\{[^}:]+\}", "x", route))


# --------------------------------------------------------------------------
# HTTP, with patience for a cold start and none for a wrong answer.
# --------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http(method, url, body=None, timeout=90):
    """(status, headers, body_bytes). Status 0 means no answer."""
    req = urllib.request.Request(url, method=method, data=body,
                                 headers={"User-Agent": "deploy-verify"})
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, {}, b""


def retry_until(check, deadline_s, interval_s=10, sleep=time.sleep,
                clock=time.monotonic):
    """Run `check()` until it returns (True, msg) or the deadline passes.

    `check` may return (None, msg) to mean "wrong, and waiting will not
    help" - a route answering 200 without a token is not a cold start.
    """
    end = clock() + deadline_s
    while True:
        ok, msg = check()
        if ok or ok is None or clock() >= end:
            return bool(ok), msg
        sleep(interval_s)


def _probe_unauthenticated(method, url):
    body = b"{}" if method in ("POST", "PATCH", "PUT") else None
    status, _, _ = http(method, url, body=body)
    if status == 401:
        return True, "401"
    if 200 <= status < 300:
        # Answering without a token is a security failure, not a delay.
        return None, f"{status} WITHOUT A TOKEN"
    # 404 while routes register, 5xx or no answer while the host wakes.
    return False, str(status or "no answer")


def check_api(base, deadline_s=300):
    failures = []
    entries = [r for r in routes() if r["kind"] == "route"]
    for r in entries:
        for method in r["methods"]:
            url = f"{base.rstrip('/')}/{concrete_path(r['route'])}"
            ok, msg = retry_until(
                lambda: _probe_unauthenticated(method, url), deadline_s)
            print(f"  {method:6} /{r['route']}: {msg}")
            if not ok:
                failures.append(f"{method} /{r['route']} -> {msg}")
            # Once the host has answered, the rest need little patience.
            deadline_s = 60
    return failures


def check_mcp(base, deadline_s=300):
    base = base.rstrip("/")
    failures = []

    def protected():
        status, headers, _ = http("POST", f"{base}/mcp", body=b"{}")
        if status == 401:
            if "www-authenticate" not in {k.lower() for k in headers}:
                return None, "401 but no WWW-Authenticate header"
            return True, "401 with WWW-Authenticate"
        if 200 <= status < 300:
            return None, f"{status} WITHOUT A TOKEN"
        return False, str(status or "no answer")

    ok, msg = retry_until(protected, deadline_s)
    print(f"  POST   /mcp: {msg}")
    if not ok:
        failures.append(f"POST /mcp -> {msg}")

    # The trailing-slash lesson (docs/mcp_server.md): Entra compares the
    # advertised resource literally, so it must equal the bare host.
    def metadata():
        status, _, body = http(
            "GET", f"{base}/.well-known/oauth-protected-resource")
        if status != 200:
            return False, str(status or "no answer")
        try:
            resource = json.loads(body).get("resource")
        except ValueError:
            return None, "metadata is not JSON"
        if resource != base:
            return None, f"resource is {resource!r}, expected {base!r}"
        return True, "resource matches, no trailing slash"

    ok, msg = retry_until(metadata, 60)
    print(f"  GET    /.well-known/oauth-protected-resource: {msg}")
    if not ok:
        failures.append(f"protected-resource metadata -> {msg}")
    return failures


def bundle_carries(asset_text, commit, version):
    """Does the bundle carry this build's identity, and can the check fail?

    Returns (ok, detail). The negative control is a version that cannot
    exist; if the grep finds it, the grep matches anything and proves
    nothing (runbook: "Always run a negative control").
    """
    bogus = f"{int(version.split('.')[0]) + 9}.9.9"
    has_version = version in asset_text
    has_commit = commit in asset_text
    control_ok = bogus not in asset_text
    detail = (f"version {version} {'found' if has_version else 'MISSING'}, "
              f"commit {commit} {'found' if has_commit else 'MISSING'}, "
              f"control {bogus} {'absent' if control_ok else 'FOUND'}")
    return has_version and has_commit and control_ok, detail


def check_dashboard(url, commit, version, deadline_s=300):
    url = url.rstrip("/")

    def live():
        status, _, body = http("GET", url + "/")
        if status != 200:
            return False, f"page {status or 'no answer'}"
        m = re.search(r"/assets/index-[A-Za-z0-9_-]+\.js", body.decode(
            "utf-8", "replace"))
        if not m:
            return False, "no bundle referenced on the page"
        status, _, asset = http("GET", url + m.group(0), timeout=120)
        if status != 200:
            return False, f"bundle {status or 'no answer'}"
        ok, detail = bundle_carries(asset.decode("utf-8", "replace"),
                                    commit, version)
        # The CDN can serve the previous build for a short while.
        return ok, f"{m.group(0)}: {detail}"

    ok, msg = retry_until(live, deadline_s, interval_s=15)
    print(f"  {msg}")
    return [] if ok else [f"dashboard -> {msg}"]


# --------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("routes", help="list the functions the app registers")
    p.add_argument("--count", action="store_true")

    p = sub.add_parser("plan", help="decide what to deploy")
    p.add_argument("--changed-files", help="file listing changed paths, "
                   "one per line; omit when there is no verified base")
    p.add_argument("--components", default="changed",
                   choices=("changed", "all") + COMPONENTS)
    p.add_argument("--migrations-applied", action="store_true")

    p = sub.add_parser("api", help="every route refuses an anonymous call")
    p.add_argument("--base", required=True)

    p = sub.add_parser("mcp", help="/mcp refuses an anonymous call")
    p.add_argument("--base", required=True)

    p = sub.add_parser("dashboard", help="the live footer is this build")
    p.add_argument("--url", required=True)
    p.add_argument("--commit", required=True)
    p.add_argument("--version", required=True)

    args = ap.parse_args(argv)

    if args.cmd == "routes":
        found = routes()
        if args.count:
            print(len(found))
        else:
            for r in found:
                print(r["name"], r.get("methods"), r.get("route"))
        return 0

    if args.cmd == "plan":
        have_base = args.changed_files is not None
        changed = []
        if have_base:
            with open(args.changed_files) as fh:
                changed = [ln.strip() for ln in fh if ln.strip()]
        chosen, error = plan(changed, args.components,
                             args.migrations_applied, have_base)
        out = os.environ.get("GITHUB_OUTPUT")
        lines = [f"{c}={'true' if c in chosen else 'false'}"
                 for c in COMPONENTS]
        lines.append(f"any={'true' if chosen and not error else 'false'}")
        if out:
            with open(out, "a") as fh:
                fh.write("\n".join(lines) + "\n")
        print("Deploying: " + (", ".join(chosen) or "nothing"))
        if error:
            print(f"::error::{error}")
            return 1
        return 0

    if args.cmd == "api":
        failures = check_api(args.base)
    elif args.cmd == "mcp":
        failures = check_mcp(args.base)
    else:
        failures = check_dashboard(args.url, args.commit, args.version)

    for f in failures:
        print(f"::error::{f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
