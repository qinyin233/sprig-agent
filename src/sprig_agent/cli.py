"""Terminal entry point; approvals default to no, including non-interactive stdin."""

import argparse
from contextlib import closing, contextmanager, ExitStack
import json
import os
from pathlib import Path
import sys
import uuid

from . import __version__
from .cli_help import SprigParser
from .local_commands import command_help
from .agent import Agent, SYSTEM_PROMPT
from .attachments import LineSelection, TailSelection, attachment_argument, line_bounds, tail_count
from .pdf_inputs import PdfSelection, page_bounds, parse_pdf_command
from .changes import ChangeError, ChangeHistory
from .change_receipts import RECORD_ID
from .config import REASONING_EFFORTS, TOOL_NAMES, redact, terminal_text
from .diagnostics import diagnose
from .model_probe import probe_model
from .provider import Provider, ProviderError
from .runtime import runtime_label, work_label
from .session import SessionError, SessionStore, validate_history
from .usage_ledger import UsagePersistenceError
from .usage_limits import limit_label
from .settings import PRESETS, Settings, default_config_path, initialize_config, load_settings, public_config
from .tools import Tools
from .questions import terminal_questions
from .skills import local_arguments as skill_arguments
from .mcp import local_arguments as mcp_arguments
from .web_fetch import local_arguments as web_arguments
from .jobs import local_arguments as job_arguments
from .lsp import local_arguments as lsp_arguments
from .lsp_calls import display as lsp_display
from .terminal_input import TerminalInputs, correction_text, current_feedback, feedback_scope
from .requirements import command as requirement_command, display as requirement_display
from .requirement_checks import command as verification_command
from .json_budget import JSON_OPTIONS
from . import check_repro, check_setup, goals


def approve(description):
    print(terminal_text(description), file=sys.stderr)
    if not sys.stdin.isatty():
        print("Non-interactive input: action rejected", file=sys.stderr)
        return False
    receiver = current_feedback()
    prompt = "Approve this exact action? [y/N; n: correction] " if receiver else "Approve this exact action? [y/N] "
    while True:
        try:
            answer = input(prompt).strip()
        except EOFError:
            return False
        if answer.lower() in {"y", "yes"}:
            if receiver is not None and receiver.ready is not True:
                print("Input receipt is uncertain; retry the same n: correction, or reject and resolve /pending.", file=sys.stderr)
                continue
            return True
        prefix, separator, text = answer.partition(":")
        if receiver is not None and separator and prefix.strip().lower() in {"n", "no"} and text.strip():
            try:
                receiver.submit(correction_text(text))
            except (OSError, ValueError, SessionError):
                print("Correction not received; current action remains unapproved. Retry the same text after a save error, or enter N to reject.", file=sys.stderr)
                continue
        return False


def check_argv(text):
    try:
        argv = json.loads(text)
        if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) for arg in argv):
            raise ValueError
        return tuple(argv)
    except (ValueError, RecursionError):
        raise argparse.ArgumentTypeError("--check expects a JSON argv array, e.g. '[\"python\",\"-m\",\"unittest\"]'") from None


def chat(agent, task, messages, emit, *, autostart=True, model_selection=None, switch_model=None, fork_conversation=None,
         pending_control=None, terminal_inputs=None, revise_conversation=None, initial_pdf=None):
    """Keep context across turns; queued work also needs explicit /queue run."""
    status = 0
    history_ready = True
    agent.restore_plan(messages)

    def pending():
        state = pending_control("count", messages)[1] if pending_control else {"pending_inputs": 0}
        return bool(state.get("blocking_inputs", state["pending_inputs"]))

    def queued_or_pending():
        state = pending_control("count", messages)[1] if pending_control else {"pending_inputs": 0}
        return bool(state["pending_inputs"] or state.get("blocking_inputs"))

    def recover(cancelled, error=None):
        nonlocal messages, status, history_ready
        status = 130 if cancelled else 1
        label = "Task cancelled" if cancelled else "Error: " + redact(str(error), agent.config.secrets)
        if messages:
            try:
                messages = validate_history(messages)
            except SessionError as recovery_error:
                history_ready = False
                status = 1
                emit(label + "; history validation failed: " + redact(str(recovery_error), agent.config.secrets)
                     + ". Model requests are blocked; use local controls or /exit and start a new session.")
                return
            try:
                agent.checkpoint(messages)
            except (OSError, ValueError, ChangeError, SessionError) as save_error:
                status = 1
                emit("Conversation retained in memory, but saving failed: " + redact(str(save_error), agent.config.secrets))
        notice = label + ". Conversation retained. Pending actions will NOT be replayed."
        if isinstance(error, ProviderError) and agent.retry_steps:
            steps = agent.retry_steps
            emit(notice)
            emit(f"/retry resumes this task with {steps} model step{'s' if steps != 1 else ''} left. "
                 "/continue starts a fresh step budget.")
        else:
            emit(notice + " Use /continue or enter a new request when ready.")

    def run(task, *, requirement=None, retry=False, goal=None, pdf=None):
        nonlocal messages, status
        if pending():
            status = 2
            emit("Saved inputs await recovery. Use /pending, then /pending apply or /pending discard before /continue. No model request sent.")
            return
        if not history_ready:
            status = 1
            emit("History is not valid; no model request sent. Use local controls or /exit and start a new session.")
            return
        if retry and not agent.retry_steps:
            emit("No interrupted task with remaining steps for /retry. No request sent.")
            return
        # Own the list before entering the agent so a budget/network/checkpoint
        # error does not throw away the turn and prevent local recovery commands.
        if not messages:
            messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        try:
            with feedback_scope(terminal_inputs):
                options = {"requirement": requirement} if requirement is not None else {}
                if goal:
                    options["goal"] = goal
                if retry:
                    options["retry"] = True
                if pdf is not None:
                    options["context_files"] = (pdf,)
                messages, complete = agent.run(task, messages, **options)
                if goal or (retry and goals.local_record(messages[-1])):
                    emit(goals.describe(messages, agent.config.max_output))
            status = 0 if complete else 2
        except KeyboardInterrupt:
            recover(True)
        except (OSError, ValueError, ChangeError, ProviderError, SessionError) as error:
            recover(False, error)

    def verify(options):
        nonlocal messages, status
        status = 2
        if pending() or not history_ready:
            emit("Resolve saved /pending inputs or invalid history before /verify. No check or model request sent.")
            return
        if messages is None:
            messages = []  # Retain intent/results even if a checkpoint fails.
        with feedback_scope(terminal_inputs):
            messages, result = agent.verify(messages, **options)
        status = 0 if not options and result["verification"] == "passed" else 2
        emit("Local fixed verification; observations retained for explicit continuation: " + json.dumps(result))

    @contextmanager
    def local_command():
        """Observe actual approval, including commands that never return a result."""
        nonlocal status
        approved = False
        def observe(phase):
            nonlocal approved
            approved |= phase == "approved"
        with agent.tools.observe_actions(observe):
            try:
                yield
            finally:
                if approved:
                    status = 2
                    agent.tools.read_versions.clear()
                    agent.tools.index.clear()
                    if history_ready:
                        agent.record_workspace_change(messages, {"action": "command", "path": ".", "outcome": "uncertain"})

    if task or (messages is not None and autostart):
        run(task, pdf=initial_pdf)
    elif pending():
        emit("Saved inputs await recovery: /pending previews them; /pending apply adds them locally; /pending discard asks fresh approval. /continue then requests the model.")
    emit("Chat ready. Enter a task; /continue, /help, /status, /ref PATH, /refs, /unref PATH, /context, /changes or /exit.")
    while True:
        try:
            task = input("sprig> ")
            from .prompt_templates import expand_prompt
            expanded = expand_prompt(agent.config, task)
            if expanded is not None:
                run(expanded)
                continue
            if task.lstrip().split(None, 1)[:1] != ["/queue"]:
                task = task.strip()
        except ValueError as error:
            emit("Prompt not sent: " + redact(str(error), agent.config.secrets))
            continue
        except EOFError:
            return status
        except KeyboardInterrupt:
            had_jobs = agent.tools.jobs.unsettled()
            agent.tools.jobs.request_cancel_all()
            emit("Input cancelled; owned background commands are stopping; conversation retained. Use /exit to close chat."
                 if had_jobs else "Input cancelled; conversation retained. Use /exit to close chat.")
            continue
        if not task:
            continue
        if task == "/exit":
            return status
        try:
            if queued_or_pending() and (task.startswith("/model ") or task.startswith("/fork ") or task.startswith("/revise") or task.startswith("/summary create")):
                emit("Resolve /pending apply or /pending discard first; no model request sent.")
                continue
            if task.split(None, 1)[:1] == ["/goal"]:
                action, text = goals.command(task[len("/goal"):])
                if action == "show":
                    emit(goals.describe(messages, agent.config.max_output))
                elif action == "pause":
                    emit("No running goal. During a task press Ctrl+C to pause.")
                elif queued_or_pending() or not history_ready:
                    emit("Resolve pending inputs, queued tasks or invalid history before changing the goal.")
                elif action in goals.START:
                    goals.begin(messages, action, text, agent.config.max_steps)
                    run(text, goal=action)
                else:
                    agent.goal_control(messages, action)
                    emit(goals.describe(messages, agent.config.max_output))
                continue
            if task.split(None, 1)[:1] == ["/requirements"]:
                request = requirement_command(task[len("/requirements"):])
                if "board" in request:
                    emit("Open --tui to use the requirements board.")
                    continue
                if "work" in request:
                    if queued_or_pending():
                        emit("Resolve pending inputs or queued tasks before submitting scoped work.")
                    else:
                        run(request["task"], requirement=request["work"])
                    continue
                if "change" in request:
                    if queued_or_pending():
                        emit("Resolve pending inputs or queued tasks before revising requirements.")
                        continue
                    if messages is None:
                        messages = []
                    messages, result = agent.change_requirement(messages, request["change"])
                    if result["changed"]:
                        status = 2
                    result = {key: value for key, value in result.items() if key != "text"}
                elif "evidence" in request:
                    result = agent.requirement_evidence(messages, request["evidence"], min(agent.config.max_output, 16384))
                elif "changes" in request:
                    result = agent.requirement_changes(messages, request["changes"])
                elif "revert" in request:
                    if queued_or_pending() or not history_ready:
                        emit("Resolve pending inputs or invalid history before reverting requirement edits.")
                        continue
                    result = agent.revert_requirement(messages, request["revert"], request["revision"],
                                                      identity=request["identity"], merge=request["merge"])
                    if not result["complete"] or result["changed"]:
                        status = 2
                    agent.record_workspace_change(messages, result)
                else:
                    result = requirement_display(messages, min(agent.config.max_output, 16384), **request)
                emit(json.dumps(result, ensure_ascii=False))
            elif task.lstrip().split(None, 1)[:1] == ["/queue"]:
                from .input_inbox import queue_command
                request = queue_command(task.lstrip()[len("/queue"):].removeprefix(" "))
                if pending_control is None:
                    emit("Queue controls require the normal --chat controller; no model request sent.")
                elif request["action"] == "run":
                    emit(f"Queue run explicitly requested; each item has at most {agent.config.max_steps} model requests. Rejection, cancellation or incomplete work pauses remaining items.")
                    _, scope = pending_control("queue_scope", messages)
                    while True:
                        if messages is None:
                            messages = []  # Own history before a delivery checkpoint can fail.
                        messages, result = pending_control({"action": "queue_take", "allowed_ids": scope["ids"]}, messages)
                        if not result.get("applied_inputs"):
                            break
                        run(None)
                        if status != 0 or getattr(agent, "had_rejected_action", False):
                            if status == 0:
                                status = 2
                            emit("Queue paused; pending items retained. /continue resumes current work; /queue run explicitly advances the queue.")
                            break
                elif request["action"] == "pause":
                    emit("Queue is idle; Ctrl+C during /queue run pauses remaining items.")
                else:
                    messages, result = pending_control({"action": "queue_add", "text": request["text"]} if request["action"] == "add" else "preview", messages)
                    emit(json.dumps(result, ensure_ascii=False))
            elif task == "/pending" or task.startswith("/pending "):
                from .input_inbox import pending_command
                request = pending_command(task[8:].strip())
                action = request["action"]
                if pending_control is None:
                    emit('{"pending_inputs": 0, "network_contacted": false}')
                else:
                    messages, result = pending_control(action if action in {"preview", "apply", "discard"} else request, messages)
                    if action == "apply" and result.get("applied_inputs"):
                        status = 2
                    emit(json.dumps(result, ensure_ascii=False))
            elif task == "/editor" or task.startswith("/editor "):
                emit("Use --tui and Ctrl+G or /editor to edit the composer with the trusted configured editor. No model request sent.")
            elif task == "/prompts" or task.startswith("/prompts "):
                from .prompt_templates import prompt_catalog
                emit(json.dumps(prompt_catalog(agent.config, int(task[9:].strip()) if task[9:].strip() else 0), ensure_ascii=False))
            elif task in {"/help", "/help all"}:
                emit("Use /help KEYWORDS to search local commands, for example /help git or /help attach file.")
                emit("/lsp format SERVER PATH [LINE COLUMN END_LINE END_COLUMN] [--tabs] [--tab-size N] requests a formatting proposal. Review the full diff separately.")
                emit("/investigate [--path DIR | --resume ID] [--requests N] QUESTION [--also ...] runs separately approved read-only investigations. Reports stay local.")
                emit("/investigations [list [OFFSET] | show ID | verify ID] reviews completed reports and compares source fingerprints locally. It cannot verify model claims.")
                emit("/investigations share ID attaches one private report for the next request after approval.")
                emit("/prompts [OFFSET] lists configured task templates; /NAME arguments sends an expanded ordinary task. Expansion never runs commands or changes the model. Numbered arguments use quotes with literal backslashes; $$ escapes a dollar.")
                emit('/queue TEXT only stores a queued task; /queue add "JSON text" preserves whitespace; /queue run explicitly starts sequential model calls with a fresh per-item step limit. Ctrl+C pauses subsequent items. /pending delivery ID steer|queue changes mode after fresh confirmation.')
                emit('/pending lists local inputs and IDs; show ID [CHAR_OFFSET] pages full text; edit ID "JSON text", drop ID, move ID POSITION or delivery ID steer|queue asks fresh local approval. manage opens the --tui manager. apply delivers guidance locally and retains queued items, discard confirms removal; /continue resumes current work, /queue run explicitly starts queued work.')
                emit('/lsp shows configured servers without startup; /lsp definition|references|implementation|hover SERVER PATH LINE COLUMN, symbols|diagnostics SERVER PATH, or workspace_symbols SERVER QUERY asks fresh approval. /lsp code_actions SERVER PATH LINE COLUMN [END_LINE END_COLUMN] lists proposals; /lsp apply_code_action ID asks fresh selection approval, then separate full-diff approval for each file. /lsp rename SERVER PATH LINE COLUMN NEW_NAME computes a proposal with the same file reviews. /lsp result ID [OFFSET] pages observations. Positions are 1-based Unicode columns. Server-driven edits and commands remain denied.')
                emit('/lsp call_hierarchy SERVER PATH LINE COLUMN lists targets. /lsp incoming_calls|outgoing_calls SERVER PATH LINE COLUMN [TARGET_ID] returns callers or callees and call sites.')
                emit('/jobs lists owned tasks. /job start {"argv":["program","arg"],"stdin":"pty"} requests a terminal on supported hosts. /job screen ID reads its current frame. Use "pipe" for a separate input pipe. /job input ID "exact text\\n", /job resize ID COLUMNS ROWS and pipe-only /job eof ID each require fresh approval. Enable execution.background or --background.')
                emit("/web shows local snapshot status; /web URL approves one public HTTP(S) GET; /web result ID [OFFSET] pages retained text without refetch. Enable with [web] enabled=true or --web. No auth, redirects, proxy, scripts or automatic replay.")
                emit("/timeline [OFFSET] lists local user turns; /fork current or /fork MESSAGE confirms a new branch through that whole turn. Workspace files are not rolled back and actions are not replayed. Only the next task or /continue requests the model.")
                emit('/revise MESSAGE "JSON replacement text" confirms a branch before that request, then sends the edited literal text. Use --tui for the independent editor. The original session is preserved, workspace files stay current, and new actions require fresh approval.')
                emit("/models lists the configured snapshot; /models reload rereads the original private configuration and process credential snapshot without changing the active model. /model KEY explicitly confirms a local model change; @startup restores original startup settings. No request is sent until the next task.")
                emit("/models recent and /models favorites filter that list. /models favorite KEY and /models unfavorite KEY affect only this process until reload.")
                emit("/probe-model asks approval for up to four fixed protocol probes of the current model, without conversation or file content.")
                emit("/mcp shows local server state; /mcp connect|disconnect|tools|resources|templates|prompts SERVER asks fresh approval for remote requests; /mcp result ID [OFFSET] reads retained local data without replay.")
                emit("/mcp watch SERVER tools|resources|prompts|URI waits for one update. /mcp read SERVER URI asks to read a resource.")
                emit("/skills lists configured skill metadata; /skill NAME [PATH [OFFSET PAGE_SHA256]] previews local UTF-8 guidance without a model call or script execution. Quote resource paths containing spaces.")
                emit("/summary previews an optional lossy checkpoint. /summary create [END] makes one extra model request after approval. /summary clear restores the full request view.")
                emit("/history search [--role ROLE] [--before N] TEXT finds local messages. /history MESSAGE [OFFSET] reads the original.")
                emit("/requirements [OFFSET] lists tracked requirements. changes NAME inspects retained edits. revert NAME REVISION [ID] [--merge] proposes an inverse. work NAME TASK submits scoped work.")
                emit("/checks [PATH] shows local project check suggestions. Choose an ID with --use-check when starting Sprig.")
                emit("/verify or /verify NAME CHECK [CHECK ...] runs configured fixed checks with fresh approval. Use numbers in configuration order. No model request or automatic continuation.")
                emit("/repro [OFFSET] lists fixed-check failures. Use show, source, report, run MESSAGE or export MESSAGE PATH. Reruns and new report files require fresh approval.")
                emit("/changes review lists retained file-edit comparisons; /changes show ID|latest [OFFSET SNAPSHOT] pages the historical diff locally. Read-only TUI viewer preserves the composer; review is not a new verification result.")
                emit("/undo-to ID restores the state before a retained edit; /redo-to ID reapplies through it. Every restore needs fresh file approval.")
                emit("/rewind [MESSAGE] reviews a turn's file backups. /rewind undo|redo [MESSAGE] requests one approval per recorded edit. Conversation and other effects remain.")
                emit("/repair proposes a missing import, re-export, base initializer or final return. "
                     "Use /changes repair ID for another file's latest edit. Review the diff, then /verify.")
                emit("/changes repair-import looks for one missing Python sibling import in the latest edit batch. Check the diff before approval.")
                emit("/resolve PATH reviews text conflicts locally. /resolve --show N[:OFFSET] SNAPSHOT PATH pages a block.")
                emit("/resolve --apply 1=ours,2=theirs SNAPSHOT PATH requests a diff. Choose ours, theirs, base or both. No staging.")
                emit("/logs lists this conversation's retained output; /log ID [OFFSET] pages historical text; /logs clear requires fresh approval. Disk retention is opt-in via --command-log-dir or storage.command_log_dir.")
                emit("/add [--tail COUNT | --lines START END | --] PATH attaches a snapshot locally for the next request and conversation history.")
                emit("/pdf [--pages START END] PATH.pdf -- QUESTION selects 1-4 locally rendered pages or the entire PDF including hidden data. First request only.")
                emit("/ref PATH adds a live file reference; /unref PATH removes it; /refs lists metadata; /refs clear removes all. No model request is sent. Small complete files refresh before requests; larger files provide path/size only.")
                emit("/worktrees lists checkouts; /worktree PATH creates one; /integrate-worktree PATH fast-forwards the current branch; /merge-worktree PATH also previews and delivers clean divergent merges; /remove-worktree PATH retains HEAD and removes a clean linked checkout. Each Git command requires approval.")
                emit("Enter a task to continue. /continue resumes with a fresh step budget. "
                     "/retry uses the remaining steps after a network failure. /status shows local context. "
                     "/plan shows model-reported progress. /context previews the request budget. "
                     "/goal TEXT starts a goal. /goal shows status. /goal edit TEXT revises it. "
                     "Use Ctrl+C to pause, /goal resume to continue, /goal done to confirm, /goal clear to release it. "
                     "/usage shows measurements. /usage limits shows remaining session limits. "
                     "/compact previews request-only compaction. /compact edits also handles oversized completed edits. "
                     "/changes lists edit backups. /undo and /redo require diff approval. /undo-batch and /redo-batch "
                     "ask for each file. /discard-history confirms backup removal. /diff and /git require approval. /exit closes chat.")
            elif task.startswith("/help "):
                emit(command_help(task[6:].strip(), tui=False, templates=agent.config.prompt_templates))
            elif task == "/probe-model":
                emit(json.dumps(probe_model(agent.config, approve), ensure_ascii=False))
            elif task == "/models reload":
                if model_selection is None:
                    emit("Model catalog refresh is unavailable for this startup; no model request sent.")
                else:
                    try:
                        emit(json.dumps(model_selection.refresh(agent), ensure_ascii=False))
                    except KeyboardInterrupt:
                        emit("Model catalog refresh cancelled; no model request sent.")
                    except (OSError, ValueError, RecursionError) as error:
                        emit("Model catalog refresh failed: " + redact(str(error), agent.config.secrets))
            elif task.startswith("/models "):
                if model_selection is None:
                    emit("Model preferences unavailable for this startup. No model request sent.")
                else:
                    try:
                        emit(json.dumps(model_selection.preference_command(task[8:].strip()), ensure_ascii=False))
                    except ValueError as error:
                        emit(redact(str(error), agent.config.secrets) + ". No model request sent.")
            elif task == "/models" or task == "/model":
                emit(json.dumps({"models": model_selection.catalog() if model_selection else agent.config.model_catalog,
                                 "network_contacted": False}, ensure_ascii=False))
            elif task.startswith("/model "):
                if switch_model is None:
                    emit("Model selection is unavailable for this startup; no model request sent.")
                else:
                    agent, messages, result = switch_model(task[7:].strip(), messages)
                    if result.get("model_changed"):
                        history_ready, status = True, 2
                    emit(json.dumps(result, ensure_ascii=False))
            elif task == "/revise" or task.startswith("/revise "):
                from .conversation_revision import revision_command
                target, body = revision_command(task[7:].lstrip(), agent.config.max_context_bytes)
                if not target or body is None:
                    emit('Use /timeline then /revise MESSAGE "JSON replacement text", or --tui for the editor. The original conversation and workspace stay intact.')
                elif revise_conversation is None:
                    emit("Historical request revision is unavailable for this startup; no model request sent.")
                else:
                    agent, messages, result = revise_conversation(target, body, messages)
                    emit(json.dumps(result, ensure_ascii=False))
                    if result.get("revised"):
                        history_ready, status = True, 2
                        run(None)
            elif task == "/timeline" or task.startswith("/timeline ") or task == "/fork":
                from .conversation_fork import timeline_page
                offset = int(task[10:].strip()) if task.startswith("/timeline ") else 0
                emit(json.dumps(timeline_page(messages, offset, secrets=agent.config.secrets,
                                             budget=min(agent.config.max_output, 8192)), ensure_ascii=False))
            elif task.startswith("/fork "):
                if fork_conversation is None:
                    emit("Conversation branching is unavailable for this startup; no model request sent.")
                else:
                    agent, messages, result = fork_conversation(task[6:].strip(), messages)
                    if result.get("forked"):
                        history_ready, status = True, 2
                    emit(json.dumps(result, ensure_ascii=False))
            elif task == "/lsp" or task.startswith("/lsp "):
                with local_command():
                    result = agent.tools.execute("lsp", lsp_arguments(task[5:].strip() if task.startswith("/lsp ") else ""))
                emit(lsp_display(result, agent.config.max_output))
            elif task == "/jobs" or task == "/job" or task.startswith("/job "):
                name, arguments = job_arguments(task[5:].strip() if task.startswith("/job ") else "")
                with local_command():
                    result = agent.tools.execute(name, arguments)
                emit(json.dumps(result, ensure_ascii=False))
            elif task == "/web":
                emit(json.dumps(agent.tools.web.status(), ensure_ascii=False))
            elif task.startswith("/web "):
                emit(json.dumps(agent.tools.web_fetch(**web_arguments(task[5:])), ensure_ascii=False))
            elif task == "/mcp":
                emit(json.dumps(agent.tools.mcp_manager.status(), ensure_ascii=False))
            elif task.startswith("/mcp "):
                with local_command():
                    result = agent.tools.mcp(**mcp_arguments(task.partition(" ")[2]))
                emit(json.dumps(result, ensure_ascii=False))
            elif task == "/skills":
                emit(json.dumps(agent.tools.skills.catalog(), ensure_ascii=False))
            elif task.startswith("/skill "):
                emit(json.dumps(agent.tools.skill(**skill_arguments(task.partition(" ")[2])), ensure_ascii=False))
            elif task.split(None, 1)[:1] == ["/pdf"]:
                if queued_or_pending():
                    raise ValueError("resolve queued and pending inputs before submitting a PDF")
                pdf, question = parse_pdf_command(task)
                run(question, pdf=pdf)
            elif task.split(None, 1)[:1] == ["/add"]:
                if not history_ready:
                    raise ValueError("recover the conversation before adding a snapshot")
                selected = attachment_argument(task[len("/add"):].strip())
                messages, result = agent.attach_files([selected], messages)
                emit(json.dumps(result, ensure_ascii=False))
            elif task == "/refs":
                emit(json.dumps(redact(agent.reference_state(), agent.config.secrets), ensure_ascii=False, indent=2))
            elif task == "/refs clear" or task.startswith(("/ref ", "/unref ")):
                operation = "clear" if task == "/refs clear" else "remove" if task.startswith("/unref ") else "add"
                paths = () if operation == "clear" else [task.partition(" ")[2].strip()]
                messages, result = agent.update_references(paths, operation=operation, messages=messages)
                emit(json.dumps(redact(result, agent.config.secrets), ensure_ascii=False))
            elif task.split(None, 1)[:1] == ["/checks"]:
                result = check_setup.report(agent.tools, task[len("/checks"):].strip() or ".")
                emit(json.dumps(redact(result, agent.config.secrets), ensure_ascii=False, indent=2))
            elif task.split(None, 1)[:1] == ["/verify"]:
                verify(verification_command(task[len("/verify"):]))
            elif task.split(None, 1)[:1] == ["/repro"]:
                request = check_repro.command(task[len("/repro"):])
                if "offset" in request:
                    emit(json.dumps(check_repro.catalog(agent.config, messages, request["offset"]), **JSON_OPTIONS))
                elif request["action"] == "run":
                    verify({"reproduction": request["position"]})
                elif request["action"] == "source":
                    emit(check_repro.source_preview(agent.tools, messages, request["position"]))
                elif request["action"] == "export":
                    result = check_repro.export(agent, messages, request["position"], request["path"])
                    if result.get("changed") or result.get("outcome") == "uncertain":
                        status = 2
                        agent.record_workspace_change(messages, result)
                    emit(json.dumps(result, **JSON_OPTIONS))
                else:
                    report = check_repro.card(agent.config, messages, request["position"])
                    emit(check_repro.markdown(report) if request["action"] == "report" else
                         json.dumps(report, **JSON_OPTIONS))
            elif task == "/retry":
                run(None, retry=True)
            elif task == "/continue":
                if messages and len(messages) >= 2:
                    run(None)
                else:
                    emit("No task to continue. Enter a task first.")
            elif task.partition(" ")[0] in {"/worktrees", "/worktree", "/remove-worktree", "/integrate-worktree", "/merge-worktree"}:
                command, _, target = task.partition(" ")
                target = target.strip()
                if bool(target) != (command != "/worktrees"):
                    emit("Use /worktrees, /worktree PATH, /integrate-worktree PATH, /merge-worktree PATH, or /remove-worktree PATH.")
                    continue
                from .worktrees import worktree_action
                with local_command():
                    result = worktree_action(agent.config, agent.tools.request_approval,
                                             path=target or None, remove=command == "/remove-worktree",
                                             integrate=command in {"/integrate-worktree", "/merge-worktree"},
                                             merge_diverged=command == "/merge-worktree",
                                             cancel_event=agent.cancel_event)
                if "error" in result and status == 0:
                    status = 2
                emit(json.dumps(redact(result, agent.config.secrets), ensure_ascii=False, indent=2))
            elif task == "/status":
                evidence = None
                if agent.config.checks and agent.config.check_files:
                    evidence = agent.refresh_verification()
                    if status == 0 and evidence["state"] == "stale":
                        status = 2
                emit(f"Messages: {len(messages or [])} | model: {agent.config.model} | acceptance checks: {len(agent.config.checks)} | baseline: {agent.baseline_status} | edit checks: {agent.edit_check_status} | last status: {status}")
                if evidence is not None:
                    emit("Acceptance evidence: " + json.dumps(evidence))
                snapshot = agent.runtime_snapshot()
                if summary := work_label(snapshot):
                    emit(summary)
                if limits := agent.session_limits():
                    emit(limit_label(limits))
                emit("Runtime (current process only): " + json.dumps(snapshot, ensure_ascii=False))
            elif task == "/context":
                emit(json.dumps(agent.context_preview(messages), ensure_ascii=False, indent=2))
            elif task == "/summary" or task.startswith("/summary "):
                parts = task.split()
                if len(parts) == 1:
                    result = agent.summary_preview(messages)
                elif parts == ["/summary", "clear"]:
                    result = agent.clear_summary(messages)
                elif len(parts) in {2, 3} and parts[1] == "create":
                    result = agent.summarize(messages, int(parts[2]) if len(parts) == 3 else None)
                else:
                    raise ValueError("Use /summary, /summary create [END], or /summary clear")
                emit(json.dumps(redact(result, agent.config.secrets), ensure_ascii=False, indent=2))
            elif task.split(None, 1)[:1] in (["/investigate"], ["/investigations"]):
                from . import investigation_command
                from .investigation_history import lookup
                try:
                    operation = investigation_command.command(agent.config, task)
                    if operation is None:
                        result = lookup(messages, agent.tools, task.split()[1:])
                        emit(json.dumps(result, ensure_ascii=False))
                    elif queued_or_pending() or not history_ready:
                        emit("Resolve pending inputs, queued tasks or invalid history before investigating or sharing.")
                    elif operation[0] == "investigate":
                        messages, reports = investigation_command.run(agent, messages, operation[1])
                        for result in reports:
                            emit(json.dumps(result, ensure_ascii=False))
                    else:
                        messages, shared = investigation_command.share(agent, messages, operation[1])
                        emit("Report attached for the next request." if shared else "Report not shared.")
                except KeyboardInterrupt:
                    emit("Investigation operation cancelled.")
                except ValueError as error:
                    emit(redact(str(error), agent.config.secrets))
            elif task.split(None, 1)[:1] == ["/history"]:
                from .summary import history_command, lookup_history
                try:
                    result = lookup_history(messages or [], history_command(task[len("/history"):]),
                                            budget=min(agent.config.max_output, 8192), secrets=agent.config.secrets)
                    emit(json.dumps(result, ensure_ascii=False))
                except KeyboardInterrupt:
                    emit("History lookup cancelled. No model request sent.")
                except ValueError as error:
                    emit(redact(str(error), agent.config.secrets))
            elif task == "/plan":
                emit("Task plan (model-reported; not approval or acceptance): " + json.dumps(agent.plan_snapshot(), ensure_ascii=False))
            elif task == "/usage limits":
                emit(limit_label(agent.session_limits()))
            elif task == "/usage":
                emit(json.dumps(agent.usage_report(), ensure_ascii=False, indent=2))
            elif task in {"/compact", "/compact edits"}:
                recent = task == "/compact edits" or agent.config.compact_recent_edits
                preview = agent.context_preview(messages, force=True, recent_edits=recent)
                emit(json.dumps(preview, ensure_ascii=False, indent=2))
                policy = ("On overflow, even recent approved, completed edits may have their bodies omitted. "
                          "Their results remain. " if recent else
                          f"The last {agent.config.context_keep_recent_messages} messages stay protected. ")
                if approve("Enable request-only compaction? Old reads, successful tool output and completed edits "
                           "may be shortened. " + policy + "Keep instructions, refusals and full saved history.") is True:
                    agent.compact_context = True
                    agent.compact_recent_edits = recent
                    emit("Compaction enabled. Use /continue when ready to resume.")
            elif (task.startswith("/changes ") and task != "/changes repair-import"
                  and not task.startswith("/changes repair ")):
                from .change_review import command as review_command
                try:
                    identity, offset, snapshot = review_command(task[len('/changes '):])
                    emit(json.dumps(agent.tools.review_changes(identity, offset, snapshot), ensure_ascii=False))
                except KeyboardInterrupt:
                    emit("Change review cancelled; conversation and workspace retained. No model request sent.")
                except ValueError as error:
                    emit(redact(str(error), agent.config.secrets))
            elif (task in {"/changes", "/changes repair-import", "/repair", "/undo", "/redo", "/undo-batch", "/redo-batch", "/discard-history"}
                  or task.startswith("/changes repair ")
                  or task.split(None, 1)[0] in {"/undo-to", "/redo-to", "/resolve", "/rewind"}):
                command, *target = task.split(None, 1)
                if task.startswith("/changes repair "):
                    key = task[len("/changes repair "):].strip()
                    if not RECORD_ID.fullmatch(key):
                        emit("Use /changes repair ID with a full edit ID from /changes.")
                        continue
                    command, target = "/repair", [key]
                elif task == "/changes repair-import":
                    command, target = "/repair", ["import"]
                if command == "/rewind":
                    from .turn_changes import arguments, run as rewind
                    options = arguments(target[0] if target else "")
                    if options["action"] in ("undo", "redo") and (not history_ready or queued_or_pending()):
                        emit("Resolve queued or /pending inputs and invalid history before restoring turn edits.")
                        continue
                    result = rewind(agent, messages, **options)
                else:
                    result = agent.tools.change_action(command[1:], **({"target": target[0]} if target else {}))
                if result.get("changed") or result.get("outcome") == "uncertain" or getattr(result, "uncertain", False):
                    status = 2
                elif ("error" in result or result.get("approved") is False) and status == 0:
                    status = 2
                if history_ready:
                    agent.record_workspace_change(messages, result)
                emit(json.dumps(result, ensure_ascii=False, indent=None if command in ("/resolve", "/rewind") else 2))
            elif task == "/logs" or task.startswith("/logs ") or task.startswith("/log "):
                parts = task.split()
                if parts == ["/logs"]:
                    result = agent.tools.log_control()
                elif parts == ["/logs", "clear"]:
                    result = agent.tools.log_control("clear")
                elif parts[0] == "/log" and len(parts) in (2, 3):
                    result = agent.tools.log_control("read", log_id=parts[1], offset=int(parts[2]) if len(parts) == 3 else 0)
                else:
                    raise ValueError("Use /logs, /logs clear or /log ID [OFFSET]")
                emit(json.dumps(result, ensure_ascii=False, indent=2))
            elif task in {"/diff", "/git"} or task.startswith(("/git ", "/diff ")):
                with local_command():
                    if task.startswith("/diff "):
                        from .git_status import diff_arguments
                        result = agent.tools.execute("git_diff", diff_arguments(task[6:]))
                    elif task == "/diff":
                        result = ({"error": "use /diff [--staged|--base|--ours|--theirs] PATH with command isolation"}
                                  if agent.config.command_sandbox != "off"
                                  else agent.tools.execute("run", {"argv": ["git", "diff", "--", "."]}))
                    else:
                        result = agent.tools.execute("git_status", {"path": task[5:]} if task.startswith("/git ") else {})
                if ("error" in result or result.get("approved") is False or result.get("returncode", 0) != 0) and status == 0:
                    status = 2
                emit(json.dumps(redact(result, agent.config.secrets), ensure_ascii=False))
            elif task.startswith("/"):
                emit("Unknown chat command. Use /help.")
            else:
                run(task)
        except KeyboardInterrupt:
            recover(True)
        except (OSError, ValueError, ChangeError, ProviderError, SessionError) as error:
            recover(False, error)


def main(argv=None):
    parser = SprigParser()
    parser.add_argument("task", nargs="?", help="task; optional when resuming")
    parser.add_argument("--version", action="version", version=__version__, help="show the installed Sprig version")
    parser.add_argument("--workdir", default=".", help="workspace directory (default: current directory)")
    parser.add_argument("--file", action="append", default=[], metavar="RELATIVE_PATH", help="attach a complete workspace text or image snapshot before the task; repeatable, privacy and context limits apply")
    parser.add_argument("--pdf", action="append", default=[], metavar="PATH",
                        help="review one whole PDF (including hidden data) for the first HTTP attempt only, requires a task")
    parser.add_argument("--pdf-pages", nargs=3, action="append", default=[], metavar=("PATH", "START", "END"),
                        help="review local PDF rendering, then send 1-4 page images once (1-based, inclusive)")
    parser.add_argument("--file-range", nargs=3, action="append", default=[], metavar=("PATH", "START", "END"),
                        help="attach inclusive 1-based lines of a workspace text file before the task; repeatable")
    parser.add_argument("--file-tail", nargs=2, action="append", default=[], metavar=("PATH", "COUNT"),
                        help="attach the last 1..2000 complete lines of a workspace text file; repeatable")
    parser.add_argument("--reference-file", "--ref-file", dest="reference_files", action="append", metavar="PATH",
                        help="explicit live workspace file reference; refresh small complete files, attach path/size only for larger files")
    parser.add_argument("--reference-budget-fallback", action=argparse.BooleanOptionalAction, default=None,
                        help="send path/size for live references whose complete contents exceed the request budget")
    configuration = parser.add_mutually_exclusive_group()
    configuration.add_argument("--config", type=Path, help="explicit trusted TOML path (or SPRIG_CONFIG); default: ~/.sprig/config.toml")
    configuration.add_argument("--no-config", action="store_true", help="ignore configuration files, including SPRIG_CONFIG")
    parser.add_argument("--provider", help="select a named configured provider (or SPRIG_PROVIDER)")
    parser.add_argument("--profile", help="select a trusted named profile (or SPRIG_PROFILE)")
    parser.add_argument("--preset", choices=PRESETS,
                        help="coding enables context compaction, read sharing, a stable prefix, syntax guard, "
                             "one output-limit recovery within max-steps and edit checks when configured. "
                             "Explicit CLI flags win. Use none to ignore a preset from config.")
    parser.add_argument("--project-config", type=Path, help="explicit private project TOML; request/UI preferences and tighter policy only; never auto-discovered")
    parser.add_argument("--model", help="model override (or SPRIG_MODEL)")
    parser.add_argument("--wire-api", choices=("chat_completions", "messages", "responses"), help="provider HTTP protocol")
    parser.add_argument("--base-url", help="API root override (or SPRIG_BASE_URL); configured credentials cannot follow a changed URL")
    parser.add_argument("--max-steps", type=int, help="limit model steps per task")
    parser.add_argument("--max-session-requests", type=int,
                        help="cap model HTTP attempts including retries and inherited usage (0 blocks all)")
    parser.add_argument("--max-session-request-bytes", type=int,
                        help="cap cumulative model request body bytes, including inherited usage")
    parser.add_argument("--stop-after-session-tokens", type=int,
                        help="stop before the next request once reported session tokens reach this threshold or are unknown")
    parser.add_argument("--timeout", type=float, help="command timeout in seconds")
    parser.add_argument("--max-output", type=int, help="maximum displayed tool output size in bytes")
    parser.add_argument("--command-output-limit", type=int,
                        help="raw command output kill limit (default 1048576; 256..8388608 bytes); 0 stops at max-output; higher limits use head/tail display")
    parser.add_argument("--max-tokens", type=int, help="request a provider output-token limit per model call (1-65536); not a total billing cap")
    parser.add_argument("--temperature", type=float, help="sampling temperature when supported")
    parser.add_argument("--top-p", type=float, help="nucleus sampling probability when supported")
    parser.add_argument("--seed", type=int, help="request a provider sampling seed")
    parser.add_argument("--reasoning-effort", choices=REASONING_EFFORTS,
                        help="request a reasoning effort level when supported")
    parser.add_argument("--token-limit-field", choices=("max_tokens", "max_completion_tokens"),
                        help="Chat Completions output limit parameter")
    parser.add_argument("--request-timeout", type=float, help="HTTP idle timeout; separate from approved command timeout")
    parser.add_argument("--request-deadline", type=float, help="total HTTP request limit in seconds (default: 300; maximum: 3600)")
    parser.add_argument("--retry-attempts", type=int, help="additional HTTP 429/500/502/503/504 attempts, sharing the request deadline (default: 0; maximum: 5)")
    parser.add_argument("--command-log-dir", type=Path, help="opt in to private bounded command log retention outside all repositories")
    parser.add_argument("--proxy", help="system, direct, or credential-free HTTP(S) proxy URL")
    parser.add_argument("--disable-tool", action="append", choices=TOOL_NAMES, help="disable a tool in schemas and execution; repeatable")
    parser.add_argument("--thinking", action=argparse.BooleanOptionalAction, default=None,
                        help="request a protocol-specific thinking preset; --no-thinking omits the preset and leaves the server default unchanged")
    parser.add_argument("--fast", action=argparse.BooleanOptionalAction, default=None,
                        help="request thinking.type=disabled (compatible Chat Completions or Messages) or reasoning.effort=none (Responses). Requires model support")
    parser.add_argument("--fast-after-seconds", type=int, metavar="SECONDS",
                        help="request --fast on later turns after this much model HTTP time in the task (0 disables, up to 86400). Requires model support")
    parser.add_argument("--fast-if-reasoning", type=int, metavar="SECONDS",
                        help="once per task, stop a reasoning-only stream after this wait and use a remaining step to request --fast (0 disables, up to 3600). Both attempts may be billed")
    parser.add_argument("--fast-after-cutoff", action=argparse.BooleanOptionalAction, default=None,
                        help="request --fast when recovering from an output limit and on later turns in this task. Requires --recover-output-limit and model support")
    parser.add_argument("--preserve-reasoning", action=argparse.BooleanOptionalAction, default=None,
                        help="opt in to retaining reasoning_content for provider tool continuity; hidden from terminal, included in enabled private session saves")
    parser.add_argument("--check-history-format", choices=("tool_calls", "observations"),
                        help="encode application fixed checks as tool calls (default) or labeled user observations for compatible providers")
    parser.add_argument("--stream", action=argparse.BooleanOptionalAction, default=None, help="display model text as it arrives")
    parser.add_argument("--request-usage", action=argparse.BooleanOptionalAction, default=None, help="request final stream token statistics; requires --stream or --tui and provider support")
    parser.add_argument("--metrics", dest="show_metrics", action=argparse.BooleanOptionalAction, default=None, help="print local numeric request measurements at CLI exit; missing token counts stay unknown")
    parser.add_argument("--read-only", action=argparse.BooleanOptionalAction, default=None, help="allow file inspection only; block writes and all commands")
    parser.add_argument("--inherit-env", action=argparse.BooleanOptionalAction, default=None, help="let approved commands inherit additional environment variables")
    parser.add_argument("--max-context-bytes", type=int, help="maximum serialized model request size; not a token/cost estimate")
    parser.add_argument("--compact-context", action=argparse.BooleanOptionalAction, default=None, help="compact old output/edit text; fold closed inspections if still oversized; keep full saved history")
    parser.add_argument("--compact-recent-edits", action=argparse.BooleanOptionalAction, default=None,
                        help="with --compact-context, allow omitting completed edit bodies in recent history only on overflow")
    parser.add_argument("--context-trigger-ratio", type=float, help="compact at this fraction of the request byte cap (default 0.8; 0 is eager), only when compaction is enabled")
    parser.add_argument("--context-keep-recent-messages", type=int, help="protect 6..1000 recent messages from compaction")
    parser.add_argument("--context-keep-read-bytes", type=int, help="retain up to 0..262144 encoded bytes of historical complete reads within the request cap; 0 disables retention")
    parser.add_argument("--attachment-scan-bytes", type=int,
                        help="scan 1..67108864 bytes per explicit file snapshot batch (default 8 MiB)")
    parser.add_argument("--deduplicate-reads", action=argparse.BooleanOptionalAction, default=None,
                        help="share overlapping search context and duplicate lines in earlier complete reads")
    parser.add_argument("--stable-prefix", action=argparse.BooleanOptionalAction, default=None,
                        help="send the step budget as a trailing application notice for providers with prefix caching")
    parser.add_argument("--task-map-bytes", type=int, help="share related workspace paths, declaration names and lines on each new human request (512..16384 bytes, 0 disables)")
    parser.add_argument("--task-source-bytes", type=int, help="share source for explicitly named declarations on a new human request (1024..16384 bytes, 0 disables)")
    parser.add_argument("--project-instructions", action=argparse.BooleanOptionalAction, default=None, help="load workspace AGENTS.md guidance; never reads parent/home directories")
    parser.add_argument("--instruction-file", dest="instruction_files", action="append", help="additional workspace-relative guidance file; repeatable, replaces configured files")
    parser.add_argument("--skill-dir", dest="skill_dirs", action="append", help="explicit skill collection directory; repeatable, replaces configured roots; no automatic execution")
    parser.add_argument("--web", dest="web_enabled", action=argparse.BooleanOptionalAction, default=None, help="opt in to approved public HTTP(S) document fetches; no auth/redirects/proxy/scripts")
    parser.add_argument("--model-commands", choices=("ask", "checks-only"),
                        help="allow command proposals or restrict the model to fixed checks by index. Each still needs approval")
    parser.add_argument("--background", dest="background_enabled", action=argparse.BooleanOptionalAction, default=None, help="opt in to approved background commands and owned terminals on supported hosts")
    parser.add_argument("--background-timeout", type=float, default=None, help="background command timeout cap, seconds (0,3600]; foreground timeout is unchanged")
    parser.add_argument("--response-language", help="preferred language for explanations; direct task requests take precedence")
    interface = parser.add_mutually_exclusive_group()
    interface.add_argument("--chat", dest="interface", action="store_const", const="chat", help="keep an interactive conversation open")
    interface.add_argument("--tui", dest="interface", action="store_const", const="tui", help="open the full-screen terminal interface (streams by default)")
    interface.add_argument("--cli", dest="interface", action="store_const", const="cli", help="one-shot interface; override the configured interface")
    fixed_checks = parser.add_mutually_exclusive_group()
    fixed_checks.add_argument("--check", dest="checks", action="append", type=check_argv, metavar="JSON_ARGV",
                        help="fixed acceptance command, repeatable; execution still requires approval")
    fixed_checks.add_argument("--use-check", action="append", metavar="ID",
                              help="select a suggested project check by ID, repeatable; execution still requires approval")
    parser.add_argument("--check-file", dest="check_files", action="append", metavar="PATH",
                        help="workspace file to compare before and after final checks, repeatable")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--check-source", dest="check_source_paths", action="append", metavar="PATH",
                         help="allow excerpts at failed fixed-check locations in model requests, repeatable file or directory ending in /")
    sources.add_argument("--no-check-sources", dest="check_source_paths", action="store_const", const=(),
                         help="omit automatic source excerpts from fixed checks")
    repairs = parser.add_mutually_exclusive_group()
    repairs.add_argument("--repair-source", dest="repair_source_paths", action="append", metavar="PATH",
                         help="allow excerpts near approved edits after failed edit checks, repeatable file or directory ending in /")
    repairs.add_argument("--no-repair-sources", dest="repair_source_paths", action="store_const", const=(),
                         help="omit automatic post-edit excerpts after failed edit checks")
    parser.add_argument("--check-before-task", action=argparse.BooleanOptionalAction, default=None,
                        help="propose fixed --check commands before every task/continue/resume; fresh approval required; final checks still run")
    parser.add_argument("--check-after-edit", action=argparse.BooleanOptionalAction, default=None,
                        help="propose fixed checks after successful file-edit batches; fresh approval and final acceptance still required")
    parser.add_argument("--finish-on-checks", action=argparse.BooleanOptionalAction, default=None,
                        help="offer independent final acceptance directly after passing edit checks, without another model turn. Requires --check-after-edit")
    parser.add_argument("--focus-after-inspections", type=int, metavar="N",
                        help="highlight verified source ranges once after N successful "
                             "inspection rounds (0 disables, default 0)")
    parser.add_argument("--syntax-guard", action=argparse.BooleanOptionalAction, default=None,
                        help="reject newly introduced parse errors in supported source files before asking to write")
    parser.add_argument("--python-binding-guard", action=argparse.BooleanOptionalAction, default=None,
                        help="check removed Python bindings and repeated receivers on statically known bound calls before writing")
    parser.add_argument("--recover-output-limit", action=argparse.BooleanOptionalAction, default=None,
                        help="allow fresh model requests after output-token limits within max-steps")
    parser.add_argument("--max-output-recoveries", type=int, default=None,
                        help="cap output recoveries at 1 (default), 2 or 3. Additional attempts require a new "
                             "failed edit check immediately before the truncated response")
    parser.add_argument("--recover-context-budget", action=argparse.BooleanOptionalAction, default=None,
                        help="ask before summarizing after a local or provider context limit")
    parser.add_argument("--max-recovery-summaries", type=int, default=None,
                        help="limit approved recovery summaries per run within max-steps (default 1). "
                             "Values above 1 allow saving partial progress. Requires --recover-context-budget")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--save-session", metavar="NAME", help="save this conversation locally without encryption")
    group.add_argument("--resume", metavar="NAME", help="resume a conversation (use /goal resume in chat to continue saved goals)")
    group.add_argument("--list-sessions", action="store_true", help="list local session metadata without contacting a model")
    group.add_argument('--session-usage', metavar='NAME', help='inspect saved numeric request usage offline; no model selection, credentials, replay or transcript output')
    group.add_argument("--verify", action="store_true", help="only run configured fixed checks with fresh approvals; no model credentials, request or saved transcript")
    group.add_argument("--suggest-checks", nargs="?", const=".", metavar="PATH", help="list offline check suggestions under a workspace directory")
    group.add_argument("--delete-session", metavar="NAME", help="delete one local session after confirmation")
    group.add_argument("--prune-sessions", action="store_true", help="apply configured retention to idle sessions, each deletion requires confirmation")
    group.add_argument("--init-config", action="store_true", help="confirm creation of a private TOML template; never overwrite an existing file")
    group.add_argument("--show-config", action="store_true", help="show effective settings with credential values withheld; no model request")
    group.add_argument("--doctor", action="store_true", help="check configuration, workspace privacy rules and dependencies offline")
    group.add_argument("--probe-model", action="store_true", help="approve up to four fixed provider protocol probes; no session or tool execution")
    group.add_argument("--models", action="store_true", help="list configured model aliases offline; no provider request")
    group.add_argument("--list-prompts", nargs="?", const=0, type=int, metavar="OFFSET", help="list a bounded page of configured prompt metadata offline; no credentials or model request")
    group.add_argument("--list-skills", action="store_true", help="inspect explicitly configured skill metadata offline; no model or script execution")
    group.add_argument("--list-mcp", action="store_true", help="show configured MCP endpoints offline; no connection or model credentials required")
    group.add_argument("--list-models", action="store_true", help="explicit GET /models on the selected provider; no chat completion")
    group.add_argument("--config-schema", action="store_true", help="print the configuration JSON schema offline")
    group.add_argument("--list-worktrees", action="store_true", help="list local Git worktrees after command approval; no model request")
    group.add_argument("--create-worktree", type=Path, metavar="PATH", help="approve a detached checkout in a new external directory; keep this conversation unchanged")
    group.add_argument("--remove-worktree", type=Path, metavar="PATH", help="retain HEAD in a recovery branch and approve removal of a clean external linked checkout")
    group.add_argument("--integrate-worktree", type=Path, metavar="PATH", help="approve a fast-forward to the commit of an external linked checkout")
    group.add_argument("--merge-worktree", type=Path, metavar="PATH", help="preview and approve delivery from an external linked checkout, including clean divergent merges")
    parser.add_argument("--worktree-ref", metavar="REF", help="local revision for --create-worktree (default HEAD); never fetch")
    parser.add_argument("--session-dir", type=Path, help="private directory for saved sessions")
    parser.add_argument("--session-max-age-days", type=int, help="retention age for explicit --prune-sessions; never auto-delete")
    parser.add_argument("--session-max-count", type=int, help="retain newest 1..256 valid sessions during explicit pruning")
    parser.add_argument("--dry-run", action="store_true", help="preview --prune-sessions candidates without deletion or approval")
    parser.add_argument("--change-history-dir", type=Path, help="explicitly persist exact edit backups in a private directory outside the repository (not encrypted)")
    args = parser.parse_args(argv)
    key = ""
    store = tools = history = provider = agent = None
    show_metrics = False
    feedback_context = ExitStack()
    feedback_context.enter_context(feedback_scope(None))
    try:
        args.file.extend(LineSelection(path, *line_bounds(start, end)) for path, start, end in args.file_range)
        args.file.extend(TailSelection(path, tail_count(count)) for path, count in args.file_tail)
        pdf_count = len(args.pdf) + len(args.pdf_pages)
        if pdf_count and (pdf_count != 1 or args.file or not args.task or not args.task.strip()):
            raise ValueError("use one --pdf or --pdf-pages with a task and without other snapshots")
        initial_pdf = PdfSelection(args.pdf[0]) if args.pdf else None
        if args.pdf_pages:
            path, start, end = args.pdf_pages[0]
            initial_pdf = PdfSelection(path, page_bounds(start, end))
        manage_sessions = args.list_sessions or args.delete_session or args.prune_sessions or args.session_usage is not None
        worktree_path = args.create_worktree or args.remove_worktree or args.integrate_worktree or args.merge_worktree
        manage_worktrees = args.list_worktrees or worktree_path is not None
        if args.worktree_ref is not None and args.create_worktree is None:
            raise ValueError("--worktree-ref requires --create-worktree")
        if args.dry_run and not args.prune_sessions:
            raise ValueError("--dry-run requires --prune-sessions")
        suggesting_checks = args.suggest_checks is not None
        local_configuration = args.init_config or args.show_config or args.doctor or args.probe_model or args.models or args.list_models or args.config_schema or args.list_skills or args.list_mcp or args.list_prompts is not None or manage_worktrees or suggesting_checks
        if os.name not in {"posix", "nt"}:
            raise ValueError("Sprig requires Linux/macOS or Windows 10+")
        if (manage_sessions or local_configuration) and (args.task or args.file or args.interface in {"chat", "tui"} or args.checks or args.use_check or args.resume):
            raise ValueError("local management cannot be combined with tasks or interactive interfaces")
        if args.verify and (args.task or args.file or args.interface in {"chat", "tui"}):
            raise ValueError("--verify cannot be combined with a task, file attachments, --chat or --tui; use /verify inside chat or TUI")
        if args.probe_model and args.reference_files:
            raise ValueError("--probe-model does not take file references")
        config_path = args.config or os.environ.get("SPRIG_CONFIG")
        if args.config_schema:
            from .configuration_schema import configuration_schema
            print(json.dumps(configuration_schema(), ensure_ascii=False, indent=2))
            return 0
        if args.init_config:
            if args.no_config:
                raise ValueError("--init-config cannot be combined with --no-config")
            if initialize_config(config_path or default_config_path(), approve):
                print("Private configuration created: " + terminal_text(str(Path(config_path or default_config_path()).expanduser().absolute())))
                print("Set the referenced environment variable, then use --doctor and start sprig.")
                return 0
            return 2
        settings = Settings() if args.no_config or (manage_sessions and args.session_dir) else load_settings(config_path, required=bool(config_path))
        if args.project_config:
            if args.no_config:
                raise ValueError("--project-config cannot be combined with --no-config")
            settings = settings.with_project(args.project_config)
        selected_interface = "cli" if args.verify or args.probe_model else settings.selection(vars(args), os.environ)[2]
        if selected_interface is None:
            selected_interface = "tui" if not (args.task or args.resume or manage_sessions or local_configuration) and sys.stdin.isatty() and sys.stdout.isatty() else "cli"
        args.chat, args.tui = selected_interface == "chat", selected_interface == "tui"
        if not (manage_sessions or local_configuration or args.verify or args.resume or args.task or args.chat or args.tui):
            raise ValueError("provide a task, --chat, --tui, --verify, or --resume NAME")
        if not local_configuration and args.chat and not sys.stdin.isatty():
            raise ValueError("--chat requires an interactive terminal")
        if not local_configuration and args.tui and (not sys.stdin.isatty() or not sys.stdout.isatty()):
            raise ValueError("--tui requires an interactive terminal (stdin and stdout)")
        options = vars(args).copy()
        if args.tui or args.probe_model:
            options["stream"] = True
        if args.tui:
            options["_tui_stream"] = True
        if manage_sessions or args.models or args.list_models or args.list_skills or args.list_mcp or args.list_prompts is not None or manage_worktrees or args.verify or suggesting_checks:
            options["_manage_sessions"] = not args.list_models
            if args.list_models and not args.model:
                options["model"] = "model-catalog"
        if args.use_check:
            inspection, _ = settings.resolve({**options, "checks": [], "check_before_task": False,
                                               "check_after_edit": False, "finish_on_checks": False}, os.environ)
            with closing(Tools(inspection, lambda _: False)) as inspector:
                options["checks"] = check_setup.select(inspector, args.use_check)
        config, details = settings.resolve(options, os.environ)
        details["interface"] = selected_interface
        if suggesting_checks:
            with closing(Tools(config, lambda _: False)) as inspector:
                result = check_setup.report(inspector, args.suggest_checks)
            print(terminal_text(json.dumps(redact(result, config.secrets), ensure_ascii=False, indent=2)))
            return 0
        if args.task:
            from .prompt_templates import expand_prompt
            expanded_task = expand_prompt(config, args.task)
            if expanded_task is not None:
                args.task = expanded_task
        key = config.secrets
        show_metrics = config.show_metrics
        session_dir = config.session_dir or Path.home() / ".local/state/sprig-agent/sessions"
        change_dir = config.change_history_dir
        if args.list_prompts is not None:
            from .prompt_templates import prompt_catalog
            print(terminal_text(json.dumps(prompt_catalog(config, args.list_prompts), ensure_ascii=False)))
            return 0
        if manage_worktrees:
            from .worktrees import worktree_action
            result = worktree_action(config, approve, path=worktree_path, remove=args.remove_worktree is not None,
                                     integrate=(args.integrate_worktree is not None or args.merge_worktree is not None),
                                     merge_diverged=args.merge_worktree is not None,
                                     ref="HEAD" if args.worktree_ref is None else args.worktree_ref)
            print(terminal_text(json.dumps(redact(result, key), ensure_ascii=False, indent=2)))
            return 2 if "error" in result or result.get("approved") is False else 0
        if args.models:
            print(terminal_text(json.dumps(redact({"models": config.model_catalog, "network_contacted": False}, key), ensure_ascii=False, indent=2)))
            return 0
        if args.list_mcp:
            print(terminal_text(json.dumps(redact({"servers": [server.public() for server in config.mcp_servers], "network_contacted": False}, key), ensure_ascii=False, indent=2)))
            return 0
        if args.list_skills:
            from .filesystem import Directory
            from .policy import FilePolicy
            from .skills import Skills
            with Directory(config.workdir) as root:
                policy = FilePolicy(root, (config.config_path, *config.config_paths), config.excluded_paths)
                result = Skills(config, root.ensure_open, lambda: None, policy).catalog()
            print(terminal_text(json.dumps(redact({**result, "network_contacted": False}, key), ensure_ascii=False, indent=2)))
            return 2 if result["issues"] or result["limited"] else 0
        if args.list_models:
            print(terminal_text(json.dumps(Provider(config).list_models(), ensure_ascii=False, indent=2)))
            return 0
        if args.probe_model:
            report = probe_model(config, approve)
            print(terminal_text(json.dumps(report, ensure_ascii=False, indent=2)))
            return 130 if report["cancelled"] else 0 if report["ok"] else 2
        if local_configuration:
            report = diagnose(config, details) if args.doctor else public_config(config, details)
            print(terminal_text(json.dumps(report, ensure_ascii=False, indent=2)))
            return 0 if report.get("ok", True) else 1
        if manage_sessions:
            store = SessionStore(session_dir, config)
            if args.session_usage is not None:
                print(terminal_text(json.dumps(redact(store.usage(args.session_usage), key), ensure_ascii=False, indent=2)))
            elif args.list_sessions:
                listing = store.scan()
                print(terminal_text(json.dumps(listing["sessions"], ensure_ascii=False, indent=2)))
                if listing["limited"]:
                    print(f"Session listing reached the {listing['limit_reason']} limit; results may be incomplete "
                          f"({listing['scanned_entries']} entries scanned, {listing['read_bytes']} bytes read).", file=sys.stderr)
                    return 2
            elif args.prune_sessions:
                result = store.prune(lambda prompt: approve(terminal_text(prompt)), dry_run=args.dry_run)
                print(terminal_text(json.dumps(result, ensure_ascii=False, indent=2)))
                return 2 if "error" in result or result.get("declined") or result.get("skipped") else 0
            elif approve("DELETE local session " + terminal_text(args.delete_session) + "\nThis deletes its saved transcript; it does not change workspace files.") is True:
                store.delete(args.delete_session)
                print("Local session deleted")
            else:
                return 2
            return 0
        if args.verify:
            emit = lambda text: print(terminal_text(redact(text, key)), flush=True)
            emit("Local fixed verification only; no model request or saved transcript. Each command requires fresh approval.")
            tools = Tools(config, lambda text: approve(redact(text, key)))
            agent = Agent(config, None, tools, emit)
            _, result = agent.verify()
            emit(json.dumps(result))
            return 0 if result["verification"] == "passed" else 2
        if not config.api_key and config.base_url.startswith("https://api.openai.com/"):
            raise ValueError("set SPRIG_API_KEY or OPENAI_API_KEY (AGNES_API_KEY also works at the Agnes HTTPS origin)")
        if args.tui:
            from .tui import run_tui
            from .model_selection import ModelSelection
            model_selection = ModelSelection(settings, options, os.environ, config)
            save_name = args.save_session or ("auto-" + uuid.uuid4().hex if config.auto_save_session and not args.resume else None)
            return run_tui(config, args.task, session_dir, save_name, args.resume,
                           change_dir=change_dir, show_metrics=show_metrics, files=args.file, model_selection=model_selection,
                           initial_pdf=initial_pdf)
        emit = lambda text: print(terminal_text(redact(text, config.secrets)), flush=True)
        confirm = lambda text: approve(redact(text, config.secrets))
        emit_delta = lambda text: print(terminal_text(text), end="", flush=True)
        messages = None
        autostart = bool(args.resume)
        session_name = args.resume or args.save_session or ("auto-" + uuid.uuid4().hex if config.auto_save_session else None)
        if session_name:
            store = SessionStore(session_dir, config)
            if args.resume:
                messages = store.load(args.resume)
                if not args.chat and store.pending_inputs(session_name)["pending"]:
                    emit("Saved pending inputs require explicit recovery. Resume with --chat and use /pending apply or /pending discard, then /continue. No model request sent.")
                    return 2
                # A bare resume must not implicitly spend a new budget on a goal.
                if not (args.task or "").strip() and (saved := goals.goal_state(messages)) is not None:
                    args.task, autostart = None, False
                    emit(f"Saved goal · {saved.status} · {saved.reason}. No model request sent. "
                         "Use /goal in --chat or --tui to review the goal and choose the next action.")
                    if not args.chat:
                        return 2
            else:
                store.ensure_new(session_name)
        emit(f"Sprig | model: {config.model} | endpoint: {config.base_url} | workdir: {config.workdir}")
        protection = ("The run tool requires the Linux bubblewrap sandbox. MCP, LSP and the external editor use separate policies."
                      if config.command_sandbox == "bubblewrap" else
                      "Commands require a Windows AppContainer and selected read-only copies. Git inspection, MCP, LSP and external editors use separate policies."
                      if config.command_sandbox == "appcontainer" else
                      "Commands are NOT sandboxed and may access outside files/network.")
        emit(f"Prompts and tool results are sent to this endpoint. {protection} Writes and commands require approval.")
        if config.model_commands == "checks-only":
            emit("Model commands: checks-only. The model can only propose configured checks by index.")
        if store:
            emit("Local transcript saving enabled (not encrypted). Resume never replays pending actions.")
        if config.preserve_reasoning or config.wire_api != "chat_completions":
            emit("Provider reasoning metadata is retained for subsequent requests and enabled local saves (not encrypted); its text is not displayed.")
        history = ChangeHistory(config, change_dir)
        if change_dir:
            emit("Exact edit backups persist locally (not encrypted). Only file-tool edits can be undone; commands are not tracked.")
        ask = (lambda questions: terminal_questions(questions, budget=config.max_output, secrets=key)) if sys.stdin.isatty() else None
        tools = Tools(config, confirm, emit_output=emit_delta, history=history, ask=ask, review_line_endings=True)
        provider = Provider(config)
        def runtime_event(event):
            if event.phase in {"model", "check", "finished"}:
                emit("[runtime] " + runtime_label(event))

        terminal_inputs = TerminalInputs(emit)
        agent = Agent(config, provider, tools, emit, terminal_inputs.checkpoint, emit_delta=emit_delta,
                      on_event=runtime_event, receive_input=terminal_inputs.receive,
                      steering_ids=terminal_inputs.inbox.steering_ids)
        terminal_inputs.bind(agent, store, session_name, messages)
        if args.resume:
            state = getattr(store, "loaded_references", None)
            agent.restore_references(state if isinstance(state, dict) else None)
            agent.restore_summary(store.loaded_summary, messages)
            agent.restore_logs(getattr(store, "loaded_logs", None))
            agent.restore_usage(getattr(store, 'loaded_usage', None), messages)
            if args.reference_files:
                messages, _ = agent.update_references(config.reference_files, messages=messages)
        if args.file:
            messages, attached = agent.attach_files(args.file, messages)
            emit("[attached snapshots] " + json.dumps(attached, ensure_ascii=False))
        if args.chat:
            from .input_inbox import UserInput, change_inputs, check_input_growth, input_change_prompt, input_page, input_preview
            recovery_required = bool(args.resume and store.loaded_inputs["pending"])
            from .model_selection import ModelSelection, ModelSwitch
            model_selection = ModelSelection(settings, options, os.environ, config)
            def pending_control(action, messages):
                nonlocal recovery_required
                state = terminal_inputs.state()
                if isinstance(action, dict):
                    request = action
                    if request["action"] == "queue_add":
                        entry = terminal_inputs.accept(request["text"], delivery="queue", history=messages)
                        return messages, {"queued_input": entry.id, "delivery": "queue", "saved": bool(store and session_name),
                                          "network_contacted": False, "task_executed": False}
                    if request["action"] == "queue_take":
                        if not terminal_inputs.ready or any(row.get("delivery", "steer") != "queue" for row in state["pending"]):
                            raise ValueError("Resolve uncertain receipt or /pending apply before running queued tasks")
                        entries = [UserInput(**row) for row in state["pending"] if row.get("delivery") == "queue"][:1]
                        if not entries or entries[0].id not in request["allowed_ids"]:
                            return messages, {"applied_inputs": 0, "network_contacted": False}
                        messages, result = agent.recover_inputs(messages, entries)
                        recovery_required = False
                        return messages, result
                    if request["action"] == "show":
                        return messages, input_page(state, request["identity"], request["offset"], min(8192, config.max_output))
                    if request["action"] == "manage":
                        return messages, {"error": "Use --tui for the manager, or /pending show|edit|drop|move in chat", "network_contacted": False}
                    if not terminal_inputs.ready or terminal_inputs.inbox.claimed():
                        raise ValueError("input receipt or delivery is uncertain; apply or discard before editing")
                    options = {key: request[key] for key in ("text", "position", "delivery") if key in request}
                    if "text" in options:
                        options["text"] = redact(options["text"], config.secrets)
                    candidate, result = change_inputs(state, request["action"], request["identity"], **options)
                    check_input_growth(state, candidate, config.max_context_bytes)
                    if confirm(input_change_prompt(state, candidate, result)) is not True:
                        return messages, {"approved": False, "network_contacted": False}
                    terminal_inputs.revise(state, candidate)
                    return messages, {**result, "approved": True}
                if action == "count":
                    blocking = len(state["pending"]) if recovery_required else sum(row.get("delivery", "steer") != "queue" for row in state["pending"])
                    return messages, {"pending_inputs": len(state["pending"]),
                                      "blocking_inputs": max(blocking, int(not terminal_inputs.ready))}
                if action == "queue_scope":
                    return messages, {"ids": [row["id"] for row in state["pending"] if row.get("delivery") == "queue"]}
                if action == "apply":
                    if terminal_inputs.retry:
                        if terminal_inputs.retry.delivery != "steer":
                            raise ValueError("Retry the same /queue text or discard pending inputs; receipt is uncertain")
                        terminal_inputs.accept(terminal_inputs.retry.text, history=messages)
                        state = terminal_inputs.state()
                    if terminal_inputs.inbox.blocked:
                        raise ValueError("input save is uncertain; restore this session or explicitly discard pending inputs")
                    messages, result = agent.recover_inputs(messages, [UserInput(**row) for row in state["pending"] if row.get("delivery", "steer") == "steer"])
                    recovery_required = False
                    result["queued_inputs"] = sum(row.get("delivery") == "queue" for row in state["pending"])
                    return messages, result
                if action == "discard" and (state["pending"] or not terminal_inputs.ready):
                    if confirm("Discard saved pending inputs? This does not run tasks or undo workspace actions.") is not True:
                        return messages, {"approved": False, "network_contacted": False}
                    result = terminal_inputs.discard()
                    recovery_required = False
                    return messages, result
                return messages, input_preview(state, min(4096, config.max_output))
            def fork_conversation(target, messages, *, replacement=None):
                from .conversation_fork import ConversationFork
                nonlocal agent, store, session_name
                if replacement is None:
                    candidate = ConversationFork(agent, messages, target,
                                                 saving=bool(session_name) or config.auto_save_session, source_name=session_name)
                else:
                    from .conversation_revision import RevisionSource
                    candidate = RevisionSource(agent, messages, target).prepare(replacement,
                                    saving=bool(session_name) or config.auto_save_session, source_name=session_name)
                if not candidate.preflight(confirm, session_dir):
                    return agent, messages, {"forked": False, "approved": False, "network_contacted": False}
                old_store = store
                agent, messages, store, session_name = candidate.commit(session_dir)
                terminal_inputs.bind(agent, store, session_name, messages)
                result = {"forked": True, "session": session_name, "through_message": candidate.through,
                          "workspace_rolled_back": False, "network_contacted": False}
                if replacement is not None:
                    result.update(revised=True, replaced_message=candidate.replaced)
                if old_store is not None:
                    try:
                        old_store.close()
                    except OSError:
                        result["warning"] = "branch active, but old session lock cleanup failed; exit before resuming that file elsewhere"
                return agent, messages, result
            def switch_model(target, messages):
                nonlocal agent, provider, config, key, store, session_name
                candidate = ModelSwitch(model_selection, agent, messages, target,
                                        saving=bool(session_name) or config.auto_save_session)
                if not candidate.changed:
                    return agent, messages, {"model_changed": False, "network_contacted": False}
                if not candidate.preflight(confirm, session_dir):
                    return agent, messages, {"approved": False, "model_changed": False, "network_contacted": False}
                old_store, previous_usage = store, agent.usage_report()
                agent, messages, store, session_name = candidate.commit(session_dir)
                terminal_inputs.bind(agent, store, session_name, messages)
                provider, config = agent.provider, agent.config
                key = config.secrets
                result = {"model_changed": True, "model": config.model, "provider": config.provider_name,
                          "wire_api": config.wire_api, "session": session_name, "network_contacted": False,
                          "old_runtime_metadata_removed": candidate.dropped, "previous_usage": previous_usage}
                if old_store is not None:
                    try:
                        old_store.close()
                    except OSError:
                        result["warning"] = "model changed, but old session lock cleanup failed; exit before resuming that file elsewhere"
                return agent, messages, result
            return chat(agent, args.task, messages, emit, autostart=autostart,
                        model_selection=model_selection, switch_model=switch_model, fork_conversation=fork_conversation,
                        pending_control=pending_control, terminal_inputs=terminal_inputs, initial_pdf=initial_pdf,
                        revise_conversation=lambda target, body, history: fork_conversation(target, history, replacement=body))
        with feedback_scope(terminal_inputs):
            options = {"context_files": (initial_pdf,)} if initial_pdf else {}
            _, complete = agent.run(args.task, messages, **options)
        return 0 if complete else 2
    except KeyboardInterrupt:
        print("Interrupted; no pending actions will be replayed on resume", file=sys.stderr)
        return 130
    except (OSError, ValueError, ChangeError, ProviderError, SessionError, UsagePersistenceError) as exc:
        print("Error: " + terminal_text(redact(str(exc), key)), file=sys.stderr)
        return 1
    finally:
        feedback_context.close()
        if show_metrics and provider is not None:
            print("[usage] " + json.dumps(agent.usage_report() if agent is not None else provider.measurements.report(), ensure_ascii=False), file=sys.stderr, flush=True)
        if tools:
            tools.close()
        elif history:
            history.close()
        if store:
            store.close()
