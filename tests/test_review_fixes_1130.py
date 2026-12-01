"""Catalog review of 2026-11-30, pinned so none of the three asks can come back.

1. The profile home comes from Hermes (``hermes_constants.get_hermes_home``), not from the
   gateway's environment, which names only the profile the gateway was launched for.
2. (Desktop markup) lives in ``dev/desktop-plugin-harness.test.mjs``.
3. The brake's bearer token never follows a redirect.
Plus the recommended one: the insight module is imported under the plugin's package name.
"""

import http.server
import importlib
import importlib.util
import json
import os
import sys
import threading
import types
from unittest.mock import MagicMock

import omniscience
from omniscience import viewer_launcher as launcher

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "viewer"))
from omniscience_viewer import brake  # noqa: E402


class _Ctx:
    def __init__(self):
        self.hooks = {}

    def register_hook(self, name, fn):
        self.hooks[name] = fn

    def __getattr__(self, name):
        return lambda *a, **k: None


def _fake_hermes(monkeypatch, home_for):
    """A stand-in for Hermes' resolver: *home_for* says which home the current call is bound to."""
    module = types.ModuleType("hermes_constants")
    module.get_hermes_home = lambda: home_for()
    monkeypatch.setitem(sys.modules, "hermes_constants", module)


def test_paths_follow_the_bound_profile_not_the_launch_profile(monkeypatch, tmp_path):
    launch, other = tmp_path / "launch", tmp_path / "profiles" / "nova"
    monkeypatch.delenv("OMNISCIENCE_DB", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(launch))
    _fake_hermes(monkeypatch, lambda: other)
    assert omniscience._db_path() == str(other / "plugin-data" / "omniscience" / "events.db")
    assert omniscience._state_db_path() == str(other / "state.db")


def test_the_home_bound_at_register_survives_an_unbound_thread(monkeypatch, tmp_path):
    """Hermes binds the profile only while register() runs; a hook on a worker thread later sees
    the launch profile. The plugin must keep recording into the profile it was loaded for."""
    launch, nova = tmp_path / "launch", tmp_path / "profiles" / "nova"
    monkeypatch.delenv("OMNISCIENCE_DB", raising=False)
    monkeypatch.setenv("OMNISCIENCE_VIEWER_AUTOSTART", "0")
    monkeypatch.setenv("HERMES_HOME", str(launch))
    bound = {"home": nova}
    _fake_hermes(monkeypatch, lambda: bound["home"])
    omniscience.register(_Ctx())
    try:
        bound["home"] = launch  # what an unbound thread would resolve
        assert omniscience._db_path().startswith(str(nova))
        assert omniscience._state_db_path() == str(nova / "state.db")
        assert omniscience._store.db_path.startswith(str(nova))
    finally:
        omniscience._store.close()


def test_without_hermes_constants_the_environment_still_works(monkeypatch, tmp_path):
    monkeypatch.delenv("OMNISCIENCE_DB", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setitem(sys.modules, "hermes_constants", None)  # import raises ImportError
    assert omniscience._db_path() == str(tmp_path / "plugin-data" / "omniscience" / "events.db")


def test_the_viewer_child_gets_the_profile_of_its_store(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch"))
    monkeypatch.setenv("OMNISCIENCE_VIEWER_AUTOSTART", "1")
    monkeypatch.setattr(launcher, "_ping_with_fingerprint", MagicMock(side_effect=[
        (False, None), (False, None), (True, None),
    ]))
    popen = MagicMock()
    monkeypatch.setattr(launcher.subprocess, "Popen", popen)
    nova = tmp_path / "profiles" / "nova"
    nova.mkdir(parents=True)
    launcher.ensure_viewer(str(tmp_path / "events.db"), log_dir=str(tmp_path), autostart=True,
                           state_db=str(nova / "state.db"))
    assert popen.call_args.kwargs["env"]["HERMES_HOME"] == str(nova)


class _Recorder(http.server.BaseHTTPRequestHandler):
    seen = []
    redirect_to = None

    def _answer(self):
        type(self).seen.append((self.path, self.headers.get("Authorization")))
        if type(self).redirect_to:
            self.send_response(302)
            self.send_header("Location", type(self).redirect_to + self.path)
            self.end_headers()
            return
        body = json.dumps({"runs": [{"id": "r1", "session_id": "s1"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer

    def log_message(self, *a):
        pass


def _serve(handler):
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_the_brake_token_does_not_follow_a_redirect(tmp_path):
    class Stranger(_Recorder):
        seen = []
        redirect_to = None

    class Api(_Recorder):
        seen = []

    stranger = _serve(Stranger)
    Api.redirect_to = f"http://127.0.0.1:{stranger.server_port}"
    api = _serve(Api)
    try:
        (tmp_path / "brake.json").write_text(json.dumps(
            {"url": f"http://127.0.0.1:{api.server_port}", "token": "secret-token"}))
        answer = brake.stop_run(str(tmp_path), "s1")
        assert answer["ok"] is False
        assert "302" in answer["reason"]
        assert Api.seen and Api.seen[0][1] == "Bearer secret-token"
        assert Stranger.seen == []  # the redirect target never saw a request, let alone the token
    finally:
        api.shutdown()
        stranger.shutdown()


def test_the_brake_still_stops_a_run_without_redirects(tmp_path):
    class Api(_Recorder):
        seen = []
        redirect_to = None

    api = _serve(Api)
    try:
        (tmp_path / "brake.json").write_text(json.dumps(
            {"url": f"http://127.0.0.1:{api.server_port}", "token": "t"}))
        answer = brake.stop_run(str(tmp_path), "s1")
        assert answer["ok"] is True
        assert [p for p, _ in Api.seen] == ["/v1/runs", "/v1/runs/r1/stop"]
    finally:
        api.shutdown()


def test_the_brake_token_never_goes_to_a_proxy(tmp_path, monkeypatch):
    class Proxy(_Recorder):
        seen = []
        redirect_to = None

    class Api(_Recorder):
        seen = []
        redirect_to = None

    proxy, api = _serve(Proxy), _serve(Api)
    try:
        for name in ("http_proxy", "HTTP_PROXY"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.server_port}")
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        (tmp_path / "brake.json").write_text(json.dumps(
            {"url": f"http://127.0.0.1:{api.server_port}", "token": "secret-token"}))
        # The opener is built at import, as in a viewer started with the proxy already set: load a
        # private copy now rather than reloading a module other tests share.
        spec = importlib.util.spec_from_file_location(
            "omni_brake_under_proxy", os.path.join(ROOT, "viewer_app", "omniscience_viewer", "brake.py"))
        fresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fresh)
        fresh.stop_run(str(tmp_path), "s1")
        assert Proxy.seen == []
        assert Api.seen and Api.seen[0][1] == "Bearer secret-token"
    finally:
        proxy.shutdown()
        api.shutdown()


def test_insight_is_imported_under_the_plugin_package_without_touching_sys_path():
    before = list(sys.path)
    module = omniscience._insight_module()
    assert module is not None
    assert module.__name__.startswith(omniscience.__name__ + ".")
    assert sys.path == before
