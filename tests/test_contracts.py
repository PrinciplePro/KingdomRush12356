"""Names and values that Lua, the client, the session and the tool text must agree on, plus the write guard."""

import asyncio
import inspect
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from mcp_bridge.server import create_server
from mcp_bridge.session import (
    ALLOWED_ACT_COMMANDS,
    DEFAULT_PAUSE_ON_EVENTS,
    VALID_PAUSE_ON_EVENTS,
    TacticalSession,
)
from tactics.bridge_client import DEFAULT_HOST, DEFAULT_PORT, KRBridgeClient
from tests.support.bridge import make_initial_state
from tests.support.luajit import GAMES, native
from tests.support.paths import COMMON_DIR, KR3_EXE, REPO_ROOT

READ_COMMANDS = {"ping", "get_state", "get_events"}
THRESHOLDS = {"leak_danger_nodes", "leak_critical_nodes", "leak_danger_eta", "leak_critical_eta", "max_run_seconds", "gold_threshold",
              "hero_low_hp"}
CORE = (COMMON_DIR / "bridge_core.lua").read_text(encoding="utf-8")


def words(text):
    return set(re.findall(r"[a-z]+(?:_[a-z]+)+", text))


class TestPauseEventContract(unittest.TestCase):
    def test_every_event_is_a_working_lua_switch(self):
        for gid in GAMES:
            with self.subTest(gid=gid):
                result = native(gid, """
local out = {defaults=call("get_state").auto_pause_config, flipped={}}
for name,value in pairs(out.defaults) do
    if type(value) == "boolean" then
        local cfg = call("configure_auto_pause", {[name]=not value}).auto_pause_config
        for other,v in pairs(cfg) do assert(other == name or v == out.defaults[other], other) end
        out.flipped[name] = cfg[name]
        call("configure_auto_pause", {[name]=value})
    end
end
return _REAL_JSON.encode(out)
""")
                defaults = result["defaults"]
                switches = {k for k, v in defaults.items() if isinstance(v, bool)}
                self.assertEqual(switches, VALID_PAUSE_ON_EVENTS | {"enabled"})
                self.assertEqual(set(defaults) - switches, THRESHOLDS)
                self.assertEqual(result["flipped"], {k: not defaults[k] for k in switches})
                self.assertEqual({k for k in switches - {"enabled"} if defaults[k]}, set(DEFAULT_PAUSE_ON_EVENTS))

    def test_client_sends_every_switch_and_threshold_under_its_own_name(self):
        params = set(inspect.signature(KRBridgeClient.configure_auto_pause).parameters) - {"self"}
        self.assertEqual(params, VALID_PAUSE_ON_EVENTS | THRESHOLDS | {"enabled", "clear_last"})
        client = KRBridgeClient()
        sent = []
        client.request = lambda cmd, payload: sent.append((cmd, payload))
        for name in sorted(params):
            value = 0.5 if name in THRESHOLDS else True
            client.configure_auto_pause(**{name: value})
            self.assertEqual(sent.pop(), ("configure_auto_pause", {name: value}))

    def test_session_configures_each_event_from_pause_on(self):
        for chosen in sorted(VALID_PAUSE_ON_EVENTS):
            with self.subTest(event=chosen), tempfile.TemporaryDirectory() as tmp:
                session = TacticalSession(data_dir=tmp, poll_interval=0)
                session._client = Mock()
                session._client.get_state.return_value = make_initial_state()
                session._client.get_events.return_value = {"events": [], "last_seq": 0}
                session._client.configure_auto_pause.return_value = {}
                session.execute(pause_on=[chosen])
                sent = session._client.configure_auto_pause.call_args.kwargs
                self.assertEqual({k for k in VALID_PAUSE_ON_EVENTS if sent[k] is True}, {chosen})
                self.assertEqual({k for k in VALID_PAUSE_ON_EVENTS if sent[k] is False}, VALID_PAUSE_ON_EVENTS - {chosen})


class TestCommandContract(unittest.TestCase):
    def test_lua_commands_are_the_act_allowlist_plus_reads_and_configuration(self):
        table = re.search(r"\tlocal COMMANDS = \{\n(.*?)\n\t\}", CORE, re.S).group(1)
        names = re.findall(r"^\t\t(\w+) = ", table, re.M)
        self.assertEqual(len(names), len(table.splitlines()))
        self.assertEqual(set(names), ALLOWED_ACT_COMMANDS | READ_COMMANDS | {"configure_auto_pause"})

    def test_client_has_a_method_for_every_command(self):
        for name in ALLOWED_ACT_COMMANDS | READ_COMMANDS | {"configure_auto_pause"}:
            self.assertTrue(callable(getattr(KRBridgeClient, name, None)), name)

    def test_tool_text_names_every_command_and_event(self):
        mcp, _ = create_server(session=TacticalSession())
        text = {t.name: t.description for t in asyncio.run(mcp.list_tools())}
        self.assertEqual(ALLOWED_ACT_COMMANDS - words(text["act"]), set())
        self.assertEqual(VALID_PAUSE_ON_EVENTS - words(text["execute"]), set())

    def test_endpoint(self):
        self.assertIn(f'local BRIDGE_HOST = "{DEFAULT_HOST}"\n', CORE)
        self.assertIn(f"local BRIDGE_PORT = {DEFAULT_PORT}\n", CORE)


class TestWriteGuard(unittest.TestCase):
    """Only announces operations through sys.audit. Nothing is attempted on a protected path."""

    PROTECTED = (
        Path(r"D:\My Coding\AI-GamePlay-Sandbox\KingdomRushPlay"),
        KR3_EXE.parent,
        Path(os.environ.get("APPDATA", "/appdata")) / "kingdom_rush_origins",
        REPO_ROOT / "notes",
        Path(tempfile.gettempdir()).parent / (Path(tempfile.gettempdir()).name + "_sibling"),
        Path(tempfile.gettempdir()) / ".." / "escaped",
    )

    def test_protected_places_reject_every_kind_of_change(self):
        for path in map(str, self.PROTECTED):
            inside = tempfile.gettempdir()
            for event, args in (
                ("os.rmdir", (path, -1)), ("os.remove", (path, -1)), ("os.mkdir", (path, 511, -1)),
                ("os.rename", (path, inside, -1, -1)), ("os.rename", (inside, path, -1, -1)),
                ("shutil.rmtree", (path, None)), ("os.truncate", (path, 0)),
                ("open", (path, "w", 0)), ("open", (path, "ab", 0)), ("open", (path, "r+", 0)), ("open", (path, "x", 0)),
                ("open", (path, None, os.O_WRONLY)), ("open", (path, None, os.O_RDWR | os.O_CREAT)),
            ):
                with self.subTest(path=path, event=event, args=args), \
                        self.assertRaisesRegex(AssertionError, "outside the temporary directory"):
                    sys.audit(event, *args)

    def test_reads_and_temporary_files_are_free(self):
        sys.audit("open", str(self.PROTECTED[0]), "rb", 0)
        self.assertIn("BRIDGE_VERSION", CORE)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a" / "b.txt"
            path.parent.mkdir()
            path.write_text("x", encoding="utf-8")
            path.rename(path.with_name("c.txt"))
            path.with_name("c.txt").unlink()

    def test_every_test_module_arms_the_guard(self):
        for path in Path(__file__).parent.glob("test_*.py"):
            source = path.read_text(encoding="utf-8")
            self.assertRegex(source, r"(?m)^from tests\.support\.", path.name)
            self.assertNotRegex(source, r"(?m)^\s*from tests\.test_", f"{path.name} borrows from another test module")


if __name__ == "__main__":
    unittest.main()
