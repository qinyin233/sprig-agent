"""Consent-bound rasterization in a short-lived interpreter. No user code in argv."""
from contextlib import closing
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import struct
import sys
import sysconfig
import tempfile
import time

from .config import redact
from .image_inputs import MAX_IMAGE_BATCH_BYTES, MAX_IMAGE_BYTES, encode_image
from .mcp_process import Process
from .policy import command_environment

MEMORY_LIMIT = 512 * 1024 * 1024
# -I -B -S keeps workspace and user startup modules out of this child. Only
# trusted package directories are appended, not sys.path or PYTHONPATH.
_POSIX_LIMITS = r"""
def darwin_budget(memory):
    # XNU compares RLIMIT_DATA against the entire existing VM map, including
    # shared reservations. Charge the resident bytes and cap further growth.
    import ctypes
    info = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
    info.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    info.restype = ctypes.c_int
    # Darwin sys/proc_info.h: PROC_PIDTASKINFO, struct proc_taskinfo.
    buf = ctypes.create_string_buffer(struct.calcsize("=6Q12i"))
    if info(os.getpid(), 4, 0, buf, len(buf)) != len(buf):
        raise ValueError("missing process memory accounting")
    virtual, resident = struct.unpack_from("=QQ", buf)
    if not 0 < resident <= virtual or resident >= memory:
        raise ValueError("invalid or exhausted renderer memory budget")
    return virtual + (memory - resident)

def apply_limits(resource, platform, memory):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if platform == "darwin":
        limit, memory = resource.RLIMIT_DATA, darwin_budget(memory)
    else:
        limit = resource.RLIMIT_AS
    soft, hard = resource.getrlimit(limit)
    cap = min([memory] + [n for n in (soft, hard) if n != resource.RLIM_INFINITY])
    resource.setrlimit(limit, (cap, cap))
"""
WORKER = _POSIX_LIMITS + r"""
import io, math, os, struct, sys
first, last, size, memory = map(int, sys.argv[1:5])
if os.name == "posix":
    import resource
    try:
        apply_limits(resource, sys.platform, memory)
    except (AttributeError, OSError, OverflowError, ValueError):
        sys.exit(8)
sys.path.extend(sys.argv[5:])
import pypdfium2 as pdf
if any(flag.lower() in ("v8", "xfa") for flag in pdf.PDFIUM_INFO.flags):
    sys.exit(7)
raw = sys.stdin.buffer.read(size + 1)
if len(raw) != size or not (1 <= first <= last <= 999999 and last - first < 4):
    sys.exit(2)
with pdf.PdfDocument(raw) as doc:
    if len(doc) < last:
        sys.exit(3)
    total = 0
    for n in range(first - 1, last):
        page = doc[n]
        w, h = page.get_size()
        if not all(math.isfinite(v) and 0 < v <= 100000 for v in (w,h)):
            sys.exit(4)
        scale = min(2.0, 1536 / max(w,h))
        bitmap = page.render(scale=scale, draw_annots=True, may_draw_forms=False)
        with bitmap.to_pil() as source, source.convert("RGB") as image, io.BytesIO() as buf:
            if max(image.size) > 1537:
                sys.exit(4)
            image.save(buf, format="PNG")
            data = buf.getvalue()
        bitmap.close()
        page.close()
        total += len(data)
        if len(data) > 1048576 or total > 2097152:
            sys.exit(5)
        sys.stdout.buffer.write(struct.pack(">I", len(data)) + data)
"""


def _libraries():
    roots = tuple(dict.fromkeys(sysconfig.get_path(key) for key in ("purelib", "platlib")))
    try:
        dist = importlib.metadata.distribution("pypdfium2")
        if Path(dist.locate_file("")).resolve() not in {Path(root).resolve() for root in roots}:
            raise ValueError("the PDF renderer must be installed in this interpreter's package directory")
        version = dist.version
    except importlib.metadata.PackageNotFoundError:
        raise ValueError("page selection requires the pdf extra, install with uv sync --locked --extra pdf") from None
    return roots, version


def _exchange(process, data, deadline, check):
    written, output, ended = 0, bytearray(), set()
    while True:
        check()
        if time.monotonic() >= deadline:
            raise ValueError("PDF renderer reached its time limit")
        progress = False
        for channel in ("stdout", "stderr"):
            if channel in ended:
                continue
            block = process.read(channel)
            if block is None:
                continue
            if not block:
                ended.add(channel)
                continue
            # Never copy child diagnostics into the terminal or the request.
            if channel == "stderr":
                raise ValueError("local PDF renderer reported an error")
            if len(output) + len(block) > MAX_IMAGE_BATCH_BYTES + 16:
                raise ValueError("rendered PDF exceeds the 2 MiB output limit")
            output.extend(block)
            progress = True
        if written < len(data):
            count = process.write(data[written:written+4096])
            written += count
            if written == len(data):
                process.close_input()
            progress |= bool(count)
        if len(ended) == 2 and (status := process.poll()) is not None:
            if status == 3:
                raise ValueError("selected page range extends past the last PDF page")
            if status == 5:
                raise ValueError("rendered PDF exceeds the PNG limit, select fewer or smaller pages")
            if status == 8:
                raise ValueError("local PDF renderer could not enforce its process limits")
            if status != 0 or written != len(data):
                raise ValueError("local PDF rendering failed")
            return output
        if not progress:
            time.sleep(.002)


def _collect(raw, first, last, check):
    offset, frames = 0, []
    for number in range(first, last + 1):
        check()
        if len(raw) < offset + 4:
            raise ValueError("incomplete PDF page output")
        size, = struct.unpack_from(">I", raw, offset)
        offset += 4
        if not 0 < size <= MAX_IMAGE_BYTES or offset + size > len(raw):
            raise ValueError("invalid PDF page output")
        image = encode_image(bytes(raw[offset:offset+size]), check)
        frames.append({"path": f"PDF page {number}", **image})
        offset += size
    if offset != len(raw):
        raise ValueError("unexpected additional PDF page output")
    return tuple(frames)


def render(document, config, tools, check):
    if config.read_only or not config.tool_enabled("run") or config.command_sandbox != "off":
        raise ValueError("PDF page rendering needs approval to run an unsandboxed local process, disabled by current policy")
    roots, version = _libraries()
    first, last = document.selection.pages
    seconds = min(12.0, config.timeout)
    argv = [sys.executable, "-I", "-B", "-S", "-c", WORKER, str(first), str(last),
            str(len(document.data)), str(MEMORY_LIMIT), *roots]
    label = (f"RUN local PDF renderer for pages {first}-{last} of {json.dumps(document.selection.path)}\n"
             f"Original SHA-256 {document.digest}\n"
             f"Interpreter {json.dumps(sys.executable)} -I -B -S, pypdfium2 {version}\n"
             f"Built-in script SHA-256 {hashlib.sha256(WORKER.encode()).hexdigest()}\n"
             f"NOT SANDBOXED. Native parser can access files/network. Only approve trusted documents and packages.\n"
             f"Temporary directory, {seconds:g}s, up to 2 MiB PNG. Separate approval before sending pages.")
    check()
    if redact([label, *roots], config.secrets) != [label, *roots]:
        raise ValueError("cannot safely display PDF renderer approval details")
    if not tools.request_approval(label):
        raise ValueError("PDF rendering declined. No request sent.")
    document.verify(config, tools, check)
    if _libraries() != (roots, version):
        raise ValueError("local PDF renderer changed during approval")
    env = {k: v for k, v in command_environment(config, minimal=True).items()
           if k.upper() in {"SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "LC_CTYPE"}}
    try:
        with tempfile.TemporaryDirectory(prefix="sprig-pdf-") as directory:
            env.update(HOME=directory, TMPDIR=directory, TEMP=directory, TMP=directory)
            check()
            deadline = time.monotonic() + seconds
            with closing(Process(argv, directory, env, windows_job_memory=MEMORY_LIMIT)) as process:
                raw = _exchange(process, document.data, deadline, check)
    except OSError:
        raise ValueError("could not start or complete local PDF rendering") from None
    check()
    return _collect(raw, first, last, check)
