"""Bounded, approval-first workspace tools."""

from contextlib import ExitStack, contextmanager, nullcontext
import copy
import difflib
from functools import lru_cache
import hashlib
import io
from itertools import chain
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import selectors
import signal
import stat
import subprocess
import sys
import time
import uuid

from .config import MODEL_COMMAND_ERROR, TOOL_NAMES, redact, terminal_text
from .check_failures import complete_output
from .command_launch import CommandNotStarted, MissingExecutable
from .command_sandbox import Launch, Sandbox
from .changes import ChangeError, ChangeHistory, unpack
from .filesystem import Directory, is_link
from .index import SymbolIndex, language_for
from .instructions import InstructionError, ProjectInstructions
from .planning import TaskPlan, validate_plan
from .revisions import MAX_RESUME_READS, READ_ID_PATTERN, ReadVersions, command_settled, valid_read_id
from .map_selection import MAX_MAP_SOURCE_LINES, MapSelection, encoded_size, match_score, nearby_symbols, source_windows
from .task_map import TaskMap
from .policy import FilePolicy, command_environment
from .output import CommandOutput, SampledCommandOutput
from .command_logs import BackgroundLog, CommandLogs, LogCapture
from .questions import answer_result, validate_questions
from .read_budget import ReadBudget
from .skills import Skills
from .mcp import McpManager
from .mcp_process import StdioApprovalExpired, StdioPreparation, finish_session, poll_unreaped
from .web_fetch import WebFetcher
from .jobs import Jobs
from .lsp import LanguageServers
from .lsp_client import LspError
from .edit_match import failure_details, proposal_position, with_edit_failure
from .edit_batch import MAX_BATCH_FILES, EditPreview, digest, preflight
from .line_edits import DuplicateBOM, LineEndingFailure, argument_error as line_argument_error, replace_lines, validate_edits
from .line_patch import PatchFailure, parse_edits
from .text_tail import MAX_TAIL_LINES, tail_page
from .file_selector import FileSelector
from .grep_arguments import ContextSides, grep_arguments
from .search import (MAX_MATCH_SYMBOL_BYTES, MAX_MATCH_SYMBOLS, MAX_SEARCH_CONTEXT, MAX_SEARCH_WINDOW_FILES,
                     MAX_WINDOW_MATCHES, WINDOW_MODES, RegexBudgetExceeded, RegexMatcher, SharedSearchContext,
                     declarations_for_hits,
                     enclosing_symbol, match_byte_offset, match_symbols, match_window_prefixes, matching_lines,
                     normalize_read_ranges, ranges_before_eof, read_window_arguments, search_pages, window_reader)
from .syntax import IndexUnavailable, first_parse_error
from .image_reads import ImageReadResult, read_image
from .file_glob import discover as discover_files
from .path_suggestions import suggest_paths, visible_path

MAX_FILE = 512 * 1024
MAX_READ = 8 * 1024 * 1024
MAX_EDITS = 32
MAX_SEARCH_WINDOW_BYTES = 4096
MAX_SYMBOL_WINDOW_BYTES = 16384
MAX_MAP_SOURCE_FILES = 4
MAX_CHECK_READ_VERSIONS = 16
DIRECTORY_GUIDANCE = "For optional directory arguments, omit the field or use '.' for the selected workspace; paths in argv do not define cwd."
FILE_PAGE_BUDGET_ERROR = "request budget cannot fit the file result; request fewer lines or use byte pages"
SEARCH_RESULT_BUDGET_ERROR = "request budget cannot fit the search result; narrow the path, limit or context"
DISCOVERY_RESULT_BUDGET_ERROR = "request budget cannot fit the discovery result; narrow the path or query"
DISCOVERY_RESULT_FIELDS = {"list_files": "entries", "glob": "files", "project_map": "files"}
_MISSING = object()
SKIP_DIRS = {"node_modules", ".venv", "__pycache__"}


def skip_directory(name):
    return name in SKIP_DIRS or name.startswith(".venv-")


def schema(name, description, properties, required=()):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties,
                           "required": list(required), "additionalProperties": False}}}


STRING = {"type": "string"}
REPLACEMENTS_SCHEMA = {
    "type": "array", "minItems": 1, "maxItems": MAX_EDITS,
    "items": {"type": "object", "properties": {"old": STRING, "new": STRING},
              "required": ["old", "new"], "additionalProperties": False},
}
LINE_EDITS_SCHEMA = {
    "type": "array", "minItems": 1, "maxItems": MAX_EDITS,
    "items": {"type": "object", "properties": {
        "start_line": {"type": "integer", "minimum": 1, "maximum": 1000000},
        "end_line": {"type": "integer", "minimum": 0, "maximum": 1000000},
        "new": STRING, "lines": {"type": "array", "items": STRING}},
        "required": ["start_line", "end_line"], "additionalProperties": False},
}
COMMAND_PLATFORM = {"win32": "Windows", "darwin": "macOS", "linux": "Linux"}.get(sys.platform, "POSIX")
GREP_SYMBOL_HELP = ". symbols: enclosing code"
TOOL_SCHEMAS = [
    schema("list_files", "One dir, no links/private paths.",
           {"path": STRING}),
    schema("glob", "Case-sensitive. Basename any depth, ** dirs. See flags.",
           {"pattern": STRING, "path": STRING,
            "hidden": {"type": "boolean"}, "limit": {"type": "integer"}}, ["pattern"]),
    schema("read_file", "offset=-N tail. ranges=[[a,b]],clip_eof,range_complete. cursor=start/end",
           {"path": STRING, "offset": {"type": "integer", "minimum": -MAX_TAIL_LINES, "maximum": 1000000},
            "limit": {"type": "integer", "minimum": 1, "maximum": 10000}, "line_numbers": {"type": "boolean"},
            "ranges": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
            "clip_eof": {"type": "boolean"},
            "cursor": {"type": "string", "maxLength": 80},
            "symbol": {"type": "string", "minLength": 1, "maxLength": 1024},
            "symbol_line": {"type": "integer", "minimum": 1, "maximum": 1000000}, "image": {"type": "boolean"}}, ["path"]),
    schema("grep", "RE2 ASCII \\w/\\d/\\b; no lookaround/backrefs; simple folding; literal=true; physical CR/LF; timed_out"
           + GREP_SYMBOL_HELP,
           {"pattern": STRING, "path": STRING, "glob": STRING,
            "ignore_case": {"type": "boolean"}, "literal": {"type": "boolean"},
            "context": {"type": "integer", "minimum": 0, "maximum": MAX_SEARCH_CONTEXT},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
            "matches_per_file": {"type": "integer", "minimum": 1, "maximum": 1000},
            "cursor": STRING,
            "output_mode": {"enum": ["content", "files", "count", "read", *WINDOW_MODES]}}, ["pattern"]),
    schema("project_map", "Syntactic calls, versioned source.",
           {"path": STRING, "query": {"type": "string", "minLength": 1, "maxLength": 256},
            "include_calls": {"type": "boolean"}, "include_source": {"type": "boolean"}}),
    schema("edit_file", "Unique old/new or edits[]. Pin read_id. Create with old='', no ID. Full diff approval.",
           {"path": STRING, "old": STRING, "new": STRING, "read_id": STRING, "edits": REPLACEMENTS_SCHEMA},
           ["path"]),
    schema("edit_lines", "1-based incl. Insert end=start-1. lines[] adds EOL. new needs EOL midfile. Or @@ patch.",
           {"path": STRING, "read_id": {"type": "string", "pattern": READ_ID_PATTERN, "maxLength": 64},
            "edits": LINE_EDITS_SCHEMA, "patch": STRING}, ["path", "read_id"]),
    schema("update_plan", "<=1 in_progress. [] clears. No approval or proof.",
           {"plan": {"type": "array", "maxItems": 16, "items": {"type": "object", "properties": {
               "step": {"type": "string", "minLength": 1, "maxLength": 256},
               "status": {"enum": ["pending", "in_progress", "completed"]}},
               "required": ["step", "status"], "additionalProperties": False}},
            "explanation": {"type": "string", "maxLength": 512}}, ["plan"]),
    schema("file_action", "mkdir; delete/move UTF-8 <=512KiB with read_id. No overwrite/recursive delete. Move asks twice, may leave both.",
           {"action": {"enum": ["mkdir", "delete", "move"]}, "path": STRING, "destination": STRING,
            "read_id": STRING}, ["action", "path"]),
    schema("run", f"{COMMAND_PLATFORM} argv, no shell. NOT sandboxed.",
           {"argv": {"type": "array", "items": STRING, "minItems": 1}, "cwd": STRING,
            "timeout": {"type": "number", "exclusiveMinimum": 0, "maximum": 120},
            "backup": {"type": "array", "items": STRING}}, ["argv"]),
]
GIT_STATUS_SCHEMA = schema("git_status", "Approved Git status by literal path. Index/worktree codes; ?? untracked. No authorship inference.",
                           {"path": STRING, "limit": {"type": "integer", "minimum": 1, "maximum": 512}})
GIT_DIFF_SCHEMA = schema("git_diff", "Approved single-file patch. staged=true: HEAD to index. For conflicts use side instead: index stage to working file. Continue with same options, snapshot and next_offset.",
                         {"path": STRING, "staged": {"type": "boolean"}, "side": {"type": "string", "enum": ["base", "ours", "theirs"]},
                          "offset": {"type": "integer", "minimum": 0},
                          "snapshot": {"type": "string", "pattern": "^[0-9a-f]{64}$"}}, ["path"])
def _field_error(name):
    """Explain rejected keyword binding with public fields only. Do not infer a call."""
    advice = {
        "grep": "Use context for surrounding lines and limit for matches.",
        "read_file": "Use offset and limit, or ranges=[[start,end]].",
        "edit_file": "Use a unique old/new pair or an edits array.",
        "run": "Use argv as a list of strings. No shell.",
        "run_check": "Use index for a configured check.",
        "search": "Use query, path, context and limit.",
    }
    parameters = next((t["function"]["parameters"] for t in TOOL_SCHEMAS if t["function"]["name"] == name), None)
    detail = advice.get(name, "")
    if parameters:
        required = parameters["required"]
        missing = " Supply " + ", ".join(required) + "." if required else ""
        fields = ", ".join(parameters["properties"])
        detail = (f"Use {fields}.{missing} " + detail).strip()
    error = f"Invalid {name} fields. " + (detail or "Check the offered schema and submit a new call.")
    return {"error": error[:205], "argument_issue": "fields"}


# A compact definition can refer to edit_lines because both are offered together.
def _patch_files_schema(*, compact):
    if compact:
        description = "One of edits (edit_lines), replacements (old/new) or patch per file. Approve each. "
        edits = {**LINE_EDITS_SCHEMA, "items": {"type": "object"}}
        replacements = edits
        identity = STRING
    else:
        description = ("Use one entry per path in files[]. Choose edits[], replacements[] (unique old/new), or patch. "
                       "1-based inclusive. Use lines[] without line endings or new with original line endings. "
                       "Preflight all, approve each. ")
        edits = LINE_EDITS_SCHEMA
        replacements = REPLACEMENTS_SCHEMA
        identity = {"type": "string", "pattern": READ_ID_PATTERN, "maxLength": 64}
    description += "@@ needs unique old lines.\n@@\n-old\n+new\n@@\n existing\n+added"
    item = {"type": "object", "required": ["path", "read_id"], "additionalProperties": False,
            "properties": {"path": STRING, "read_id": identity, "patch": STRING, "edits": edits,
                           "replacements": replacements}}
    return schema("patch_files", description,
                  {"files": {"type": "array", "minItems": 1, "maxItems": MAX_BATCH_FILES, "items": item}}, ["files"])


COMPACT_PATCH_FILES_SCHEMA = _patch_files_schema(compact=True)
PATCH_FILES_SCHEMA = _patch_files_schema(compact=False)


def configured_schema(config, template):
    """Keep the main agent and scoped investigations on the same search modes."""
    result = copy.deepcopy(template)
    function = result["function"]
    if function["name"] == "edit_file" and not (config.tool_enabled("edit_lines") and config.tool_enabled("read_file")):
        function["parameters"]["properties"].pop("read_id", None)
        function["description"] = "Unique old/new (old='' creates) or edits on original. Full diff approval."
    if function["name"] == "grep":
        modes = function["parameters"]["properties"]["output_mode"]["enum"]
        if not config.tool_enabled("read_file"):
            modes[:] = ["content", "files", "count"]
        elif not config.tool_enabled("project_map"):
            modes.remove("symbols")
        if "symbols" not in modes:
            function["description"] = function["description"].removesuffix(GREP_SYMBOL_HELP)
    return result


class ToolError(Exception):
    pass


class _RangeOutputLimit(ToolError):
    """The requested source result does not fit its output or wire budget."""


class _ReadPastEnd(ToolError):
    """A validated text file has fewer lines than the requested offset."""


class _WorkspacePathMissing(FileNotFoundError):
    def __init__(self, directory_parts):
        super().__init__("Workspace path not found.")
        self.directory_parts = directory_parts


def protected(name):
    return name == ".git" or name == ".env" or name.startswith(".env.")


class Tools:
    def __init__(self, config, approve, cancel_event=None, emit_output=None, history=None, *, ask=None,
                 review_line_endings=False):
        self.config, self.approve = config, approve
        self.review_line_endings = review_line_endings is True
        self._conversation_version = 0
        self.cancel_event = cancel_event
        self.ask = ask
        self.root = Directory(config.workdir)
        self.history = history or ChangeHistory(config)
        self.policy = FilePolicy(self.root, (config.config_path, *config.config_paths), config.excluded_paths)
        self.index = SymbolIndex()
        self.plan = TaskPlan()
        self.read_versions = ReadVersions()
        self.logs = CommandLogs(config, self._check_cancelled)
        self._edit_preview = False
        self._edit_batch = None
        self._action_observer = None
        self._api_reviews = None
        self._format_history = None
        self._check_output = None
        self._patch_superseded = None
        self._page_wire_budget = (None, None)
        self._map_task = None
        self.emit_output = emit_output
        self.instructions = ProjectInstructions(self._read_instruction, self._check_cancelled,
                                                config.project_instructions, config.instruction_files)
        self.skills = Skills(config, self.root.ensure_open, self._check_cancelled, self.policy)
        self.mcp_manager = McpManager(config, self._check_mcp, self.request_approval, self._prepare_stdio_process)
        self.web = WebFetcher(config, self._check_mcp, self.request_approval)
        self.jobs = Jobs(config, self._check_mcp)
        self.lsp_manager = LanguageServers(config, self._check_mcp, self.request_approval, self._prepare_stdio_process,
                                           self._lsp_document, self._lsp_rename, self._lsp_code_action, self._lsp_format)
        self._jobs_revision = self.jobs.revision

    def _check_mcp(self):
        self.root.ensure_open()
        self._check_cancelled()

    @contextmanager
    def _prepare_stdio_process(self, server):
        self._check_mcp()
        config, version = self.config, self._conversation_version
        parts = self._parts(server.cwd)
        if any(secret in arg for secret in config.credential_secrets for arg in server.command):
            raise ToolError("stdio argv cannot contain configured credentials; use declared environment references")
        with ExitStack() as directories:
            directory, chain = directories.enter_context(self._command_directory(parts))
            rules = self.instructions.prepare_action(parts)

            def check_policy():
                self._check_mcp()
                if self.config is not config or self._conversation_version != version:
                    raise StdioApprovalExpired("stdio owner or policy changed; request fresh approval")
                try:
                    self._parts(server.cwd)
                except (OSError, ToolError, ValueError):
                    raise StdioApprovalExpired("stdio working directory is no longer allowed; request fresh approval") from None

            @contextmanager
            def checked_directory():
                check_policy()
                with ExitStack() as stack:
                    try:
                        current, _ = stack.enter_context(self._command_directory(parts, chain))
                    except (OSError, ToolError, ValueError):
                        raise StdioApprovalExpired("stdio working directory changed; request fresh approval") from None
                    yield current, stack

            def check_directory():
                with checked_directory():
                    pass

            def check_rules():
                try:
                    self.instructions.recheck_action(parts, rules)
                except InstructionError:
                    raise StdioApprovalExpired("stdio project instructions changed; request fresh approval") from None
                self.read_versions.clear()

            def recheck():
                with checked_directory():
                    check_rules()

            @contextmanager
            def launch():
                with checked_directory() as (current, validated):
                    check_rules()
                    if any(secret in arg for secret in config.credential_secrets for arg in server.command):
                        raise StdioApprovalExpired("configured credentials cannot appear in stdio argv")
                    env = command_environment(config, minimal=True)
                    for name, value in server.env:
                        if os.name == "nt":
                            for previous in list(env):
                                if previous.upper() == name.upper():
                                    del env[previous]
                        env[name] = value
                    if os.name == "nt":
                        directories.enter_context(validated.pop_all())
                    with self._command_launch(current, list(server.command), env) as command:
                        yield command, directories if os.name == "nt" else None

            yield StdioPreparation(directory.path, check_directory, recheck, launch)

    def rebind_model(self, config):
        """Idle model changes cannot change tool policy or drop known secrets."""
        from .config import validate_model_change
        self.root.ensure_open()
        self._check_cancelled()
        try:
            validate_model_change(self.config, config)
        except ValueError as error:
            raise ToolError(str(error)) from None
        self._conversation_version += 1
        self.jobs.reset()
        self.lsp_manager.reset()
        self.mcp_manager.reset()
        self.web.reset()
        self.read_versions.clear()
        self.index.clear()
        self.logs.reset_memory()
        self.config = config
        self.skills.config = config
        self.logs.config = config
        self.mcp_manager.config = config
        self.web.config = config
        self.jobs.config = config
        self.lsp_manager.config = config
        if self.history.store is not None:
            self.history.store.config = config

    def _read_instruction(self, path, limit):
        self.policy.reload()
        if self.policy.excluded(PurePosixPath(path).parts):
            return None
        try:
            with self._parent(path) as (directory, name):
                raw = self._read(directory, name, limit)
            if len(raw) > limit:
                raise InstructionError("project instruction file exceeds 16 KiB: " + path)
            return redact(self._decode(raw).removeprefix("\ufeff"), self.config.secrets)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, ToolError):
            # Fixed diagnostics: decoding and OS errors must not echo rule text.
            raise InstructionError("cannot safely load project instructions: " + path
                                   + "; check privacy, UTF-8, regular-file and 16 KiB limits; remove invalid explicit files or disable AGENTS.md discovery") from None

    def _check_cancelled(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise KeyboardInterrupt

    @contextmanager
    def observe_actions(self, observer):
        previous, self._action_observer = self._action_observer, observer
        try:
            yield
        finally:
            self._action_observer = previous

    @contextmanager
    def collect_api_reviews(self, format_history=None):
        """Return only the completed files from this one approved tool call."""
        previous, self._api_reviews = self._api_reviews, []
        prior_formats, self._format_history = self._format_history, format_history
        try:
            yield self._api_reviews
        finally:
            self._api_reviews = previous
            self._format_history = prior_formats

    @contextmanager
    def collect_check_output(self):
        """Only the running fixed check can provide a pre-sampling diagnostic."""
        previous, self._check_output = self._check_output, []
        try:
            yield self._check_output
        finally:
            self._check_output = previous

    @contextmanager
    def guard_patch(self, superseded):
        previous, self._patch_superseded = self._patch_superseded, superseded
        try:
            yield
        finally:
            self._patch_superseded = previous

    @contextmanager
    def map_task(self, task, *, related_only=False, on_declaration=None):
        """A local ranking hint for one broad overview, never a tool argument."""
        previous, self._map_task = self._map_task, (task, related_only, on_declaration) if task else None
        try:
            yield
        finally:
            self._map_task = previous

    @contextmanager
    def limit_page(self, name, wire_budget):
        if callable(wire_budget):
            # Scopes only grow within a tool call. Remeasure if a search
            # added directories, not for every candidate prefix.
            @lru_cache(maxsize=1)
            def budget(scope_count):
                return wire_budget()
        else:
            budget = wire_budget
        previous, self._page_wire_budget = self._page_wire_budget, (name, budget)
        try:
            yield
        finally:
            self._page_wire_budget = previous

    def _wire_limit_for(self, *names):
        scoped_name, budget = self._page_wire_budget
        if scoped_name not in names:
            return None
        return budget(len(self.instructions.scopes)) if callable(budget) else budget

    def _wire_budget_for(self, *names):
        value = self._wire_limit_for(*names)
        return value.equal if isinstance(value, ReadBudget) else value

    def upcoming_read_scopes(self, requests):
        """Only explicit, in-scope targets of consecutive inspection calls."""
        if not self.config.project_instructions or not self.config.tool_enabled("read_file"):
            return
        for name, args, error in requests:
            self._check_cancelled()
            if name not in {"read_file", "grep", "search", "project_map", "glob", "list_files"}:
                break  # Never look past an approval or a possible change.
            if error or not isinstance(args, dict) or not self.config.tool_enabled(name):
                continue
            if name == "read_file" and args.get("image"):
                break
            if name in {"glob", "list_files"} or name == "project_map" and args.get("include_source") is not True:
                continue
            single = name == "read_file"
            if name == "grep":
                args = grep_arguments(args)
                if args is None:
                    continue
            if name in {"search", "grep"}:
                mode = args.get("output_mode", "content")
                if mode not in ("read", *WINDOW_MODES) and not (mode == "content" and not self.config.read_only
                                                            and self.config.tool_enabled("edit_lines")):
                    continue
                if mode == "symbols" and not self.config.tool_enabled("project_map"):
                    continue
                single = mode == "read" or mode == "symbols" and "cursor" in args
            if not args.get("path"):
                continue
            try:
                parts = self._parts(args["path"])
                with self._scope_parent(parts) as (_, info):
                    if info is None:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        directory = parts[:-1]
                    elif not single and stat.S_ISDIR(info.st_mode):
                        directory = parts
                    else:
                        continue
            except (OSError, ValueError, ToolError):
                continue
            if directory not in self.instructions.scopes:
                yield directory

    def request_approval(self, description):
        observer = self._action_observer
        if observer is not None:
            observer("waiting")
        self._check_cancelled()
        scope = self.history.edit_scope
        if scope is not None:
            description = f"User-selected edit scope is {scope['name']} (revision {scope['revision']}).\n" + description
        approved = self.approve(description) is True
        if observer is not None:
            observer("approved" if approved else "rejected")
        self._check_cancelled()
        if approved and observer is not None:
            observer("running")
            self._check_cancelled()
        return approved

    def _require_tool(self, name):
        self.root.ensure_open()
        if self._jobs_revision != self.jobs.revision:
            self.read_versions.clear()
            self.index.clear()
            self._jobs_revision = self.jobs.revision
        if name in TOOL_NAMES and not self.config.tool_enabled(name):
            raise ToolError("tool is disabled by configuration")

    def close(self):
        self.jobs.close()
        self.lsp_manager.reset(closing=True)
        self.mcp_manager.reset()
        self.web.reset()
        self.root.close()
        self.history.close()
        self.index.clear()
        self.read_versions.clear()
        self.logs.close()

    def _parts(self, path):
        if not isinstance(path, str) or not path or len(path) > 4096 or "\0" in path or "\\" in path:
            raise ToolError("path must be a nonempty relative POSIX path using '/' separators. " + DIRECTORY_GUIDANCE)
        parsed = PurePosixPath(path)
        if parsed.is_absolute() or ".." in parsed.parts or any(protected(p.lower() if os.name == "nt" else p) for p in parsed.parts):
            raise ToolError("path escapes workdir or names a protected component. " + DIRECTORY_GUIDANCE)
        self.policy.reload()
        if self.policy.excluded(parsed.parts):
            raise ToolError("path is excluded by file privacy policy")
        if os.name == "nt":
            from .windows import validate_component
            for part in parsed.parts:
                validate_component(part)
        return parsed.parts

    @contextmanager
    def _directory(self, parts, *, root=None, identities=None):
        directory = self.root if root is None else root
        directory.ensure_open()
        opened = []
        try:
            if identities is not None:
                identities.append(directory.identity())
            for part in parts:
                try:
                    directory = directory.child(part)
                except FileNotFoundError:
                    # A scoped investigation may already start below the root.
                    raise _WorkspacePathMissing(directory.path.relative_to(self.root.path).parts) from None
                opened.append(directory)
                if identities is not None:
                    identities.append(directory.identity())
            yield directory
        finally:
            for directory in reversed(opened):
                directory.close()

    @contextmanager
    def _command_directory(self, parts, expected=None):
        changed = "command working directory changed; request fresh approval"
        with ExitStack() as stack:
            try:
                named_root = stack.enter_context(Directory(self.root.path))
            except (OSError, ValueError):
                raise ToolError(changed) from None
            if named_root.identity() != self.root.identity():
                raise ToolError(changed)
            try:
                identities = []
                cwd = stack.enter_context(self._directory(parts, root=named_root, identities=identities))
            except (OSError, ValueError):
                if expected is None:
                    raise
                raise ToolError(changed) from None
            chain = tuple(identities)
            if expected is not None and chain != expected:
                raise ToolError(changed)
            yield cwd, chain

    @contextmanager
    def _command_launch(self, directory, argv, env):
        if sys.platform != "linux":
            self._check_cancelled()
            yield Launch(argv, directory.path, env, ())
            return
        import fcntl
        # Popen uses cwd before closing the child descriptors. Keep the
        # reference above the stdio slots and close it before user code runs.
        fd = fcntl.fcntl(directory.fd, fcntl.F_DUPFD_CLOEXEC, 3)
        try:
            path = Path(f"/proc/self/fd/{fd}")
            try:
                info = path.stat()
            except OSError:
                raise ToolError("cannot bind command working directory through /proc/self/fd") from None
            if (info.st_dev, info.st_ino) != directory.identity():
                raise ToolError("cannot bind command working directory through /proc/self/fd")
            self._check_cancelled()
            yield Launch(argv, path, env, ())
        finally:
            os.close(fd)

    @contextmanager
    def _parent(self, path):
        parts = self._parts(path)
        if not parts:
            raise ToolError("a file path is required")
        with self._directory(parts[:-1]) as fd:
            yield fd, parts[-1]

    @contextmanager
    def _open_read(self, path):
        with self._parent(path) as (parent, name), ExitStack() as stack:
            try:
                handle = stack.enter_context(parent.open_read(name))
            except FileNotFoundError:
                parts = parent.path.relative_to(self.root.path).parts
                raise _WorkspacePathMissing(parts) from None
            yield handle

    def _read(self, parent, name, limit):
        return parent.read(name, limit)

    @staticmethod
    def _scope_stat(parent, parts):
        if not parts:
            return None
        try:
            return parent.stat(parts[-1])
        except FileNotFoundError:
            raise _WorkspacePathMissing(parts[:-1]) from None

    @contextmanager
    def _scope_parent(self, parts):
        with self._directory(parts[:-1]) as parent:
            yield parent, self._scope_stat(parent, parts)

    def _missing_path_result(self, error, name, arguments):
        self._check_cancelled()
        result = {"error": str(error)}
        directory = "/".join(error.directory_parts) or "."
        if self.policy.excluded(error.directory_parts) or not visible_path(self, directory):
            return result
        budget = self._wire_budget_for(name)
        hint = {**result, "suggested_directory": directory}
        if not self.config.tool_enabled("list_files"):
            return hint if self._search_result_fits(hint, budget) else result
        if name in {"read_file", "grep", "search", *DISCOVERY_RESULT_FIELDS} and arguments.get("path"):
            try:
                paths = suggest_paths(self, name, arguments["path"], error.directory_parts, skip_directory)
            except (OSError, ValueError, ToolError):
                return result
            for count in range(len(paths), 0, -1):
                candidate = {**hint, "suggested_paths": paths[:count],
                             "guidance": "Check the path before retrying. Names only, no file contents read."}
                if self._search_result_fits(candidate, budget):
                    return candidate
        hint["guidance"] = "Use list_files at suggested_directory to choose a path."
        return hint if self._search_result_fits(hint, budget) else result

    @staticmethod
    def _revision(info):
        if info is None:
            return None
        # Reading during review can change atime without changing the file.
        return tuple(getattr(info, name, None) for name in (
            "st_dev", "st_ino", "st_mode", "st_nlink", "st_uid", "st_gid", "st_size",
            "st_mtime_ns", "st_ctime_ns", "st_file_attributes"))

    @staticmethod
    def _text_header(data):
        # Some valid PDFs consist entirely of UTF-8 bytes. Do not leak their
        # source through grep, a renamed file, a short prefix or byte paging.
        if data.startswith((b"%PDF-", b"\xef\xbb\xbf%PDF-")):
            raise ToolError("PDF contents require explicit user selection with /pdf or --pdf")

    def _decode(self, data):
        self._text_header(data)
        if b"\0" in data:
            raise ToolError("binary files are not supported")
        try:
            text = data.decode("utf-8")
            self.policy.check_text(text)
            return text
        except UnicodeDecodeError:
            raise ToolError("file must be UTF-8 text") from None

    def execute(self, name, arguments):
        self._check_cancelled()
        if self.instructions.model_action_active and self.config.model_command_blocked(name):
            return {"error": MODEL_COMMAND_ERROR}
        batch = self._edit_batch if name in {"edit_file", "edit_lines"} else None
        if batch is not None and batch.failed:
            return batch.stopped_result()
        try:
            self.root.ensure_open()
            self._require_tool(name)
            if not isinstance(arguments, dict):
                raise ToolError("tool arguments must be an object")
            if name == "read_file":
                arguments = read_window_arguments(arguments)
                if arguments is None:
                    return redact(_field_error(name), self.config.secrets)
            if name == "grep":
                arguments = grep_arguments(arguments)
                if arguments is None:
                    result = {"argument_issue": "fields", "error": "Invalid grep fields. Use only one spelling per "
                              "option. Prefer pattern, path, glob, ignore_case, literal, output_mode, context and limit. "
                              "Line numbers are automatic in content mode."}
                    return redact(result, self.config.secrets)
            if batch is not None:
                arguments, deferred = batch.route(name, arguments)
                if deferred is not None:
                    return deferred
            if name == "patch_files":
                from .multi_patch import apply_request
                return redact(apply_request(self, arguments, superseded=self._patch_superseded), self.config.secrets)
            method = {"list_files": self.list_files, "glob": self.glob, "read_file": self.read_file,
                      "search": self.search, "grep": self.grep, "project_map": self.project_map,
                      "edit_file": self.edit_file, "edit_lines": self.edit_lines,
                      "run": self.run, "run_check": self.run_check, "update_plan": self.update_plan,
                      "file_action": self.file_action,
                      "read_log": self.read_log, "question": self.question, "skill": self.skill, "mcp": self.mcp,
                      "web_fetch": self.web_fetch, "job": self.job, "lsp": self.lsp, "git_status": self.git_status,
                      "git_diff": self.git_diff}.get(name)
            if method is None:
                raise ToolError("unknown tool")
            try:
                result = method(**arguments)
            except TypeError as exc:
                if exc.__traceback__.tb_next is not None:
                    raise  # A failure inside a tool is not a binding error.
                result = _field_error(name)
            if name in DISCOVERY_RESULT_FIELDS:
                budget = self._wire_budget_for(name)
                if budget is not None:
                    result = self._fit_discovery_result(result, DISCOVERY_RESULT_FIELDS[name], budget)
        except _WorkspacePathMissing as exc:
            result = self._missing_path_result(exc, name, arguments)
        except MissingExecutable as exc:
            if name == "run" and self.instructions.model_action_active:
                return CommandNotStarted.missing(exc.program, self.config)
            result = {"error": str(exc)}
        except (OSError, ToolError, ChangeError, TypeError, ValueError) as exc:
            result = {"error": str(exc)}
        if isinstance(result, (EditPreview, ImageReadResult)):
            return result
        if batch is not None:
            batch.finish(arguments, result)
        return redact(result, self.config.secrets)

    def git_status(self, path=".", limit=128):
        self._require_tool("git_status")
        from .git_status import git_status
        return git_status(self, path, limit)

    def git_diff(self, path, staged=False, offset=0, snapshot=None, side=None):
        self._require_tool("git_diff")
        from .git_status import git_diff
        return git_diff(self, path, staged, offset, snapshot, side)

    def git_checkout_marker(self) -> bool | None:
        if (self.config.read_only or not self.config.tool_enabled("run")
                or not any(self.config.tool_enabled(name) for name in ("git_status", "git_diff"))):
            return None
        from .git_status import checkout_marker
        self._check_cancelled()
        try:
            with self._command_directory(()) as (workspace, _):
                return checkout_marker(workspace)
        except (OSError, ToolError, ValueError):
            return None

    def edit_batch(self, requests, guard=None, *, model_action=True):
        return preflight(self, requests, guard, model_action=model_action)

    def web_fetch(self, url=None, result_id=None, offset=0, format="text"):
        self._require_tool("web_fetch")
        self._check_cancelled()
        rules = self.instructions.prepare_action(()) if url is not None else None
        def recheck():
            self._check_mcp()
            self.instructions.recheck_action((), rules)
        return self.web.fetch(url, result_id, offset, format, recheck=recheck)

    def job(self, action="list", job_id=None, offset=0, end=None, seconds=0, text=None, columns=None, rows=None):
        self._require_tool("job")
        self._check_cancelled()
        if action != 'resize' and (columns is not None or rows is not None):
            raise ToolError('terminal dimensions apply only to resize')
        if action in {"input", "eof", "resize"}:
            if type(offset) is not int or offset != 0 or end is not None or type(seconds) not in (int, float) or seconds != 0:
                raise ToolError("job input and resize do not accept output offsets or wait durations")
            return self._job_input(action, job_id, text, (columns, rows) if action == 'resize' else None)
        if text is not None:
            raise ToolError("text applies only to job input")
        if action == "cancel":
            self.jobs.control("status", job_id)
            if not self.request_approval("STOP owned background command " + str(job_id)
                                         + "; terminate its process tree. Prior filesystem/network effects are not undone."):
                return {"approved": False, "job_id": job_id}
            self.root.ensure_open()
        result = self.jobs.control(action, job_id, offset, end, seconds)
        if action == "cancel":
            result["approved"] = True
        return result

    def _job_input(self, action, identity, text, size=None):
        proposal = self.jobs.prepare_input(action, identity, text, size)
        if self.config is not proposal.config:
            raise ToolError("stdin policy changed; request fresh approval")
        row = proposal.row
        cwd = row.cwd.relative_to(self.config.workdir).as_posix()
        parts = self._parts(cwd)
        rules = self.instructions.prepare_action(parts)
        with self._command_directory(parts, row.cwd_chain):
            def recheck():
                self._check_mcp()
                self._require_tool("job")
                if self.config is not proposal.config:
                    raise ToolError("stdin policy changed; request fresh approval")
                self._parts(cwd)
                with self._command_directory(parts, row.cwd_chain):
                    pass
                if text is not None and any(secret in text for secret in self.config.credential_secrets):
                    raise ToolError("configured credentials must not appear in stdin input")
                self.instructions.recheck_action(parts, rules)
            recheck()
            if action == 'resize':
                description = f'RESIZE owned terminal {identity} to {size[0]} columns × {size[1]} rows'
            elif action == 'input':
                description = 'SEND UTF-8 ' + ('TERMINAL INPUT' if row.terminal_size else 'STDIN') + ' to owned background command ' + str(identity)
            else:
                description = 'SEND EOF to owned background command ' + str(identity)
            description += ("\ncwd: " + json.dumps(cwd, ensure_ascii=False)
                            + "\ncommand preview" + (" (truncated)" if row.command_truncated else "") + ": "
                            + terminal_text(redact(row.label, self.config.secrets)))
            description += ("\nThe program may perform further filesystem or network actions. "
                            "The original job deadline and output caps still apply. "
                            "A failed or partial operation stops the job and can leave incomplete effects.")
            if text is not None:
                description += ("\nUTF-8 input bytes: " + str(len(proposal.data)) + "; previously written: " + str(row.stdin_bytes)
                                + "/65536\nExact text (no newline added): " + json.dumps(text, ensure_ascii=False))
            if not self.request_approval(description):
                return {"approved": False, "job_id": identity}
            recheck()
            self.read_versions.clear()
            self.index.clear()
            try:
                return self.jobs.deliver_input(proposal, recheck)
            finally:
                self.read_versions.clear()
                self.index.clear()

    def _lsp_document(self, path):
        self._check_mcp()
        if not self.config.tool_enabled("read_file"):
            raise LspError("LSP source synchronization requires read_file")
        try:
            parts = self._parts(path)
            with self._parent(path) as (directory, name):
                raw = self._read(directory, name, MAX_FILE + 1)
            if len(raw) > MAX_FILE:
                raise LspError("LSP source exceeds 512 KiB")
            text = self._decode(raw)
            if any(secret in text for secret in self.config.credential_secrets):
                raise LspError("LSP source contains configured credentials; synchronization is blocked")
            return {"path": "/".join(parts), "uri": self.config.workdir.joinpath(*parts).as_uri(), "text": text,
                    "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
        except (ToolError, OSError, UnicodeError) as error:
            raise LspError("cannot safely synchronize LSP source; check workspace scope, privacy, UTF-8 and regular-file limits") from None

    def lsp(self, action="status", **arguments):
        self._require_tool("lsp")
        try:
            return self.lsp_manager.control(action, **arguments)
        finally:
            if action not in {"status", "result"}:
                self.read_versions.clear()
                self.index.clear()

    def _lsp_rename(self, plans, guard):
        return self._lsp_text_edits(plans, guard, 'rename')

    def _lsp_code_action(self, plans, guard):
        return self._lsp_text_edits(plans, guard, 'apply_code_action')

    def _lsp_format(self, plans, guard):
        return self._lsp_text_edits(plans, guard, 'format')

    def _lsp_text_edits(self, plans, guard, action):
        label = 'code action' if action == 'apply_code_action' else action
        requests=[]
        for plan in plans:
            doc=plan['document']
            if doc['text']==plan['after']:
                continue
            # Whole-file line replacement keeps the full source hash guard and
            # all ordinary privacy, diff, identity, backup and approval checks.
            total=sum(1 for _ in io.StringIO(doc['text'][1:] if doc['text'].startswith('\ufeff') else doc['text'],newline=''))
            after=plan['after'][1:] if doc['text'].startswith('\ufeff') else plan['after']
            requests.append(('edit_file',{'path':doc['path'],'sha256':doc['sha256'],
                'line_edits':[{'start_line':1,'end_line':total,'new':after}]},None))
        result={'action':action,'approved':True,'changed':False,'changed_files':0,'requested_files':len(requests),
                'unversioned_target_files':sum(not plan['version_confirmed'] for plan in plans),'not_acceptance':True}
        if not requests:
            guard();return result
        def detail(value):
            text=str(redact(value.get('error','Operation was refused or did not complete'),self.config.secrets))
            while len(json.dumps(text,ensure_ascii=False).encode('utf-8'))>384:
                text=text[:max(1,len(text)//2)]
            return text
        def bounded(value):
            # All other fields are bounded counters/enums and a 32-byte ID.
            # Only diagnostics vary; never discard completed-prefix facts.
            if len(json.dumps(value,ensure_ascii=False).encode('utf-8'))>min(self.config.max_output,16384):
                value.pop('detail',None)
                value['detail_omitted']=True
            return value
        def expired():
            try:
                guard()
            except (ValueError,OSError) as error:
                result.update(error=f'LSP {label} owner expired; inspect completed files and backups before continuing',
                    reason='owner_expired',partial=result['changed'],detail=detail({'error':str(error)}))
                return True
            return False
        with self.edit_batch(requests,guard,model_action=self.instructions.model_action_active) as blocked:
            if blocked is not None:
                failed=next((value for value in blocked if value.get('batch_preflight')=='failed'),blocked[0])
                return bounded({**result,'error':f'LSP {label} batch preflight failed; no writes executed','reason':'preflight','detail':detail(failed)})
            result['batch_id']=self._edit_batch.identity
            for index,(name,arguments,_) in enumerate(requests):
                if expired():return bounded(result)
                value=self.execute(name,arguments)
                if value.get('changed') is True and value.get('approved') is True and 'error' not in value and not value.get('outcome'):
                    result['changed_files']+=1;result['changed']=True
                if ('error' in value or value.get('approved') is False or value.get('outcome') or value.get('skipped')):
                    uncertain=bool(value.get('outcome') or self.history.state['pending'] is not None)
                    result.update(partial=result['changed'] or uncertain,stopped_file_index=index+1,
                        reason='rejected' if value.get('approved') is False else 'file_error',
                        detail=detail(value),
                        error=f'LSP {label} stopped; inspect the changed prefix and backups before requesting a new operation')
                    if value.get('approved') is False:result['approved']=False
                    if uncertain:result['outcome']='uncertain'
                    return bounded(result)
        if expired():return bounded(result)
        return bounded(result)

    def file_action(self, action, path, read_id=None, destination=None):
        from .file_actions import execute
        return execute(self, action, path, read_id, destination)

    def update_plan(self, plan, explanation=""):
        self._require_tool("update_plan")
        selected = redact({"plan": plan, "explanation": explanation}, self.config.secrets)
        result = validate_plan(selected["plan"], selected["explanation"])
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > self.config.max_output:
            raise ToolError("plan exceeds max-output; shorten the descriptions")
        self._check_cancelled()
        self.plan.update(result)
        return result

    def list_files(self, path="."):
        self._require_tool("list_files")
        entries, size, truncated = [], 0, False
        parts = self._parts(path)
        with self._directory(parts) as fd, fd.scandir() as iterator:
            for entry in iterator:
                if self.policy.excluded((*parts, entry.name)) or is_link(entry):
                    continue
                kind = "dir" if entry.is_dir(follow_symlinks=False) else "file"
                size += len(entry.name.encode("utf-8")) + 30
                if size > self.config.max_output:
                    truncated = True
                    break
                entries.append({"name": entry.name, "type": kind})
        return {"entries": sorted(entries, key=lambda item: item["name"]), "truncated": truncated}

    def glob(self, pattern, path=".", *, hidden=False, limit=100):
        self._require_tool("glob")
        matcher = FileSelector(pattern)
        if type(hidden) is not bool or type(limit) is not int or not 1 <= limit <= 1000:
            raise ToolError("glob hidden must be boolean and limit an integer from 1 to 1000")
        parts = self._parts(path)
        if len(parts) > 32:
            raise ToolError("glob scope exceeds 32 path components; narrow the workspace")
        return discover_files(self, parts, matcher, hidden, limit, skip_directory)

    def read_file(self, path, offset=1, limit=None, *, line_numbers=_MISSING, cursor=_MISSING, symbol=_MISSING,
                  symbol_line=_MISSING, ranges=_MISSING, image=False, clip_eof=False):
        return self._read_file(path, offset, limit, line_numbers=line_numbers, cursor=cursor, symbol=symbol,
                               symbol_line=symbol_line, ranges=ranges, image=image, clip_eof=clip_eof, measure=False)

    def estimate_read_file(self, arguments, *, ahead):
        """Measure only an explicit later text read. Its actual call reopens and validates the file."""
        if "image" in arguments or "cursor" in arguments or "measure" in arguments:
            return None
        arguments = read_window_arguments(arguments)
        if arguments is None:
            return None
        try:
            result = self._read_file(**arguments, measure=True)
            if (not result or "error" in result or result.get("line_truncated")
                    or "sha256" not in result or redact(result, self.config.secrets) != result):
                return None
            # Do not generate, resolve, retain or evict any real version.
            width = self.read_versions.projected_id_width(ahead)
            row = {**result, "read_id": ""}
            if "ranges" in row and encoded_size(row) + width > self.config.max_output:
                return None
            return self._result_wire_size(row) + width
        except _ReadPastEnd as error:
            # Only the encoded length survives. The actual call reopens the
            # file and may return source if it has grown since measurement.
            return self._result_wire_size({"error": str(error)})
        except (OSError, ToolError, TypeError, ValueError):
            return None

    def _measure_text(self, path, limit=MAX_FILE):
        # Do not infer sizes from masked text, even outside a selected range.
        raw, text = self._read_validated(path, scan_limit=min(MAX_FILE, limit))
        if any(secret in text for secret in self.config.secrets):
            raise ToolError("cannot estimate protected text")
        return raw, text

    def _read_file(self, path, offset=1, limit=None, *, line_numbers=_MISSING, cursor=_MISSING, symbol=_MISSING,
                   symbol_line=_MISSING, ranges=_MISSING, image=False, clip_eof=False, measure):
        if measure:
            self._check_cancelled()
            if not self.config.tool_enabled("read_file"):
                return None
        else:
            self._require_tool("read_file")
        if symbol_line is not _MISSING and (type(symbol_line) is not int or not 1 <= symbol_line <= 1000000):
            raise ToolError("symbol_line must be an integer from 1 to 1000000")
        symbol_read = symbol is not _MISSING or symbol_line is not _MISSING
        if type(clip_eof) is not bool or (clip_eof and ranges is _MISSING):
            raise ToolError("clip_eof must be boolean and requires ranges when enabled")
        if type(image) is not bool:
            raise ToolError("image must be a boolean")
        if image:
            if (offset != 1 or type(offset) is not int or limit is not None
                    or symbol_read or any(value is not _MISSING for value in (line_numbers, cursor, ranges))):
                raise ToolError("image=true cannot be combined with text range, symbol or formatting options")
            return read_image(self, path)
        if type(offset) is not int or not offset or not -MAX_TAIL_LINES <= offset <= 1000000:
            raise ToolError(f"offset must be 1 to 1000000 (1-based), or -{MAX_TAIL_LINES} to -1 from EOF")
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 10000):
            raise ToolError("limit must be an integer from 1 to 10000")
        if line_numbers is not _MISSING and type(line_numbers) is not bool:
            raise ToolError("line_numbers must be a boolean")
        if symbol is not _MISSING:
            if (not isinstance(symbol, str) or not symbol.strip() or len(symbol) > 1024
                    or any(ord(char) < 32 or ord(char) == 127 or 0xd800 <= ord(char) <= 0xdfff for char in symbol)
                    or len(symbol.encode("utf-8")) > 1024):
                raise ToolError("symbol must be an exact indexed name of at most 1024 UTF-8 bytes without control characters")
        if symbol_read and (offset < 0 or cursor is not _MISSING):
            raise ToolError("symbol reads cannot use a tail offset or cursor; set limit to cap lines")
        if symbol_line is not _MISSING and offset != 1:
            raise ToolError("symbol_line anchors the page; omit offset and use limit to cap lines")
        if cursor is not _MISSING and (offset != 1 or limit is not None or line_numbers is not _MISSING):
            raise ToolError("cursor cannot be combined with line options")
        if ranges is not _MISSING:
            if offset != 1 or limit is not None or cursor is not _MISSING or symbol_read:
                raise ToolError("ranges cannot be combined with offset, limit, cursor or symbol; choose one read mode")
            if line_numbers is False:
                raise ToolError("ranges always returns numbered lines; omit line_numbers or set it to true")
        ranged = offset != 1 or limit is not None
        numbered = ranged if line_numbers is _MISSING else line_numbers
        parts = self._parts(path)
        if not measure and self.config.project_instructions:
            self.instructions.register(parts[:-1])
        if ranges is not _MISSING:
            return self._read_ranges(path, parts, ranges, clip_eof=clip_eof, measure=measure)
        if symbol_read:
            result = self._read_symbol(path, symbol, symbol_line=symbol_line, measure=measure, offset=offset, limit=limit,
                                       line_numbers=True if line_numbers is _MISSING else line_numbers)
            return result if measure else self._read_result(parts, result)
        if cursor is not _MISSING:
            return self._read_bytes(path, parts, cursor)
        if ranged or numbered:
            result = self._read_page(path, offset, limit or 2000, line_numbers=numbered, measure=measure)
            return result if measure else self._read_result(parts, result, tail=offset < 0)
        if measure:
            raw, text = self._measure_text(path, self.config.max_output)
            return {"path": path, "content": text, "truncated": False, "sha256": digest(raw)}
        with self._open_read(path) as handle:
            opened = os.fstat(handle.fileno())
            raw = handle.read(self.config.max_output + 1)
            # If the next turn can propose an edit, avoid making it reread
            # already visible lines just to obtain a version. Standalone
            # reads and read-only tasks keep the inexpensive prefix path.
            editable = (len(raw) > self.config.max_output and max(len(raw), opened.st_size) <= MAX_FILE
                        and self.instructions.model_action_active and not self.config.read_only
                        and self.config.tool_enabled("edit_lines") and self._wire_budget_for("read_file") is not None)
            if not editable:
                try:
                    return self._read_prefix(path, parts, raw)
                except _RangeOutputLimit:
                    pass  # Even an unversioned prefix is too big for the next request.
            raw, text = self._validated_contents(handle, opened, MAX_FILE if editable else MAX_READ, raw)
        if any(secret in text for secret in self.config.secrets):
            raise ToolError("file contains configured credentials or protected values; paging refused")
        self._parts(path)
        # Keep room for continuation/patch_files on paged reads. Prefer even
        # one whole line to a byte page if giving back the reserve allows it.
        budget = self._wire_budget_for("read_file")
        reduced = budget - min(1024, max(0, budget - 1024))
        page = self._line_page(path, raw, text, 1, 2000)
        if not page["line_truncated"]:
            page["range_complete"] = not page["truncated"]
            for allowance in dict.fromkeys((reduced, budget)):
                with self.limit_page("read_file", allowance):
                    try:
                        return self._read_result(parts, page)
                    except _RangeOutputLimit:
                        continue
        with self.limit_page("read_file", reduced):
            return self._byte_page(path, parts, raw, 0)

    def _read_prefix(self, path, parts, raw):
        truncated = len(raw) > self.config.max_output
        if truncated:
            self._text_header(raw)
            # A byte cap may bisect a UTF-8 character. Ignore only that trailing fragment.
            import codecs
            decoder = codecs.getincrementaldecoder("utf-8")()
            text = decoder.decode(raw[:self.config.max_output], final=False)
            if "\0" in text:
                raise ToolError("binary files are not supported")
            self.policy.check_text(text)
        else:
            text = self._decode(raw)
        result = {"path": path, "content": text, "truncated": truncated}
        if truncated:
            result["read_guidance"] = ("Prefix only; no edit read_id. Use offset/limit for complete numbered lines, "
                                       "symbol for a known indexed declaration, or cursor='start' for byte pages, within scan limits.")
        if not truncated and not any(secret in text for secret in self.config.credential_secrets):
            result["sha256"] = hashlib.sha256(raw).hexdigest()
        if len(raw) > MAX_FILE:
            result["edit_limit_bytes"] = MAX_FILE
        return self._read_result(parts, result)

    def _read_result(self, parts, result, *, tail=False):
        def fit(value):
            if self._file_result_fits(value):
                return value
            if "end_line" not in value or value["line_truncated"]:
                raise _RangeOutputLimit(FILE_PAGE_BUDGET_ERROR)
            lines = list(io.StringIO(value["content"], newline=""))

            def page(count):
                # Keep the requested line even when only one complete line fits.
                center = value.get("symbol_line", value["offset"]) - value["offset"]
                first = len(lines) - count if tail else max(0, min(center - count // 2, len(lines) - count))
                offset = value["offset"] + first
                end = offset + count - 1
                return {**value, "content": "".join(lines[first:first + count]), "offset": offset, "end_line": end,
                        "truncated": True,
                        "next_offset": value["next_offset"] if tail else end + 1 if end < value["total_lines"] else None,
                        **{flag: False for flag in ("range_complete", "symbol_complete") if flag in value}}

            return self._fit_file_prefix(len(lines) - 1, page)

        if "sha256" in result and not result.get("line_truncated") and "edit_limit_bytes" not in result:
            def validate(identity):
                nonlocal result
                result = fit({**result, "read_id": identity})

            self.read_versions.remember(parts, result["sha256"], validate=validate)
            return result
        return fit(result)

    def _file_result_fits(self, result):
        budget = self._wire_limit_for("read_file")
        if budget is None:
            return True
        size = self._result_wire_size(result)
        if isinstance(budget, ReadBudget):
            if "path" not in result or size <= budget.equal or size > budget.total:
                return size <= budget.equal
            budget = budget.expanded
            # Sizing later files can take time. Recheck the current read before
            # publishing any bytes or issuing a version, even on fallback.
            self._check_cancelled()
            self._parts(result["path"])
        return size <= budget

    def _result_wire_size(self, result):
        self._check_cancelled()
        content = json.dumps(redact(result, self.config.secrets), ensure_ascii=False)
        return encoded_size(redact(content, self.config.secrets))

    def _fit_discovery_result(self, result, field, budget, *, error=DISCOVERY_RESULT_BUDGET_ERROR, shared=None):
        if self._result_wire_size(result) <= budget:
            return result
        rows = result[field]
        narrowed = {**result, "truncated": True}

        def fits(candidate):
            return self._result_wire_size(candidate) <= budget

        def prefix(count):
            subset = rows[:count]
            if shared:
                shared.restore_tail(subset)
            return {**narrowed, field: subset}

        selected = self._largest_prefix(0, len(rows) - 1, prefix, fits)
        if selected is None:
            raise ToolError(error)
        first = rows[0]
        if selected[field] or not isinstance(first, dict) or not first.get("symbols"):
            return selected

        # Keep the first path and complete symbol rows when its full outline
        # would otherwise leave the map empty.
        def symbol_prefix(count):
            record = {**first, "symbols": first["symbols"][:count], "symbols_truncated": True}
            return {**selected, field: [record]}

        def map_fits(candidate):
            return (fits(candidate)
                    and max(encoded_size(candidate), encoded_size(redact(candidate, self.config.secrets)))
                    <= self.config.max_output)

        return self._largest_prefix(0, len(first["symbols"]) - 1, symbol_prefix, map_fits) or selected

    @staticmethod
    def _largest_prefix(low, high, render, fits):
        best = None
        while low <= high:
            middle = (low + high) // 2
            candidate = render(middle)
            if fits(candidate):
                best, low = candidate, middle + 1
            else:
                high = middle - 1
        return best

    def _fit_file_prefix(self, maximum, render):
        best = self._largest_prefix(1, maximum, render, self._file_result_fits)
        if best is None:
            raise _RangeOutputLimit(FILE_PAGE_BUDGET_ERROR)
        return best

    def _read_validated(self, path, *, scan_limit=MAX_READ):
        # Validate the whole bounded file before exposing a page: selecting a
        # clean line must not bypass the credential/binary policy elsewhere.
        if type(scan_limit) is not int or not 0 < scan_limit <= MAX_READ:
            raise ToolError("invalid source scan limit")
        with self._open_read(path) as handle:
            return self._validated_contents(handle, os.fstat(handle.fileno()), scan_limit)

    def _validated_contents(self, handle, opened, scan_limit, prefix=b""):
        error = ("ranged read exceeds the 8 MiB scan limit" if scan_limit == MAX_READ else
                 "read exceeds the 512 KiB scan limit; use ordinary ranged reads or byte pages")
        if opened.st_size > scan_limit:
            raise ToolError(error)
        raw = bytearray(prefix)
        while True:
            self._check_cancelled()
            chunk = handle.read(min(65536, scan_limit - len(raw) + 1))
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > scan_limit:
                raise ToolError(error)
        if len(raw) != opened.st_size or self._revision(os.fstat(handle.fileno())) != self._revision(opened):
            raise ToolError("file changed while reading; retry the read")
        self._check_cancelled()
        text = self._decode(raw)
        return raw, text

    def verification_stamp(self, paths):
        """Fingerprint only explicitly selected files, with no model or edit handles."""
        if not self.config.tool_enabled("read_file"):
            raise ToolError("reading watched check files is disabled")
        stamp = []
        for path in paths:
            self._check_cancelled()
            parts = self._parts(path)
            with self._command_directory(parts[:-1]) as (parent, chain):
                name = parts[-1]
                named = parent.stat(name)
                with parent.open_read(name) as handle:
                    opened = os.fstat(handle.fileno())
                    if (not os.path.samestat(named, opened) or named.st_size != opened.st_size
                            or named.st_mtime_ns != opened.st_mtime_ns or opened.st_size > MAX_FILE):
                        raise ToolError("watched check file changed or exceeds 512 KiB")
                    raw = bytearray()
                    while len(raw) <= MAX_FILE:
                        self._check_cancelled()
                        chunk = handle.read(min(65536, MAX_FILE - len(raw) + 1))
                        if not chunk:
                            break
                        raw.extend(chunk)
                    if (len(raw) != opened.st_size or
                            self._revision(opened) != self._revision(os.fstat(handle.fileno()))):
                        raise ToolError("watched check file changed while reading")
                text = self._decode(raw)
                if any(secret in text for secret in self.config.secrets):
                    raise ToolError("watched check file contains a configured credential")
            self._parts(path)  # Privacy or path permissions may have changed during the read.
            with self._command_directory(parts[:-1], chain) as (parent, _):
                revision = self._revision(parent.stat(name))
            if revision != self._revision(named):
                raise ToolError("watched check file changed while reading")
            stamp.append((chain, revision, hashlib.sha256(raw).digest()))
        self._check_cancelled()
        return tuple(stamp)

    def revalidate_check_reads(self, entries, owner, revision):
        """Restore recent handles only after rereading their complete source."""
        config, version = owner
        verified = []
        for identity, (parts, digest) in entries[-MAX_CHECK_READ_VERSIONS:]:
            self._check_cancelled()
            if self._matching_read_version("/".join(parts), digest, config.credential_secrets):
                verified.append((identity, (parts, digest)))
        self._check_cancelled()
        if (self.config is config and self._conversation_version == version
                and self.jobs.revision == revision and not self.jobs.unsettled()):
            self.read_versions.restore_verified(verified)

    def _matching_read_version(self, path, digest, secrets):
        try:
            raw, text = self._read_validated(path, scan_limit=MAX_FILE)
            if any(secret in text for secret in secrets) or hashlib.sha256(raw).hexdigest() != digest:
                return False
            self._parts(path)  # Reload privacy rules after reading.
            return True
        except (OSError, ValueError, ToolError):
            return False

    def verified_read_sources(self, observations, *, eligible=None):
        """Match the newest visible version per target without issuing any handles."""
        config, owner, revision = self.config, self._conversation_version, self.jobs.revision
        if (config.read_only or not config.tool_enabled("read_file") or not config.tool_enabled("edit_lines")
                or self.jobs.unsettled()):
            return {}
        self._require_tool("read_file")
        seen, verified = set(), {}
        secrets = config.secrets
        for observation in observations:
            self._check_cancelled()
            path, digest, _ = observation
            try:
                parts = self._parts(path)
            except (OSError, ValueError, ToolError):
                continue
            key = tuple(part.casefold() for part in parts) if os.name == "nt" else parts
            if key in seen or redact(path, secrets) != path:
                continue
            seen.add(key)
            if (digest is not None and (eligible is None or (parts, digest) in eligible)
                    and self._matching_read_version(path, digest, secrets)):
                verified[path, digest] = parts
            if len(seen) >= MAX_RESUME_READS:
                break
        self._check_cancelled()
        if (self.config is not config or self._conversation_version != owner
                or self.jobs.revision != revision or self.jobs.unsettled()):
            return {}
        return verified

    def revalidate_resume_reads(self, observations, *, eligible=None):
        return {source: (self.read_versions.remember(parts, source[1]), parts)
                for source, parts in self.verified_read_sources(observations, eligible=eligible).items()}

    @staticmethod
    def _byte_version(parts, digest):
        return hashlib.sha256("\0".join((*parts, digest)).encode("utf-8")).hexdigest()

    def _read_bytes(self, path, parts, cursor):
        invalid = "cursor must be 'start', 'end' or a returned next_cursor"
        if not isinstance(cursor, str) or len(cursor) > 80:
            raise ToolError(invalid)
        offset, expected, backward = 0, None, cursor == "end"
        if cursor not in ("start", "end"):
            version, separator, position = cursor.rpartition(":")
            if (not separator or len(version) != 65 or not version.startswith(("b", "p"))
                    or any(char not in "0123456789abcdef" for char in version[1:])
                    or not position.isascii() or not position.isdecimal()
                    or len(position) > 7 or not 0 <= int(position) <= MAX_READ):
                raise ToolError(invalid)
            backward = version.startswith("p")
            expected = version[1:]
            offset = int(position)
        raw, text = self._read_validated(path)
        # Arbitrary byte boundaries could otherwise split one configured key
        # across separately redacted pages. Never expose such pages or hashes.
        if any(secret in text for secret in self.config.secrets):
            raise ToolError("file contains configured credentials or protected values; byte paging refused")
        return self._byte_page(path, parts, raw, len(raw) if cursor == "end" else offset, expected,
                               backward=backward)

    def _byte_page(self, path, parts, raw, offset, expected=None, *, backward=False):
        digest = hashlib.sha256(raw).hexdigest()
        # Cursors are read-only content references, separate from edit read_ids.
        # Revalidate bytes and privacy even after a new run or restored session.
        version = self._byte_version(parts, digest)
        if expected is not None and version != expected:
            restart = "end" if backward else "start"
            raise ToolError(f"file changed or cursor belongs to another path; restart with cursor='{restart}'")
        if offset > len(raw) or (offset < len(raw) and (raw[offset] & 0xc0) == 0x80):
            raise ToolError("cursor must point to a UTF-8 character boundary within the file")
        if backward:
            start = max(0, offset - self.config.max_output)
            while start < offset and (raw[start] & 0xc0) == 0x80:
                start += 1
            content = raw[start:offset].decode("utf-8")
        else:
            import codecs
            end = min(len(raw), offset + self.config.max_output)
            content = codecs.getincrementaldecoder("utf-8")().decode(raw[offset:end], final=end == len(raw))

        def page(count):
            if backward:
                suffix = content[len(content) - count:]
                begin = offset - len(suffix.encode("utf-8"))
                return {"path": path, "content": suffix, "byte_offset": begin, "end_byte_offset": offset,
                        "total_bytes": len(raw), "truncated": bool(begin), "sha256": digest, "direction": "backward",
                        "next_cursor": f"p{version}:{begin}" if begin else None}
            prefix = content[:count]
            end_byte = offset + len(prefix.encode("utf-8"))
            more = end_byte < len(raw)
            return {"path": path, "content": prefix, "byte_offset": offset, "end_byte_offset": end_byte,
                    "total_bytes": len(raw), "truncated": more, "sha256": digest,
                    "next_cursor": f"b{version}:{end_byte}" if more else None}

        self._check_cancelled()
        result = page(len(content))
        return result if self._file_result_fits(result) else self._fit_file_prefix(len(content) - 1, page)

    def _read_page(self, path, offset, limit, *, line_numbers=False, measure=False):
        raw, text = self._measure_text(path) if measure else self._read_validated(path)
        if offset < 0:
            if any(secret in text for secret in self.config.secrets):
                raise ToolError("file contains configured credentials or protected values; tail read refused")
            result = tail_page(text, offset, limit, line_numbers, self.config.max_output, self._check_cancelled)
            if len(raw) > MAX_FILE:
                result["edit_limit_bytes"] = MAX_FILE
            return {"path": path, **result, "sha256": hashlib.sha256(raw).hexdigest()}
        result = self._line_page(path, raw, text, offset, limit, line_numbers=line_numbers)
        requested_end = min(result["total_lines"], offset + limit - 1)
        result["range_complete"] = not result["line_truncated"] and result["end_line"] >= requested_end
        return result

    def _read_ranges(self, path, parts, ranges, *, clip_eof, measure=False):
        try:
            ranges = normalize_read_ranges(ranges)
        except ValueError as error:
            raise ToolError(str(error)) from None
        raw, text = self._measure_text(path) if measure else self._read_validated(path)
        try:
            return self._render_ranges(path, parts, ranges, raw, text, clip_eof=clip_eof, measure=measure)
        except _RangeOutputLimit as error:
            # Direct callers, measurements and search windows require an exact
            # result. Model reads can continue with an explicit remainder.
            if (measure or not self.instructions.model_action_active
                    or any(secret in text for secret in self.config.secrets)):
                raise
            reason = str(error)
        page = self._range_page(path, parts, ranges, raw, text, clip_eof)
        if page is None:
            raise _RangeOutputLimit(reason)
        return page

    def _range_page(self, path, parts, ranges, raw, text, clip_eof):
        from .range_pages import fit_ranges

        cap, secrets = self.config.max_output, self.config.secrets
        metadata = {"path": path}
        if len(raw) > MAX_FILE:
            metadata["edit_limit_bytes"] = MAX_FILE
        else:
            metadata["sha256"] = digest(raw)

        def fits(row):
            self._check_cancelled()
            return (max(encoded_size(row), encoded_size(redact(row, secrets))) <= cap
                    and self._file_result_fits(row))

        def fit(maximum, render):
            def select(identity=None):
                nonlocal result
                if identity is not None:
                    metadata["read_id"] = identity
                result = self._largest_prefix(1, maximum, lambda n: {**metadata, **render(n)}, fits)
                self._check_cancelled()
                self._parts(path)
                if result is None:
                    raise _RangeOutputLimit(FILE_PAGE_BUDGET_ERROR)

            result = None
            if "sha256" in metadata:
                self.read_versions.remember(parts, metadata["sha256"], validate=select)
            else:
                select()
            return result

        return fit_ranges(text, ranges, clip_eof=clip_eof, budget=cap, check=self._check_cancelled, fit=fit)

    def _render_ranges(self, path, parts, ranges, raw, text, *, output_cap=None, wire_cap=None, clip_eof=False,
                       reader=None, measure=False, **metadata):
        output_cap = self.config.max_output if output_cap is None else output_cap
        selected, content_bytes, range_index, number = [], 0, 0, 0
        output_error = "ranges exceeds max-output; select fewer lines or matches, or use byte pages"
        if ranges:
            from .range_pages import physical_spans
            lines = reader(ranges) if reader else enumerate((text[a:b] for a, b in physical_spans(text)), 1)
            for number, line in lines:
                if number % 256 == 0:
                    self._check_cancelled()
                start, end = ranges[range_index]
                if number < start:
                    continue
                if len(line) > output_cap - content_bytes:
                    raise _RangeOutputLimit(output_error)
                displayed = f"{number}: {line}"
                content_bytes += len(displayed.encode("utf-8"))
                if content_bytes > output_cap:
                    raise _RangeOutputLimit(output_error)
                selected.append(displayed)
                if number == end:
                    range_index += 1
                    if range_index == len(ranges):
                        break
        self._check_cancelled()
        self._parts(path)
        secrets = self.config.secrets
        if range_index != len(ranges):
            in_bounds = ranges_before_eof(ranges, number)
            if clip_eof and in_bounds:
                ranges = in_bounds
                metadata.update(eof_clipped=True, total_lines=number)
            elif measure:
                return None
            else:
                error = {"error": "a requested range extends beyond the end of the file"}
                limit = {**error, "total_lines": number}
                guidance = {**limit, "first_out_of_range": ranges[range_index], "retry_ranges": in_bounds}
                for candidate in (guidance, limit):
                    if (max(encoded_size(candidate), encoded_size(redact(candidate, secrets))) <= output_cap
                            and self._file_result_fits(candidate)
                            and (wire_cap is None or self._result_wire_size(candidate) <= wire_cap)):
                        return candidate
                return error
        result = {"path": path, "content": "".join(selected), "ranges": ranges, "line_numbers": True,
                  "range_complete": True, **metadata}
        if measure:
            return {**result, "sha256": digest(raw)}

        def check_output(value):
            if max(encoded_size(value), encoded_size(redact(value, secrets))) > output_cap:
                raise _RangeOutputLimit(output_error)
            if not self._file_result_fits(value):
                raise _RangeOutputLimit(FILE_PAGE_BUDGET_ERROR)
            if wire_cap is not None and self._result_wire_size(value) > wire_cap:
                raise _RangeOutputLimit(SEARCH_RESULT_BUDGET_ERROR)

        if not ranges or any(secret in text for secret in secrets):
            result.pop("next_cursor", None)
            check_output(result)
        elif len(raw) > MAX_FILE:
            result["edit_limit_bytes"] = MAX_FILE
            check_output(result)
        else:
            result["sha256"] = hashlib.sha256(raw).hexdigest()
            result["read_id"] = self.read_versions.remember(
                parts, result["sha256"], validate=lambda identity: check_output({**result, "read_id": identity}))
        return result

    def _read_symbol(self, path, symbol, *, line_numbers, symbol_line=_MISSING, measure=False, offset=1, limit=None):
        language = language_for(path)
        if language is None:
            raise ToolError("symbol reads require a supported source language; use ordinary line reads")
        raw, text = self._measure_text(path) if measure else self._read_validated(path, scan_limit=MAX_FILE)
        try:
            index = SymbolIndex() if measure else self.index
            records = index.symbols(text, language, self._check_cancelled, spans=True)
        except IndexUnavailable:
            raise ToolError("symbol parsing reached a resource limit; use ordinary line reads") from None
        if records is None:
            raise ToolError("file could not be parsed for symbols; use ordinary line reads")
        budget = None if measure else self._wire_budget_for("read_file")
        if symbol is _MISSING:
            enclosing = enclosing_symbol(records, symbol_line)
            if (enclosing is None or not enclosing["name"].isprintable()
                    or redact(enclosing["name"], self.config.secrets) != enclosing["name"]):
                raise ToolError("no unique indexed declaration at symbol_line; use ordinary offset/limit reads")
            return self._symbol_page(path, raw, text, enclosing, line_numbers, symbol_line, offset, limit)
        matches = [item for item in records if item["name"] == symbol]
        if not matches:
            result = {"error": "symbol not found; use an exact indexed name or ordinary line reads", "symbol_match_count": 0}
            secrets = self.config.secrets
            hints = {**result, "symbol_suggestions": [], "symbol_suggestions_truncated": False}
            for item in nearby_symbols(records, symbol, self._check_cancelled):
                name = item["name"]
                if "\n" in name or terminal_text(name) != name or redact(name, secrets) != name:
                    continue
                suggestion = {key: item[key] for key in ("name", "start_line", "end_line")}
                candidates = hints["symbol_suggestions"]
                if len(candidates) == 8:
                    hints["symbol_suggestions_truncated"] = True
                    break
                candidate = {**hints, "symbol_suggestions": [*candidates, suggestion]}
                if not self._search_result_fits(candidate, budget):
                    hints["symbol_suggestions_truncated"] = True
                    continue
                hints = candidate
            if hints["symbol_suggestions"]:
                self._parts(path)
                return hints
            return result
        choices = matches if symbol_line is _MISSING else [item for item in matches if item["line"] == symbol_line]
        if len(choices) != 1:
            error = ("symbol is ambiguous; specify symbol_line or read by offset/limit" if symbol_line is _MISSING
                     else "symbol_line does not select one declaration; check locations or read by offset/limit")
            result = {"error": error, "symbol_match_count": len(matches),
                      "symbol_locations": [], "symbol_locations_truncated": True}
            for item in matches[:8]:
                location = {key: item[key] for key in ("start_line", "end_line")}
                location["symbol_line"] = item["line"]
                candidate = {**result, "symbol_locations": [*result["symbol_locations"], location],
                             "symbol_locations_truncated": False}
                if not self._search_result_fits(candidate, budget):
                    break
                result = candidate
            result["symbol_locations_truncated"] = len(result["symbol_locations"]) < len(matches)
            self._parts(path)
            return result
        return self._symbol_page(path, raw, text, choices[0], line_numbers, symbol_line, offset, limit)

    def _symbol_page(self, path, raw, text, selected, line_numbers, symbol_line, offset, limit):
        start, stop = selected["start_line"], selected["end_line"]
        if offset != 1 and not start <= offset <= stop:
            raise ToolError(f"offset {offset} is outside the declaration ({start}..{stop}); omit offset or use ordinary line reads")
        first = start if offset == 1 else offset
        cap = limit or 10000
        if symbol_line is not _MISSING and limit is not None:
            first = max(start, min(symbol_line - cap // 2, stop - cap + 1))

        def page(first):
            return self._line_page(path, raw, text, first, min(cap, stop - first + 1), line_numbers=line_numbers)

        result = page(first)
        if symbol_line is not _MISSING and result["end_line"] < symbol_line:
            # A long declaration can exhaust the output limit before the
            # requested line. Reuse the validated snapshot, never reopen it.
            result = page(symbol_line)
        if result["offset"] != start:
            result["truncated"] = True
        complete = not result["line_truncated"] and result["offset"] == start and result["end_line"] == stop
        result.update(symbol=selected["name"], symbol_start_line=start, symbol_end_line=stop, symbol_complete=complete)
        if symbol_line is not _MISSING:
            result["symbol_line"] = symbol_line
        self._parts(path)
        return result

    def _line_page(self, path, raw, text, offset, limit, *, line_numbers=False):
        selected, size, partial, capped, total = [], 0, False, False, 0
        # Iterate rather than allocating one list entry per line for a file
        # containing millions of blank lines. Keep CR/LF endings unchanged.
        for line in io.StringIO(text, newline=""):
            total += 1
            if total % 256 == 0:
                self._check_cancelled()
            if total < offset or total >= offset + limit or capped:
                continue
            displayed = f"{total}: " + line if line_numbers else line
            encoded = displayed.encode("utf-8")
            if size + len(encoded) > self.config.max_output:
                if not selected:
                    import codecs
                    selected.append(codecs.getincrementaldecoder("utf-8")().decode(
                        encoded[:self.config.max_output], final=False))
                    partial = True
                capped = True
                continue
            selected.append(displayed)
            size += len(encoded)
        self._check_cancelled()
        if offset > total and not (offset == 1 and not total):
            error = f"offset {offset} is beyond the end of the file ({total} lines)"
            if not total:
                raise _ReadPastEnd(error + ". File is empty")
            count = min(total, limit, 20)
            raise _ReadPastEnd(error + f". To inspect the end, retry with offset={total - count + 1}, limit={count}")
        end = offset - 1 + len(selected)
        truncated = partial or end < total
        result = {"path": path, "content": "".join(selected), "offset": offset, "end_line": end,
                "total_lines": total, "truncated": truncated, "line_truncated": partial,
                "next_offset": end + 1 if truncated and not partial else None}
        if line_numbers:
            result["line_numbers"] = True
        # Never expose a fingerprint of configured credentials that were masked
        # from content, including a secret outside the requested line range.
        if not any(secret in text for secret in self.config.credential_secrets):
            result["sha256"] = hashlib.sha256(raw).hexdigest()
        if len(raw) > MAX_FILE:
            result["edit_limit_bytes"] = MAX_FILE
        return result

    def grep(self, pattern, path=".", *, glob=_MISSING, ignore_case=False, literal=False, context=0, limit=100,
             output_mode="content", cursor=_MISSING, matches_per_file=_MISSING):
        self._require_tool("grep")
        if type(literal) is not bool:
            raise ToolError("literal must be a boolean; false uses RE2 regex, true uses exact text")
        result = self.search(pattern, path, glob=glob, ignore_case=ignore_case, regex=not literal,
                             context=context, limit=limit, output_mode=output_mode, cursor=cursor,
                             matches_per_file=matches_per_file)
        # Legacy search's regex=true suggestion does not apply to this API.
        result.pop("search_guidance", None)
        return result

    def _search_cursor(self, parts, raw, query, ignore_case, context, regex, line):
        binding = (str(self.root.path), parts, hashlib.sha256(raw).hexdigest(), query,
                   ignore_case, context, regex, line)
        payload = json.dumps(binding, ensure_ascii=True, separators=(",", ":")).encode()
        return f"s{hashlib.sha256(payload).hexdigest()}:{line}"

    def _match_location(self, parts, raw, text, line, query, ignore_case, matcher):
        if not self.config.tool_enabled("read_file") or any(secret in text for secret in self.config.secrets):
            return {}
        offset = match_byte_offset(text, line, query, ignore_case, matcher, self._check_cancelled)
        if offset is None:
            return {}
        self._check_cancelled()
        self._parts("/".join(parts))
        # Supply nearby context and never split a UTF-8 code point, even at byte zero.
        start = max(0, offset - 64)
        while start and raw[start] & 0xc0 == 0x80:
            start -= 1
        version = self._byte_version(parts, hashlib.sha256(raw).hexdigest())
        return {"line": line, "match_byte_offset": offset, "read_file_cursor": f"b{version}:{start}"}

    def _search_result_size(self, value):
        size = encoded_size(value)
        secrets = self.config.secrets
        return max(size, encoded_size(redact(value, secrets))) if secrets else size

    def _search_result_fits(self, value, wire_cap):
        return (self._search_result_size(value) <= self.config.max_output
                and (wire_cap is None or self._result_wire_size(value) <= wire_cap))

    @staticmethod
    def _search_position(cursor):
        if cursor is _MISSING or cursor == "start":
            return None
        invalid = "read cursor must be 'start' or a returned next_cursor"
        if not isinstance(cursor, str) or len(cursor) > 73:
            raise ToolError(invalid)
        signature, separator, position = cursor.rpartition(":")
        if (not separator or len(signature) != 65 or not signature.startswith("s")
                or any(char not in "0123456789abcdef" for char in signature[1:])
                or not position.isascii() or not position.isdecimal() or not 1 <= int(position) <= MAX_READ):
            raise ToolError(invalid)
        return int(position)

    def _search_start(self, cursor, position, text, parts, raw, query, ignore_case, context, regex):
        if position is None:
            return 1
        if (any(secret in text for secret in self.config.secrets)
                or cursor != self._search_cursor(parts, raw, query, ignore_case, context, regex, position)):
            raise ToolError("file or search settings changed; restart with cursor='start'")
        return position

    def _search_read(self, query, path, ignore_case, context, limit, matcher, cursor):
        self._require_tool("read_file")
        position = self._search_position(cursor)
        parts = self._parts(path)
        if self.config.project_instructions:
            self.instructions.register(parts[:-1])
        raw, text = self._read_validated(path)
        def page_cursor(line):
            return self._search_cursor(parts, raw, query, ignore_case, context, matcher is not None, line)

        start_line = self._search_start(cursor, position, text, parts, raw, query, ignore_case, context, matcher is not None)
        matches = matching_lines(text, query, ignore_case, context, self._check_cancelled, matcher,
                                 start_line=start_line)
        try:
            prefixes, following = match_window_prefixes(matches, limit)
            wire_cap = self._wire_budget_for("search", "grep")
            try:
                return self._render_search_page(path, parts, raw, text, prefixes, following, page_cursor,
                                                wire_cap=wire_cap)
            except _RangeOutputLimit as error:
                if not prefixes:
                    raise
                location = self._match_location(parts, raw, text, prefixes[0][0], query, ignore_case, matcher)
                if not location:
                    raise
                reason = "window exceeds max-output" if "max-output" in str(error) else "window exceeds request budget"
                result = {"error": f"{reason}; pass read_file_cursor to read_file as cursor",
                          "truncated": True, **location}
                next_line = prefixes[1][0] if len(prefixes) > 1 else following
                if next_line is not None:
                    with_next = {**result, "next_cursor": page_cursor(next_line)}
                    if self._search_result_fits(with_next, wire_cap):
                        return with_next
                if self._search_result_fits(result, wire_cap):
                    return result
                raise
        except RegexBudgetExceeded:
            return {"error": "read mode reached the regex work budget; no source window returned",
                    "truncated": True, "timed_out": True}

    def _render_search_page(self, path, parts, raw, text, prefixes, following, cursor, *,
                            window_cap=None, wire_cap=None, declarations=None, reader=None):
        pages = search_pages(prefixes, single_file=window_cap is None, declarations=declarations)
        reason = SEARCH_RESULT_BUDGET_ERROR
        for count, ranges, hits in pages:
            next_line = prefixes[count][0] if count < len(prefixes) else following
            metadata = {"matched_lines": count, "truncated": next_line is not None}
            if window_cap is None:
                metadata.update(output_mode="read", timed_out=False)
            if next_line is not None:
                metadata["next_cursor"] = cursor(next_line)
            if hits is not None:
                metadata["hits"] = hits
            try:
                return self._render_ranges(path, parts, ranges, raw, text, output_cap=window_cap,
                                           wire_cap=wire_cap, reader=reader, **metadata)
            except _RangeOutputLimit as error:
                reason = str(error)
        raise _RangeOutputLimit(reason)

    def _attach_match_reads(self, result, digests, wire_budget):
        """Spend only leftover space on versions of files whose lines survived paging."""
        if not digests or result.get("timed_out"):
            return
        paths = {hit["path"] for hit in result["matches"]}
        rows = []
        for path, digest in digests.items():
            self._check_cancelled()
            if path not in paths:
                continue
            parts = PurePosixPath(path).parts

            def validate(identity):
                row = {"path": path, "read_id": identity, "sha256": digest}
                if not self._search_result_fits({**result, "match_reads": [*rows, row]}, wire_budget):
                    raise _RangeOutputLimit(SEARCH_RESULT_BUDGET_ERROR)
                rows.append(row)

            try:
                self.read_versions.remember(parts, digest, validate=validate)
            except _RangeOutputLimit:
                continue
        if rows:
            result["match_reads"] = rows

    def _attach_match_symbols(self, result, hints, wire_budget):
        rows = []
        for hit in result["matches"]:
            row = hints.get((hit["path"], hit["line"]))
            if row and self._search_result_size([*rows, row]) <= MAX_MATCH_SYMBOL_BYTES:
                rows.append(row)
                if len(rows) == MAX_MATCH_SYMBOLS:
                    break
        if rows:
            fitted = self._largest_prefix(1, len(rows), lambda n: {**result, "match_symbols": rows[:n]},
                                          lambda value: self._search_result_fits(value, wire_budget))
            if fitted:
                result["match_symbols"] = fitted["match_symbols"]

    def search(self, query, path=".", *, glob=_MISSING, ignore_case=False, regex=False, context=0, limit=100,
               output_mode="content", cursor=_MISSING, matches_per_file=_MISSING):
        self._require_tool("search")
        if not isinstance(query, str) or not query or len(query) > 1000:
            raise ToolError("query must be a nonempty string (at most 1000 characters)")
        if not isinstance(ignore_case, bool):
            raise ToolError("ignore_case must be a boolean")
        if not isinstance(regex, bool):
            raise ToolError("regex must be a boolean")
        # A model can ask for too much surrounding context. Only ordinary
        # content searches may return an explicitly smaller subset in one
        # scan. Preserve direct API validation and cursor/window semantics.
        limited_context = (self.instructions.model_action_active and output_mode == "content"
                           and type(context) is int and context > MAX_SEARCH_CONTEXT)
        if limited_context:
            context = MAX_SEARCH_CONTEXT
        sides = context if isinstance(context, ContextSides) else (context,)
        if any(type(value) is not int or not 0 <= value <= MAX_SEARCH_CONTEXT for value in sides):
            raise ToolError(f"context must be an integer between 0 and {MAX_SEARCH_CONTEXT}. "
                            "Use read_file offset/limit or symbol for more surrounding code.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ToolError("limit must be an integer between 1 and 1000")
        window_mode = output_mode in WINDOW_MODES
        if not isinstance(output_mode, str) or output_mode not in ("content", "files", "count", "read", *WINDOW_MODES):
            raise ToolError("output_mode must be content, files, count, read, windows or symbols")
        if output_mode in ("files", "count") and context:
            raise ToolError("files/count output requires context=0; use content or read for surrounding lines")
        if cursor is not _MISSING and output_mode not in ("read", "symbols"):
            raise ToolError("cursor requires output_mode='read' or 'symbols'")
        if cursor is not _MISSING and glob is not _MISSING:
            raise ToolError("cursor requires a single explicit file path; omit glob")
        if matches_per_file is not _MISSING:
            if output_mode != "content" and not window_mode:
                raise ToolError("omit matches_per_file for this mode, or use output_mode='content' (1-1000) "
                                "or output_mode='windows' or 'symbols' (1-8)")
            maximum = MAX_WINDOW_MATCHES if window_mode else 1000
            if type(matches_per_file) is not int or not 1 <= matches_per_file <= maximum:
                raise ToolError(f"matches_per_file must be an integer from 1 to {maximum} for {output_mode} mode")
        if output_mode == "read":
            if glob is not _MISSING:
                raise ToolError("read mode requires a single explicit file path; omit glob")
            matcher = RegexMatcher(query, ignore_case, self._check_cancelled) if regex else None
            return self._search_read(query, path, ignore_case, context, limit, matcher, cursor)
        if window_mode:
            self._require_tool("read_file")
            if output_mode == "symbols":
                self._require_tool("project_map")
            limit = min(limit, MAX_SEARCH_WINDOW_FILES)
            if matches_per_file is _MISSING:
                matches_per_file = 1
        position = self._search_position(cursor)
        file_glob = FileSelector(glob) if glob is not _MISSING else None
        matcher = RegexMatcher(query, ignore_case, self._check_cancelled) if regex else None
        parts = self._parts(path)
        field = "matches" if output_mode == "content" else "files"
        result = {field: [], "truncated": False, "skipped_files": 0,
                  "files_read": 0, "bytes_read": 0, "entries_scanned": 0}
        if output_mode != "content":
            result["output_mode"] = output_mode
        shared = None
        if limited_context:
            result["context_limited_to"] = context
            result["truncated"] = True
        if output_mode == "content" and context and self.config.deduplicate_reads:
            shared = SharedSearchContext()
            result["shared_context"] = context._asdict() if isinstance(context, ContextSides) else context
        if regex:
            result["timed_out"] = False
        capped_content = output_mode == "content" and matches_per_file is not _MISSING
        limited_paths = set()
        if capped_content:
            result["limited_files"] = 0
        # Reserve the whole JSON envelope and counter growth, including redaction.
        envelope = {**result, "skipped_files": 5000, "files_read": 5000,
                    "bytes_read": MAX_READ + 1, "entries_scanned": 5001}
        if capped_content:
            envelope["limited_files"] = 5000
        remaining = self.config.max_output - self._search_result_size(envelope)
        # Hold at most eight already scanned windows (one scan budget in
        # total) until their combined instruction scopes are known.
        windows, upgrades = [], []
        wire_budget = None if window_mode else self._wire_budget_for("search", "grep")
        wire_remaining = None if wire_budget is None else wire_budget - self._result_wire_size(envelope)
        budget, stopped, oversized = MAX_READ, False, 0
        content_hits = 0
        # Lower bound before adding a nonempty path, escapes and optional context.
        min_hit_bytes = encoded_size({"path": "", "line": 1, "text": ""}) + 2
        locations = {}
        first_source = None
        collect_versions = (output_mode == "content" and not self.config.read_only
                            and self.config.tool_enabled("read_file") and self.config.tool_enabled("edit_lines"))
        digests = {}
        # Reuse validated text locally. Bound the extra indexing work across
        # the entire search to one ordinary file's byte budget.
        symbol_sources = {}
        symbol_budget = MAX_FILE if (output_mode in ("content", "symbols") and self.config.tool_enabled("project_map")
                                     and self.config.tool_enabled("read_file")) else 0

        def add_record(record):
            nonlocal remaining, wire_remaining, stopped
            shortened = None
            if shared:
                shortened, record = shared.propose(result[field], record)
            if output_mode == "content":
                # Reject very large lines before encoding. The preceding row
                # can only return bytes it already spent on its trailing lines.
                chars = len(record["text"])
                if context:
                    chars += sum(map(len, record["before"])) + sum(map(len, record["after"]))
                if chars > (self.config.max_output if shortened else remaining):
                    return False
            size = self._search_result_size(record) + 2
            # The record's outer quotes account for the comma and space between entries.
            wire_size = None if wire_remaining is None else self._result_wire_size(record)
            if shortened:
                previous = result[field][-1]
                size += self._search_result_size(shortened) - self._search_result_size(previous)
                if wire_size is not None:
                    wire_size += self._result_wire_size(shortened) - self._result_wire_size(previous)
            if (len(result[field]) >= limit or size > remaining
                    or wire_size is not None and wire_size > wire_remaining):
                result["truncated"] = True
                if output_mode != "content":
                    stopped = True
                return False
            if shortened:
                shared.shorten(result[field], shortened)
            result[field].append(record)
            remaining -= size
            if wire_size is not None:
                wire_remaining -= wire_size
            return True

        def locate_omitted(path, file_parts, raw, text, hit, *, displaced=False):
            # A requested context window is indivisible. Keep the matched
            # line separately, or a byte jump if even that line cannot fit.
            if (len(locations) >= MAX_SEARCH_WINDOW_FILES
                    or not self.config.tool_enabled("read_file") or not visible_path(self, path)
                    or any(secret in text for secret in self.config.secrets)):
                return
            base = {**result, "matches": [], "truncated": True} if displaced else result
            if context and len(hit["text"]) <= self.config.max_output:
                row = {"path": path, "line": hit["line"], "text": hit["text"], "context_omitted": True}
                if self._search_result_fits({**base, "match_locations": [row]}, wire_budget):
                    locations[path] = row
                    return
            location = self._match_location(file_parts, raw, text, hit["line"], query, ignore_case, matcher)
            if location:
                row = {"path": path, **location}
                if self._search_result_fits({**base, "match_locations": [row]}, wire_budget):
                    locations[path] = row

        def collect_window(path, file_parts, raw, text, matches):
            nonlocal stopped
            prefixes, following = match_window_prefixes(matches, matches_per_file)
            if not prefixes:
                return
            if output_mode == "symbols" and any(s in path or s in text for s in self.config.secrets):
                raise ToolError("source contains a configured credential")
            if len(windows) >= limit:
                result["truncated"] = stopped = True
                return
            if self.config.project_instructions:
                self.instructions.register(file_parts[:-1])
            if output_mode == "symbols":
                collect_match_source(path, raw, text)
            windows.append((path, file_parts, raw, text, prefixes, following))

        def add_window(path, file_parts, raw, text, prefixes, following):
            @lru_cache(maxsize=MAX_WINDOW_MATCHES)
            def page_cursor(line):
                return self._search_cursor(file_parts, raw, query, ignore_case, context, regex, line)

            declarations = None
            reader = None
            if output_mode == "symbols":
                declarations = {}
                reader = window_reader(text, self._check_cancelled)
                if path in symbol_sources:
                    self._parts(path)
                    language, _ = symbol_sources[path]
                    declarations = declarations_for_hits(text, language, [line for line, _ in prefixes], self.index,
                                                         self.config.secrets, self._check_cancelled)
            cap = MAX_SYMBOL_WINDOW_BYTES if declarations else MAX_SEARCH_WINDOW_BYTES

            def render(window_cap, wire_cap):
                return self._render_search_page(path, file_parts, raw, text, prefixes, following, page_cursor,
                                                window_cap=window_cap, wire_cap=wire_cap, declarations=declarations,
                                                reader=reader)

            try:
                left = len(windows) - len(result[field])
                share = None if wire_remaining is None else wire_remaining // left
                window_cap = min(cap, remaining - 2)
                fair_cap = min(window_cap, remaining // left - 2) if declarations else window_cap
                try:
                    record = render(fair_cap, share)
                except _RangeOutputLimit:
                    if share == wire_remaining and fair_cap == window_cap:
                        raise
                    record = render(window_cap, wire_remaining)  # A single useful window can exceed its share.
            except _RangeOutputLimit:
                # Keep a location even when one complete window cannot fit.
                result["truncated"] = True
                self._parts(path)
                record = {"path": path, "line": prefixes[0][0], "window_omitted": True}
            if not add_record(record):
                return False
            if declarations and left > 1 and record.get("read_id"):
                complete = sum(len(hit["lines"]) for hit in record["hits"] if hit.get("symbol_complete"))
                if complete < len(declarations) or record["matched_lines"] < len(prefixes):
                    upgrades.append((len(result[field]) - 1, render))
            return True

        def expand_windows():
            # Later files can use less than their share. Try earlier incomplete
            # declarations again using the same snapshots and visible IDs.
            nonlocal remaining, wire_remaining
            for position, render in upgrades:
                self._check_cancelled()
                previous = result[field][position]
                available = remaining + self._search_result_size(previous)
                wire = None if wire_remaining is None else wire_remaining + self._result_wire_size(previous)
                try:
                    expanded = render(min(MAX_SYMBOL_WINDOW_BYTES, available), wire)
                except (OSError, ToolError, ValueError):
                    continue  # The final privacy check still covers the first result.
                result[field][position] = expanded
                remaining = available - self._search_result_size(expanded)
                if wire is not None:
                    wire_remaining = wire - self._result_wire_size(expanded)

        def collect_match_source(path, raw, text):
            nonlocal symbol_budget
            version = collect_versions and len(digests) < MAX_SEARCH_WINDOW_FILES
            language = None
            if len(raw) <= symbol_budget and len(symbol_sources) < MAX_MAP_SOURCE_FILES:
                language = language_for(path)
            if not (version or language) or "\\" in path or len(path) > 4096:
                return
            secrets = self.config.secrets
            if any(secret in text or secret in path for secret in secrets):
                return
            if version:
                digests[path] = hashlib.sha256(raw).hexdigest()
            if language and path.isprintable() and redact(path, secrets) == path:
                symbol_sources[path] = language, text
                symbol_budget -= len(raw)

        def scan_file(directory, name, prefix, *, explicit=None):
            nonlocal budget, stopped, oversized, content_hits, first_source
            self._check_cancelled()
            if file_glob is not None and not file_glob.matches((*prefix, name)):
                return
            if budget <= 0:
                result["truncated"] = stopped = True
                return
            path = "/".join((*prefix, name))
            large = explicit is not None and explicit.st_size > MAX_FILE and self.config.tool_enabled("read_file")
            if large:
                raw, text = self._read_validated(path)
                self._parts(path)
            else:
                raw = self._read(directory, name, min(MAX_FILE, budget))
            self._check_cancelled()
            budget -= len(raw)
            result["bytes_read"] += len(raw)
            result["files_read"] += 1
            if (not large and len(raw) > MAX_FILE) or budget < 0:
                oversized += len(raw) > MAX_FILE
                result["skipped_files"] += 1
                result["truncated"] = True
                return
            if not large:
                text = self._decode(raw)  # Check all contents before returning even one hit.
            try:
                start = self._search_start(cursor, position, text, parts, raw, query, ignore_case, context, regex)
                matched = matching_lines(text, query, ignore_case, context, self._check_cancelled, matcher, start_line=start)
                if window_mode:
                    collect_window(path, (*prefix, name), raw, text, matched)
                elif output_mode == "content":
                    visible = tried_location = False
                    for number, hit in enumerate(matched, 1):
                        self._check_cancelled()
                        if capped_content and number > matches_per_file:
                            # Only the first extra hit proves that a line was omitted.
                            # Stop this file, not the directory walk.
                            limited_paths.add(path)
                            result["truncated"] = True
                            break
                        # Count omitted lines too. Do not allow a long line to
                        # hide later short matches, or to bypass the global cap.
                        if content_hits >= limit:
                            result["truncated"] = stopped = True
                            return
                        content_hits += 1
                        if not add_record({"path": path, **hit}):
                            result["truncated"] = True
                            if explicit is None:
                                available = remaining if wire_remaining is None else min(remaining, wire_remaining)
                                if available < min_hit_bytes + 1:
                                    stopped = True
                                    return
                                if available < min_hit_bytes + len(path):
                                    return  # A shorter path in a later file might still fit.
                                if not tried_location:
                                    tried_location = True
                                    locate_omitted(path, (*prefix, name), raw, text, hit)
                                continue
                            stopped = True
                            if not result[field]:
                                location = self._match_location(parts, raw, text, hit["line"], query, ignore_case, matcher)
                                if location and self._search_result_fits({**result, **location}, wire_budget):
                                    result.update(location)
                            return
                        if not visible and len(raw) <= MAX_FILE:
                            collect_match_source(path, raw, text)
                            if (explicit is None and wire_budget is not None
                                    and len(result[field]) == 1 and path in digests):
                                first_source = (path, (*prefix, name), raw, text, hit)
                            visible = True
                else:
                    count = 0
                    for _ in matched:
                        self._check_cancelled()
                        count += 1
                        if output_mode == "files":
                            break
                    # Counts describe a complete file scan. A timeout below
                    # must not publish a partial count as if it were exact.
                    if count:
                        add_record({"path": path, **({"count": count} if output_mode == "count" else {})})
            except RegexBudgetExceeded:
                result["timed_out"] = result["truncated"] = stopped = True

        def walk(fd, prefix, depth):
            nonlocal stopped
            if depth > 32:
                result["truncated"] = True
                return
            with fd.scandir() as iterator:
                for entry in iterator:
                    self._check_cancelled()
                    result["entries_scanned"] += 1
                    if result["entries_scanned"] > 5000:
                        result["truncated"] = stopped = True
                        return
                    if self.policy.excluded((*prefix, entry.name)) or is_link(entry):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not skip_directory(entry.name):
                                with fd.child(entry.name) as child:
                                    walk(child, (*prefix, entry.name), depth + 1)
                        elif entry.is_file(follow_symlinks=False):
                            scan_file(fd, entry.name, prefix)
                    except (OSError, ToolError, ValueError):
                        result["skipped_files"] += 1
                        result["truncated"] = True
                    if stopped:
                        return

        self._check_cancelled()
        with self._scope_parent(parts) as (parent, info):
            if info is not None and stat.S_ISREG(info.st_mode):
                scan_file(parent, parts[-1], parts[:-1], explicit=info)
            else:
                if cursor is not _MISSING:
                    raise ToolError("cursor requires a single explicit file path")
                with self._directory(parts) as fd:
                    walk(fd, parts, 0)
        self._check_cancelled()
        prior_ids = set()
        if window_mode:
            wire_budget = self._wire_budget_for("search", "grep")
            if wire_budget is not None:
                wire_remaining = wire_budget - self._result_wire_size(envelope)
                prior_ids = {identity for identity, _ in self.read_versions.snapshot()}
            if output_mode == "symbols" and result.get("timed_out"):
                windows.clear()
            for window in windows:
                self._check_cancelled()
                try:
                    if not add_window(*window):
                        break
                except (OSError, ToolError, ValueError):
                    if info is not None and stat.S_ISREG(info.st_mode):
                        raise
                    result["skipped_files"] += 1
                    result["truncated"] = True
            expand_windows()
        if oversized:
            candidate = {**result, "over_file_limit": oversized, "file_limit_bytes": MAX_FILE}
            if self.config.tool_enabled("read_file"):
                candidate["explicit_file_limit_bytes"] = MAX_READ
            if self._search_result_fits(candidate, wire_budget):
                result = candidate
        hints = {}
        if output_mode == "content" and (digests or symbol_sources) and not result.get("timed_out"):
            # Register eligible hit paths together, before measuring the final
            # budget. The policy check below still covers this extra work.
            self.policy.reload()
            for source in dict.fromkeys((*digests, *symbol_sources)):
                file_parts = PurePosixPath(source).parts
                if self.policy.excluded(file_parts):
                    symbol_sources.pop(source, None)
                    digests.pop(source, None)
                    continue
                if source not in digests:
                    continue
                try:
                    self.instructions.register(file_parts[:-1])
                except InstructionError:
                    symbol_sources.pop(source, None)
                    del digests[source]
            previous_budget = wire_budget
            wire_budget = self._wire_budget_for("search", "grep")
            # New AGENTS.md scopes can displace even the first match.
            # Use the original snapshot before the final privacy check.
            first = result["matches"][:1]
            if shared:
                shared.restore_tail(first)
            if (first_source and first_source[0] in digests and wire_budget is not None
                    and wire_budget < previous_budget
                    and self._result_wire_size({**result, "matches": first, "truncated": True}) > wire_budget):
                try:
                    locate_omitted(*first_source, displaced=True)
                except RegexBudgetExceeded:
                    result["timed_out"] = True
            hints = match_symbols(symbol_sources, result["matches"], self.index, self.config.secrets, self._check_cancelled)
        if result.get("timed_out"):
            locations.clear()
        if (window_mode or output_mode == "content") and (result[field] or locations):
            self.policy.reload()
            excluded = set()
            for source in dict.fromkeys(chain((record["path"] for record in result[field]), locations)):
                self._check_cancelled()
                file_parts = PurePosixPath(source).parts
                if self.policy.excluded(file_parts):
                    self.read_versions.discard(file_parts)
                    excluded.add(source)
                    result["truncated"] = True
                    result["skipped_files"] += 1
            if excluded:
                result[field] = [record for record in result[field] if record["path"] not in excluded]
                for source in excluded:
                    locations.pop(source, None)
            if capped_content:
                result["limited_files"] = len(limited_paths - excluded)
        if (not result[field] and not locations and "read_file_cursor" not in result and not regex
                and any(char in query for char in "|^$[]().*+?{}\\")):
            guidance = "Literal query; set regex=true for patterns. Not retried."
            candidate = {**result, "search_guidance": guidance}
            if self._search_result_fits(candidate, wire_budget):
                result = candidate
        if wire_budget is not None and output_mode == "content":
            result = self._fit_discovery_result(result, field, wire_budget, error=SEARCH_RESULT_BUDGET_ERROR, shared=shared)
        elif wire_budget is not None:
            # Check the combined result after counters and redaction are final.
            while self._result_wire_size(result) > wire_budget:
                if not result[field]:
                    raise ToolError(SEARCH_RESULT_BUDGET_ERROR)
                dropped = result[field].pop()
                identity = dropped.get("read_id")
                if identity is not None and identity not in prior_ids:
                    self.read_versions.forget(identity)
                result["truncated"] = True
        # Full matches and their versions take priority. Locations alone
        # never create editable reads.
        self._attach_match_reads(result, digests, wire_budget)
        for row in locations.values():
            candidate = {**result, "match_locations": [*result.get("match_locations", ()), row]}
            if self._search_result_fits(candidate, wire_budget):
                result = candidate
        if hints:
            self._attach_match_symbols(result, hints, wire_budget)
        return result

    def project_map(self, path=".", query="", include_calls=False, include_source=False):
        self._require_tool("project_map")
        self._check_cancelled()
        if type(include_calls) is not bool:
            raise ToolError("include_calls must be a boolean")
        if type(include_source) is not bool:
            raise ToolError("include_source must be a boolean")
        if not isinstance(query, str) or len(query.encode("utf-8")) > 256 or any(ord(char) < 32 or ord(char) == 127 for char in query):
            raise ToolError("query must be a literal string of at most 256 UTF-8 bytes without control characters")
        if query and not query.strip():
            raise ToolError("query must contain a non-whitespace character")
        query = query.strip().casefold()
        if include_calls and not query.replace("$", "_").isidentifier():
            raise ToolError("include_calls requires query to be one simple identifier, without a path or qualified name")
        if include_source:
            if not query:
                raise ToolError("include_source requires a declaration query")
            self._require_tool("read_file")
            query = query.replace("::", ".").replace("r#", "")

        def measure(record):
            size = encoded_size(record)
            if self.config.secrets:
                size = max(size, encoded_size(redact(record, self.config.secrets)))
            return size

        max_output = self.config.max_output
        map_budget = max_output - min(2048, max_output // 3) if include_source and max_output > 1024 else max_output
        selection = MapSelection(map_budget, measure, include_calls=include_calls,
                                 include_source=include_source) if query else None
        overview = None
        if self._map_task and not query:
            task, related_only, on_declaration = self._map_task
            overview = TaskMap(task, self._check_cancelled, related_only=related_only, on_declaration=on_declaration)
        symbol_options = {"spans": True} if include_source else {}
        sources = {}
        parts = self._parts(path)
        map_patterns = self.policy.patterns
        files, scanned, budget, truncated = [], 0, 8 * 1024 * 1024, False
        # Reserve the complete envelope; redaction can expand short credentials.
        size = measure({"files": [], "truncated": False})

        def scan_file(directory, name, prefix):
            nonlocal budget, size, truncated
            record = {"path": "/".join((*prefix, name))}
            if (overview is not None and overview.related_only and
                    (terminal_text(record["path"]) != record["path"] or "\n" in record["path"]
                     or redact(record["path"], self.config.secrets) != record["path"])):
                return True
            language = language_for(name)
            if language:
                raw = self._read(directory, name, min(MAX_FILE, budget))
                self._check_cancelled()
                budget -= len(raw)
                if len(raw) > MAX_FILE or budget < 0:
                    truncated = True
                    record["symbols_unavailable"] = True
                else:
                    try:
                        text = self._decode(raw)
                        if (include_calls or include_source or overview) and any(secret in text for secret in self.config.secrets):
                            raise ToolError("configured credential blocks source indexing")
                        if overview and language == "python" and overview.defer_python(record["path"], raw):
                            return True
                        symbols = self.index.symbols(text, language, self._check_cancelled, **symbol_options)
                        self._check_cancelled()
                        if symbols is None:
                            record["symbols_unavailable"] = True
                        else:
                            record["symbols"] = symbols
                            calls = []
                            if include_calls:
                                try:
                                    sites = self.index.call_sites(text, language, self._check_cancelled)
                                except IndexUnavailable:
                                    sites = None
                                if sites is None:
                                    record["symbols_unavailable"] = True
                                    truncated = True
                                else:
                                    from .call_sites import matching_calls
                                    calls = list(matching_calls(sites, query, include_source, self._check_cancelled))
                                    record["symbols"] = sorted([*symbols, *calls],
                                        key=lambda item: (item["line"], item.get("column", 0)))
                                    truncated |= sites["unresolved"]
                            if include_source:
                                matches = [item for item in symbols if match_score(
                                    item["name"].replace("::", ".").replace("r#", ""), query) == 3]
                                if matches or calls:
                                    sources[record["path"]] = None if len(matches) > 1 else (
                                        hashlib.sha256(raw).hexdigest(), matches[0] if matches else None, len(calls))
                    except IndexUnavailable:
                        truncated = True
                        record["symbols_unavailable"] = True
                    except (ValueError, ToolError):
                        record["symbols_unavailable"] = True
            if selection is not None:
                selection.add(record, query, self._check_cancelled)
                return True
            if overview is not None:
                overview.add(record, language, raw if "symbols" in record else None)
                if overview.overflow:
                    return True
            record_size = measure(record) + (2 if files else 0)
            if size + record_size > self.config.max_output:
                if overview is not None:
                    overview.overflow = True
                    return True
                # Keep a large module discoverable even when its symbol list is too big.
                record = {"path": record["path"], "symbols_unavailable": True}
                record_size = measure(record) + (2 if files else 0)
                truncated = True
            if size + record_size > self.config.max_output:
                return False
            files.append(record)
            size += record_size
            return True

        def walk(directory, prefix, depth):
            nonlocal scanned, truncated
            if depth > 32:
                truncated = True
                return
            with directory.scandir() as iterator:
                for entry in iterator:
                    self._check_cancelled()
                    scanned += 1
                    if scanned > 5000 or budget <= 0 or (selection is None and overview is None and size >= max_output):
                        truncated = True
                        return
                    if self.policy.excluded((*prefix, entry.name)) or is_link(entry):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not skip_directory(entry.name):
                                with directory.child(entry.name) as child:
                                    walk(child, (*prefix, entry.name), depth + 1)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        if not scan_file(directory, entry.name, prefix):
                            return
                    except (OSError, ToolError):
                        truncated = True

        with self._scope_parent(parts) as (parent, info):
            if info is not None and stat.S_ISREG(info.st_mode):
                # A file lookup is not a complete sweep: retain unrelated cache entries.
                scan_file(parent, parts[-1], parts[:-1])
                self._parts(path)  # Recheck privacy rules before publishing this explicit file.
            else:
                modes = (b"\0spans\0" if include_source else b"\0",)
                if include_calls:
                    modes += (b"\0calls\0",)
                with self._directory(parts) as directory, self.index.scan(lambda: not truncated, modes=modes):
                    walk(directory, parts, 0)
                    if overview and overview.overflow and not overview.prepare(self.index):
                        truncated = True
        self._check_cancelled()
        if selection is not None:
            result = selection.result(truncated, self._check_cancelled)
            return self._map_source_windows(result, sources, measure) if include_source else result
        result = {"files": sorted(files, key=lambda item: item["path"]), "truncated": truncated}
        if overview is not None:
            wire = self._wire_budget_for("project_map")
            if overview.overflow or wire is not None and self._result_wire_size(result) > wire:
                result = overview.result(self.index, max_output, measure, wire, self._result_wire_size)
            self._check_cancelled()
            self.policy.reload()
            if map_patterns != self.policy.patterns:
                raise ToolError("file privacy rules changed during project_map; retry the map")
        return result

    def _map_snapshots(self, records, sources):
        """Validate the bounded source set before budgeting or issuing read IDs."""
        snapshots = {}
        attempted = 0
        for record in records:
            self._check_cancelled()
            path = record["path"]
            source = sources.get(path)
            if source is None:
                continue
            if attempted >= MAX_MAP_SOURCE_FILES:
                break
            attempted += 1
            try:
                parts = self._parts(path)
                raw, text = self._read_validated(path, scan_limit=MAX_FILE)
                if hashlib.sha256(raw).hexdigest() != source[0]:
                    continue
                self.instructions.register(parts[:-1])
                snapshots[path] = parts, raw, text
            except (OSError, ToolError):
                continue
        return snapshots

    def _map_source_windows(self, result, sources, measure):
        ranked = result["files"]
        if len(result["files"]) > MAX_SEARCH_WINDOW_FILES:
            result["files"] = result["files"][:MAX_SEARCH_WINDOW_FILES]
            result["truncated"] = True
        snapshots = self._map_snapshots(result["files"], sources)
        wire_budget = self._wire_budget_for("project_map")
        if wire_budget is not None:
            result = self._fit_discovery_result(result, "files", wire_budget)
            if wire_budget >= 1024 and self._result_wire_size(result) > wire_budget // 2:
                smaller = self._fit_discovery_result(result, "files", wire_budget // 2)
                if smaller["files"] and smaller["files"][0]["path"] in snapshots:
                    result = smaller

        limited = not sources.keys() <= {record["path"] for record in result["files"]}
        for record in result["files"]:
            self._check_cancelled()
            path = record["path"]
            if path not in sources:
                continue
            if path not in snapshots:
                limited = True
                continue
            _, symbol, total_calls = sources[path]
            parts, raw, source_text = snapshots[path]
            calls = [item for item in record["symbols"] if item["kind"] == "call"]
            limited |= len(calls) < total_calls
            if symbol is None and not calls:
                continue
            output_cap = min(MAX_SEARCH_WINDOW_BYTES, self.config.max_output - measure(result))
            wire_cap = None if wire_budget is None else wire_budget - self._result_wire_size(result)
            try:
                for ranges, metadata, omitted in source_windows(symbol, calls, source_text, self._check_cancelled):
                    try:
                        window = self._render_ranges(path, parts, ranges, raw, source_text,
                                                     output_cap=output_cap, wire_cap=wire_cap, **metadata)
                    except _RangeOutputLimit:
                        continue
                    if "read_id" in window:
                        record.update(window)
                        limited |= omitted
                        break
                else:
                    limited = True
            except (OSError, ToolError):
                limited = True

        self.policy.reload()
        visible = []
        for record in result["files"]:
            self._check_cancelled()
            parts = PurePosixPath(record["path"]).parts
            if self.policy.excluded(parts):
                self.read_versions.discard(parts)
                result["truncated"] = limited = True
            else:
                visible.append(record)
        result.update(files=visible, source_limited=limited)
        if result.get("calls_are_syntactic") and len(ranked) > len(visible):
            # Preserve navigation to omitted callers after fitting all visible
            # source. No extra snapshots, file contents, or version handles.
            shown = {row["path"] for row in visible}
            extra = []
            for record in ranked:
                self._check_cancelled()
                path = record["path"]
                if (path in shown or self.policy.excluded(PurePosixPath(path).parts)
                        or terminal_text(path) != path or redact(path, self.config.secrets) != path):
                    continue
                lines = sorted({item["line"] for item in record.get("symbols", ()) if item["kind"] == "call"})
                if not lines:
                    continue
                item = {"path": path, "lines": lines[:MAX_MAP_SOURCE_LINES]}
                if not self._search_result_fits({**result, "other_call_lines": [*extra, item]}, wire_budget):
                    break
                extra.append(item)
                if len(extra) == MAX_SEARCH_WINDOW_FILES:
                    break
            if extra:
                result["other_call_lines"] = extra
        return result

    @staticmethod
    def _diff(path, before, after):
        # Use the same CR/LF/CRLF coordinates as read_file and edit_lines.
        def physical_lines(text):
            return io.StringIO(text or "", newline="").readlines()

        def display(line):
            if line.endswith("\n"):
                return line
            # A display LF alone would make CR look like a literal CRLF.
            marker = "CR line ending" if line.endswith("\r") else "No newline at end of file"
            return f"{line}\n\\ {marker}\n"

        diff = difflib.unified_diff(physical_lines(before), physical_lines(after),
                                    fromfile=path if before is not None else "/dev/null",
                                    tofile=path if after is not None else "/dev/null")
        return "".join(map(display, diff))

    def _snapshot(self, fd, name):
        try:
            data, info = self._read(fd, name, MAX_FILE), fd.stat(name)
        except FileNotFoundError:
            return None, None
        if len(data) > MAX_FILE:
            raise ToolError("file exceeds 512 KiB")
        return data, info

    def _unchanged(self, fd, name, before_raw, before_stat):
        data, info = self._snapshot(fd, name)
        if self._revision(info) != self._revision(before_stat) or data != before_raw:
            raise ToolError("file changed during approval; request a fresh diff")

    def _replace(self, fd, name, data, mode, before_stat, *, private=False, before_replace=None):
        if data is None:
            if before_replace is not None:
                before_replace()
            fd.unlink(name)
        else:
            temp = f".sprig-{uuid.uuid4().hex}.tmp"
            try:
                fd.write_new(temp, data, mode, private=private, permissions_from=name if before_stat else None)
                if before_replace is not None:
                    before_replace()
                fd.replace(temp, name)
            finally:
                try:
                    fd.unlink(temp)
                except FileNotFoundError:
                    pass
        fd.sync()

    def review_changes(self, identity=None, offset=0, snapshot=None, *, scopes=None):
        """User-local read-only inspection; not a model tool or workspace action."""
        from .change_review import catalog, page
        try:
            if identity is None and (type(offset) is not int or offset != 0 or snapshot is not None):
                raise ValueError("catalog inspection does not accept a page offset or snapshot")
            if identity is not None and scopes is not None:
                raise ValueError("select either a retained edit or a requirement's scope")
            return catalog(self, scopes=scopes) if identity is None else page(self, identity, offset, snapshot)
        except (OSError, ToolError, ChangeError, ValueError, TypeError, RuntimeError, RecursionError) as error:
            result = {"error": terminal_text(redact(str(error), self.config.secrets)), "network_contacted": False}
            if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > min(self.config.max_output, 16384):
                return {"error": "change review exceeds the output budget"}
            return result

    def change_action(self, action, *, target=None):
        """Local user controls only; deliberately absent from model tool schemas."""
        try:
            self._check_cancelled()
            if action == "changes":
                result = self.history.summary()
            elif action == "resolve":
                from .conflicts import resolve
                result = resolve(self, target)
            elif action == "repair":
                result = self._repair_python(target)
            elif action == "discard-history":
                description = "DISCARD exact edit backups (workspace files unchanged). Undo/redo will no longer be available.\n" + json.dumps(self.history.summary(), ensure_ascii=False)
                if not self.request_approval(description):
                    result = {"approved": False}
                else:
                    self._check_cancelled()
                    self.history.discard()
                    result = {"approved": True, "discarded": True}
            elif action in {"undo-batch", "redo-batch", "undo-to", "redo-to"}:
                from .batch_restore import restore
                return restore(self, action, target=target)
            else:
                result = self._restore_change(action)
            return redact(result, self.config.secrets)
        except (OSError, ToolError, ChangeError, ValueError) as exc:
            return {"error": redact(str(exc), self.config.secrets)}

    def _plan_repair(self, target):
        from .python_repair import Repair
        for tool in ("read_file", "edit_file", "edit_lines"):
            self._require_tool(tool)
        if self.jobs.unsettled() or self._edit_batch or self._edit_preview or getattr(self, "_restoring_batch", False):
            raise ToolError("wait for other operations before requesting a repair")
        sibling = None
        if target == "import":
            from .sibling_imports import propose
            sibling = propose(self)
            if sibling is None:
                raise ToolError("no single supported sibling import in the latest batch")
            sibling.verify(self)
            record = next(row for row in sibling.records if row["path"] == sibling.caller)
            revision = sibling.revisions[sibling.caller]
        else:
            record, revision = self.history.plan_repair(target)
        path = record["path"]
        if self.history.state["cursor"] != len(self.history.state["records"]):
            raise ToolError("repair would discard redo history; review /changes first")
        if (language_for(path) != "python" or record.get("origin") or record.get("reverts")
                or record["before"] is None or record["after"] is None):
            raise ToolError("repair needs the latest retained edit of an existing Python file")
        return Repair(record, revision, self.jobs.revision, self.history.state, target, sibling)

    def _repair_available(self, record, observation):
        """No cached plan or source. Approval always starts from a new observation."""
        if self.config.read_only or language_for(record["path"]) != "python":
            return False
        try:
            repair = self._plan_repair(record["id"])
            return repair.record == record and bool(self._repair_lines(record["path"], repair, *observation))
        except (ChangeError, ToolError):
            return False

    def _repair_python(self, target=None):
        """Local command only. Create a new, undoable edit from a retained backup or the latest batch."""
        if self.config.read_only:
            return {"approved": False, "changed": False, "error": "read-only mode blocks repairs"}
        repair = self._plan_repair(target)
        path = repair.record["path"]
        try:
            result = self._edit_file(path, repair=repair)
        except (ChangeError, OSError) as exc:
            if not self.history.state["pending"]:
                raise
            return {"action": "repair", "approved": True, "changed": False, "path": path,
                    "outcome": "uncertain", "error": "Inspect the file and pending backup before continuing: " + str(exc)}
        if not result["changed"]:
            return result
        return {"action": "repair", "path": path, "approved": True, "changed": True,
                "note": "Use /verify to recheck, or /undo to revert just this repair."}

    def _repair_lines(self, path, repair, raw, revision):
        from .python_repair import repair_edits
        record = repair.record
        if revision is None or revision != repair.revision or raw != unpack(record["after"]):
            raise ToolError("file changed outside the recorded edit; repair blocked")
        old, current = self._decode(unpack(record["before"])), self._decode(raw)
        if any(secret in old or secret in current for secret in self.config.secrets):
            raise ToolError("repair unavailable for protected content")
        if repair.sibling:
            return repair.sibling.edits()
        with self.collect_api_reviews():
            _, review, _ = self._edit_syntax(path, old, current, raw)
        edits = repair_edits(old, current, review)
        if not edits:
            raise ToolError("no unambiguous single-line repair for this edit")
        return edits

    def _restore_change(self, action, *, before_write=None, description_prefix=""):
        self._require_tool("edit_file")
        if getattr(self, "_restoring_batch", False) and before_write is None:
            raise ToolError("batch recovery is in progress")
        if self.config.read_only:
            return {"approved": False, "changed": False, "error": "read-only mode blocks undo/redo"}
        record, revision = self.history.plan(action)
        path = record["path"]
        expected = unpack(record["after"] if action == "undo" else record["before"])
        target = unpack(record["before"] if action == "undo" else record["after"])
        with self._parent(path) as (fd, name):
            current, info = self._snapshot(fd, name)
            if current != expected or self._revision(info) != revision:
                raise ToolError("file changed outside the recorded edit; undo/redo blocked to preserve external changes")
            before = None if current is None else self._decode(current)
            after = None if target is None else self._decode(target)
            if any(secret in (text or "") for secret in self.config.credential_secrets for text in (before, after)):
                raise ToolError("configured API key must not appear in change backups")
            description = action.upper() + " " + json.dumps(path) + "\n" + (self._diff(path, before, after) or "(empty file create/delete)")
            if os.name == "nt" and info is None and target is not None:
                description += "\nRe-created Windows file uses a private current-user ACL; previous shared access is not restored."
            if not self.request_approval(description_prefix + description):
                return {"approved": False, "changed": False}
            if before_write is not None:
                before_write()
            self._parts(path)  # File privacy rules may have changed during review.
            self._unchanged(fd, name, current, info)
            self._check_cancelled()
            try:
                self.read_versions.discard(self._parts(path))
                self.history.begin_restore(action, path)
                self._replace(fd, name, target, record["mode"], info,
                              private=os.name == "nt" and info is None and target is not None)
                self.history.complete(self._revision(fd.stat(name)) if target is not None else None)
            except (OSError, ChangeError) as error:
                return {"approved": True, "changed": False, "outcome": "uncertain", "path": path, "action": action,
                        "error": "Restore outcome is uncertain; inspect current files and the pending backup before continuing: " + str(error)}
        return {"approved": True, "changed": True, "path": path, "action": action,
                "file_removed": target is None,
                "note": "Workspace changed; previous model conclusions and acceptance results need rechecking."}

    def edit_lines(self, /, path=_MISSING, read_id=_MISSING, edits=_MISSING, patch=_MISSING, **unsupported):
        self._require_tool("edit_lines")
        if self.config.read_only:
            return {"approved": False, "changed": False, "error": "read-only mode blocks file writes"}
        # Reject the entire proposal before looking up an ID. Never guess an
        # alias or echo a potentially long or sensitive keyword in a TypeError.
        if error := line_argument_error(path, edits, patch, unsupported, missing=_MISSING):
            return error
        digest = self._edit_revision(path, read_id)
        if isinstance(digest, dict):
            return digest
        try:
            result = self._edit_file(path, sha256=digest, line_edits=edits, line_patch=patch, read_id=read_id)
        except (PatchFailure, LineEndingFailure, DuplicateBOM) as failure:
            if isinstance(failure, LineEndingFailure) and patch is not _MISSING:
                # Parsed hunks correspond one-to-one to replacements. A patch has no new/lines fields.
                failure = PatchFailure("Check the hunk's line ending and EOF marker to avoid joining lines.",
                                       failure.details["index"], "patch_format")
            result = {"error": str(failure), "changed": False}
            if not self.config.tool_enabled("read_file"):
                return result
            return with_edit_failure(self.config, result, {"source": "read_id", **failure.details})
        if isinstance(result, dict) and "edit_failure" in result:
            result["edit_failure"] = {**result["edit_failure"], "source": "read_id"}
        return result

    def _edit_revision(self, path, read_id):
        if read_id is _MISSING:
            return {"error": "edit_lines requires read_id from read_file", "changed": False,
                    "edit_failure": {"reason": "missing_revision", "source": "read_id"}}
        if not valid_read_id(read_id):
            return {"error": "read_id must be a complete identifier returned by read_file", "changed": False,
                    "edit_failure": {"reason": "invalid_revision", "source": "read_id"}}
        parts = self._parts(path)
        digest = self.read_versions.resolve(read_id, parts)
        if digest is None:
            return {"error": "read_id is not valid for this file/current run; read_file again", "changed": False,
                    "edit_failure": {"reason": "unknown_read_id", "source": "read_id"}}
        return digest

    def _edit_syntax(self, path, before, after, data, previous_formats=(), *, binding_guard=None):
        language = language_for(path)
        if language is None:
            return None, None, ()

        review = None
        if (language == "python" and not self._edit_preview
                and (self._api_reviews is not None or self.config.syntax_guard or binding_guard is not None)
                and self.config.tool_enabled("read_file")):
            from .python_api import EditReview
            review = EditReview(self._check_cancelled, creating=before is None, previous_formats=previous_formats,
                                binding_guard=binding_guard)
        on_python = review.observe if review else binding_guard.inspect if binding_guard else None

        def inspect(text):
            try:
                return self.index.syntax.diagnostics(text, language, self._check_cancelled, on_python=on_python)
            except (IndexUnavailable, RecursionError, MemoryError):
                return {"status": "unavailable", "reason": "parse_limit"}
            except (ImportError, ValueError, RuntimeError):
                return {"status": "unavailable", "reason": "parser_unavailable"}

        report = {"language": language, "parser": "python_ast" if language == "python" else "tree_sitter",
                  "before": {"status": "absent"} if before is None else inspect(before), "after": inspect(after),
                  "sha256": hashlib.sha256(data).hexdigest(), "not_acceptance": True}
        if language == "python":
            report["python_version"] = ".".join(map(str, sys.version_info[:3]))
        return report, review.report if review else None, review.active_formats if review else ()

    def edit_file(self, path, old=_MISSING, new=_MISSING, *, edits=_MISSING, sha256=_MISSING,
                  line_edits=_MISSING, line_patch=_MISSING, read_id=_MISSING):
        if read_id is not _MISSING:
            self._require_tool("edit_file")
            self._require_tool("read_file")
            self._require_tool("edit_lines")
            if self.config.read_only:
                return {"approved": False, "changed": False, "error": "read-only mode blocks file writes"}
            if any(v is not _MISSING for v in (sha256, line_edits, line_patch)) or old == "":
                raise ToolError("read_id on edit_file requires nonempty old/new or exact replacements on an existing file")
            revision = self._edit_revision(path, read_id)
            if isinstance(revision, dict):
                return revision
            return self._edit_file(path, old, new, edits=edits, sha256=revision, read_id=read_id)
        return self._edit_file(path, old, new, edits=edits, sha256=sha256, line_edits=line_edits, line_patch=line_patch)

    def _edit_file(self, path, old=_MISSING, new=_MISSING, *, edits=_MISSING, sha256=_MISSING,
                   line_edits=_MISSING, line_patch=_MISSING, repair=None, read_id=None, resolution=None):
        self._require_tool("edit_file")
        if self.config.read_only:
            return {"approved": False, "changed": False, "error": "read-only mode blocks file writes"}
        multiple = edits is not _MISSING
        by_line = line_edits is not _MISSING or line_patch is not _MISSING
        if repair:
            replacements = []
        elif by_line:
            if multiple or old is not _MISSING or new is not _MISSING:
                raise ToolError("choose old/new, edits, or sha256 plus line_edits")
            if sha256 is _MISSING:
                return {"error": "line_edits require full sha256 from read_file; prefer edit_lines with read_id", "changed": False,
                        "edit_failure": {"reason": "missing_revision", "source": "sha256"}}
            if not isinstance(sha256, str) or len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
                return {"error": "sha256 must be 64 lowercase hex characters from read_file; prefer edit_lines with read_id", "changed": False,
                        "edit_failure": {"reason": "invalid_revision", "source": "sha256"}}
            if line_patch is not _MISSING:
                if line_edits is not _MISSING:
                    raise ToolError("choose line_edits or line_patch, not both")
            else:
                validate_edits(line_edits, MAX_FILE, self._check_cancelled)
            replacements = []
        elif sha256 is not _MISSING and read_id is None:
            raise ToolError("sha256 requires line_edits")
        elif multiple:
            if old is not _MISSING or new is not _MISSING:
                raise ToolError("provide old/new or edits, not both")
            if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS:
                raise ToolError("edits must contain between 1 and 32 replacements")
            if any(not isinstance(edit, dict) or set(edit) != {"old", "new"} for edit in edits):
                raise ToolError("each edit must contain only old and new")
            replacements = [(edit["old"], edit["new"]) for edit in edits]
        else:
            replacements = [(old, new)]
        total = 0
        for previous, replacement in replacements:
            self._check_cancelled()
            if not isinstance(previous, str) or not isinstance(replacement, str):
                raise ToolError("old and new must be strings")
            if multiple and not previous:
                raise ToolError("edits require nonempty old text in an existing file")
            sizes = len(previous.encode("utf-8")), len(replacement.encode("utf-8"))
            if max(sizes) > MAX_FILE:
                raise ToolError("edit exceeds 512 KiB")
            total += sum(sizes)
            if multiple and total > MAX_FILE:
                raise ToolError("combined edits exceed 512 KiB")
        parts = self._parts(path)
        rules = self.instructions.prepare_action(parts[:-1])
        added_endings = None
        positions = [] if self.config.syntax_guard and self.config.tool_enabled("read_file") else None
        with self._parent(path) as (fd, name):
            before_raw, before_stat = self._snapshot(fd, name)
            before = self._decode(before_raw or b"")
            if resolution is not None:
                resolution(before_raw, before_stat)
            if self._edit_batch is not None:
                self._edit_batch.check_source(self, parts, before_raw, before_stat)
            if read_id is not None and not by_line and digest(before_raw) != sha256:
                return {"error": "file revision changed; read the file again before replacing text", "changed": False,
                        "edit_failure": {"reason": "stale_revision", "source": "read_id"}}
            if repair:
                line_edits = self._repair_lines(path, repair, before_raw, self._revision(before_stat))
                validate_edits(line_edits, MAX_FILE, self._check_cancelled)
                after = replace_lines(before, line_edits, self._check_cancelled)
            elif by_line:
                if before_stat is None:
                    raise ToolError("line_edits require an existing file")
                if hashlib.sha256(before_raw).hexdigest() != sha256:
                    return {"error": "file revision changed; read the file again before proposing line_edits", "changed": False,
                            "edit_failure": {"reason": "stale_revision"}}
                if line_patch is not _MISSING:
                    line_edits = parse_edits(before, line_patch, MAX_FILE, self._check_cancelled)
                elif read_id is not None and self.review_line_endings and self.instructions.model_action_active:
                    added_endings = {}
                after = replace_lines(before, line_edits, self._check_cancelled, review=added_endings,
                                      positions=positions)
            elif before_stat is None:
                if multiple:
                    raise ToolError("edits require an existing file")
                if old:
                    raise ToolError("new files require old to be empty")
                after = new
            else:
                spans = []
                for index, (previous, replacement) in enumerate(replacements, 1):
                    self._check_cancelled()
                    start = before.find(previous) if previous else -1
                    # Search from start+1: even overlapping repeated matches
                    # are ambiguous (for example 'aa' within 'aaa').
                    second = before.find(previous, start + 1) if start >= 0 else -1
                    if start < 0 or second >= 0:
                        result = {"error": "old must match exactly once in an existing file", "changed": False}
                        navigate = (self.config.tool_enabled("read_file")
                                    and not any(secret in before for secret in self.config.secrets))
                        detail = failure_details(before, previous, index,
                                                 (start, second) if second >= 0 else (), self._check_cancelled,
                                                 replacement=replacement, navigate=navigate)
                        return with_edit_failure(self.config, result, detail)
                    spans.append((start, start + len(previous), replacement, index))
                spans.sort(key=lambda span: span[0])
                if any(left[1] > right[0] for left, right in zip(spans, spans[1:])):
                    raise ToolError("replacement matches overlap in the original file")
                chunks, end, shift = [], 0, 0
                for start, stop, replacement, index in spans:
                    if positions is not None:
                        left = start + shift
                        positions.append((index, stop, left, left + len(replacement)))
                        shift = left + len(replacement) - stop
                    chunks.extend((before[end:start], replacement))
                    end = stop
                chunks.append(before[end:])
                after = "".join(chunks)
                if read_id is not None and after.startswith("\ufeff\ufeff") and not before.startswith("\ufeff\ufeff"):
                    return {"error": "Duplicate UTF-8 BOM. Remove the extra leading U+FEFF.", "changed": False,
                            "edit_failure": {"source": "read_id", "reason": "duplicate_bom"}}
            data = after.encode("utf-8")
            if len(data) > MAX_FILE:
                raise ToolError("result exceeds 512 KiB")
            self._decode(data)
            if any(secret in before or secret in after for secret in self.config.credential_secrets):
                raise ToolError("configured API key must not appear in change backups")
            config, version = self.config, self._conversation_version
            previous_formats = ()
            if self._format_history and parts in self._format_history and before_stat is not None:
                expected, prior, _ = self._format_history[parts]
                if digest(before_raw) == expected:
                    previous_formats = prior
            binding_guard = None
            if config.python_binding_guard and before_stat is not None and language_for(path) == "python":
                from .python_imports import BindingGuard
                binding_guard = BindingGuard(self._check_cancelled)
            guarded = ((config.syntax_guard or binding_guard is not None)
                       and self._edit_preview != "fragment" and (before_stat is None or before != after))
            if guarded:
                syntax, review, active = self._edit_syntax(path, before if before_stat else None, after, data,
                                                           previous_formats, binding_guard=binding_guard)
                self._check_cancelled()
                issue = first_parse_error(syntax)
                if config.syntax_guard and issue and issue["before"] in {"parsed", "absent"}:
                    problem = "Syntax guard: proposal does not parse"
                    failure = {"reason": "syntax_guard"}
                    if config.tool_enabled("read_file"):
                        problem = f"Syntax guard: proposed {issue['language']} parse error"
                        if "diagnostic" in issue:
                            failure["diagnostic"] = issue["diagnostic"]
                        if "line" in issue:
                            problem += f" at line {issue['line']}, column {issue['column']}"
                            if positions:
                                failure["position"] = proposal_position(
                                    before, after, positions, issue, self._check_cancelled, hunk=line_patch is not _MISSING)
                    return with_edit_failure(config, {"error": problem + ". Revise and retry.", "changed": False}, failure)
                if (binding_guard and binding_guard.issue and syntax["before"]["status"] == "parsed"
                        and syntax["after"]["status"] == "parsed"):
                    failure = {"reason": "python_binding"}
                    problem = "Python binding guard: check the proposed changes."
                    if config.tool_enabled("read_file"):
                        failure.update(binding_guard.issue)
                        if failure.get("issue") == "extra_receiver":
                            problem = (f"Python binding guard: bound call at L{failure['line']} already supplies its receiver."
                                       f" Check the first argument against L{failure['declaration_line']}.")
                        elif failure.get("issue") == "orphaned_class_body":
                            problem = (f"Python binding guard: removed class header at old L{failure['before_line']}."
                                       f" Its method at proposed L{failure['line']} replaces L{failure['declaration_line']}."
                                       " If inserting a class, preserve the following header.")
                        else:
                            problem = (f"Python binding guard: removed {failure['binding']} at old L{failure['before_line']}"
                                       f" still used at proposed L{failure['line']}.")
                    return with_edit_failure(config, {"error": problem, "changed": False}, failure)
            if self._edit_preview:
                return EditPreview(path, parts, self._revision(before_stat), digest(before_raw), digest(data), rules,
                                   line_edits if by_line else None)
            calls = ()
            if self._edit_batch is not None:
                calls = self._edit_batch.check_proposal(parts, data)
            if before_stat is not None and before == after:
                return {"changed": False}
            diff = self._diff(path, before if before_stat else None, after)
            label = f" (combined edit_lines calls {', '.join(map(str, calls))})" if calls else ""
            adjustment = None
            if added_endings:
                ending = next(iter(added_endings.values()))
                adjustment = {"eol": ending, "edits": sorted(added_endings)}
                noun = "edit" if len(added_endings) == 1 else "edits"
                indices = ", ".join(map(str, adjustment["edits"]))
                label += f"\nPreview adds {ending} after {noun} {indices} to keep the following text on a separate line."
            operation = "REPAIR (unverified Python insertions)" if repair else "WRITE"
            if repair and repair.sibling:
                hint = repair.sibling
                label += (f"\nUnbound call L{hint.call_line}. Possible definition in {json.dumps(hint.source)} "
                          f"L{hint.definition_line}. Check the import and possible cycles.")
            elif repair and repair.target:
                label += f"\nSource change {repair.target}. Other files are not restored."
            if resolution is not None:
                operation = "RESOLVE (text only, no staging)"
            if guarded and review:
                from .python_api import approval_warning
                label += approval_warning(review)
            if not self.request_approval(f"{operation} {json.dumps(path)}{label}\n{diff or '(create empty file)'}"):
                return {"approved": False, "changed": False}
            # Unless the user opted into preflight, parse only after approval.
            if not guarded:
                syntax, review, active = self._edit_syntax(path, before if before_stat else None, after, data,
                                                           previous_formats)
            if repair:
                if (self.config is not config or self._conversation_version != version or self.jobs.unsettled()
                        or self.jobs.revision != repair.jobs or self.history.state is not repair.journal):
                    raise ToolError("repair context changed; request a new diff")
                if repair.sibling:
                    repair.sibling.verify(self)
                elif self.history.plan_repair(repair.target) != (repair.record, repair.revision):
                    raise ToolError("repair context changed; request a new diff")
                if not syntax or syntax["after"]["status"] != "parsed":
                    raise ToolError("could not validate Python syntax; repair was not written")
            # Recheck after approval: an editor may have changed the file while the user read the diff.
            self._parts(path)
            self.instructions.recheck_action(parts[:-1], rules)
            self._unchanged(fd, name, before_raw, before_stat)
            if self._edit_batch is not None:
                self._edit_batch.check_pending(self)
            if resolution is not None:
                resolution(before_raw, before_stat)
            self._check_cancelled()
            if self.config is not config or self._conversation_version != version:
                raise ToolError("edit owner or policy changed during approval; request a fresh diff")
            if read_id is not None:
                self._require_tool("edit_lines")
                if self.read_versions.resolve(read_id, parts) != sha256:
                    raise ToolError("read_id expired during approval; read the file again and request a fresh diff")
            self.read_versions.discard(parts)
            mode = stat.S_IMODE(before_stat.st_mode) & 0o777 if before_stat else 0o600
            self.history.begin_edit(path, before_raw, data, mode, self._revision(before_stat),
                                    batch=self._edit_batch.backup_label() if self._edit_batch is not None else None)
            self._replace(fd, name, data, mode, before_stat)
            self.history.complete(self._revision(fd.stat(name)))
        result = {"approved": True, "changed": True, "path": path}
        written_digest = digest(data)
        if self._api_reviews is not None and self.config is config and self._conversation_version == version:
            if self._format_history is not None:
                self._format_history.pop(parts, None)
                if active:
                    from .python_formats import warning_locations
                    if len(self._format_history) >= 8:
                        self._format_history.pop(next(iter(self._format_history)))
                    self._format_history[parts] = written_digest, active, warning_locations(review)
            if review:
                self._api_reviews.append((path, written_digest, review))
        if by_line:
            result["sha256"] = written_digest
        if syntax is not None:
            # A patch has a single outer output budget. Preserve the location
            # before trimming this intermediate file receipt to its own limit.
            if self._edit_batch is not None and (issue := first_parse_error(syntax)):
                self._edit_batch.syntax_errors[path] = issue
            result["syntax"] = syntax
            if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > self.config.max_output:
                result["syntax"] = {"status": "omitted", "reason": "output_limit", "not_acceptance": True}
                if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > self.config.max_output:
                    del result["syntax"]
        if (self.config is config and self._conversation_version == version
                and config.tool_enabled("read_file") and config.tool_enabled("edit_lines")
                and not any(secret in after for secret in config.secrets)):
            def fits(value):
                return max(encoded_size(value), encoded_size(redact(value, config.secrets))) <= config.max_output

            def fit(identity):
                if not fits({**result, "read_id": identity}):
                    raise ToolError("edit result has no space for a read identifier")

            try:
                new_id = self.read_versions.remember(parts, written_digest, validate=fit)
            except ToolError:
                pass
            else:
                result["read_id"] = new_id
                if not by_line and fits({**result, "sha256": written_digest}):
                    result["sha256"] = written_digest
        if adjustment:
            candidate = {**result, "added_line_endings": adjustment}
            if len(json.dumps(redact(candidate, config.secrets), ensure_ascii=False).encode()) <= config.max_output:
                result = candidate
        return result

    def mcp(self, action="status", **arguments):
        self._require_tool("mcp")
        try:
            return self.mcp_manager.control(action, **arguments)
        finally:
            if action not in {"status", "result"}:
                self.read_versions.clear()  # Includes uncertain/cancelled external delivery.

    def skill(self, name, path="SKILL.md", offset=0, page_sha256=None):
        self._require_tool("skill")
        return self.skills.load(name, path, offset, page_sha256=page_sha256,
                                model_action=self.instructions.model_action_active)

    def question(self, questions):
        self._require_tool("question")
        questions = validate_questions(questions, self.config.secrets)
        if not callable(self.ask):
            return {"answered": False, "error": "interactive questions are unavailable; wait for explicit user input instead of assuming a choice",
                    "not_authorization": True}
        self._check_cancelled()
        answers = self.ask(questions)
        self.root.ensure_open()
        self._check_cancelled()
        if answers is None:
            return {"answered": False, "dismissed": True, "not_authorization": True}
        return answer_result(questions, answers, self.config.max_output, self.config.secrets)

    def read_log(self, log_id, offset=0, *, query=None):
        self._require_tool("read_log")
        return self.logs.read(log_id, offset, query=query, wire_budget=self._wire_budget_for("read_log"), model_view=True)

    def log_control(self, action="list", **arguments):
        self.root.ensure_open()
        self._check_cancelled()
        if action == "list":
            return self.logs.list()
        if action == "read":
            return self.logs.read(**arguments)
        if action == "clear":
            return self.logs.clear(self.request_approval)
        raise ToolError("unknown command log operation")

    def _retain_log(self, preview, capture, result):
        if capture is None:
            return result
        self._check_cancelled()
        text, limited = capture.finish()
        if "unavailable" in preview or type(result.get("returncode")) is not int:
            result["log"] = {"saved": False, "reason": "log storage unavailable or command did not produce an exit status"}
            return result
        try:
            result["log"] = self.logs.save(preview, text, limited, result)
        except ValueError as error:
            result["log"] = {"saved": False, "reason": str(error)}
        except (OSError, ChangeError):
            # Command outcome remains authoritative even if optional logging
            # fails, including an uncertain replace/sync outcome.
            result["log"] = {"saved": False, "outcome": "unknown", "reason": "command log save failed; inspect /logs before relying on retention"}
        return result

    def _finish_foreground(self, result, stream, preview, capture, memory_generation):
        summary = stream.finish()
        if summary is not None:
            if (self._check_output is not None and summary["output_truncated"]
                    and result.get("returncode") and complete_output(result)):
                # Do not look up a log ID, accept a saved preview, or keep a
                # second transcript. The caller extracts locations immediately.
                self._check_output.append(redact(result, self.config.secrets))
            if memory_generation is not None and summary["output_truncated"]:
                result["log"] = self.logs.retain_memory(memory_generation, result)
            result.update(summary)
        if self.emit_output:
            result["streamed"] = True
        if preview is not None and capture is None:
            result["log"] = {"saved": False, "reason": "command log storage unavailable before approval"}
        return self._retain_log(preview, capture, result)

    def run_check(self, index):
        self._require_tool("run_check")
        if self.config.read_only:
            return {"approved": False, "error": "read-only mode blocks command execution"}
        if type(index) is not int or not 1 <= index <= len(self.config.checks):
            raise ToolError("select a check number from the configured checks")
        revision = self.jobs.revision
        if self.jobs.unsettled():
            raise ToolError("wait for owned background commands to settle before running a configured check")
        owner = (self.config, self._conversation_version)
        reads = self.read_versions.snapshot()
        argv, cwd = self.config.fixed_checks()[index - 1]
        result = self.run(list(argv), cwd=cwd)
        if cwd != ".":
            result["cwd"] = cwd
        if self.jobs.revision != revision or self.jobs.unsettled():
            result.update(outcome="uncertain", error="background state changed during the configured check")
        if reads and command_settled(result):
            self.revalidate_check_reads(reads, owner, revision)
        return {"check": index, "overall_acceptance": False, **result}

    def _python_import_hint(self, argv, parts, result):
        if (result.get("approved") is not True or result.get("returncode") not in (1, 2, 4)
                or any(result.get(key) for key in ("timed_out", "output_limited", "output_truncated",
                                                   "cancelled", "interrupted", "skipped", "outcome", "error"))
                or not self.config.tool_enabled("read_file")):
            return
        program = PureWindowsPath(argv[0]).name.casefold()
        if not re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)?)?(?:\.exe)?", program):
            return
        index = 1
        while index < len(argv) and argv[index] in {"-B", "-I", "-E", "-s", "-S"}:
            index += 1
        pytest = argv[index:index + 2] == ["-m", "pytest"]
        if pytest:
            if result["returncode"] not in (2, 4) or any("pythonpath=" in arg for arg in argv[index + 2:]):
                return
        elif (result["returncode"] != 1 or index + 1 >= len(argv) or argv[index] != "-c"
              or "sys.path" in argv[index + 1]):
            return
        match = re.search(r"(?m)^[ \t]*(?:E[ \t]+)?ModuleNotFoundError: No module named '([a-zA-Z_][a-zA-Z0-9_]{0,63})'[ \t]*\r?$",
                          result.get("output", ""))
        if not match:
            return
        name = match[1]
        for tail in ((name, "__init__.py"), (name + ".py",)):
            self._check_cancelled()
            try:
                with self._open_read("/".join((*parts, "src", *tail))):
                    break
            except (OSError, ValueError, ToolError):
                continue
        else:
            return
        diagnostic = {"module": name, "source_directory": "src"}
        if pytest:
            diagnostic.update(kind="pytest_source_import", suggested_args=["-o", "pythonpath=src"],
                              hint="Use these pytest options if its rootdir is the command directory. Propose any rerun for fresh approval.")
        else:
            diagnostic.update(kind="python_source_import",
                              hint="For local imports use import sys; sys.path.insert(0, 'src') first. Reruns need fresh approval.")
        candidate = {**result, "diagnostic": diagnostic}
        if encoded_size(redact(candidate, self.config.secrets)) <= self.config.max_output:
            result["diagnostic"] = diagnostic

    def run(self, argv, cwd=".", timeout=None, background=False, stdin="closed", *, backup=_MISSING):
        self._require_tool("run")
        if self.config.read_only:
            return {"approved": False, "error": "read-only mode blocks command execution"}
        if type(background) is not bool:
            raise ToolError("background must be a boolean")
        if not isinstance(stdin, str) or stdin not in {"closed", "pipe", "pty"} or stdin != "closed" and not background:
            raise ToolError("stdin must be closed or an explicitly opted-in background pipe or PTY")
        if backup is not _MISSING and background:
            raise ToolError("backup is available only for foreground commands")
        job_epoch = None
        if background:
            self.jobs.available()
            if stdin == 'pty' and not self.jobs.terminal_enabled():
                raise ToolError('owned terminal sessions are unavailable on this host')
            job_epoch = self.jobs.epoch
        if (not isinstance(argv, list) or not argv or len(argv) > 256
                or any(not isinstance(arg, str) or "\0" in arg for arg in argv) or not argv[0]):
            raise ToolError("argv must be a nonempty array of strings (at most 256)")
        if sum(len(arg) for arg in argv) > 65536:
            raise ToolError("argv is too large")
        argv = list(argv)  # Approval callbacks cannot mutate the proposed argv.
        if any(secret in arg for secret in self.config.credential_secrets for arg in argv):
            raise ToolError("configured API key must not appear in command arguments")
        maximum = self.config.background_timeout if background else self.config.timeout
        seconds = maximum if timeout is None else timeout
        if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds) or not 0 < seconds <= maximum):
            raise ToolError(f"command timeout must be positive and at most {maximum:g} seconds; omit timeout to use that configured limit")
        parts = self._parts(cwd)
        if self.config.command_sandbox == "appcontainer" and (background or backup is not _MISSING):
            raise ToolError("AppContainer checks use read-only snapshots without background execution or backups")
        with ExitStack() as directories:
            pinned, cwd_chain = directories.enter_context(self._command_directory(parts))
            observation = None
            if backup is not _MISSING:
                from .command_changes import CommandChanges
                observation = CommandChanges(self, backup)
            return self._run_in_directory(argv, parts, pinned, cwd_chain, seconds, stdin, job_epoch, directories, observation)

    def _run_in_directory(self, argv, parts, pinned, cwd_chain, seconds, stdin, job_epoch, directories, observation):
        config, version = self.config, self._conversation_version
        background = job_epoch is not None
        sandbox = None
        if config.command_sandbox == "bubblewrap":
            sandbox = Sandbox(config, self.root, pinned, self.policy, self._check_cancelled)
        elif config.command_sandbox == "appcontainer":
            from .appcontainer import AppContainerSandbox
            sandbox = AppContainerSandbox(self, parts, argv)
        directory = pinned.path
        rules = self.instructions.prepare_action(parts)
        output_limit = self.config.command_output_limit or self.config.max_output
        protection = sandbox.description() if sandbox else "RUN (NOT SANDBOXED; may access outside files/network)"
        description = (f"{protection}\n"
                       f"cwd: {json.dumps(str(directory))}\nargv: {json.dumps(argv)}\n"
                       f"timeout: {seconds}s; output cap: {output_limit} bytes")
        if output_limit > self.config.max_output:
            description += f"; displayed output cap: {self.config.max_output} bytes, head/tail with omission notice"
            if self._check_output is not None:
                description += "\nUse complete diagnostics, including omitted lines, to locate opted-in check source."
        if sandbox is None and (self.config.env_allowlist or self.config.command_env or self.config.inherit_env):
            description += ("\nenvironment: " + ("expanded inheritance" if self.config.inherit_env else "minimal inheritance")
                            + "; additional inherited names: " + json.dumps(self.config.env_allowlist)
                            + "; override names: " + json.dumps([name for name, _ in self.config.command_env]))
        if observation is not None:
            description += observation.description()
        preview = memory_generation = None
        if background:
            modes = {
                'closed': 'Non-interactive stdin is closed. ',
                'pipe': 'STDIN PIPE stays open. Text and EOF each require fresh approval. ',
                'pty': 'PTY starts at 80 columns × 24 rows with merged output. Input and resize each require fresh approval. ',
            }
            description += ("\nBACKGROUND: returns an owned job handle. "
                            + modes[stdin]
                            + ('' if stdin == 'closed' else 'Input is limited to 4 KiB per approval and 64 KiB per job. ')
                            + "At most four active / eight retained records, <=1 MiB redacted output per job in memory. "
                            "Completion only notifies locally, without automatic model requests or acceptance. "
                            "Cancellation/reset/exit stops the process tree. Not resumed or replayed after restore.")
        if self.config.command_log_dir is not None:
            try:
                preview = self.logs.preview(background=True) if background else self.logs.preview()
            except (OSError, ValueError):
                preview = {"unavailable": True}
            description += ("\nRETAIN redacted command output in private storage: " + str(self.config.command_log_dir)
                            + "; up to 8 MiB per log / 16 records / 16 MiB journal; readback expires in 7 days, "
                            "payload remains until approved save/clear; temporary payload up to 16 MiB. "
                            + ("BACKGROUND: append only after exit; no eviction or stale pending cleanup. Up to 8 MiB extra capture memory per active job. "
                               "Concurrent appends allowed; removed/changed approved records, quota, cancellation or owner changes refuse retention. "
                               "A crash before completion loses the uncommitted output. " if background else
                               "Expired/old records may be removed as needed, plus the fixed stale pending file. ")
                            + "No command is replayed. Retention candidates (IDs only): "
                            + json.dumps([] if background else preview.get("retention_candidates", [])))
            if "unavailable" in preview:
                description += "\nLogging is unavailable; this command will run without a retained log."
        elif not background and output_limit > self.config.max_output:
            memory_generation, previous = self.logs.memory_preview()
            description += ("\nIf the output preview omits text, keep up to 1 MiB of redacted output in this conversation's memory. "
                            "Pages read by the model may be saved in session history.")
            if previous is not None:
                description += " This may replace in-memory log " + previous + "."
        if not self.request_approval(description):
            return {"approved": False}
        self._require_tool("run")
        if self.config is not config or self._conversation_version != version:
            raise ToolError("command owner or policy changed; request fresh approval")
        self._parts("/".join(parts) or ".")
        if any(secret in arg for secret in self.config.credential_secrets for arg in argv):
            raise ToolError("configured credentials cannot appear in command argv")
        env = {} if sandbox else command_environment(self.config)
        self.instructions.recheck_action(parts, rules)
        current, _ = directories.enter_context(self._command_directory(parts, cwd_chain))
        if observation is not None:
            observation.check_before()
        launch = sandbox.launch(argv) if sandbox else self._command_launch(current, argv, env)
        result = self._execute_command(argv, directory, cwd_chain, launch, seconds, output_limit, stdin, job_epoch,
                                       preview, memory_generation, directories)
        if observation is not None:
            result["command_changes"] = (observation.finish() if type(result.get("returncode")) is int
                                         else {"recorded": 0, "status": "unavailable"})
        self._python_import_hint(argv, parts, result)
        return result

    def _execute_command(self, argv, directory, cwd_chain, launch, seconds, output_limit, stdin, job_epoch,
                         preview, memory_generation, directories):
        background = job_epoch is not None
        if background:
            self.read_versions.clear()
            try:
                log = BackgroundLog(self.logs, preview) if preview is not None and "unavailable" not in preview else None
                status = ({"saved": False, "pending": True} if log is not None else
                          {"saved": False, "reason": "command log storage unavailable before approval"} if preview is not None else None)
                with launch as command:
                    return self.jobs.start(argv, directory, cwd_chain, command, seconds, output_limit,
                                           epoch=job_epoch, stdin=stdin, log=log, log_status=status,
                                           directory_guard=directories if os.name == "nt" else None)
            finally:
                self.read_versions.clear()
        sampled = output_limit > self.config.max_output

        def output_channels(secrets):
            stream = (SampledCommandOutput(self.emit_output, secrets, self.config.max_output) if sampled
                      else CommandOutput(self.emit_output, secrets))
            capture = LogCapture(secrets) if preview is not None and "unavailable" not in preview else None
            return stream, capture

        def emit_chunk(data):
            stream.write(data)
            if capture is not None:
                capture.write(data)

        self.read_versions.clear()
        if os.name == "nt":
            from .windows import run_command
            try:
                with launch as command:
                    options = {}
                    secrets = self.config.secrets
                    if command.container is not None or self.config.command_sandbox == "appcontainer":
                        if command.container is None or self.config.command_sandbox != "appcontainer":
                            raise ToolError("AppContainer launch policy changed. Request fresh approval.")
                        options["container"] = command.container
                        secrets += command.private_paths
                    stream, capture = output_channels(secrets)
                    result = run_command(command.argv, command.cwd, command.env, seconds, output_limit,
                                         self.cancel_event, emit_chunk, **options)
                    if command.container is not None:
                        # Unsampled replies and in-memory log retention use the
                        # bounded command result separately from the live stream.
                        result["output"] = redact(result["output"], secrets)
            finally:
                self.read_versions.clear()
            return self._finish_foreground(result, stream, preview, capture, memory_generation)
        stream, capture = output_channels(self.config.secrets)
        with launch as command:
            try:
                process = subprocess.Popen(command.argv, cwd=command.cwd, env=command.env, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           start_new_session=True, shell=False, pass_fds=command.pass_fds)
            except FileNotFoundError as exc:
                # A missing cwd or sandbox launcher is not evidence about argv[0].
                if (self.config.command_sandbox != "off" or exc.filename != argv[0]
                        or exc.filename == os.fspath(command.cwd)):
                    raise
                raise MissingExecutable(argv[0]) from None
        output = bytearray()
        reason = None
        deadline = time.monotonic() + seconds
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while selector.get_map():
                    self._check_cancelled()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        reason = "timeout"
                        break
                    for key, _ in selector.select(min(remaining, 0.1)):
                        chunk = os.read(key.fileobj.fileno(), min(65536, output_limit - len(output) + 1))
                        if not chunk:
                            selector.unregister(key.fileobj)
                        else:
                            space = output_limit - len(output)
                            output.extend(chunk[:space])
                            emit_chunk(chunk[:space])
                            if len(chunk) > space:
                                reason = "output_limit"
                                break
                    if reason:
                        break
                if not reason:
                    while poll_unreaped(process) is None:
                        self._check_cancelled()
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            reason = "timeout"
                            break
                        time.sleep(min(0.01, remaining))
        finally:
            self.read_versions.clear()
            try:
                finish_session(process)
            finally:
                process.stdout.close()
                self.read_versions.clear()
        result = {"approved": True, "returncode": process.returncode, "streamed": bool(self.emit_output),
                "output": output.decode("utf-8", errors="replace"),
                "timed_out": reason == "timeout", "output_limited": reason == "output_limit"}
        return self._finish_foreground(result, stream, preview, capture, memory_generation)
