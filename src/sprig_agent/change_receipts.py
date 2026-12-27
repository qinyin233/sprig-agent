"""Local links from tool results to ordered journal records. No workspace authority."""
import re

EDIT_IDS = "sprig_edit_ids"
EDIT_TOOLS = frozenset(("edit_file", "edit_lines", "patch_files", "file_action", "run", "lsp"))
RECORD_ID = re.compile(r"[a-f0-9]{32}")
MAX_RECORDS = 16


def edit_ids(row):
    ids = row[EDIT_IDS]
    if (row.get("role") != "tool" or not isinstance(ids, list) or not 1 <= len(ids) <= MAX_RECORDS
            or not all(isinstance(value, str) and RECORD_ID.fullmatch(value) for value in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("invalid local edit receipt")
    return list(ids)
