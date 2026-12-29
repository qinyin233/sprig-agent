"""Approved semantic queries with private paths, current source snapshots and pages."""
from collections import OrderedDict
from contextlib import ExitStack
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shlex
import threading
import urllib.parse
import urllib.request
import uuid

from .config import redact
from .lsp_calls import CALL_ACTIONS, call_approval, call_hierarchy
from .lsp_client import Budget, Client, LspError, MAX_FRAME, encode

METHODS = {"definition": ("textDocument/definition", "definitionProvider"),
           "references": ("textDocument/references", "referencesProvider"),
           "implementation": ("textDocument/implementation", "implementationProvider"),
           "hover": ("textDocument/hover", "hoverProvider"),
           "symbols": ("textDocument/documentSymbol", "documentSymbolProvider"),
           **{action: ("textDocument/prepareCallHierarchy", "callHierarchyProvider") for action in CALL_ACTIONS}}
LSP_SCHEMA = {"type": "function", "function": {"name": "lsp",
    "description": "Approved configured language servers; 1-based Unicode positions. rename, format and apply_code_action require separate per-file diff approvals, versions and undo. format uses path and optional line,column,end_line,end_column (exclusive), default 4 spaces. code_actions lists proposals for path/position or range; apply_code_action uses action_id only, never server commands. workspace_symbols: server+query. result_id+offset pages observations.",
    "parameters": {"type": "object", "properties": {
        "action": {"enum": ["status", "definition", "references", "implementation", "hover", *CALL_ACTIONS,
                            "symbols", "workspace_symbols", "diagnostics", "rename", "format", "code_actions",
                            "apply_code_action", "disconnect", "result"]},
        "server": {"type": "string", "maxLength": 64}, "path": {"type": "string", "maxLength": 4096},
        "target_id": {"type": "string", "pattern": "^call-[a-f0-9]{24}$",
                      "description": "incoming_calls/outgoing_calls use path, line, column. If ambiguous, repeat with target_id from candidates. call_hierarchy previews targets."},
        "query": {"type": "string", "maxLength": 256},
        "new_name": {"type": "string", "minLength": 1, "maxLength": 256},
        "line": {"type": "integer", "minimum": 1, "maximum": 1000000},
        "column": {"type": "integer", "minimum": 1, "maximum": 1000000},
        "end_line": {"type": "integer", "minimum": 1, "maximum": 1000000},
        "end_column": {"type": "integer", "minimum": 1, "maximum": 1000000},
        "tab_size": {"type": "integer", "minimum": 1, "maximum": 16},
        "insert_spaces": {"type": "boolean"},
        "action_id": {"type": "string", "maxLength": 43},
        "result_id": {"type": "string", "maxLength": 40}, "offset": {"type": "integer", "minimum": 0, "maximum": MAX_FRAME}},
        "required": ["action"], "additionalProperties": False}}}


def _lines(text):
    return re.split(r"\r\n|\r|\n", text)


def position(text, line, column):
    lines = _lines(text)
    if type(line) is not int or type(column) is not int or not 1 <= line <= len(lines) or not 1 <= column <= len(lines[line - 1]) + 1:
        raise LspError("LSP line/column must identify a 1-based Unicode position in the current document")
    return {"line": line - 1, "character": len(lines[line - 1][:column - 1].encode("utf-16-le")) // 2}


def location_range(text, value):
    return _range_on_lines(_lines(text), value)


def _range_reader():
    # One RPC result can contain hundreds of positions in the same file.
    # Keep the caller and most recent neighbor only, never a global source cache.
    split = lru_cache(maxsize=2)(_lines)
    return lambda text, value: _range_on_lines(split(text), value)


def _range_on_lines(lines, value):
    if not isinstance(value, dict) or set(value) != {"start", "end"}:
        raise LspError("invalid LSP range")
    result = {}
    previous = None
    for label in ("start", "end"):
        point = value[label]
        if (not isinstance(point, dict) or type(point.get("line")) is not int or type(point.get("character")) is not int
                or not 0 <= point["line"] < len(lines) or point["character"] < 0):
            raise LspError("invalid LSP position")
        raw = lines[point["line"]].encode("utf-16-le")
        if point["character"] * 2 > len(raw):
            raise LspError("LSP result position exceeds the current document")
        try:
            column = len(raw[:point["character"] * 2].decode("utf-16-le")) + 1
        except UnicodeError:
            raise LspError("LSP result splits a UTF-16 surrogate pair") from None
        current = (point["line"] + 1, column)
        if previous is not None and current < previous:
            raise LspError("LSP result has a reversed range")
        previous = current
        result[label + "_line"], result[label + "_column"] = current
    return result


class LanguageServers:
    def __init__(self, config, check, approve, prepare, document, apply_rename=None, apply_code_action=None,
                 apply_format=None):
        self.config, self.check, self.approve = config, check, approve
        self.prepare, self.document = prepare, document
        self.apply_rename = apply_rename
        self.apply_code_action = apply_code_action
        self.apply_format = apply_format
        from .lsp_actions import CodeActions
        self.code_actions = CodeActions(self)
        self.clients, self.results = {}, OrderedDict()
        self.lock, self.operation = threading.RLock(), threading.Lock()
        self.epoch, self.closed = 0, False

    def reset(self, *, closing=False):
        with self.lock:
            self.closed |= closing
            self.epoch += 1
            self.results.clear()
            self.code_actions.clear()
            for name, client in list(self.clients.items()):
                client.close()
                self.clients.pop(name, None)

    def status(self):
        self.check()
        with self.lock:
            return {"servers": [{**server.public(), "connection": self.clients[server.name].status() if server.name in self.clients else {"running": False}}
                                 for server in self.config.lsp_servers], "processes_started": False, "persistent": False}

    def path_from_uri(self, uri):
        if not isinstance(uri, str) or len(uri) > 8192:
            raise LspError("invalid LSP file URI")
        parts = urllib.parse.urlsplit(uri)
        if parts.scheme != "file" or parts.netloc or parts.query or parts.fragment:
            raise LspError("LSP results must use local workspace file URIs")
        path = Path(urllib.request.url2pathname(parts.path))
        if not path.is_absolute():
            raise LspError("LSP file URI is not absolute")
        root = self.config.workdir
        if path.is_relative_to(root):
            return path.relative_to(root).as_posix()
        if os.name == 'nt':
            from .windows import long_path
            return long_path(path).relative_to(root).as_posix()
        # Resolve only an alias of the workspace root. Keep the untrusted
        # suffix intact for the normal no-follow document/privacy checks.
        for parent in path.parents:
            self.check()
            if parent.resolve() == root:
                return path.relative_to(parent).as_posix()
        raise LspError('LSP file URI is outside the workspace')

    def control(self, action="status", server=None, path=None, line=None, column=None, query=None, result_id=None, offset=0, new_name=None,
                end_line=None, end_column=None, action_id=None, target_id=None, tab_size=None, insert_spaces=None):
        if not self.operation.acquire(blocking=False):
            raise LspError("another LSP operation is active; wait or cancel it")
        epoch = self.epoch
        config = self.config
        def check():
            self.check()
            if self.closed or epoch != self.epoch or self.config is not config:
                raise LspError("LSP operation expired after owner reset/close")
        scope = ExitStack()
        try:
            check()
            if not self.config.tool_enabled("lsp"):
                raise LspError("LSP tool is disabled")
            format_range = False
            if action == "format":
                if not self.config.tool_enabled("edit_file") or not callable(self.apply_format):
                    raise LspError("LSP format requires enabled file editing")
                if (tab_size is not None and (type(tab_size) is not int or not 1 <= tab_size <= 16)
                        or insert_spaces is not None and type(insert_spaces) is not bool):
                    raise LspError("format expects tab_size from 1 to 16 and boolean insert_spaces")
                formatting = {"tabSize": 4 if tab_size is None else tab_size,
                              "insertSpaces": True if insert_spaces is None else insert_spaces}
                bounds = line, column, end_line, end_column
                format_range = any(value is not None for value in bounds)
                if format_range and not all(type(value) is int for value in bounds):
                    raise LspError("format a complete file or supply line, column, end_line and end_column")
            elif tab_size is not None or insert_spaces is not None:
                raise LspError("tab_size and insert_spaces are only valid for format")
            if target_id is not None and (not CALL_ACTIONS.get(action) or not isinstance(target_id, str)
                                          or not re.fullmatch(r"call-[a-f0-9]{24}", target_id)):
                raise LspError("target_id requires incoming_calls or outgoing_calls and a returned call target")
            if action == 'apply_code_action':
                if any(value is not None for value in (server, path, line, column, query, result_id, new_name, end_line, end_column)) or offset:
                    raise LspError('apply_code_action accepts only action_id')
                if self.config.read_only or not self.config.tool_enabled('read_file') or self.config.max_output < 1024:
                    raise LspError('applying code actions requires writable mode, read_file and max_output >= 1024')
                return self.code_actions.apply(action_id, check, scope)
            if action_id is not None or action not in ('code_actions', 'format') and (end_line is not None or end_column is not None):
                raise LspError('action_id is only valid for apply_code_action; range end needs code_actions or format')
            if action == 'rename':
                if not self.config.tool_enabled('edit_file') or not callable(self.apply_rename):
                    raise LspError('LSP rename requires enabled file editing')
                if (not isinstance(new_name,str) or not 1<=len(new_name)<=256 or len(new_name.encode('utf-8'))>1024
                        or any(ord(char)<32 or ord(char)==127 for char in new_name)
                        or any(secret in new_name for secret in self.config.credential_secrets)):
                    raise LspError('LSP rename requires a bounded new_name without controls or configured credentials')
            elif new_name is not None:
                raise LspError('new_name is only valid for rename')
            if action == "status":
                if any(value is not None for value in (server, path, line, column, query, result_id)) or offset:
                    raise LspError("LSP status has no query parameters")
                return self._save(self.status(), (), check)
            if action == "result":
                if any(value is not None for value in (server, path, line, column, query)):
                    raise LspError("LSP result accepts only result_id and offset")
                return self._page(result_id, offset, check)
            workspace = action == "workspace_symbols"
            if result_id is not None or offset or action not in {*METHODS, "diagnostics", "disconnect", "workspace_symbols", "rename", "format", "code_actions"}:
                raise LspError("invalid LSP action or query parameters")
            if workspace:
                if not isinstance(server, str) or any(value is not None for value in (path, line, column)):
                    raise LspError("workspace_symbols requires an explicit server and query; no path or line/column")
                if (not isinstance(query, str) or len(query) > 256 or len(query.encode("utf-8")) > 1024
                        or any(ord(char) < 32 or ord(char) == 127 for char in query)):
                    raise LspError("workspace symbol query must be at most 256 characters without controls; empty requests all symbols")
                if any(secret in query for secret in self.config.credential_secrets):
                    raise LspError("LSP queries must not contain configured credentials")
            elif query is not None:
                raise LspError("query is only valid for workspace_symbols")
            if self.config.read_only:
                raise LspError("read-only mode blocks language-server execution and RPCs")
            if self.config.max_output < 1024:
                raise LspError("LSP queries require max_output >= 1024")
            choices = [row for row in self.config.lsp_servers if row.enabled and (row.name == server if server is not None else
                       path is not None and Path(path).suffix.lower() in {suffix.lower() for suffix, _ in row.languages})]
            if len(choices) != 1:
                raise LspError("select one configured enabled LSP server; suffix selection must be unambiguous")
            selected = choices[0]
            if selected.missing_env or any(name not in dict(selected.env) for name, _ in selected.env_from):
                raise LspError("LSP credential environment is missing; no process started")
            if action == "disconnect":
                if any(value is not None for value in (path, line, column)):
                    raise LspError("disconnect accepts only the server name")
                if self.approve("STOP owned language server " + selected.name + "; prior filesystem/network effects are not undone") is not True:
                    return {"approved": False}
                check()
                with self.lock:
                    client = self.clients.get(selected.name)
                    if client:
                        client.close()
                        self.clients.pop(selected.name, None)
                return {"approved": True, "disconnected": True, "server": selected.name}
            if not self.config.tool_enabled("read_file"):
                raise LspError("LSP queries require the read_file tool")
            if not workspace and not isinstance(path, str):
                raise LspError("LSP query requires a workspace-relative file path")
            suffixes = {suffix.lower(): language for suffix, language in selected.languages}
            if not workspace and Path(path).suffix.lower() not in suffixes:
                raise LspError("file suffix is not declared for the selected language server")
            primary = None if workspace else self.document(path)
            positioned = action in {"definition", "references", "implementation", "hover", "rename", "code_actions", *CALL_ACTIONS}
            point = position(primary["text"], line, column) if positioned or format_range else None
            selection = None
            if action == 'code_actions' or format_range:
                if (end_line is None) != (end_column is None):
                    raise LspError('code_actions requires both end_line and end_column or neither')
                stop = point if end_line is None else position(primary['text'], end_line, end_column)
                selection = {'start': point, 'end': stop}
                location_range(primary['text'], selection)
                if format_range and point == stop:
                    raise LspError("format range must not be empty")
            if point is None and (line is not None or column is not None):
                raise LspError("this LSP operation does not use line/column")
            preparation = scope.enter_context(self.prepare(selected.process_config()))
            with self.lock:
                client = self.clients.get(selected.name)
                if client is not None and not client.status()["running"]:
                    client.close()
                    self.clients.pop(selected.name, None)
                    client = None
                # Refresh only explicitly opened documents; cap four snapshots.
                try:
                    if client is not None:
                        client.check_directory()
                    opened = list(client.documents.values()) if client else []
                    if primary is not None and client and primary["uri"] not in client.documents:
                        opened = opened[-3:]
                    prepared = {row["uri"]: self.document(row["path"]) for row in opened}
                    if primary is not None:
                        prepared[primary["uri"]] = primary
                except BaseException:
                    if client is not None:
                        client.close()
                        self.clients.pop(selected.name, None)
                    raise
            for document in prepared.values():
                encode({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {
                    "uri": document["uri"], "languageId": suffixes.get(Path(document["path"]).suffix.lower(), "plaintext"),
                    "version": 1, "text": document["text"]}}})
            listing = [{"path": row["path"], "sha256": row["sha256"], "bytes": row["bytes"]} for row in prepared.values()]
            if workspace:
                subject = "\nQuery: " + json.dumps(query, ensure_ascii=False)
            else:
                subject = "\nQuery target: " + json.dumps(primary["path"], ensure_ascii=False)
                if point is not None:
                    subject += f" at line {line}, column {column} (1-based Unicode)"
                    if end_line is not None:
                        subject += f" to line {end_line}, column {end_column} (exclusive)"
                    subject += "\nPosition (zero-based UTF-16): " + json.dumps(point)
            text = (f"LSP {action} via {selected.name}\n" + ("START " if client is None else "REUSE ") + json.dumps(list(selected.command))
                    + "\ncwd: " + json.dumps(str(preparation.directory)) + "\nEnvironment names: " + json.dumps([key for key, _ in (*selected.env, *selected.env_from)])
                    + subject
                    + "\nSynchronize current UTF-8 source snapshots: " + json.dumps(listing, ensure_ascii=False)
                    + f"; idle {selected.timeout:g}s; total {selected.deadline:g}s."
                    + "\nExternal server has current-user filesystem/network authority; NOT an OS sandbox and may act before queries or while idle."
                    + ("\nRename new_name: "+json.dumps(new_name,ensure_ascii=False)+". Compute a text-edit proposal; each file needs a separate full-diff approval. Unversioned targets bind current bytes after the response, not a proven server-index snapshot. Server closes before file approvals."
                       if action=='rename' else
                       "\nFormat options: " + json.dumps(formatting) +
                       ". Sprig accepts only plain edits to this target. Server closes before a separate full-diff approval."
                       if action=='format' else
                       '\nSelection: '+json.dumps(selection)+'. Refresh bounded file diagnostics and list plain-edit proposals. Optional resolve needs later fresh selection approval; no writes or commands now.'
                       if action=='code_actions' else
                       call_approval(action, target_id) if action in CALL_ACTIONS else "\nSemantic observations only.")
                    + "\nServer-driven edits/commands are denied, configuration replies are empty. No installation, automatic restart or replay. Server results grant no write approval, read_id or fixed acceptance.")
            if self.approve(redact(text, self.config.secrets)) is not True:
                return {"approved": False, "server_contacted": False}
            check()
            for document in prepared.values():
                if self.document(document["path"])["sha256"] != document["sha256"]:
                    raise LspError("LSP source changed during approval; no query sent")
            budget = Budget(selected, check)
            try:
                with self.lock:
                    check()
                    if client is None:
                        client = Client(selected, preparation, self.config.workdir.as_uri(), check)
                        self.clients[selected.name] = client
                    else:
                        preparation.recheck()
                client.check_directory()
                if not client.capabilities:
                    client.initialize(budget, require_sync=bool(prepared))
                for document in prepared.values():
                    client.sync(document, suffixes.get(Path(document["path"]).suffix.lower(), "plaintext"), budget)
                params = {"query": query} if workspace else {"textDocument": {"uri": primary["uri"]}}
                if action == 'format':
                    params["options"] = formatting
                    if format_range:
                        params["range"] = selection
                elif point is not None and action != 'code_actions':
                    params["position"] = point
                if action == 'code_actions':
                    params.update(range=selection, context={'diagnostics': [], 'triggerKind': 1})
                if action == "references":
                    params["context"] = {"includeDeclaration": True}
                if action == "diagnostics":
                    raw = client.diagnostic_report(primary['uri'], budget)
                else:
                    method, capability = (("workspace/symbol", "workspaceSymbolProvider") if workspace else
                        ("textDocument/rangeFormatting", "documentRangeFormattingProvider") if format_range else
                        ("textDocument/formatting", "documentFormattingProvider") if action == "format" else
                        ("textDocument/rename","renameProvider") if action=='rename' else
                        ('textDocument/codeAction','codeActionProvider') if action=='code_actions' else METHODS[action])
                    provider = client.capabilities.get(capability)
                    if provider is not True and not isinstance(provider, dict):
                        raise LspError("language server does not advertise this semantic operation")
                    if action == 'code_actions':
                        diagnostics, diagnostic_context = self._code_action_diagnostics(client, primary, selection, budget)
                        params['context']['diagnostics'] = diagnostics
                    if action=='rename':
                        if isinstance(provider,dict) and provider.get('prepareProvider') is True:
                            prepared_name=client.exchange('textDocument/prepareRename',params,budget)
                            if prepared_name is None:
                                raise LspError('language server cannot rename this position')
                            if not isinstance(prepared_name,dict):
                                raise LspError('invalid LSP prepareRename result')
                            if set(prepared_name)=={'start','end'}:
                                location_range(primary['text'],prepared_name)
                            elif set(prepared_name)=={'range','placeholder'} and isinstance(prepared_name['placeholder'],str):
                                location_range(primary['text'],prepared_name['range'])
                            elif set(prepared_name)!={'defaultBehavior'} or prepared_name['defaultBehavior'] is not True:
                                raise LspError('invalid LSP prepareRename result')
                        params['newName']=new_name
                    raw = client.exchange(method, params, budget)
                if action in CALL_ACTIONS:
                    value, paths = call_hierarchy(self, client, budget, action, raw, primary=primary, point=point,
                                                  target_id=target_id, location=_range_reader())
                budget.check()
                for document in prepared.values():
                    if self.document(document["path"])["sha256"] != document["sha256"]:
                        raise LspError("LSP source changed during the query; stale results discarded")
                if action in ('rename', 'format'):
                    from .lsp_edits import prepare as prepare_edits, replacement
                    if action == 'format':
                        # Both formatting RPCs return plain TextEdit[], never WorkspaceEdit.
                        # Bind even a whole-document replacement to the original snapshot.
                        after = (primary["text"] if raw is None else
                                 replacement(primary["text"], raw, budget.check, selection=selection))
                        plans = [{"document": primary, "after": after, "version_confirmed": False}]
                        apply = self.apply_format
                    else:
                        plans = prepare_edits(raw, self.path_from_uri, self.document, client.documents, budget.check)
                        apply = self.apply_rename
                    budget.check()
                    with self.lock:
                        client.close()
                        self.clients.pop(selected.name,None)
                    # Human file-review time is outside the completed RPC budget.
                    # The owner/config/cancellation guard remains live per write.
                    def application_guard():
                        check()
                        client.check_directory()

                    application_guard()
                    return apply(plans, application_guard)
                if action == 'code_actions':
                    value, paths = self.code_actions.catalog(raw, selected, client, prepared, budget.check)
                    value['diagnostics_context'] = diagnostic_context
                elif action not in CALL_ACTIONS:
                    value, paths = self._normalize(action, raw, primary, check=budget.check)
                budget.check()
                value.update(server=selected.name, action=action, not_authorization=True, not_acceptance=True)
                if workspace:
                    value.update(query=query, synchronized_documents=[{"path": row["path"], "sha256": row["sha256"],
                        "version": client.documents[row["uri"]]["version"]} for row in prepared.values()])
                else:
                    value["source"] = {"path": path, "sha256": primary["sha256"], "version": client.documents[primary["uri"]]["version"]}
                return self._save(value, tuple(dict.fromkeys((*[row["path"] for row in prepared.values()], *paths))), budget.check, approved=True)
            except BaseException:
                with self.lock:
                    if client is not None and self.clients.get(selected.name) is client:
                        try:
                            client.close()
                        finally:
                            if client.closed:
                                self.clients.pop(selected.name, None)
                raise
        finally:
            try:
                scope.close()
            finally:
                self.operation.release()

    def _code_action_diagnostics(self, client, primary, selection, budget):
        report = client.diagnostic_report(primary['uri'], budget, optional=True)
        info = {'included': 0, 'omitted': 0, 'version_confirmed': False}
        if report is None:
            return [], info
        version = client.documents[primary['uri']]['version']
        if (report.get('source_sha256') != primary['sha256']
                or report.get('version') is not None and report['version'] != version):
            info['omitted'] = len(report['items'])
            return [], info
        info['version_confirmed'] = report.get('version') is not None
        start = (selection['start']['line'], selection['start']['character'])
        stop = (selection['end']['line'], selection['end']['character'])
        result = []
        locate = _range_reader()
        for row in report['items']:
            budget.check()
            try:
                if not isinstance(row, dict) or not isinstance(row.get('message'), str):
                    raise LspError('invalid diagnostic context')
                locate(primary['text'], row.get('range'))
                span = row['range']
                left = (span['start']['line'], span['start']['character'])
                right = (span['end']['line'], span['end']['character'])
                if right < start or left > stop or redact(row, self.config.secrets) != row:
                    raise LspError('diagnostic is outside the selection or contains credentials')
                result.append(row)
            except (ValueError, OSError):
                info['omitted'] += 1
        info['included'] = len(result)
        return result, info

    def _normalize(self, action, raw, primary, *, check=None):
        check = check or self.check
        paths, omitted = set(), 0
        docs = {primary["path"]: primary} if primary is not None else {}
        locate = _range_reader()
        def doc(path):
            check()
            if path not in docs:
                if len(docs) >= 64:
                    raise LspError("LSP target document limit exceeded")
                docs[path] = self.document(path)
            return docs[path]
        def place(uri, range):
            path = self.path_from_uri(uri)
            current = doc(path)
            result = {"path": path, **locate(current["text"], range), "source_sha256": current["sha256"]}
            paths.add(path)
            return result
        if action == "hover":
            if raw is None:
                return {"available": False, "content": ""}, paths
            if not isinstance(raw, dict):
                raise LspError("invalid LSP hover result")
            contents = raw.get("contents")
            rows = contents if isinstance(contents, list) else [contents]
            if len(rows) > 32:
                raise LspError("LSP hover exceeds 32 content parts")
            output = []
            for row in rows:
                if isinstance(row, str):
                    output.append(row)
                elif isinstance(row, dict) and isinstance(row.get("value"), str):
                    output.append(row["value"])
                else:
                    raise LspError("invalid LSP hover content")
            return {"available": True, "content": "\n".join(output), "format": "external text; never rendered/executed"}, paths
        if action == "diagnostics":
            if raw is None:
                return {"available": False, "diagnostics": [], "version_confirmed": False, "reason": "no diagnostic report observed; absence is not a clean check"}, paths
            if not isinstance(raw, dict) or not isinstance(raw.get("items"), list) or len(raw["items"]) > 256:
                raise LspError("invalid or oversized LSP diagnostic report")
            result = []
            for row in raw["items"]:
                if not isinstance(row, dict) or not isinstance(row.get("message"), str):
                    raise LspError("invalid LSP diagnostic")
                try:
                    where = place(primary["uri"], row.get("range"))
                    result.append({**where, "message": row["message"],
                                   "severity": row.get("severity") if type(row.get("severity")) is int and 1 <= row["severity"] <= 4 else None,
                                   "code": row.get("code") if type(row.get("code")) in (int, str) else None})
                except (OSError, ValueError):
                    omitted += 1
            return {"available": True, "diagnostics": result, "version_confirmed": raw.get("version") is not None,
                    "mode": "pull" if raw.get("pull") else "push", "omitted": omitted, "scope_limited": True}, paths
        if action == "workspace_symbols" and raw is not None and not isinstance(raw, list):
            raise LspError("workspace symbols must be an array or null")
        rows = [] if raw is None else raw if isinstance(raw, list) else [raw]
        if len(rows) > 512:
            raise LspError("LSP result exceeds 512 entries")
        result, queue = [], [(row, None, 0) for row in rows]
        while queue:
            check()
            row, parent, depth = queue.pop(0)
            if len(result) + len(queue) > 512 or depth > 24:
                raise LspError("LSP symbol tree exceeds bounds")
            if not isinstance(row, dict):
                omitted += 1
                continue
            try:
                if action == "workspace_symbols" and not isinstance(row.get("location"), dict):
                    raise LspError("workspace symbol requires a location")
                if action == "symbols" and "location" not in row:
                    where = place(primary["uri"], row.get("selectionRange", row.get("range")))
                else:
                    location = row.get("location", row)
                    where = place(location.get("targetUri", location.get("uri")), location.get("targetSelectionRange", location.get("range")))
                if action in {"symbols", "workspace_symbols"}:
                    if not isinstance(row.get("name"), str) or len(row["name"]) > 1024:
                        raise LspError("invalid symbol name")
                    kind = row.get("kind")
                    where.update(name=row["name"], kind=kind if type(kind) is int and 1 <= kind <= 26 else None)
                    if action == "workspace_symbols":
                        container = row.get("containerName")
                        if container is not None and (not isinstance(container, str) or len(container) > 1024):
                            raise LspError("invalid workspace symbol container")
                        where["container"] = container
                    else:
                        where["parent"] = parent
                        children = row.get("children", [])
                        if not isinstance(children, list):
                            raise LspError("invalid LSP symbol children")
                        queue.extend((child, row["name"], depth + 1) for child in children)
                result.append(where)
            except (OSError, ValueError, AttributeError):
                omitted += 1
        return {"results": result, "omitted": omitted, "scope_limited": True, "complete_project_index": False}, paths

    def _save(self, value, paths, check, *, approved=None):
        raw = json.dumps(redact(value, self.config.secrets), ensure_ascii=False).encode("utf-8")
        if len(raw) > MAX_FRAME:
            raise LspError("normalized LSP result exceeds 1 MiB")
        with self.lock:
            check()
            while len(self.results) >= 8:
                self.results.popitem(last=False)
            identity = "lsp-" + uuid.uuid4().hex
            self.results[identity] = (raw, paths)
        try:
            return self._page(identity, 0, check, approved=approved)
        except BaseException:
            with self.lock:
                self.results.pop(identity, None)
            raise

    def _page(self, identity, offset, check, *, approved=None):
        check()
        if not isinstance(identity, str) or type(offset) is not int or offset < 0:
            raise LspError("invalid LSP result handle or UTF-8 offset")
        with self.lock:
            check()
            if identity not in self.results:
                raise LspError("LSP result unavailable in this conversation; no request is replayed")
            raw, paths = self.results[identity]
        try:
            for path in paths:
                check()
                self.document(path)
            if redact(raw.decode("utf-8"), self.config.secrets).encode("utf-8") != raw:
                raise LspError("LSP result expired after credential policy changed")
        except BaseException:
            with self.lock:
                self.results.pop(identity, None)
            raise
        if offset > len(raw):
            raise LspError("LSP result offset exceeds retained data")
        try:
            text = raw[offset:].decode("utf-8")
        except UnicodeError:
            raise LspError("LSP result offset must be a UTF-8 boundary") from None
        result = {"result_id": identity, "offset": offset, "total_bytes": len(raw), "content": "", "next_offset": None,
                  "complete": False, "historical": approved is None, "not_authorization": True, "untrusted": True}
        if approved is not None:
            result["approved"] = approved
        low, high = 0, len(text)
        while low < high:
            check()
            count = (low + high + 1) // 2
            end = offset + len(text[:count].encode("utf-8"))
            result.update(content=text[:count], next_offset=end if end < len(raw) else None, complete=end == len(raw))
            if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= min(self.config.max_output, 16384):
                low = count
            else:
                high = count - 1
        end = offset + len(text[:low].encode("utf-8"))
        result.update(content=text[:low], next_offset=end if end < len(raw) else None, complete=end == len(raw))
        if text and not low or len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > min(self.config.max_output, 16384):
            raise LspError("LSP page metadata exceeds max_output")
        check()
        return result


def local_arguments(text):
    parts = shlex.split(text)
    if not parts:
        return {"action": "status"}
    if parts[0] == "result" and len(parts) in (2, 3):
        return {"action": "result", "result_id": parts[1], "offset": int(parts[2]) if len(parts) == 3 else 0}
    if parts[0] == "disconnect" and len(parts) == 2:
        return {"action": "disconnect", "server": parts[1]}
    if parts[0] == "workspace_symbols" and len(parts) == 3:
        return {"action": parts[0], "server": parts[1], "query": parts[2]}
    if parts[0]=='rename' and len(parts)==6:
        return {'action':'rename','server':parts[1],'path':parts[2],'line':int(parts[3]),'column':int(parts[4]),'new_name':parts[5]}
    if parts[0] == "format" and len(parts) >= 3:
        args = {"action": "format", "server": parts[1], "path": parts[2]}
        rest = parts[3:]
        if rest and not rest[0].startswith("--"):
            if len(rest) < 4 or not all(re.fullmatch(r"[1-9][0-9]{0,6}", value) for value in rest[:4]):
                raise LspError("format needs four positive 1-based range coordinates")
            args.update(zip(("line", "column", "end_line", "end_column"), map(int, rest[:4])))
            rest = rest[4:]
        while rest:
            if rest[0] == "--tabs" and "insert_spaces" not in args:
                args["insert_spaces"] = False
                rest = rest[1:]
            elif (rest[0] == "--tab-size" and "tab_size" not in args and len(rest) >= 2
                  and re.fullmatch(r"[1-9]|1[0-6]", rest[1])):
                args["tab_size"] = int(rest[1])
                rest = rest[2:]
            else:
                raise LspError("Use /lsp format SERVER PATH [LINE COLUMN END_LINE END_COLUMN] [--tabs] [--tab-size 1-16]")
        return args
    if parts[0] == 'apply_code_action' and len(parts) == 2:
        return {'action': parts[0], 'action_id': parts[1]}
    if parts[0] == 'code_actions' and len(parts) in (5, 7):
        result = {'action': parts[0], 'server': parts[1], 'path': parts[2], 'line': int(parts[3]), 'column': int(parts[4])}
        if len(parts) == 7:
            result.update(end_line=int(parts[5]), end_column=int(parts[6]))
        return result
    if parts[0] in {"symbols", "diagnostics"} and len(parts) == 3:
        return {"action": parts[0], "server": parts[1], "path": parts[2]}
    if parts[0] in {"definition", "references", "implementation", "hover", *CALL_ACTIONS} and (
            len(parts) == 5 or len(parts) == 6 and CALL_ACTIONS.get(parts[0])):
        args = {"action": parts[0], "server": parts[1], "path": parts[2], "line": int(parts[3]), "column": int(parts[4])}
        if len(parts) == 6:
            args["target_id"] = parts[5]
        return args
    raise LspError("Use /lsp, /lsp ACTION SERVER PATH [LINE COLUMN], /lsp code_actions SERVER PATH LINE COLUMN [END_LINE END_COLUMN], /lsp apply_code_action ID, /lsp rename SERVER PATH LINE COLUMN NEW_NAME, /lsp workspace_symbols SERVER QUERY, /lsp result ID [OFFSET], or /lsp disconnect SERVER")
