"""Bounded, one-hop LSP call queries on the approved connection."""
import hashlib
import json

from .config import terminal_text
from .lsp_client import LspError


CALL_ACTIONS = {"call_hierarchy": None, "incoming_calls": "callHierarchy/incomingCalls",
                "outgoing_calls": "callHierarchy/outgoingCalls"}
ITEM_FIELDS = {"name", "kind", "tags", "detail", "uri", "range", "selectionRange", "data"}


def call_approval(action, target_id):
    text = "\ntextDocument/prepareCallHierarchy"
    if CALL_ACTIONS[action]:
        text += " then " + CALL_ACTIONS[action] + " for one symbol on the same server"
        text += " (target " + target_id + ")" if target_id else " (only when unambiguous)"
    return text + ". Semantic observations only."


def display(page, limit, *, indent=None):
    """Present a complete local call query as locations. Retain the raw page for /lsp result."""
    fallback = json.dumps(page, ensure_ascii=False, indent=indent)
    if indent and len(fallback.encode("utf8")) > limit:
        fallback = json.dumps(page, ensure_ascii=False)
    if not (page.get("approved") and page.get("complete") and page.get("offset") == 0):
        return fallback
    try:
        value = json.loads(page["content"])
        action = value.get("action")
        if action not in CALL_ACTIONS:
            return fallback

        def where(path, site):
            text = f'{path}:{site["start_line"]}:{site["start_column"]}'
            return terminal_text(text).replace("\n", "\\n")

        def label(row):
            return json.dumps(row["name"], ensure_ascii=False) + "  " + where(row["path"], row)

        lines = [f'LSP {action} · {value["server"]}  语言服务器结果可能不完整，已略过 {value["omitted"]} 项']
        if "candidates" in value:
            for row in value["candidates"]:
                lines.append(f'候选  {label(row)}  target_id={row["target_id"]}')
            if not value["available"]:
                lines.append("没有可用的目标符号")
            if value["selection_required"]:
                lines.append("在查询命令末尾加上所选 target_id 再查询")
        else:
            incoming = action == "incoming_calls"
            lines.append("目标  " + label(value["target"]))
            for edge in value["results"]:
                lines.append(("调用方  " if incoming else "被调用方  ") + label(edge["caller" if incoming else "callee"]))
                for site in edge["sites"]:
                    lines.append("  " + where(edge["site_path"], site))
            if not value["results"]:
                lines.append("没有可显示的调用记录" if value["available"] else "服务器未返回调用报告")
        lines.append("原始记录  /lsp result " + page["result_id"])
        text = terminal_text("\n".join(lines))
        if len(text.encode("utf8")) <= limit:
            return text
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    return fallback


def call_hierarchy(manager, client, budget, action, items, *, primary, point, target_id, location):
    docs = {primary["path"]: primary}

    def recheck():
        for doc in docs.values():
            budget.check()
            if manager.document(doc["path"])["sha256"] != doc["sha256"]:
                raise LspError("LSP source changed during call query; stale results discarded")

    def symbol(item):
        if (not isinstance(item, dict) or not isinstance(item.get("name"), str)
                or not 1 <= len(item["name"]) <= 1024 or type(item.get("kind")) is not int
                or any(ord(c) < 32 or ord(c) == 127 for c in item["name"])
                or any(secret in item["name"] for secret in manager.config.secrets)
                or not 1 <= item["kind"] <= 26):
            raise LspError("invalid call hierarchy symbol")
        path = manager.path_from_uri(item.get("uri"))
        if path not in docs:
            if len(docs) >= 64:
                raise LspError("LSP target document limit exceeded")
            docs[path] = manager.document(path)
        doc = docs[path]
        extent = location(doc["text"], item.get("range"))
        selection = location(doc["text"], item.get("selectionRange"))
        if ((selection["start_line"], selection["start_column"]) < (extent["start_line"], extent["start_column"])
                or (selection["end_line"], selection["end_column"]) > (extent["end_line"], extent["end_column"])):
            raise LspError("LSP call selection is outside its symbol")
        return {"name": item["name"], "kind": item["kind"], "path": path, **selection,
                "symbol_range": extent, "source_sha256": doc["sha256"]}

    if items is not None and (not isinstance(items, list) or len(items) > 32):
        raise LspError("invalid or oversized LSP call hierarchy candidates")
    # Re-prepare on every approved operation. The public selector never contains
    # server data and is independent of ordering and connection-local tokens.
    choices = []
    omitted = 0
    for item in items or []:
        budget.check()
        try:
            candidate = symbol(item)
        except (OSError, ValueError):
            omitted += 1
            continue
        key = [client.server.name, primary["path"], primary["sha256"], point, candidate]
        fingerprint = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        choices.append(({**candidate, "target_id": "call-" + fingerprint[:24]}, item))
    common = {"scope_limited": True, "complete_project_index": False}
    # One remaining visible symbol is not proof of a unique resolution.
    if action == "call_hierarchy" or (target_id is None and (len(choices) != 1 or omitted)):
        recheck()
        return {**common, "candidates": [row for row, _ in choices], "available": bool(choices),
                "omitted": omitted, "selection_required": bool(choices) and len(items) > 1}, tuple(docs)
    matches = [(row, item) for row, item in choices if target_id is None or row["target_id"] == target_id]
    if len(matches) != 1:
        raise LspError("LSP call target changed or ambiguous; query call_hierarchy again")
    target, selected = matches[0]
    recheck()
    # Only the selected standard item is echoed to this server. In particular,
    # its opaque data stays off the transcript, tool output and disk.
    item = {k: v for k, v in selected.items() if k in ITEM_FIELDS}
    raw = client.exchange(CALL_ACTIONS[action], {"item": item}, budget)
    if raw is not None and (not isinstance(raw, list) or len(raw) > 512):
        raise LspError("invalid or oversized LSP call results")
    edges = []
    count = 0
    incoming = action == "incoming_calls"
    for edge in raw or []:
        budget.check()
        if not isinstance(edge, dict) or not isinstance(edge.get("fromRanges"), list):
            omitted += 1
            continue
        count += len(edge["fromRanges"])
        if count > 512:
            raise LspError("LSP result exceeds 512 call sites")
        try:
            neighbor = symbol(edge.get("from" if incoming else "to"))
            caller = neighbor if incoming else target
            sites = []
            for span in edge["fromRanges"]:
                budget.check()
                sites.append(location(docs[caller["path"]]["text"], span))
        except (OSError, ValueError):
            budget.check()
            omitted += 1
            continue
        edges.append({"caller" if incoming else "callee": neighbor, "site_path": caller["path"], "sites": sites})
    recheck()
    return {**common, "target": target, "results": edges, "omitted": omitted, "available": raw is not None}, tuple(docs)
