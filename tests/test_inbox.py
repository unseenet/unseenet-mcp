"""The inbox tool (#11): off by default, passphrase from the keyring, vault only read,
key never on disk or in a result."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass

import pytest
from unseenet.core import crypto
from unseenet.core.vault import seal

from unseenet_mcp import inbox, server

LOW = dict(ops=1, mem=8192)        # a fast KDF for tests


def make_vault(tmp_path, passphrase="hunter2", names=("me",)):
    ids = {n: crypto.Identity.generate() for n in names}
    data = {"v": 1, "default_identity": names[0], "groups": {}, "nodes": [],
            "identities": {n: {"seed": i.seed.hex(), "display": n, "signature": ""}
                           for n, i in ids.items()}}
    path = tmp_path / "unseenet.vault"
    path.write_bytes(seal(json.dumps(data).encode(), passphrase, **LOW))
    return path, ids


# --- switched on or not ---

async def test_no_inbox_tool_unless_switched_on():
    async def never():
        raise AssertionError
    names = {t.name for t in await server.build(never).list_tools()}
    assert "inbox" not in names
    tools = await server.build(never, never).list_tools()
    tool = next(t for t in tools if t.name == "inbox")
    assert tool.annotations.read_only_hint
    assert not any("post" in t.name or "send" in t.name or "reply" in t.name for t in tools)


def test_enabled_only_with_1(monkeypatch):
    monkeypatch.delenv("UNSEENET_MCP_INBOX", raising=False)
    assert not inbox.enabled()
    monkeypatch.setenv("UNSEENET_MCP_INBOX", "yes")
    assert not inbox.enabled()
    monkeypatch.setenv("UNSEENET_MCP_INBOX", "1")
    assert inbox.enabled()


# --- the passphrase: keyring only ---

def test_passphrase_from_keyring():
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="correct horse\n", stderr="")
    assert inbox.keyring_passphrase(run) == "correct horse"
    assert "unseenet-mcp" in calls[0]


def test_passphrase_missing_says_how(monkeypatch):
    monkeypatch.setenv("UNSEENET_VAULT_PASSPHRASE", "not used")   # env is never read

    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
    with pytest.raises(inbox.InboxError, match="keyring"):
        inbox.keyring_passphrase(run)


def test_keyring_reached_when_dbus_is_switched_off(tmp_path, monkeypatch):
    monkeypatch.setattr(inbox.sys, "platform", "linux")
    monkeypatch.setattr(inbox, "Path", lambda p: tmp_path / "bus")     # the user's bus
    (tmp_path / "bus").touch()
    env = inbox.keyring_env({"DBUS_SESSION_BUS_ADDRESS": "disabled:"}, uid=1000)
    assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={tmp_path / 'bus'}"
    kept = inbox.keyring_env({"DBUS_SESSION_BUS_ADDRESS": "unix:path=/x"}, uid=1000)
    assert kept["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/x"


# --- the vault: read, never written or locked ---

def test_identity_read_without_touching_the_vault(tmp_path):
    path, ids = make_vault(tmp_path, names=("me", "other"))
    before = path.read_bytes()
    assert inbox.load_identity(path, "hunter2").key_text == ids["me"].key_text
    assert inbox.load_identity(path, "hunter2", "other").key_text == ids["other"].key_text
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["unseenet.vault"]   # no lock file


def test_wrong_passphrase_missing_vault_unknown_identity(tmp_path):
    path, _ = make_vault(tmp_path)
    with pytest.raises(inbox.InboxError, match="cannot read"):
        inbox.load_identity(path, "wrong")
    with pytest.raises(inbox.InboxError, match="no vault"):
        inbox.load_identity(tmp_path / "nope.vault", "hunter2")
    assert not (tmp_path / "nope.vault").exists()           # never starts a new vault
    with pytest.raises(inbox.InboxError, match="no identity"):
        inbox.load_identity(path, "hunter2", "someone")


async def test_inbox_session_never_saves_the_key(tmp_path):
    me = crypto.Identity.generate()
    s = await server.make_session(tmp_path, me, "inbox-x.json")
    s.save()
    text = (tmp_path / "inbox-x.json").read_text()
    assert me.seed.hex() not in text
    assert s.my_inbox.startswith("inbox@")


# --- what the tool returns ---

@dataclass
class Msg:
    number: int
    body: str = "hello"
    readable: bool = True
    error: str | None = None
    message_id: str = ""
    kind: str = "post"
    subject: str = "hi"
    from_name: str = "Regin"
    sender_key: str | None = "key-of-sender"
    date: object = None
    content_type: str = "text/plain"
    mention_group: str | None = None
    raw: bytes = b"SECRET-RAW"
    file_keys: dict | None = None
    team_invite: dict | None = None


class FakeSession:
    nodes = ["n.onion:1119"]
    my_inbox = "inbox@abc"

    def __init__(self, msgs):
        self.msgs = msgs

    async def fetch_group(self, gid):
        assert gid == self.my_inbox
        return list(self.msgs)

    async def ensure_inbox(self):                     # would post: must never be called
        raise AssertionError("ensure_inbox called")


async def test_first_run_then_only_new(tmp_path):
    msgs = [Msg(n, team_invite={"seed": "TEAMSEED"}, file_keys={"b": "FILEKEY"})
            for n in range(1, 9)]
    box = inbox.Inbox(FakeSession(msgs), tmp_path / "seen.json")
    first = await box.check()
    assert first["first_run"] and [m["number"] for m in first["new_messages"]] == [4, 5, 6, 7, 8]
    assert "untrusted_network_content" in first
    dumped = json.dumps(first)
    for secret in ("SECRET-RAW", "TEAMSEED", "FILEKEY"):
        assert secret not in dumped
    assert (await box.check())["new_messages"] == []
    msgs += [Msg(9), Msg(10, sender_key=None)]
    peek = await box.check(mark_seen=False)
    assert [m["number"] for m in peek["new_messages"]] == [9, 10]
    assert peek["new_messages"][1]["sender_key"] is None
    again = await box.check()
    assert [m["number"] for m in again["new_messages"]] == [9, 10]
    assert (await box.check())["new_messages"] == []


async def test_a_real_private_message_is_opened(tmp_path, monkeypatch):
    """End to end through the core: an inbox article to my key, decrypted by the
    inbox session's fetch_group - the node is faked, the crypto is not."""
    from unseenet.core.groups import inbox_article, personal_inbox_id
    me, sender = crypto.Identity.generate(), crypto.Identity.generate()
    gid = personal_inbox_id(me.public_key)
    art = inbox_article(gid, me.public_key, from_name="Regin", subject="Hej Andreas",
                        body="Virker det?", sender=sender, pow_bits=0)
    s = await server.make_session(tmp_path, me, "inbox-me.json")
    s.add_node("abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyz2345.onion:1119", default=True)

    async def read_range(group_id, entry, after, node, skip, window):
        assert group_id == gid
        return [(1, art.to_bytes())], 1, 1
    monkeypatch.setattr(s, "_read_range", read_range)
    result = await inbox.Inbox(s, tmp_path / "seen.json").check()
    [m] = result["new_messages"]
    assert (m["subject"], m["text"].strip(), m["readable"]) == ("Hej Andreas", "Virker det?", True)
    assert m["sender_key"] == sender.key_text


async def test_inbox_session_has_a_tor_folder_of_its_own(tmp_path):
    """Session puts its own Tor beside its state file: the inbox's must not be the
    reader's, or each would stop the other's Tor (seen 15 Dec 2026)."""
    reader = await server.make_session(tmp_path)
    box = await server.make_session(tmp_path / "inbox", crypto.Identity.generate(), "inbox-x.json")
    assert reader.vault.path.resolve().parent != box.vault.path.resolve().parent


async def test_an_empty_inbox_gets_a_starting_point_too(tmp_path):
    """#14: an empty inbox was a first run every time, so the first six messages to
    arrive were cut to the newest five."""
    msgs = []
    box = inbox.Inbox(FakeSession(msgs), tmp_path / "seen.json")
    first = await box.check()
    assert first["first_run"] and first["new_messages"] == []
    assert not (await box.check())["first_run"]                 # not again, day after day
    msgs += [Msg(n) for n in range(1, 7)]
    got = await box.check()
    assert not got["first_run"] and [m["number"] for m in got["new_messages"]] == [1, 2, 3, 4, 5, 6]
    assert (await box.check())["new_messages"] == []


async def test_a_peek_at_an_empty_inbox_sets_nothing(tmp_path):
    box = inbox.Inbox(FakeSession([]), tmp_path / "seen.json")
    assert (await box.check(mark_seen=False))["first_run"]
    assert (await box.check(mark_seen=False))["first_run"]       # mark_seen=False never saves
