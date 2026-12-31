"""Editor assistance for the TOML configuration; runtime validation is authoritative."""

from .config import REASONING_EFFORTS, RESERVED_BODY_FIELDS, TOOL_NAMES, SHORTCUT_ACTIONS
from .local_commands import COMMANDS
from .prompt_templates import NAME_PATTERN
from .settings import PRESETS
from .usage_limits import MAX_LIMIT, MAX_PARALLEL_REQUESTS


def configuration_schema():
    def obj(properties, **extra):
        return {"type": "object", "properties": properties, "additionalProperties": False, **extra}

    def integer(low, high):
        return {"type": "integer", "minimum": low, "maximum": high}

    def number(low, high, exclusive=False):
        return {"type": "number", "exclusiveMinimum" if exclusive else "minimum": low, "maximum": high}

    text = {"type": "string", "minLength": 1, "maxLength": 4096, "pattern": r"^[^\x00-\x1f]+$"}
    identifier = r"^[A-Za-z0-9_-]{1,64}$"
    environment = {"type": "string", "pattern": r"^[A-Za-z_][A-Za-z0-9_]{0,127}$"}
    boolean = {"type": "boolean"}
    model_name = {**text, "maxLength": 200}
    check_argv = {"type": "array", "minItems": 1, "maxItems": 256, "items": {"type": "string"}}
    checks = {"type": "array", "maxItems": 16, "items": {"oneOf": [check_argv, obj({
        "argv": check_argv, "cwd": {**text, "description": "Workspace-relative directory using '/' separators."}},
        required=["argv", "cwd"])]}}
    generation = obj({
        "max_tokens": integer(1, 65536), "thinking": boolean,
        "fast": {**boolean, "description": "Request thinking.type=disabled (compatible Chat Completions or Messages) or reasoning.effort=none (Responses). Requires model support."},
        "fast_if_reasoning": {**integer(0, 3600), "default": 0,
                              "description": "Once per task, interrupt a reasoning-only stream after this many seconds and request fast mode within the remaining steps. Both requests may be billed. Zero disables."},
        "fast_after_cutoff": {**boolean, "default": False,
                              "description": "Request fast mode for output-limit recovery and later turns in the same task. Requires agent.recover_output_limit and model support. Trusted setting."},
        "fast_after_seconds": {**integer(0, 86400), "default": 0,
                               "description": "Use fast mode on later requests after this many seconds of model HTTP time in a task. 0 disables. Requires model support."},
        "temperature": number(0, 2), "top_p": number(0, 1),
        "seed": integer(0, 2147483647), "reasoning_effort": {"enum": list(REASONING_EFFORTS)},
        "token_limit_field": {"enum": ["max_tokens", "max_completion_tokens"]},
        "extra_body": {"type": "object", "maxProperties": 32, "propertyNames": {"not": {"enum": sorted(RESERVED_BODY_FIELDS)}},
                       "description": "Provider-specific JSON fields; <=16 KiB, depth <=12. Reserved request/security fields are rejected."},
    })
    mcp_common = {"enabled": boolean, "protocol_version": {"enum": ["2026-07-28", "2025-11-25", "2025-06-18"]},
                  "timeout": number(0, 120, True), "deadline": number(0, 3600, True)}
    mcp_http = obj({**mcp_common, "transport": {"const": "streamable_http"}, "url": text, "proxy": text,
                    "headers": {"type": "object", "maxProperties": 16, "additionalProperties": {**text, "writeOnly": True}},
                    "headers_env": {"type": "object", "maxProperties": 16, "additionalProperties": environment}}, required=["url"])
    mcp_stdio = obj({**mcp_common, "transport": {"const": "stdio"},
                     "command": {"type": "array", "minItems": 1, "maxItems": 256,
                                 "prefixItems": [{"type": "string", "minLength": 1, "maxLength": 65536, "pattern": r"^[^\x00]*$"}],
                                 "items": {"type": "string", "maxLength": 65536, "pattern": r"^[^\x00]*$"}}, "cwd": text,
                     "env": {"type": "object", "maxProperties": 32, "propertyNames": environment,
                             "additionalProperties": {"type": "string", "maxLength": 4096, "pattern": r"^[^\x00]*$", "writeOnly": True}},
                     "env_from": {"type": "object", "maxProperties": 32, "propertyNames": environment, "additionalProperties": environment}},
                    required=["transport", "command"])
    agent = obj({
        "max_steps": integer(1, 100), "timeout": number(0, 120, True), "max_output": integer(256, 1000000),
        "max_session_requests": {**integer(0, MAX_LIMIT), "description": "Cap model HTTP attempts including retries and inherited usage. Zero blocks all attempts."},
        "max_session_request_bytes": {**integer(0, MAX_LIMIT), "description": "Cap cumulative model request body bytes, including inherited usage."},
        "stop_after_session_tokens": {**integer(0, MAX_LIMIT), "description": "Stop before the next model request when the reported session token threshold is reached or usage is incomplete. A response can overshoot."},
        "max_context_bytes": integer(4096, 2097152), "max_tokens": integer(1, 65536), "checks": checks,
        "check_files": {"type": "array", "maxItems": 16, "items": text,
                        "description": "Workspace-relative UTF-8 files whose changes invalidate fixed acceptance checks. Trusted user or profile setting."},
        "check_source_paths": {"type": "array", "maxItems": 16, "items": {**text, "maxLength": 512}, "default": [],
                               "description": "Allow source excerpts from failed fixed checks in the next model request. Use literal workspace files or directory prefixes ending in /, up to 512 UTF-8 bytes each. Trusted user or profile setting."},
        "repair_source_paths": {"type": "array", "maxItems": 16, "items": {**text, "maxLength": 512}, "default": [],
                                "description": "Allow current source near approved edits in the request after failed edit checks. Use literal workspace files or directory prefixes ending in /, up to 512 UTF-8 bytes each. Trusted user or profile setting."},
        "syntax_guard": {**boolean, "default": False, "description": "Reject new parser errors before proposing a write. Trusted user or profile setting."},
        "finish_on_checks": {**boolean, "default": False,
                             "description": "Offer fresh final acceptance directly after passing edit checks. Requires check_after_edit and fixed checks."},
        "python_binding_guard": {**boolean, "default": False,
                                 "description": "Check removed Python bindings with unresolved runtime uses and extra receivers in statically known bound calls. Trusted user or profile setting."},
        "focus_after_inspections": {**integer(0, 100), "default": 0,
                                    "description": "Highlight verified source ranges once after N inspection rounds. Zero disables. Trusted user or profile setting."},
        "recover_output_limit": {**boolean, "default": False, "description": "Allow fresh requests after output-token limits within max_steps. Trusted user or profile setting."},
        "max_output_recoveries": {**integer(1, 3), "default": 1, "description": "Cap output recoveries per run. Each additional recovery needs a new failed edit check immediately before the truncated reply. Trusted user or profile setting."},
        "recover_context_budget": {**boolean, "default": False, "description": "Offer individually approved summaries after a local or recognized provider context limit. Trusted user or profile setting."},
        "max_recovery_summaries": {**integer(1, 100), "default": 1, "description": "Limit recovery summaries per run within max_steps. Values above 1 allow partial checkpoints. Requires recover_context_budget. Trusted user or profile setting."},
        **{name: boolean for name in ("stream", "thinking", "read_only", "inherit_env", "compact_context", "request_usage", "project_instructions", "check_before_task", "check_after_edit")},
    })
    groups = {
        "editor": obj({"command": {"type": "array", "maxItems": 32,
                                   "items": {"type": "string", "maxLength": 4096},
                                   "description": "Trusted TUI editor argv; empty disables. Optional standalone {file}, otherwise append private draft path. No shell or environment expansion."},
                       "timeout": number(0, 3600, True)}),
        "agent": agent, "generation": generation,
        "tools": obj({name: boolean for name in TOOL_NAMES}),
        "files": obj({"exclude": {"type": "array", "maxItems": 256, "items": {**text, "maxLength": 256},
                                  "description": "Relative POSIX glob patterns; no !, .. components, backslashes or absolute paths. Adds to .sprigignore."}}),
        "execution": obj({"command_sandbox": {"enum": ["off", "bubblewrap", "appcontainer"], "default": "off"},
                          "model_commands": {"enum": ["ask", "checks-only"], "default": "ask",
                                             "description": "Restrict model command proposals to fixed checks by index with checks-only. Each command needs approval."},
                          "sandbox_read_dirs": {"type": "array", "maxItems": 8, "items": {**text, "maxLength": 4096}},
                          "sandbox_sources": {"type": "array", "maxItems": 32, "items": {**text, "maxLength": 1024},
                                              "description": "Workspace-relative UTF-8 files or source directories for read-only Windows AppContainer snapshots."},
                          "inherit_env": boolean, "timeout": number(0, 120, True), "max_output": integer(256, 1000000),
                          "background": boolean, "background_timeout": number(0, 3600, True), "explore": boolean,
                          "explore_parallelism": {**integer(1, MAX_PARALLEL_REQUESTS), "default": 1,
                                                  "description": "Max separately approved explore calls in one foreground batch. Requires explore."},
                          "output_limit": {**integer(0, 8388608), "not": {"minimum": 1, "maximum": 255}, "default": 1048576,
                                           "description": "Raw command output kill limit; defaults to 1 MiB. 0 restores stopping at max_output. Higher values use bounded redacted head/tail display."},
                          "env_allowlist": {"type": "array", "maxItems": 128, "items": environment},
                          "env": {"type": "object", "maxProperties": 32, "propertyNames": environment,
                                  "additionalProperties": {"type": "string", "maxLength": 8192}}}),
        "storage": obj({"session_dir": text, "change_history_dir": text, "command_log_dir": text, "auto_save_session": boolean,
                        "session_max_age_days": integer(1, 36500), "session_max_count": integer(1, 256)}),
        "context": obj({"max_bytes": integer(4096, 2097152), "compact": boolean,
                        "compact_recent_edits": {**boolean, "default": False,
                                                 "description": "With compaction enabled, omit completed edit bodies even in recent messages only to fit an oversized request. Keep full saved history."},
                        "trigger_ratio": number(0, 1), "keep_recent_messages": integer(6, 1000),
                        "keep_read_bytes": integer(0, 262144),
                        "attachment_scan_bytes": {**integer(1, 67108864), "default": 8388608,
                            "description": "Source scan limit per explicit snapshot batch. User or profile only. Sent text and tool limits are unchanged."},
                        "deduplicate_reads": {**boolean, "default": False,
                                              "description": "Share overlapping search context and reference identical lines from older reads in a later complete result."},
                        "stable_prefix": {**boolean, "default": False,
                                          "description": "Send the step budget and progress reminder as a trailing application notice."},
                        "task_map_bytes": {"oneOf": [{"const": 0}, integer(512, 16384)], "default": 0,
                                           "description": "Share related code locations on a new human request. Zero disables the map. Trusted user or profile setting."},
                        "task_source_bytes": {"oneOf": [{"const": 0}, integer(1024, 16384)], "default": 0,
                                              "description": "Share source for explicitly named declarations on a new human request. Zero disables source sharing. Trusted user or profile setting."},
                        "reference_budget_fallback": {**boolean, "default": False,
                                                      "description": "Keep path/size for live references when their complete contents exceed the content or request budget."},
                        "files": {"type": "array", "maxItems": 16, "items": text,
                                  "description": "Initial workspace-relative POSIX file references; <=8 KiB total paths. Runtime selections are saved separately. Small complete snapshots refresh before requests; larger files attach path/size only."}}),
        "instructions": obj({"files": {"type": "array", "maxItems": 16, "items": {**text, "maxLength": 256},
                                      "description": "Required workspace-relative UTF-8 files; no globs. Existing privacy and instruction limits apply."},
                             "response_language": {**text, "maxLength": 80}}),
        "skills": obj({"dirs": {"type": "array", "maxItems": 8, "items": text,
                                "description": "Explicit skill collection directories, relative to the declaring user/profile config. Project settings cannot add roots. No automatic home/workspace scan."}}),
        "mcp": obj({"servers": {"type": "object", "maxProperties": 8, "propertyNames": {"pattern": identifier}, "additionalProperties": {"oneOf": [mcp_http, mcp_stdio]}}}),
        "lsp": obj({"servers": {"type": "object", "maxProperties": 8, "propertyNames": {"pattern": identifier}, "additionalProperties": obj({
            "command": {"type": "array", "minItems": 1, "maxItems": 256, "items": {"type": "string"}},
            "languages": {"type": "object", "minProperties": 1, "maxProperties": 32, "propertyNames": {"pattern": r"^\.[A-Za-z0-9_+-]{1,16}$"}, "additionalProperties": {"type": "string", "pattern": r"^[A-Za-z0-9_+-]{1,64}$"}},
            "cwd": text, "enabled": boolean, "timeout": number(0,120,True), "deadline": number(0,3600,True),
            "env": {"type": "object", "maxProperties": 32, "propertyNames": environment, "additionalProperties": {"type": "string", "maxLength":4096}},
            "env_from": {"type": "object", "maxProperties":32, "propertyNames":environment, "additionalProperties":environment},
        }, required=["command", "languages"])}}),
        "web": obj({"enabled": {**boolean, "description": "Opt-in public HTTP(S) documents. Each GET needs approval; no proxies, auth, redirects, retries or persistent cache. Project configuration cannot enable it."}}),
        "prompts": {"type": "object", "maxProperties": 32,
                    "propertyNames": {"pattern": "^" + NAME_PATTERN + "$", "not": {"enum": sorted(COMMANDS)}},
                    "additionalProperties": obj({"template": {"type": "string", "minLength": 1, "maxLength": 16384,
                        "description": "Literal task text, at most 16 KiB UTF-8. $ARGUMENTS or contiguous $1..$9, $$ for a literal dollar. No shell, file or environment interpolation."},
                        "description": {"type": "string", "maxLength": 160}}, required=["template"]),
                    "description": "Trusted user/profile prompt library, at most 48 KiB UTF-8 total; project settings cannot define prompts."},
        "tui": obj({"theme": {"enum": ["textual-dark", "textual-light", "nord", "gruvbox", "dracula", "monokai", "tokyo-night", "solarized-dark", "solarized-light"]},
                    "sidebar": boolean, "editor_height": integer(3, 12), "steering_mode": {"enum": ["all", "one-at-a-time"]}, "metrics": boolean,
                    "keybindings": obj({action: {"type": "array", "maxItems": 4, "items": {"type": "string",
                        "pattern": r"^(?:(?:ctrl|alt|shift)\+)*(?:f(?:[1-9]|1[0-2])|[a-z0-9]|home|end|pageup|pagedown|up|down|left|right)$"}} for action in SHORTCUT_ACTIONS})}),
    }
    interface = {"enum": ["cli", "chat", "tui"]}
    model = obj({"id": model_name, "generation": generation, "max_context_bytes": integer(4096, 2097152),
                 "favorite": {**boolean, "description": "Show this alias first in the local model picker. Does not select or contact it."}},
                required=["id"])
    headers = {"type": "object", "maxProperties": 16, "propertyNames": {"type": "string", "pattern": r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}$"}, "additionalProperties": text}
    provider = obj({
        "model": model_name, "base_url": text, "api_key": {**text, "writeOnly": True}, "api_key_env": environment,
        "request_timeout": number(0, 120, True), "request_deadline": number(0, 3600, True),
        "retry_attempts": integer(0, 5),
        "proxy": {**text, "description": "system, direct, or an HTTP(S) proxy URL without credentials."},
        "api_key_header": text, "api_key_scheme": {"enum": ["auto", "bearer", "raw"]}, "headers": headers,
        "wire_api": {"enum": ["chat_completions", "messages", "responses"]},
        "preserve_reasoning": boolean,
        "check_history_format": {"enum": ["tool_calls", "observations"]},
        "headers_env": {**headers, "additionalProperties": environment}, "generation": generation,
        "models": {"type": "object", "maxProperties": 64, "propertyNames": {"pattern": identifier}, "additionalProperties": model},
    }, **{"not": {"required": ["api_key", "api_key_env"]}})
    preset = {"enum": list(PRESETS), "default": "none",
              "description": "Trusted configuration preset. Explicit settings in the same layer take precedence."}
    profile = obj({**groups, "provider": text, "model": model_name, "interface": interface, "preset": preset})
    schema = obj({
        **groups, "schema_version": {"const": 1}, "provider": text, "profile": text, "interface": interface, "preset": preset,
        "providers": {"type": "object", "maxProperties": 32, "propertyNames": {"pattern": identifier}, "additionalProperties": provider},
        "profiles": {"type": "object", "maxProperties": 32, "propertyNames": {"pattern": identifier}, "additionalProperties": profile},
    })
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "title": "Sprig user configuration",
            "description": "Private TOML, schema version 1. Cross-field, endpoint, path and permission restrictions are additionally checked at runtime.", **schema}
