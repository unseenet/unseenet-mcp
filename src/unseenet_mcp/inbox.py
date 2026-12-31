"""Your own inbox: private messages to you, read only, and only if switched on (#11).

Everything else in this server reads with a key of its own. Private messages are
encrypted to *your* key, so reading them means using it. To keep that narrow:

- **Off by default.** The ``inbox`` tool only exists with ``UNSEENET_MCP_INBOX=1``.
- **The passphrase comes from the OS keyring**, never an environment variable or a
  file (``secret-tool`` on Linux, the Keychain on macOS). See ``keyring_passphrase``.
- **The vault is read, never opened for writing.** ``vault.unseal`` decrypts a copy
  of the file in memory: no lock is taken (your client can have it open at the same
  time) and nothing is ever saved to it.
- **The key stays in memory.** Only the one identity's key is kept, in a session of
  its own (``Session.from_key``). Its state file holds how far it has read - never
  the key (``KeyStore.save`` leaves identities out). No tool returns it.
- **Only reads.** It fetches your inbox group and decrypts what is there. No reply,
  no delete, no read marks in your other clients, and not ``ensure_inbox`` (which
  can renew key-bound groups, i.e. post).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .untrusted import clean, wrapped

KEYRING_SERVICE = "unseenet-mcp"
KEYRING_ACCOUNT = "vault"
FIRST_RUN_SHOW = 5


class InboxError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get("UNSEENET_MCP_INBOX", "").strip() == "1"


def keyring_env(environ=os.environ, uid=None) -> dict:
    """The environment for asking the keyring. Claude Desktop starts MCP servers with
    D-Bus switched off (``DBUS_SESSION_BUS_ADDRESS=disabled:``), so ``secret-tool``
    could never reach it: use the user's own session bus when that is the case."""
    env = dict(environ)
    addr = env.get("DBUS_SESSION_BUS_ADDRESS", "")
    if sys.platform != "darwin" and (not addr or addr.startswith("disabled")):
        bus = Path(f"/run/user/{os.getuid() if uid is None else uid}/bus")
        if bus.exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    return env


def keyring_passphrase(run=subprocess.run) -> str:
    """The vault passphrase from the OS keyring, stored once by the user:

        Linux:  secret-tool store --label="Unseenet vault (unseenet-mcp)" service unseenet-mcp account vault
        macOS:  security add-generic-password -s unseenet-mcp -a vault -w
    """
    if sys.platform == "darwin":
        cmd = ["security", "find-generic-password", "-s", KEYRING_SERVICE, "-a", KEYRING_ACCOUNT, "-w"]
    else:
        cmd = ["secret-tool", "lookup", "service", KEYRING_SERVICE, "account", KEYRING_ACCOUNT]
    try:
        out = run(cmd, capture_output=True, text=True, timeout=30, env=keyring_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InboxError(f"cannot ask the keyring ({cmd[0]}): {exc}") from exc
    passphrase = (out.stdout or "").rstrip("\n")
    if out.returncode != 0 or not passphrase:
        raise InboxError(f"no vault passphrase in the keyring under service={KEYRING_SERVICE} "
                         f"account={KEYRING_ACCOUNT} (see the README, 'Your inbox')")
    return passphrase


def vault_path() -> Path:
    if os.environ.get("UNSEENET_MCP_VAULT"):
        return Path(os.environ["UNSEENET_MCP_VAULT"]).expanduser()
    from unseenet.client.session import default_vault_path
    return default_vault_path()


def load_identity(path: Path, passphrase: str, name: str | None = None):
    """One identity from the vault, read without opening it for writing."""
    from unseenet.core import crypto
    from unseenet.core.vault import VaultError, unseal
    path = Path(path)
    if not path.is_file():                 # Vault.open would start a new one; we never do
        raise InboxError(f"no vault at {path} (set UNSEENET_MCP_VAULT)")
    try:
        data = json.loads(unseal(path.read_bytes(), passphrase))
    except VaultError as exc:
        raise InboxError(f"cannot read the vault: {exc}") from exc
    ids = data.get("identities") or {}
    name = name or data.get("default_identity") or next(iter(ids), None)
    if name not in ids:
        raise InboxError(f"no identity {name!r} in the vault")
    identity = crypto.Identity.from_seed(bytes.fromhex(ids[name]["seed"]))
    data.clear()
    return identity


def private_message(m, limit: int = 4000) -> dict:
    """One private message as the model sees it: who sent it and what it says. Never
    a key's secret part, a team key handed over, file keys or the raw article."""
    text = m.body if m.readable else f"[not readable: {m.error or 'encrypted'}]"
    return {
        "number": m.number, "id": m.message_id,
        "kind": m.kind, "subject": clean(m.subject, 300),
        "from_name": clean(m.from_name, 100),
        "sender_key": getattr(m, "sender_key", None),      # None: sent anonymously
        "date": m.date.isoformat() if m.date else None,
        "text": clean(text, limit), "readable": bool(m.readable),
        # a mention notice (UN-RFC 0032): where you were mentioned
        "mention_in": getattr(m, "mention_group", None),
    }


@dataclass
class Inbox:
    session: object
    state_path: Path
    _ready: bool = field(default=False, init=False)

    def _seen(self) -> int | None:
        try:
            return int(json.loads(self.state_path.read_text())["seen"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _save(self, high: int) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"v": 1, "seen": high}, f)
        os.replace(tmp, self.state_path)

    async def check(self, mark_seen: bool = True, limit: int = 30) -> dict:
        s = self.session
        if not self._ready:
            if not s.nodes:
                await s.fall_back_to_known_node()
            self._ready = True
        gid = s.my_inbox
        msgs = sorted(await s.fetch_group(gid), key=lambda m: m.number)
        seen = self._seen()
        fresh = [m for m in msgs if seen is None or m.number > seen]
        if seen is None:
            fresh = fresh[-FIRST_RUN_SHOW:]
        # a starting point also for an empty inbox (#14): else it stays a "first run",
        # and the first messages to arrive are cut to the newest few
        if mark_seen and (msgs or seen is None):
            self._save(max(msgs[-1].number if msgs else 0, seen or 0))
        return wrapped({
            "first_run": seen is None,
            "note": ("First run: this sets the starting point; the newest few private "
                     "messages are shown.") if seen is None else None,
            "inbox": gid, "messages_in_inbox": len(msgs),
            "new_messages": [private_message(m) for m in fresh[-limit:]],
        })
