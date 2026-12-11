"""The deploy workflow's planning and verification logic.

Network-free: the live checks are exercised through their pure parts,
because a test that needs production tells you about production.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import verify_deploy as vd  # noqa: E402


# -- what a change deploys --------------------------------------------------

@pytest.mark.parametrize("path, expected", [
    ("function_app.py", ["function"]),
    ("requirements.txt", ["function"]),
    ("ingest/queries.py", ["function", "mcp"]),
    ("mcp_server/server.py", ["mcp"]),
    ("Dockerfile", ["mcp"]),
    ("dashboard/src/App.tsx", ["dashboard"]),
    ("VERSION", ["dashboard"]),
    ("docs/BACKLOG.md", []),
    ("tests/test_parse_csv.py", []),
    ("scripts/cut_release.py", []),
    (".github/workflows/deploy.yml", []),
    # A near-miss must not match: prefixes are directories, not stems.
    ("dashboard-notes.md", []),
])
def test_changed_path_maps_to_components(path, expected):
    chosen, error = vd.plan([path])
    assert chosen == expected
    assert error is None


def test_no_verified_base_deploys_everything():
    chosen, _ = vd.plan([], have_base=False)
    assert chosen == ["dashboard", "function", "mcp"]


def test_explicit_component_ignores_the_diff():
    chosen, _ = vd.plan(["docs/index.md"], requested="mcp")
    assert chosen == ["mcp"]


def test_unknown_component_is_refused():
    with pytest.raises(ValueError):
        vd.plan([], requested="database")


# -- the migration guard ----------------------------------------------------

def test_migration_stops_a_backend_deploy():
    chosen, error = vd.plan(["sql/31_new.sql", "ingest/queries.py"])
    assert chosen == ["function", "mcp"]
    assert "sql/31_new.sql" in error


def test_migration_applied_lets_it_through():
    _, error = vd.plan(["sql/31_new.sql", "ingest/queries.py"],
                       migrations_applied=True)
    assert error is None


def test_migration_does_not_block_a_dashboard_only_deploy():
    # The dashboard never touches the database.
    chosen, error = vd.plan(["sql/31_new.sql", "dashboard/src/App.tsx"])
    assert chosen == ["dashboard"]
    assert error is None


def test_migrate_script_itself_is_not_a_migration():
    _, error = vd.plan(["sql/migrate.py", "function_app.py"])
    assert error is None


# -- routes read from source -------------------------------------------------

def test_routes_match_the_app():
    found = vd.routes()
    names = [r["name"] for r in found]
    assert len(names) == len(set(names))
    by_name = {r["name"]: r for r in found}
    assert by_name["ingest"]["auth_level"] == "FUNCTION"
    assert by_name["list_sessions"]["route"] == "sessions"
    assert by_name["list_sessions"]["methods"] == ["GET"]
    # Every registered function is an HTTP route today; if that changes
    # the count still has to match Azure's list, which is the point.
    assert all(r["kind"] == "route" for r in found)


def test_routes_count_every_app_decorator(tmp_path):
    src = tmp_path / "function_app.py"
    src.write_text(
        "import azure.functions as func\n"
        "app = func.FunctionApp()\n"
        "@app.route(route='a/{x:int}', methods=['PATCH'],\n"
        "           auth_level=func.AuthLevel.ANONYMOUS)\n"
        "def a(req): pass\n"
        "@app.timer_trigger(schedule='0 0 * * * *', arg_name='t')\n"
        "def tick(t): pass\n"
        "def helper(): pass\n")
    found = vd.routes(str(src))
    assert [r["name"] for r in found] == ["a", "tick"]
    assert found[0]["methods"] == ["PATCH"]
    assert found[1]["kind"] == "timer_trigger"


@pytest.mark.parametrize("route, expected", [
    ("sessions", "sessions"),
    ("sessions/{session_id:int}", "sessions/1"),
    ("events/{event_id:int}/summary", "events/1/summary"),
    ("things/{slug}", "things/x"),
])
def test_concrete_path(route, expected):
    assert vd.concrete_path(route) == expected


# -- the footer check and its negative control -------------------------------

def test_bundle_with_this_build_passes():
    ok, detail = vd.bundle_carries('x="1.0.0",y="abc1234"', "abc1234",
                                   "1.0.0")
    assert ok, detail


def test_bundle_from_another_commit_fails():
    ok, _ = vd.bundle_carries('x="1.0.0",y="0000000"', "abc1234", "1.0.0")
    assert not ok


def test_negative_control_catches_a_grep_that_matches_anything():
    # A bundle containing the impossible version means the check could
    # not fail, so it must not pass.
    ok, detail = vd.bundle_carries('"1.0.0" "abc1234" "10.9.9"',
                                   "abc1234", "1.0.0")
    assert not ok
    assert "FOUND" in detail


# -- retry semantics ----------------------------------------------------------

def _fake_clock():
    t = [0.0]
    return (lambda: t[0]), (lambda s: t.__setitem__(0, t[0] + s))


def test_retry_waits_through_a_cold_start():
    answers = iter([(False, "503"), (False, "404"), (True, "401")])
    clock, sleep = _fake_clock()
    ok, msg = vd.retry_until(lambda: next(answers), 300, sleep=sleep,
                             clock=clock)
    assert ok and msg == "401"


def test_retry_gives_up_at_the_deadline():
    clock, sleep = _fake_clock()
    ok, msg = vd.retry_until(lambda: (False, "503"), 30, sleep=sleep,
                             clock=clock)
    assert not ok and msg == "503"


def test_open_route_fails_at_once():
    calls = []

    def check():
        calls.append(1)
        return None, "200 WITHOUT A TOKEN"

    clock, sleep = _fake_clock()
    ok, _ = vd.retry_until(check, 300, sleep=sleep, clock=clock)
    assert not ok
    assert len(calls) == 1


def test_plan_writes_github_outputs(tmp_path, monkeypatch):
    changed = tmp_path / "changed.txt"
    changed.write_text("dashboard/src/App.tsx\ndocs/index.md\n")
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert vd.main(["plan", "--changed-files", str(changed)]) == 0
    lines = dict(ln.split("=") for ln in out.read_text().split())
    assert lines == {"function": "false", "mcp": "false",
                     "dashboard": "true", "any": "true"}


def test_plan_stops_on_unapplied_migration(tmp_path, monkeypatch):
    changed = tmp_path / "changed.txt"
    changed.write_text("sql/31_new.sql\nfunction_app.py\n")
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert vd.main(["plan", "--changed-files", str(changed)]) == 1
    assert "any=false" in out.read_text()
