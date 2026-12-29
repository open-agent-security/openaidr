"""Who each agent kind is signed in as on this machine (ADR-0027).

Each agent keeps its own sign-in record, in its own file and shape. This module
reads it, one file read per call, and answers in one vocabulary, so a consumer
asks `signed_in(kind)` and never learns where any agent keeps it.

Devin keeps no record of the person on disk; only its own `devin auth status`
can say, by asking Devin's server. This package never runs it: its sensing is
read-only. `sign_in_query(kind)` says how to ask and reads the answer, and a
consumer that chooses to ask runs it.

It reports what the agent says and nothing more: no lookup elsewhere, no
matching of one agent's account to another's. A kind that cannot say returns
None rather than a guess. A kind is answered here once its sessions are read
here (ADR-0027 clause 1).
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tomllib
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .model import Account

_OPENAI_AUTH_CLAIM = "https://api.openai.com/auth"
_OPENAI_PROFILE_CLAIM = "https://api.openai.com/profile"


def signed_in(
    kind: str, *, config_dir: Path | None = None, home: Path | None = None
) -> Account | None:
    """The account `kind` is signed in as now, or None.

    `config_dir` is the agent's own configuration directory when it is not the
    default: Claude Code's `~/.claude` (or `CLAUDE_CONFIG_DIR`), Codex's
    `~/.codex` (or `CODEX_HOME`). `home` stands in for the home directory.
    Never raises: a missing, unreadable or malformed record is no account.
    """
    reader = _READERS.get(kind)
    if reader is None:
        return None
    return reader(config_dir, Path.home() if home is None else home)


def _claude_code(config_dir: Path | None, home: Path) -> Account | None:
    """`oauthAccount` in Claude Code's configuration file, or, in a Claude
    Code cloud session, the account the session runs as (ADR-0028).

    With the default directory the file is `~/.claude.json`, beside it; with
    `CLAUDE_CONFIG_DIR` set Claude Code keeps it inside that directory and
    writes nothing to the home directory. A legacy `.config.json` in the
    directory wins over either, as Claude Code reads it first.

    A cloud session (`CLAUDE_CODE_REMOTE=true`) names its account in
    `CLAUDE_CODE_ACCOUNT_UUID` and its address in `CLAUDE_CODE_USER_EMAIL`,
    set for the person who started it. Those win: an environment several
    people start sessions in keeps one configuration file, which need not be
    theirs. The file then adds the name and plan only when it records the
    same account.
    """
    document = _json(_claude_record(config_dir, home))
    fields = _strings(document.get("oauthAccount") if isinstance(document, dict) else None)
    session = _cloud_session()
    if session is not None:
        account_id, email = session
        own = fields if fields.get("accountUuid") == account_id else {}
        return Account(
            kind="claude-code",
            account_id=account_id,
            display_name=own.get("displayName"),
            email=email,
            plan=own.get("billingType"),
        )
    account_id = fields.get("accountUuid")
    if account_id is None:
        return None
    return Account(
        kind="claude-code",
        account_id=account_id,
        display_name=fields.get("displayName"),
        email=fields.get("emailAddress"),
        plan=fields.get("billingType"),
    )


def _cloud_session() -> tuple[str, str | None] | None:
    """`(account id, email)` a Claude Code cloud session names for the person
    it runs as, from this package's environment; None outside one, or where
    it names no account."""
    if os.environ.get("CLAUDE_CODE_REMOTE") != "true":
        return None
    account_id = os.environ.get("CLAUDE_CODE_ACCOUNT_UUID", "").strip()
    if not account_id:
        return None
    email = os.environ.get("CLAUDE_CODE_USER_EMAIL", "").strip()
    return account_id, email or None


#: Where Devin Desktop ships its copy of the CLI. A machine with Desktop alone
#: has no other.
_DEVIN_APP_BINARIES: tuple[Path, ...] = (
    Path("/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin"),
)

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _codex(config_dir: Path | None, home: Path) -> Account | None:
    """The identity token in Codex's `auth.json`, when signed in with ChatGPT.

    Only the token's payload is decoded, and only its identity claims are kept.
    The same file holds the access token, the refresh token and any API key;
    none of them is read into anything this returns. The signature is not
    checked: this reports what Codex holds on this machine, not a proof of who
    the person is. Signed in with an API key there is no person to name, and
    where Codex keeps the sign-in off `auth.json` there is none to read here
    (`_codex_record`).
    """
    record = _codex_record(config_dir, home)
    if record is None:
        return None
    document = _json(record)
    if not isinstance(document, dict) or not _codex_signs_in_with_chatgpt(document):
        return None
    tokens = document.get("tokens")
    id_token = tokens.get("id_token") if isinstance(tokens, dict) else None
    claims = _token_claims(id_token)
    auth = _strings(claims.get(_OPENAI_AUTH_CLAIM))
    profile = _strings(claims.get(_OPENAI_PROFILE_CLAIM))
    names = _strings(claims)
    # Codex's own reading of the same token (`parse_chatgpt_jwt_claims`): the
    # user is `chatgpt_user_id`, else `user_id`, and the email is the
    # top-level claim, else the profile's. Codex reads no other user claim, so
    # a token with neither names no account Codex would recognise.
    account_id = auth.get("chatgpt_user_id") or auth.get("user_id")
    if account_id is None:
        return None
    return Account(
        kind="codex",
        account_id=account_id,
        display_name=names.get("name"),
        email=names.get("email") or profile.get("email"),
        plan=auth.get("chatgpt_plan_type"),
    )


#: Fields of Codex's `auth.json` that, present without an explicit
#: `auth_mode`, make Codex sign in with something other than ChatGPT, in
#: Codex's own order (`resolved_mode`).
_CODEX_NON_CHATGPT_FIELDS = (
    "personal_access_token",
    "bedrock_api_key",
    "bedrock_access_keys",
    "OPENAI_API_KEY",
)


#: Codex's `AuthMode` values that sign in with ChatGPT tokens, spelled exactly
#: as it serialises them. Codex refuses any value it does not define, so an
#: unknown one is no sign-in.
_CODEX_CHATGPT_MODES = frozenset({"chatgpt", "chatgptAuthTokens"})


def _codex_signs_in_with_chatgpt(document: Mapping[str, object]) -> bool:
    """Whether Codex uses the file's ChatGPT tokens, as its `resolved_mode`
    decides: an explicit `auth_mode` wins, else any key field present means a
    key, else ChatGPT. Only the ChatGPT modes carry a person. A key field is
    asked whether it is set, never what it holds."""
    mode = document.get("auth_mode")
    if mode is not None:
        return isinstance(mode, str) and mode in _CODEX_CHATGPT_MODES
    return not any(document.get(name) is not None for name in _CODEX_NON_CHATGPT_FIELDS)


def _cursor(config_dir: Path | None, home: Path) -> Account | None:
    """`authInfo` in the Cursor CLI's `cli-config.json`, which the CLI writes
    after a sign-in: the user's id, email and name. Nothing in it is a
    credential; the tokens live in a separate `auth.json`, never read here.
    `account_id` is the numeric `userId` Cursor assigns, else its `authId`.

    When the CLI names no one, the desktop app's sign-in (`_cursor_desktop`).
    When both name the same `authId`, the CLI's account takes the desktop
    app's plan, which the CLI does not record."""
    desktop = _cursor_desktop(home)
    document = _json(_cursor_root(config_dir, home) / "cli-config.json")
    info = document.get("authInfo") if isinstance(document, dict) else None
    if not isinstance(info, dict):
        return desktop
    user = info.get("userId")
    if isinstance(user, int) and not isinstance(user, bool):
        account_id: str | None = str(user)
    else:
        account_id = user if isinstance(user, str) and user else None
    auth = info.get("authId")
    auth_id = auth if isinstance(auth, str) and auth else None
    if account_id is None:
        account_id = auth_id
    if account_id is None:
        return desktop
    names = _strings(info)
    same = desktop is not None and auth_id is not None and desktop.account_id == auth_id
    return Account(
        kind="cursor",
        account_id=account_id,
        display_name=names.get("displayName"),
        email=names.get("email"),
        plan=desktop.plan if same and desktop is not None else None,
    )


#: The desktop app's sign-in, in `ItemTable`. The tokens beside these rows are
#: never read.
_CURSOR_DESKTOP_AUTH = "cursorAuth/stripeMembershipAuthId"
_CURSOR_DESKTOP_EMAIL = "cursorAuth/cachedEmail"
_CURSOR_DESKTOP_PLAN = "cursorAuth/stripeMembershipType"


def _cursor_desktop(home: Path) -> Account | None:
    """Who the desktop app is signed in as: the `authId` its membership was
    fetched for, the cached email and the membership type, which is the plan.
    The app writes them after a sign-in and clears them at a sign-out."""
    path = _cursor_state_db(home)
    try:
        # Opening a FIFO would block, and `signed_in` must return.
        if not stat.S_ISREG(path.stat().st_mode):
            return None
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    except (sqlite3.Error, OSError, ValueError):
        return None
    try:
        rows = connection.execute(
            "SELECT key, value FROM ItemTable WHERE key IN (?, ?, ?)",
            (_CURSOR_DESKTOP_AUTH, _CURSOR_DESKTOP_EMAIL, _CURSOR_DESKTOP_PLAN),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    values = _strings({key: value for key, value in rows if isinstance(key, str)})
    account_id = values.get(_CURSOR_DESKTOP_AUTH)
    if account_id is None:
        return None
    return Account(
        kind="cursor",
        account_id=account_id,
        email=values.get(_CURSOR_DESKTOP_EMAIL),
        plan=values.get(_CURSOR_DESKTOP_PLAN),
    )


def _devin(config_dir: Path | None, home: Path) -> Account | None:
    """Devin keeps no record of the person on disk: its configuration names
    the organization, its session store has no user column, and its
    credentials file holds the API key alone. `sign_in_query("devin")` says
    how to ask Devin itself."""
    del config_dir, home
    return None


@dataclass(frozen=True)
class SignInQuery:
    """How to ask an agent who is signed in, for a kind that keeps no record
    of the person on disk (ADR-0027).

    This package never runs it. The agent answers by asking its own server
    with its own credential, which is not read-only sensing. A consumer that
    chooses to ask runs `argv` with `environment` added to its own, bounded
    by a timeout of its own choosing, and hands what it printed to `read`.
    """

    kind: str
    argv: tuple[str, ...]
    environment: Mapping[str, str] = field(default_factory=dict)

    def read(self, output: str) -> Account | None:
        """The account the agent's answer names, or None for one that names
        no user: signed out, offline, or a layout this package does not know."""
        return _QUERY_READERS[self.kind](output)


def sign_in_query(kind: str, *, home: Path | None = None) -> SignInQuery | None:
    """How to ask `kind` who is signed in, or None for a kind that is read
    from disk (`signed_in`) or that cannot be asked."""
    if kind != "devin":
        return None
    explicit_home = home is not None
    home = Path.home() if home is None else home
    binary = _devin_binary(home)
    if binary is None:
        return None
    environment = {"NO_COLOR": "1", "TERM": "dumb"}
    if explicit_home:
        environment["HOME"] = str(home)
    return SignInQuery(kind="devin", argv=(str(binary), "auth", "status"), environment=environment)


def _devin_status(output: str) -> Account | None:
    """`devin auth status`'s `User` and `Account` sections. Devin prints them
    only once its server has answered; offline it prints neither."""
    sections = _sections(_ANSI.sub("", output))
    user = sections.get("User", {})
    account_id = user.get("User ID")
    if account_id is None:
        return None
    return Account(
        kind="devin",
        account_id=account_id,
        display_name=user.get("Name"),
        email=user.get("Email"),
        plan=sections.get("Account", {}).get("Plan"),
    )


_QUERY_READERS: dict[str, Callable[[str], Account | None]] = {"devin": _devin_status}


def _devin_data_root(home: Path) -> Path:
    return _env_dir("XDG_DATA_HOME", home / ".local" / "share") / "devin"


def _devin_binary(home: Path) -> Path | None:
    """The CLI where it installs itself, else on PATH, else Desktop's copy."""
    installed = _devin_data_root(home) / "cli" / "_versions" / "current" / "bin" / "devin"
    on_path = shutil.which("devin")
    for candidate in (installed, Path(on_path) if on_path else None, *_DEVIN_APP_BINARIES):
        if candidate is not None and _is_file(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _sections(text: str) -> dict[str, dict[str, str]]:
    """`Heading:` lines, each followed by indented `Key: value` lines."""
    sections: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for line in text.splitlines():
        if line and not line[0].isspace() and line.rstrip().endswith(":"):
            current = sections.setdefault(line.strip()[:-1], {})
        elif current is not None and line[:1].isspace() and ":" in line:
            key, _, value = line.strip().partition(":")
            if value.strip():
                current[key.strip()] = value.strip()
    return sections


_READERS: dict[str, Callable[[Path | None, Path], Account | None]] = {
    "claude-code": _claude_code,
    "codex": _codex,
    "cursor": _cursor,
    "devin": _devin,
}


def sign_in_records(
    kind: str, *, config_dir: Path | None = None, home: Path | None = None
) -> tuple[Path, ...]:
    """Every file whose change can change who `kind` is signed in as, existing
    or not; empty for a kind with no reader. A consumer asks again when any
    of them is created, changed or removed, which for Devin's `sign_in_query`
    is the difference between one call to its server and one per pass. Only
    their existence and times are a consumer's business: some hold the
    credential.

    Claude Code's are the legacy `.config.json` and the file it falls back to:
    the legacy file winning is a change the fallback file need not show
    (ADR-0027 clause 5). Codex's are its `config.toml` and `auth.json`
    whatever the store: the store setting can move the sign-in on or off
    `auth.json` without the file changing."""
    home = Path.home() if home is None else home
    if kind == "claude-code":
        legacy, modern = _claude_paths(config_dir, home)
        return (legacy, modern)
    if kind == "codex":
        root = _codex_root(config_dir, home)
        return (root / "config.toml", root / "auth.json")
    if kind == "devin":
        return (_devin_data_root(home) / "credentials.toml",)
    if kind == "cursor":
        state_db = _cursor_state_db(home)
        return (
            _cursor_root(config_dir, home) / "cli-config.json",
            state_db,
            Path(f"{state_db}-wal"),
        )
    return ()


def _claude_record(config_dir: Path | None, home: Path) -> Path:
    """Claude Code's configuration file, where Claude Code itself looks: the
    legacy `.config.json` in the configuration directory when it is there, as
    Claude Code reads it first; else inside that directory whenever one is
    named, by `CLAUDE_CONFIG_DIR` or by the caller, even when it names
    `~/.claude`; else `~/.claude.json`."""
    legacy, modern = _claude_paths(config_dir, home)
    return legacy if _exists(legacy) else modern


def _claude_paths(config_dir: Path | None, home: Path) -> tuple[Path, Path]:
    """`(legacy, modern)`: the legacy `.config.json` Claude Code reads first
    when it is there, and the file it reads otherwise. Both are named
    whether or not each exists, so a consumer sees the legacy file appear.
    Named or not is the test for the directory, never whether its path
    equals the default."""
    named = config_dir if config_dir is not None else _named_dir("CLAUDE_CONFIG_DIR")
    root = named if named is not None else home / ".claude"
    # Claude Code names the file `.claude${suffix}.json`, the suffix
    # `-custom-oauth` when `CLAUDE_CODE_CUSTOM_OAUTH_URL` is set and empty in
    # every shipped build otherwise (ADR-0027 clause 3).
    suffix = "-custom-oauth" if os.environ.get("CLAUDE_CODE_CUSTOM_OAUTH_URL") else ""
    modern = (named if named is not None else home) / f".claude{suffix}.json"
    # Claude Code looks for the legacy file in its configuration directory
    # normalised to NFC, and for the other file in the directory as given.
    legacy = Path(unicodedata.normalize("NFC", str(root))) / ".config.json"
    return legacy, modern


def _is_file(path: Path) -> bool:
    """Whether `path` is a file, False where it cannot be told. Before Python
    3.14 `Path.is_file` raises on an untraversable directory, and a probe that
    raises would break `signed_in`'s promise never to. Claude Code's own probe,
    `existsSync`, answers false there too."""
    try:
        return path.is_file()
    except OSError:
        return False


def _exists(path: Path) -> bool:
    """Node's `existsSync`: anything at `path`, a directory included, through
    symlinks; False where it cannot be told. Claude Code chooses its legacy
    file this way, so a directory there is chosen too, and reads as no
    account."""
    try:
        return path.exists()
    except OSError:
        return False


def _codex_record(config_dir: Path | None, home: Path) -> Path | None:
    """`auth.json`, where Codex's configured store can keep the sign-in, else
    None (ADR-0027 clause 5, checked against Codex's auth storage).

    `cli_auth_credentials_store` in Codex's `config.toml` chooses the store.
    `file`, the default, and `auto` use `auth.json`: `auto` tries the keyring
    first, falls back to the file, and deletes the file on every keyring
    save, so a file that is there is the one in use. `keyring`, `ephemeral`
    and any other value keep the sign-in off disk. Only a missing
    `config.toml` leaves the default: Codex's own loader treats that as
    `Ok(None)` and falls back to it, but an existing file it cannot read or
    parse is an error there, not a default, so there is no store to read.
    """
    root = _codex_root(config_dir, home)
    config_path = root / "config.toml"
    try:
        # A missing file leaves the default store. A path that is not a
        # regular file cannot be read, and opening a FIFO would block.
        if not stat.S_ISREG(config_path.stat().st_mode):
            return None
        raw = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        store = "file"
    except (OSError, UnicodeDecodeError):
        return None
    else:
        try:
            config = tomllib.loads(raw)
        except (tomllib.TOMLDecodeError, RecursionError):
            return None
        store = config.get("cli_auth_credentials_store", "file")
    return root / "auth.json" if store in ("file", "auto") else None


def _cursor_root(config_dir: Path | None, home: Path) -> Path:
    """Cursor's configuration root, as its reader resolves it
    (`readers/cursor.py`): `CURSOR_CONFIG_DIR`, else `XDG_CONFIG_HOME/cursor`."""
    if config_dir is not None:
        return config_dir
    named = _named_dir("CURSOR_CONFIG_DIR")
    if named is not None:
        return named
    xdg = _named_dir("XDG_CONFIG_HOME")
    return xdg / "cursor" if xdg is not None else home / ".cursor"


def _cursor_state_db(home: Path) -> Path:
    """The desktop app's state database, under its user data directory as its
    reader resolves it (`readers/cursor.py`): `VSCODE_PORTABLE/user-data`,
    else `VSCODE_APPDATA/Cursor`, else the platform's application data."""
    portable = _named_dir("VSCODE_PORTABLE")
    appdata = _named_dir("VSCODE_APPDATA")
    if portable is not None:
        root = portable / "user-data"
    elif appdata is not None:
        root = appdata / "Cursor"
    elif sys.platform == "darwin":
        root = home / "Library" / "Application Support" / "Cursor"
    else:
        root = (_named_dir("XDG_CONFIG_HOME") or home / ".config") / "Cursor"
    return root / "User" / "globalStorage" / "state.vscdb"


def _codex_root(config_dir: Path | None, home: Path) -> Path:
    return config_dir if config_dir is not None else _env_dir("CODEX_HOME", home / ".codex")


def _named_dir(variable: str) -> Path | None:
    value = os.environ.get(variable)
    return Path(value) if value else None


def _env_dir(variable: str, default: Path) -> Path:
    value = os.environ.get(variable)
    return Path(value) if value else default


def _json(path: Path) -> object:
    """One read of `path` as JSON, or None. One read, so fields used together
    come from the same account even while the agent rewrites the file. None
    for anything that is not readable JSON: an unreadable path, bytes that
    are not UTF-8, text that does not parse, and nesting deep enough to
    exhaust the decoder. A path that is not a regular file is unreadable:
    opening a FIFO would block."""
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None


def _strings(value: object) -> dict[str, str]:
    """The non-empty string fields of a JSON object; empty for anything else."""
    if not isinstance(value, Mapping):
        return {}
    return {str(key): item for key, item in value.items() if isinstance(item, str) and item.strip()}


#: `-_` to `+/`, so a strict standard decoder can read a base64url payload.
_URLSAFE_TO_STANDARD = bytes.maketrans(b"-_", b"+/")


def _token_claims(token: object) -> dict[str, object]:
    """The payload of a JWT, decoded but not verified; empty when malformed.

    Decoded exactly as Codex's own decoder (Rust's `URL_SAFE_NO_PAD`) would:
    no embedded padding, since base64url-no-pad never has any; no character
    outside the base64 alphabet, which Python's own decoder would otherwise
    silently drop; and no non-canonical final symbol, whose unused bits a
    lenient decoder discards instead of rejecting, so two different strings
    would decode to the same claims. Reading past any of these would mean an
    account from a credential Codex itself cannot load.

    The three segments must each be non-empty, as Codex's own
    `decode_jwt_payload` requires: a header, payload or signature missing
    entirely is a shape Codex itself refuses, not one lacking only a payload.
    """
    if not isinstance(token, str):
        return {}
    segments = token.split(".")
    if len(segments) != 3 or not all(segments):
        return {}
    payload = segments[1]
    if "=" in payload:
        return {}
    padded = payload + "=" * (-len(payload) % 4)
    try:
        standard = padded.encode("ascii").translate(_URLSAFE_TO_STANDARD)
        decoded = base64.b64decode(standard, validate=True)
        if base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != payload:
            return {}
        claims = json.loads(decoded)
    except (binascii.Error, ValueError, RecursionError):
        return {}
    return claims if isinstance(claims, dict) else {}
