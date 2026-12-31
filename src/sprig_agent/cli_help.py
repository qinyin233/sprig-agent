"""Topic help generated from the parser's registered options, before configuration."""
import argparse


TOPICS = {
    "start": ("Start a task", "help version workdir preset tui chat cli read-only response-language"),
    "config": ("Configuration and diagnostics",
               "init-config doctor show-config config no-config project-config config-schema profile "
               "list-prompts list-skills list-mcp"),
    "models": ("Providers, generation and streaming",
               "provider models list-models probe-model model wire-api base-url proxy stream thinking fast fast-after-seconds "
               "fast-if-reasoning fast-after-cutoff preserve-reasoning temperature top-p seed reasoning-effort token-limit-field max-tokens"),
    "files": ("Files, PDF and project instructions",
              "file file-range file-tail pdf pdf-pages reference-file reference-budget-fallback "
              "attachment-scan-bytes project-instructions instruction-file skill-dir"),
    "context": ("Context and recovery",
                "max-context-bytes compact-context compact-recent-edits context-trigger-ratio "
                "context-keep-recent-messages context-keep-read-bytes deduplicate-reads stable-prefix "
                "task-map-bytes task-source-bytes focus-after-inspections recover-output-limit max-output-recoveries "
                "recover-context-budget max-recovery-summaries"),
    "limits": ("Limits, timeouts and usage",
               "max-steps max-session-requests max-session-request-bytes stop-after-session-tokens "
               "max-output command-output-limit timeout request-timeout request-deadline retry-attempts "
               "request-usage metrics"),
    "tools": ("Commands and tool access",
              "disable-tool inherit-env web model-commands background background-timeout command-log-dir"),
    "checks": ("Verification and edit guards",
               "check use-check check-file check-source no-check-sources repair-source no-repair-sources "
               "check-before-task check-after-edit finish-on-checks "
               "check-history-format verify suggest-checks syntax-guard python-binding-guard"),
    "sessions": ("Sessions and local change backups",
                 "save-session resume list-sessions session-usage delete-session prune-sessions session-dir "
                 "session-max-age-days session-max-count dry-run change-history-dir"),
    "git": ("Git worktrees",
            "list-worktrees create-worktree remove-worktree integrate-worktree merge-worktree worktree-ref"),
}
_INDEX = {flag: key for key, (_, flags) in TOPICS.items() for flag in flags.split()}

_START = """Sprig Agent - coding with explicit approval for writes and commands.

  sprig --init-config                Create a private config after confirmation
  sprig --doctor                     Check the local setup
  sprig --tui --preset coding        Open the terminal UI
  sprig --read-only "Explain this repository"
  sprig --file-tail app.log 30 "Summarize the last failure"

In the TUI, Enter sends a task or new guidance. Type /help for local commands.
Review the configured provider before sending files or workspace content.
Use --read-only to block writes and commands. Commands are unsandboxed by default."""


class _ShowHelp(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        topic = values or "all"
        if topic not in TOPICS and topic != "all":
            parser.error("unknown help topic. Choose from " + ", ".join(TOPICS) + ", all")
        print(parser.topic_help(topic), end="")
        parser.exit()


class SprigParser(argparse.ArgumentParser):
    def __init__(self):
        super().__init__(prog="sprig", usage="%(prog)s [options] [task]", add_help=False,
                         formatter_class=argparse.RawDescriptionHelpFormatter)
        self.add_argument("-h", "--help", action=_ShowHelp, nargs="?", metavar="TOPIC",
                          help="show all options or one topic, e.g. --help files")

    def format_help(self):
        return self.topic_help("all")

    def topic_help(self, topic):
        formatter = self._get_formatter()
        formatter.add_usage(self.usage, self._actions, self._mutually_exclusive_groups)
        if topic in {"start", "all"}:
            formatter.add_text(_START)
        formatter.add_text("sprig --help TOPIC\n  " + "  ".join(TOPICS))
        groups = {name: [] for name in TOPICS}
        for action in self._actions:
            if action.help == argparse.SUPPRESS:
                continue
            primary = next((flag[2:] for flag in action.option_strings if flag.startswith("--")), None)
            groups[_INDEX.get(primary, "start")].append(action)
        for name, actions in groups.items():
            if topic in {"all", name}:
                formatter.start_section(TOPICS[name][0])
                formatter.add_arguments(actions)
                formatter.end_section()
        return formatter.format_help()
