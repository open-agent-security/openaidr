"""What a tool *is*, and its arguments under one key name — per kind, from tables.

Every kind names its tools its own way: Claude Code's shell is `Bash`, Devin
CLI's is `exec`. A consumer asking *did this session run a command* should not
have to learn every kind's vocabulary, and holding that knowledge is what this
package is for (ADR-0021). The tables below come first. A name a table does not
list is `other` where its agent declared an Agent Client Protocol kind for the
call (`class_of_acp_kind`, ADR-0025): known to be the agent's own, with no
capability claimed. Otherwise it gets no class, never a guessed one. A key a kind does not
record is absent from the canonical arguments, never filled from a neighbour.

`tool_name` and `arguments` are left exactly as recorded beside both.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable, Mapping

#: The closed vocabulary. `mcp` is any call with an MCP server; `script` is a
#: built-in that runs other tools, each of which the agent records as its own
#: call (ADR-0036); `other` is a built-in the table knows and that fits no
#: class above it.
TOOL_CLASSES = frozenset(
    {
        "shell",
        "shell_control",
        "file_read",
        "file_search",
        "file_write",
        "file_edit",
        "web_fetch",
        "web_search",
        "delegate",
        "skill",
        "mcp",
        "script",
        "other",
    }
)

#: The canonical argument keys, by the class that uses them.
CANONICAL_KEYS = frozenset(
    {"command", "path", "content", "new_text", "url", "agent", "skill", "edits"}
)

_CLASS_BY_NAME: dict[str, dict[str, str]] = {
    "claude-code": {
        "Bash": "shell",
        "BashOutput": "shell_control",
        "KillShell": "shell_control",
        "KillBash": "shell_control",
        "Read": "file_read",
        "NotebookRead": "file_read",
        "Grep": "file_search",
        "Glob": "file_search",
        "LS": "file_search",
        "Write": "file_write",
        "Edit": "file_edit",
        "MultiEdit": "file_edit",
        "NotebookEdit": "file_edit",
        "WebFetch": "web_fetch",
        "WebSearch": "web_search",
        "Agent": "delegate",
        "Task": "delegate",
        "Skill": "skill",
        "TodoWrite": "other",
        "ExitPlanMode": "other",
        "AskUserQuestion": "other",
        "SlashCommand": "other",
        "ListMcpResourcesTool": "other",
        "ReadMcpResourceTool": "other",
        # Each seen in a real transcript. `Monitor` runs its `command` as a
        # shell script and streams the output. `TaskOutput` and `TaskStop`
        # reach a background agent as well as a shell, so they are not
        # `shell_control`.
        "Monitor": "shell",
        "TaskOutput": "other",
        "TaskStop": "other",
        "TaskCreate": "other",
        # The task list's other tools, and the self-paced wakeup: each keeps
        # state in the agent and reaches nothing else.
        "TaskUpdate": "other",
        "TaskList": "other",
        "TaskGet": "other",
        "ScheduleWakeup": "other",
        "ToolSearch": "other",
        "EnterPlanMode": "other",
        "SendMessage": "other",
        "ListAgents": "other",
        "SubagentHandback": "other",
        "Artifact": "other",
        "ReportFindings": "other",
        "SendUserFile": "other",
    },
    # Devin CLI 3000.11.3's built-in tool names, as its binary declares them.
    "devin": {
        "exec": "shell",
        "get_output": "shell_control",
        "write_to_process": "shell_control",
        "kill_shell": "shell_control",
        "read": "file_read",
        "notebook_read": "file_read",
        "grep": "file_search",
        "glob": "file_search",
        # Not in the 3000.11.3 schemas this table was first read from, and
        # called in real sessions on the `swe-1-6` models. The binary's own
        # hook matcher groups `find_file_by_name` with `read` and `grep`, and
        # Devin declares both as ACP `search`.
        "find_file_by_name": "file_search",
        "code_search": "file_search",
        "web_search": "web_search",
        "write": "file_write",
        "edit": "file_edit",
        "apply_patch": "file_edit",
        "notebook_edit": "file_edit",
        "webfetch": "web_fetch",
        "run_subagent": "delegate",
        "skill": "skill",
        "read_subagent": "other",
        "todo_write": "other",
        "exit_plan_mode": "other",
        "request_scope": "other",
        "mcp_list_servers": "other",
        "mcp_list_tools": "other",
        "mcp_read_resource": "other",
    },
    # Codex CLI 0.163.0's built-in tools, as the request it sends the model
    # declares them, and the older builds' `shell`, `shell_command` and
    # `local_shell`. Codex has no tool to read, search, write or fetch: it does
    # all four through the shell, so those calls are `shell`.
    "codex": {
        # Code Mode's cell: JavaScript whose nested tool calls Codex dispatches
        # and records one by one, each with its own completion item (ADR-0036).
        "exec": "script",
        "exec_command": "shell",
        "shell": "shell",
        "shell_command": "shell",
        "local_shell": "shell",
        "write_stdin": "shell_control",
        "view_image": "file_read",
        "apply_patch": "file_edit",
        "web_search": "web_search",
        "spawn_agent": "delegate",
        # These reach an agent that already exists, as Claude Code's
        # `SendMessage` and Devin's `read_subagent` do: Multi-Agent V1's and
        # V2's (`CollabAgentTool`, `protocol/src/items.rs`).
        "send_input": "other",
        "resume_agent": "other",
        "wait_agent": "other",
        "close_agent": "other",
        "send_message": "other",
        "followup_task": "other",
        "interrupt_agent": "other",
        "list_agents": "other",
        "tool_search": "other",
        "update_plan": "other",
        "request_user_input": "other",
        "list_mcp_resources": "other",
        "list_mcp_resource_templates": "other",
        "read_mcp_resource": "other",
        "get_goal": "other",
        "create_goal": "other",
        "update_goal": "other",
        "image_generation": "other",
        "sleep": "other",
    },
    # The Cursor CLI's model-facing tools, as the request 2026.10.19 sends the
    # model declares them. They differ by model family: `gpt-5.5` gets
    # `ReadFile`, `rg`, `ApplyPatch` and `Subagent`, `claude-sonnet-4-5` gets
    # `Read`, `Grep`, `Write`, `StrReplace` and `Task`. Both spellings are here.
    # `CallMcpTool` names its own server and tool, so the reader gives it an
    # MCP server and it is `mcp` above any table.
    "cursor": {
        "Shell": "shell",
        "AwaitShell": "shell_control",
        "WriteShellStdin": "shell_control",
        "ReadFile": "file_read",
        "Read": "file_read",
        "Glob": "file_search",
        "rg": "file_search",
        "Grep": "file_search",
        "LS": "file_search",
        "Write": "file_write",
        "Delete": "file_write",
        "StrReplace": "file_edit",
        "ApplyPatch": "file_edit",
        "EditNotebook": "file_edit",
        "WebSearch": "web_search",
        "WebFetch": "web_fetch",
        "Fetch": "web_fetch",
        "Subagent": "delegate",
        "Task": "delegate",
        "TodoWrite": "other",
        "AskQuestion": "other",
        "SwitchMode": "other",
        "CreatePlan": "other",
        "GetMcpTools": "other",
        "FetchMcpResource": "other",
        "ListMcpResources": "other",
        "GenerateImage": "other",
    },
    # Pi's built-in tools, as `@mariozechner/pi-coding-agent` 0.73 declares
    # them. `read`, `bash`, `edit` and `write` are on by default; `grep`,
    # `find` and `ls` are on with `--tools`. From 0.99, `powershell` is the
    # shell on Windows, `codemode` runs a script whose calls Pi records on its
    # result (ADR-0036), and the MCP tools name no server in their own name.
    "pi": {
        "bash": "shell",
        "powershell": "shell",
        "read": "file_read",
        "grep": "file_search",
        "find": "file_search",
        "ls": "file_search",
        "write": "file_write",
        "edit": "file_edit",
        "codemode": "script",
        "tool_search": "other",
        "list_mcp_resources": "other",
        "list_mcp_resource_templates": "other",
        "read_mcp_resource": "other",
    },
    # OpenCode 1.19.5's built-in tools (`packages/opencode/src/tool/`). The
    # shell is `bash` on every platform, kept for its plugins. `list` and
    # `todoread` are older builds' names. `execute` is its experimental code
    # mode. `invalid` answers a call to a tool that does not exist.
    "opencode": {
        "bash": "shell",
        "read": "file_read",
        "glob": "file_search",
        "grep": "file_search",
        "list": "file_search",
        "write": "file_write",
        "edit": "file_edit",
        "apply_patch": "file_edit",
        "webfetch": "web_fetch",
        "websearch": "web_search",
        "task": "delegate",
        "skill": "skill",
        "execute": "script",
        "todowrite": "other",
        "todoread": "other",
        "question": "other",
        "lsp": "other",
        "plan_exit": "other",
        "invalid": "other",
        "list_mcp_resources": "other",
        "list_mcp_resource_templates": "other",
        "read_mcp_resource": "other",
    },
}

#: `(canonical key, recorded key)` pairs per tool, in preference order. Only
#: keys the kind is known to record: Claude Code's from its transcripts, Devin
#: CLI's from the input schemas its binary declares. A tool absent here has no
#: canonical arguments yet, which is the honest answer for a schema not seen.
_ARGUMENT_KEYS: dict[str, dict[str, tuple[tuple[str, str], ...]]] = {
    "claude-code": {
        "Bash": (("command", "command"),),
        "Monitor": (("command", "command"),),
        "Read": (("path", "file_path"),),
        "NotebookRead": (("path", "notebook_path"),),
        "Grep": (("path", "path"),),
        "Glob": (("path", "path"),),
        "Write": (("path", "file_path"), ("content", "content")),
        "Edit": (("path", "file_path"), ("new_text", "new_string")),
        "MultiEdit": (("path", "file_path"),),
        "NotebookEdit": (("path", "notebook_path"), ("new_text", "new_source")),
        "WebFetch": (("url", "url"),),
        "Agent": (("agent", "subagent_type"),),
        "Task": (("agent", "subagent_type"),),
        "Skill": (("skill", "skill"),),
    },
    "devin": {
        "exec": (("command", "command"),),
        "read": (("path", "file_path"),),
        "notebook_read": (("path", "notebook_path"),),
        "notebook_edit": (("path", "notebook_path"),),
        "write": (("path", "file_path"), ("content", "content")),
        "edit": (("path", "file_path"), ("new_text", "new_string")),
        "webfetch": (("url", "url"),),
        # The profile a sub-agent runs with, as a recorded 3000.11.3 call holds
        # it: `{"title", "task", "profile", "is_background"}`.
        "run_subagent": (("agent", "profile"),),
        # The skill tool's one input is the skill's name; the binary does not
        # say which of these two spellings it serialises, and under this tool
        # either one can only hold that name.
        "skill": (("skill", "skill"), ("skill", "name")),
    },
    "codex": {
        # The script as the model wrote it. Codex runs it as `bash -lc <cmd>`,
        # and the wrapper is Codex's, not the command.
        "exec_command": (("command", "cmd"),),
        "shell_command": (("command", "command"),),
        "view_image": (("path", "path"),),
        "spawn_agent": (("agent", "agent_type"),),
    },
    # The keys the Cursor CLI's tool schemas declare, as the probe's calls
    # recorded them.
    "cursor": {
        "Shell": (("command", "command"),),
        "ReadFile": (("path", "path"),),
        "Read": (("path", "path"),),
        "Glob": (("path", "target_directory"),),
        "rg": (("path", "path"),),
        "Grep": (("path", "path"),),
        "Write": (("path", "path"), ("content", "contents")),
        "Delete": (("path", "path"),),
        "StrReplace": (("path", "path"), ("new_text", "new_string")),
        "EditNotebook": (("path", "target_notebook"), ("new_text", "new_string")),
        "WebFetch": (("url", "url"),),
        "Fetch": (("url", "url"),),
        "Subagent": (("agent", "subagent_type"),),
        "Task": (("agent", "subagent_type"),),
    },
    # The keys Pi's tool schemas declare, 0.73 to 1.5.
    "pi": {
        "bash": (("command", "command"),),
        "powershell": (("command", "command"),),
        "read": (("path", "path"),),
        "grep": (("path", "path"),),
        "find": (("path", "path"),),
        "ls": (("path", "path"),),
        "write": (("path", "path"), ("content", "content")),
        "edit": (("path", "path"),),
    },
    # The keys OpenCode 1.19.5's tool schemas declare.
    "opencode": {
        "bash": (("command", "command"),),
        "read": (("path", "filePath"),),
        "glob": (("path", "path"),),
        "grep": (("path", "path"),),
        "list": (("path", "path"),),
        "write": (("path", "filePath"), ("content", "content")),
        "edit": (("path", "filePath"), ("new_text", "newString")),
        "webfetch": (("url", "url"),),
        "task": (("agent", "subagent_type"),),
        "skill": (("skill", "name"),),
    },
}

#: Shells whose `-c` script is the command a person would read, not the shell.
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish"})

#: A file section of Codex's `apply_patch` grammar.
_PATCH_FILE = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+?)\s*$")
_PATCH_MOVE = re.compile(r"^\*\*\* Move to: (.+?)\s*$")


def _argv_command(arguments: Mapping[str, object]) -> dict[str, object]:
    """`command` for a tool that records an argv: the script of `bash -lc
    <script>` and the like, else the argv joined as a shell would read it."""
    argv = arguments.get("command")
    if isinstance(argv, str):
        return {"command": argv}
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        return {}
    flag = argv[1] if len(argv) == 3 else ""
    if (
        argv[0].rsplit("/", 1)[-1] in _SHELLS
        and flag.startswith("-")
        and not flag.startswith("--")
        and "c" in flag
    ):
        return {"command": argv[2]}
    return {"command": shlex.join(argv)}


def _patch_edits(arguments: Mapping[str, object]) -> dict[str, object]:
    """`edits`, one `{path, kind, old_text, new_text}` per file a patch touches,
    with `old_text` its removed lines and `new_text` its added lines. A patch to
    one file also gets `path` and `new_text`, the keys a single-file edit has
    everywhere else.

    From the patch's own grammar when the call recorded it (`input`), else from
    the per-file changes Codex recorded when it applied one (`changes`).
    """
    patch = arguments.get("input")
    changes = arguments.get("changes")
    if isinstance(patch, str):
        edits = _parse_patch(patch)
    elif isinstance(changes, Mapping):
        edits = _changed_files(changes)
    else:
        return {}
    if not edits:
        return {}
    found: dict[str, object] = {"edits": edits}
    if len(edits) == 1:
        found["path"] = edits[0]["path"]
        found["new_text"] = edits[0]["new_text"]
    return found


def _parse_patch(text: str) -> list[dict[str, str]]:
    files: list[tuple[list[str], list[str], list[str]]] = []
    current: tuple[list[str], list[str], list[str]] | None = None
    for line in text.splitlines():
        section = _PATCH_FILE.match(line)
        if section is not None:
            current = ([section.group(2), section.group(1).lower()], [], [])
            files.append(current)
            continue
        moved = _PATCH_MOVE.match(line)
        if moved is not None and current is not None:
            # The file ends up at the new path; that is where the text lands.
            current[0][0] = moved.group(1)
            continue
        if current is not None and line.startswith("+"):
            current[1].append(line[1:])
        elif current is not None and line.startswith("-") and current[0][1] == "update":
            current[2].append(line[1:])
    edits: list[dict[str, str]] = []
    for head, added, removed in files:
        edit = {"path": head[0], "kind": head[1], "new_text": "\n".join(added)}
        # An added file removed nothing. A deleted file's section holds no
        # lines in the grammar, so what it removed is not in the call.
        if head[1] == "add":
            edit["old_text"] = ""
        elif head[1] == "update":
            edit["old_text"] = "\n".join(removed)
        edits.append(edit)
    return edits


def _changed_files(changes: Mapping[object, object]) -> list[dict[str, str]]:
    edits: list[dict[str, str]] = []
    for path, change in changes.items():
        if not isinstance(path, str) or not isinstance(change, Mapping):
            continue
        kind = change.get("type")
        if kind not in ("add", "update", "delete"):
            continue
        old_text: str | None = None
        if kind == "add":
            content = change.get("content")
            new_text = content if isinstance(content, str) else ""
            old_text = ""
        else:
            diff = change.get("unified_diff")
            if isinstance(diff, str):
                body = diff.splitlines()
                # Only the diff's own "--- a" / "+++ b" header is excluded, by
                # position: an added line that itself starts with "++" (e.g.
                # "++counter;") is content, not a second header, and a removed
                # line that starts with "--" is content in the same way.
                if len(body) >= 2 and body[0].startswith("--- ") and body[1].startswith("+++ "):
                    body = body[2:]
                new_text = "\n".join(line[1:] for line in body if line.startswith("+"))
                old_text = "\n".join(line[1:] for line in body if line.startswith("-"))
            else:
                new_text = ""
            # Codex records a deleted file's content (`FileChange::Delete`).
            content = change.get("content")
            if kind == "delete" and isinstance(content, str):
                old_text = content
        moved = change.get("move_path")
        edit = {
            "path": moved if isinstance(moved, str) and moved else path,
            "kind": kind,
            "new_text": new_text,
        }
        if old_text is not None:
            edit["old_text"] = old_text
        edits.append(edit)
    return edits


def _edit(path: str, old: object, new: object, *, empty_old_adds: bool) -> dict[str, str]:
    """One string replacement as an `edits` entry. A text the call did not
    record is absent. `empty_old_adds` is for a tool whose own code treats an
    empty `old_string` as creating the file."""
    kind = "add" if empty_old_adds and old == "" else "update"
    edit = {"path": path, "kind": kind}
    if isinstance(old, str):
        edit["old_text"] = old
    if isinstance(new, str):
        edit["new_text"] = new
    return edit


def _replacement(
    path_key: str,
    *,
    empty_old_adds: bool = False,
    old_key: str = "old_string",
    new_key: str = "new_string",
) -> Callable[[Mapping[str, object]], dict[str, object]]:
    """`edits` for a tool that records one old text and one new text."""

    def derive(arguments: Mapping[str, object]) -> dict[str, object]:
        path = arguments.get(path_key)
        if not isinstance(path, str):
            return {}
        old, new = arguments.get(old_key), arguments.get(new_key)
        if not isinstance(old, str) and not isinstance(new, str):
            return {}
        return {"edits": [_edit(path, old, new, empty_old_adds=empty_old_adds)]}

    return derive


def _multi_edit(arguments: Mapping[str, object]) -> dict[str, object]:
    """`edits`, one per hunk of Claude Code's `MultiEdit`, and `new_text`, the
    hunks' added text joined, the key a single edit has everywhere else."""
    path, hunks = arguments.get("file_path"), arguments.get("edits")
    if not isinstance(path, str) or not isinstance(hunks, list):
        return {}
    recorded = [hunk for hunk in hunks if isinstance(hunk, Mapping)]
    if not recorded:
        return {}
    found: dict[str, object] = {
        "edits": [
            _edit(path, hunk.get("old_string"), hunk.get("new_string"), empty_old_adds=True)
            for hunk in recorded
        ]
    }
    added = [hunk.get("new_string") for hunk in recorded]
    if all(isinstance(text, str) for text in added):
        found["new_text"] = "\n".join(text for text in added if isinstance(text, str))
    return found


def _notebook_edit(arguments: Mapping[str, object]) -> dict[str, object]:
    """`edits` for Claude Code's `NotebookEdit`. Its input holds no old source,
    so no `old_text`. The notebook must already exist, so the file is updated.
    A cell deletion adds nothing: Claude Code ignores `new_source` for it."""
    path = arguments.get("notebook_path")
    if not isinstance(path, str):
        return {}
    edit = {"path": path, "kind": "update"}
    source = arguments.get("new_source")
    if arguments.get("edit_mode") == "delete":
        edit["new_text"] = ""
    elif isinstance(source, str):
        edit["new_text"] = source
    return {"edits": [edit]}


def _pi_edit(arguments: Mapping[str, object]) -> dict[str, object]:
    """`edits` for Pi's `edit`: one entry per `edits[]` replacement, and the
    legacy top-level `oldText`/`newText` pair Pi still accepts, appended last as
    Pi's own `prepareEditArguments` appends it. `new_text` joins the new texts.
    Pi also repairs `edits` sent as a JSON string or as one bare object before
    the call runs, and the recorded arguments are the model's, so both are read."""
    path = arguments.get("path")
    if not isinstance(path, str):
        return {}
    hunks = arguments.get("edits")
    if isinstance(hunks, str):
        try:
            hunks = json.loads(hunks)
        except (ValueError, RecursionError):
            hunks = None
    if isinstance(hunks, Mapping):
        hunks = [hunks]
    recorded = [h for h in hunks if isinstance(h, Mapping)] if isinstance(hunks, list) else []
    if isinstance(arguments.get("oldText"), str) or isinstance(arguments.get("newText"), str):
        recorded.append({"oldText": arguments.get("oldText"), "newText": arguments.get("newText")})
    if not recorded:
        return {}
    found: dict[str, object] = {
        "edits": [
            _edit(path, h.get("oldText"), h.get("newText"), empty_old_adds=False) for h in recorded
        ]
    }
    added = [h.get("newText") for h in recorded]
    if all(isinstance(text, str) for text in added):
        found["new_text"] = "\n".join(text for text in added if isinstance(text, str))
    return found


def _default_role(arguments: Mapping[str, object]) -> dict[str, object]:
    """Codex runs a sub-agent with no `agent_type` as its `default` role
    (`DEFAULT_ROLE_NAME`), so that is the agent a bare spawn names."""
    role = arguments.get("agent_type")
    return {} if isinstance(role, str) and role.strip() else {"agent": "default"}


#: Canonical arguments a table of keys cannot express, per kind and tool. Each
#: reads only the call's recorded arguments.
_DERIVED: dict[str, dict[str, Callable[[Mapping[str, object]], dict[str, object]]]] = {
    "claude-code": {
        "Edit": _replacement("file_path", empty_old_adds=True),
        "MultiEdit": _multi_edit,
        "NotebookEdit": _notebook_edit,
    },
    "devin": {
        "edit": _replacement("file_path"),
    },
    "codex": {
        "shell": _argv_command,
        "local_shell": _argv_command,
        "apply_patch": _patch_edits,
        "spawn_agent": _default_role,
    },
    # Cursor's `ApplyPatch` takes Codex's patch grammar under `patch`.
    "cursor": {
        "ApplyPatch": lambda arguments: _patch_edits({"input": arguments.get("patch")}),
        "StrReplace": _replacement("path"),
    },
    "pi": {
        "edit": _pi_edit,
    },
    # OpenCode's `apply_patch` takes Codex's patch grammar under `patchText`.
    # Its `edit` creates a file from an empty `oldString` when none exists.
    "opencode": {
        "edit": _replacement(
            "filePath", empty_old_adds=True, old_key="oldString", new_key="newString"
        ),
        "apply_patch": lambda arguments: _patch_edits({"input": arguments.get("patchText")}),
    },
}


def tool_class(agent_kind: str | None, tool_name: str, mcp_server: str | None) -> str | None:
    """The class of one call, or None where the kind's table does not know it."""
    if mcp_server is not None:
        return "mcp"
    table = _CLASS_BY_NAME.get(agent_kind or "")
    if table is None:
        return None
    return table.get(tool_name)


#: The Agent Client Protocol's tool kinds (`ToolKind`, schema v1), one of which
#: an agent speaking ACP declares for each call. A call the table above does not
#: name falls back to its declared kind (ADR-0025), and the kind says one thing:
#: the call is the agent's own built-in. ACP defines kinds so a client can pick
#: an icon, and its definitions span "files or data", "commands or code" and
#: "external data", so none says what a tool touched. A capability comes only
#: from the table.
ACP_TOOL_KINDS = frozenset(
    {
        "read",
        "edit",
        "delete",
        "move",
        "search",
        "execute",
        "think",
        "fetch",
        "switch_mode",
        "other",
    }
)


def class_of_acp_kind(kind: object) -> str | None:
    """`other` for any kind ACP defines, None for anything else."""
    return "other" if isinstance(kind, str) and kind in ACP_TOOL_KINDS else None


def canonical_arguments(
    agent_kind: str | None,
    tool_name: str,
    mcp_server: str | None,
    arguments: Mapping[str, object],
) -> dict[str, object]:
    """The call's arguments under canonical keys, holding only what was recorded."""
    if mcp_server is not None:
        return {}
    keys = _ARGUMENT_KEYS.get(agent_kind or "", {}).get(tool_name, ())
    found: dict[str, object] = {}
    for canonical, recorded in keys:
        if canonical not in found and recorded in arguments:
            found[canonical] = arguments[recorded]
    derive = _DERIVED.get(agent_kind or "", {}).get(tool_name)
    if derive is not None:
        for canonical, value in derive(arguments).items():
            found.setdefault(canonical, value)
    return found
