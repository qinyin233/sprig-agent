"""Local evidence that native foreground execution stopped before starting the program."""

from pathlib import PureWindowsPath


class MissingExecutable(FileNotFoundError):
    def __init__(self, program):
        super().__init__("command executable was not found")
        self.program = program


_ALTERNATIVES = {
    **dict.fromkeys(("ls", "dir", "get-childitem"), "list_files"),
    **dict.fromkeys(("cat", "type", "head", "tail", "get-content"), "read_file"),
    **dict.fromkeys(("grep", "rg", "findstr", "select-string"), "grep"),
    **dict.fromkeys(("find", "fd"), "glob"),
}


class CommandNotStarted(dict):
    """In-process marker only. Never infer launch state from serialized tool output."""

    @classmethod
    def missing(cls, program, config):
        from .config import redact

        result = {"approved": True, "started": False, "command_error": "executable_not_found",
                  "error": "Program or interpreter not found. No command started."}
        name = PureWindowsPath(program).name.casefold().removesuffix(".exe")
        hint = _ALTERNATIVES.get(name)
        if hint and config.model_tool_enabled(hint):
            result["suggested_tool"] = hint
            result["error"] += f" For inspection, try {hint}."
        return cls(redact(result, config.secrets))
