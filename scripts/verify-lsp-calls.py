"""Exercise a locally installed clangd on a disposable two-file C++ project."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import tempfile

from sprig_agent.cli import approve
from sprig_agent.config import Config
from sprig_agent.lsp_config import LspServer
from sprig_agent.tools import Tools


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clangd", required=True, type=Path, help="path to an installed clangd with call hierarchy support")
    args = parser.parse_args()
    executable = args.clangd.resolve(strict=True)
    server = LspServer("cpp", (str(executable), "--log=error", "--background-index=false", "--enable-config=false"),
                       ((".cpp", "cpp"), (".hpp", "cpp")), timeout=15, deadline=60)
    header = ("namespace left { inline int choose(int x) { return x; } }\r\n"
              "namespace right { inline int choose(int x) { return x; } }\r\n")
    source = ('#include "api.hpp"\r\n'
              'int drive() { return /*🎍*/ left::choose(2) + left::choose(1); }\r\n'
              'int other() { return right::choose(3); }\r\n')
    files = {"api.hpp": header.encode(), "main.cpp": source.encode(), "compile_flags.txt": b"-std=c++17\n"}
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp) / "目录 space"
        root.mkdir()
        for name, data in files.items():
            (root / name).write_bytes(data)
        with closing(Tools(Config(root, "offline", lsp_servers=(server,)), approve)) as tools:
            def query(action, path, **parameters):
                page = tools.execute("lsp", {"action": action, "path": path, **parameters})
                if page.get("error") or not page.get("approved") or not page.get("complete"):
                    raise SystemExit(page.get("error", "A fresh query approval and complete result are required."))
                result = json.loads(page["content"])
                assert result.get("omitted", 0) == 0
                return result

            query("symbols", "main.cpp")
            position = {"line": 1, "column": header.index("choose") + 1}
            target, = query("call_hierarchy", "api.hpp", **position)["candidates"]
            incoming = query("incoming_calls", "api.hpp", **position, target_id=target["target_id"])
            caller, = incoming["results"]
            assert (caller["caller"]["name"], caller["site_path"]) == ("drive", "main.cpp")
            outgoing = query("outgoing_calls", "main.cpp", line=2, column=5)
            callee, = outgoing["results"]
            assert (callee["callee"]["path"], callee["callee"]["start_line"]) == ("api.hpp", 1)
            assert callee["site_path"] == "main.cpp"
            assert caller["sites"] == callee["sites"]
            assert [(s["start_line"], s["start_column"]) for s in caller["sites"]] == [(2, 34), (2, 52)]
            assert all((root / name).read_bytes() == data for name, data in files.items())
    print(json.dumps({"passed": True, "executable_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
                      "approved_queries": 4, "target": "left::choose", "caller": "drive",
                      "sites_in_both_directions": caller["sites"], "other_namespace_excluded": True,
                      "source_unchanged": True, "model_requests": 0}, indent=2))


if __name__ == "__main__":
    main()
