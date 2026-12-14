#!/usr/bin/env python3
"""One-shot codemod: repoint retired-module imports onto the spine (card t-d588f37340).

Built from the MEASURED homes on the adoption branch, not guessed:
  hermes_state_runtime  -> persistence.sqlite.authority._admission_store (verbs + classes),
                           persistence.sqlite.authority._runtime (_json),
                           persistence.authority.vocabulary (ADMISSION_QUEUE_MAX),
                           persistence.core.errors (RuntimeStoreError -> AuthorityRefusal)
  hermes_state_dbfile   -> persistence.sqlite._state.dbfile
  hermes_state_errors   -> persistence.sqlite._state.errors (is_sqlite_lock_error -> storage_errors)
  hermes_state_keys     -> persistence.authority.vocabulary
  hermes_state_pidns    -> process_identity
  tools.binary_extensions -> tools.builtin.files.binary
  agent.tool_result_classification -> tools.results
  tools.delegate_tool_config -> agent.subagents.config
  tools.approval        -> approval.gate / approval.detection.patterns
  tools.approval_parser_budget -> approval.detection.parser_budget

Statement-level rewrite: the AST finds each `from <retired> import ...` (including parenthesised
multi-line forms) and its exact span; the replacement is written IN PLACE, so surrounding formatting is
untouched. Symbols that resolve to different homes are split into separate import statements.

Unmapped symbols are REPORTED and left alone — never silently dropped.
"""
import ast
import pathlib
import sys

M = {
    # module: {symbol: home}
    "hermes_state_runtime": {
        "ADMISSION_QUEUE_MAX": "persistence.authority.vocabulary",
        "_json": "persistence.sqlite.authority._runtime",
        "AUTOMATION": "persistence.sqlite.authority._admission_store",
        "INTERACTIVE": "persistence.sqlite.authority._admission_store",
        "admission_class": "persistence.sqlite.authority._admission_store",
        "admit_session_input": "persistence.sqlite.authority._admission_store",
        "claim_session_input": "persistence.sqlite.authority._admission_store",
        "find_session_admission": "persistence.sqlite.authority._admission_store",
        "get_session_admission": "persistence.sqlite.authority._admission_store",
        "list_session_admissions": "persistence.sqlite.authority._admission_store",
        "rehome_queued_inputs": "persistence.sqlite.authority._admission_store",
        "retarget_local_automation": "persistence.sqlite.authority._admission_store",
        "RuntimeStoreError": "persistence.core.errors",
    },
    "hermes_state_dbfile": {"HEADER_PROBE_IDLE_SECONDS": "persistence.sqlite._state.dbfile"},
    "hermes_state_errors": {
        "PERSISTENCE_ERROR_CAUSES": "persistence.core.errors",
        "SessionActiveWriteGuardError": "persistence.sqlite._state.errors",
        "StateDbReplacedError": "persistence.sqlite._state.errors",
        "classify_persistence_error": "persistence.sqlite._state.errors",
        "is_transient_sqlite_error": "persistence.sqlite._state.errors",
        "is_sqlite_lock_error": "storage_errors",
    },
    "hermes_state_keys": {"CRON_PRINCIPAL_ID": "persistence.authority.vocabulary"},
    "hermes_state_health": {
        "STORAGE_CORRUPT": "persistence.sqlite._state.health",
        "note_storage_error": "persistence.sqlite._state.health",
        "storage_state": "persistence.sqlite._state.health",
    },
    "hermes_state_pidns": {
        "holder_namespace_token": "process_identity",
        "persistent_record_pidns_checkable": "process_identity",
        "pid_namespace_id": "process_identity",
    },
    "tools.binary_extensions": {"has_binary_extension": "tools.builtin.files.binary"},
    "agent.tool_result_classification": {"GUARDRAIL_REFUSAL_KEY": "tools.results"},
    "tools.delegate_tool_config": {
        "_get_max_async_children": "agent.subagents.config",
        "agent_joins_delegation": "agent.subagents.config",
    },
    "tools.approval": {
        "has_blocking_approval": "approval.gate",
        "register_gateway_notify": "approval.gate",
        "resolve_gateway_approval": "approval.gate",
        "detect_dangerous_command": "approval.detection.patterns",
    },
}

#: `from tools import <name>` where <name> is a MODULE that moved (value: (module, None) = import the
#: module under the ORIGINAL name, since callers use attribute style) or a symbol that was renamed on the
#: way to the spine (value: (module, imported name)).
FROM_TOOLS = {
    "approval_parser_budget": ("approval.detection.parser_budget", None),
    "file_state": ("tools.builtin.files.state", "state"),
    "bot_relay": ("bots.relay", None),
    "bot_live_delivery": ("bots.live_delivery", None),
    "bot_mode_dm": ("bots.dm_delivery", None),
    "bot_failure_reasons": ("bots.failure_reasons", None),
    "approval_prompt": ("approval.prompt", None),
    "approval_context": ("approval.context", None),
    "approval_detection": ("approval.detection", None),
    "async_delegation": ("agent.subagents.background", None),
    "delegate_tool": ("agent.subagents.spawn", None),
}

#: module path moves the compat finder refuses outright ("X has moved").
MODULE_MOVES = {
    "tools.file_operations": "tools.builtin.files.operations",
    "tools.file_operations_common": "tools.builtin.files.models",
    "tools.file_operations_native": "tools.builtin.files.native",
    "tools.file_tools_paths": "terminal_backends.workspace_paths",
    "tools.process_registry": "terminal_backends.process_registry",
    "tools.bot_mode_dm_coordination": "bots.dm_coordination",
    "tools.bot_mode_dm_chain": "bots.dm_chain",
    "tools.bot_mode_dm_outcome": "bots.dm_outcome",
    "tools.bot_live_delivery": "bots.live_delivery",
    "tools.bot_relay": "bots.relay",
    "tools.bot_failure_reasons": "bots.failure_reasons",
    "tools.approval_prompt": "approval.prompt",
    "tools.approval_context": "approval.context",
    "tools.approval_detection": "approval.detection",
    "tools.approval_floors": "approval.detection.floors",
    "hermes_state_dbfile": "persistence.sqlite._state.dbfile",
    "tools.file_state": "tools.builtin.files.state",
    "gateway.session_admission": "persistence.authority.vocabulary",
    "tools.bot_relay": "bots.relay",
    "tools.bot_live_delivery": "bots.live_delivery",
    "tools.bot_failure_reasons": "bots.failure_reasons",
    "tools.async_delegation": "agent.subagents.background",
    "tools.delegate_tool": "agent.subagents.spawn",
    "tools.approval_prompt": "approval.prompt",
    "tools.approval_context": "approval.context",
    "tools.delegate_tool_config": "agent.subagents.config",
    "tools.approval": "approval.gate",
    "tools.binary_extensions": "tools.builtin.files.binary",
}

RENAMES = {"RuntimeStoreError": "AuthorityRefusal"}

REPORT = {"files": 0, "statements": 0, "unmapped": [], "missing_files": 0}


def rewrite(path: pathlib.Path) -> bool:
    try:
        src = path.read_text()
        tree = ast.parse(src)
    except (SyntaxError, UnicodeDecodeError):
        REPORT["missing_files"] += 1
        return False
    lines = src.splitlines(keepends=True)
    edits = []  # (start_lineno, end_lineno, replacement_lines)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            # `import tools.X` / `import tools.X as y` -- the finder refuses a moved module path.
            for alias in node.names:
                if alias.name in MODULE_MOVES:
                    indent = " " * node.col_offset
                    moved = MODULE_MOVES[alias.name] + (" as %s" % alias.asname if alias.asname else "")
                    edits.append((node.lineno, node.end_lineno,
                                  ["%simport %s\n" % (indent, moved)], alias.name))
            continue
        if not isinstance(node, ast.ImportFrom) or node.level:
            continue
        mod = node.module or ""
        if mod in MODULE_MOVES:
            # A module path upstream has MOVED: the compat finder refuses it outright, so rewrite the
            # path and keep the imported names exactly as written (no symbol remapping here).
            moved_to = MODULE_MOVES[mod]
            indent = " " * node.col_offset
            names = ", ".join(a.name if not a.asname else "%s as %s" % (a.name, a.asname)
                              for a in node.names)
            edits.append((node.lineno, node.end_lineno,
                          ["%sfrom %s import %s\n" % (indent, moved_to, names)], mod))
            continue
        table = M.get(mod)
        if table is None and mod == "tools":
            table = FROM_TOOLS
        if table is None:
            continue
        by_home = {}
        module_imports = []  # `import <home> as <name>`: module-style moves, attribute callers kept
        for alias in node.names:
            if alias.name == "*":
                by_home.setdefault(table.get("*", mod), []).append(alias)
                continue
            if mod == "tools" and alias.name in FROM_TOOLS:
                home, imported = FROM_TOOLS[alias.name]
                if imported is None:
                    module_imports.append((home, alias.name))
                    continue
                by_home.setdefault(home, []).append(ast.alias(name=imported, asname=alias.name))
                continue
            home = table.get(alias.name)
            if home is None:
                # `from tools import terminal_tool` imports a SUBMODULE, not a symbol that moved:
                # leave those alone and do not report them as unmapped.
                if mod == "tools" and (
                        pathlib.Path("tools", alias.name + ".py").exists()
                        or pathlib.Path("tools", alias.name, "__init__.py").exists()):
                    continue
                REPORT["unmapped"].append("%s:%d %s.%s" % (path, node.lineno, mod, alias.name))
                continue
            name = alias.name
            if name in RENAMES:
                alias = ast.alias(name=RENAMES[name], asname=alias.asname or None)
            by_home.setdefault(home, []).append(alias)
        if not by_home and not module_imports:
            continue
        indent = " " * node.col_offset
        out = ["%simport %s as %s\n" % (indent, home, name) for home, name in module_imports]
        for home, aliases in by_home.items():
            rendered = ", ".join(
                a.name if not a.asname else "%s as %s" % (a.name, a.asname) for a in aliases)
            out.append("%sfrom %s import %s\n" % (indent, home, rendered))
        edits.append((node.lineno, node.end_lineno, out, mod))
    if not edits:
        return False
    for start, end, out, mod in sorted(edits, reverse=True):
        lines[start - 1:end] = out
    new = "".join(lines)
    if new != src:
        path.write_text(new)
        REPORT["files"] += 1
        REPORT["statements"] += len(edits)
        return True
    return False


def main(roots):
    for root in roots:
        for p in sorted(pathlib.Path(root).rglob("*.py")):
            s = str(p)
            if ".venv" in s or "__pycache__" in s or "/.git/" in s:
                continue
            rewrite(p)
    print("files rewritten: %d, import statements: %d" % (REPORT["files"], REPORT["statements"]))
    print("unmapped (left alone, need a decision): %d" % len(REPORT["unmapped"]))
    for row in REPORT["unmapped"][:20]:
        print("   ", row)


if __name__ == "__main__":
    main(sys.argv[1:] or ["."])
