"""Asynchronous LaTeX compilation against copies of the working tree."""
from __future__ import annotations

import json
from contextlib import contextmanager
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import tempfile
import time
import uuid

from .core import ReviewError, ReviewStore, digest, timestamp, content_bytes
from .system import ENGINES, available_tools
from .annotations import review_annotations, sync_records


def complete_pdf(path: Path) -> bool:
    """Only expose a PDF from this build after the engine has finished writing it."""
    try:
        with path.open("rb") as stream:
            if not stream.read(8).startswith(b"%PDF-"):
                return False
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 1024))
            return b"%%EOF" in stream.read()
    except OSError:
        return False


def compile_diagnostics(log: str) -> dict:
    missing = list(dict.fromkeys(re.findall(r"(?:LaTeX Error: File|Missing input file:)\s*[`'\"]([^`'\"]+\.(?:sty|cls))[`'\"]", log)))
    if missing:
        error = "Required LaTeX package or class not found: " + ", ".join(missing) + ". Check your TeX installation and the manuscript's package requirements."
    else:
        error = next((line.strip() for line in log.splitlines() if "LaTeX Error:" in line or "Undefined control sequence" in line or
                      ("Package " in line and " Error:" in line)), "")
    return {"error": error, "missing_packages": missing}


def stop_process_tree(process):
    """Stop the timed-out compiler and its children on supported desktop systems."""
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


class PreviewManager:
    def __init__(self, store: ReviewStore, timeout: int = 120):
        self.store, self.timeout = store, timeout
        self.root = store.repo.root / "review_queue" / "build"
        for path in (self.root.parent, self.root):
            if path.is_symlink() or path.exists() and not path.is_dir():
                raise ReviewError("Preview build paths must be ordinary directories.")
            path.mkdir(exist_ok=True)
        ignore = self.root / ".gitignore"
        if ignore.is_symlink():
            raise ReviewError("Preview build ignore file cannot be a symlink.")
        try:
            with ignore.open("x") as stream:
                stream.write("*\n")
        except FileExistsError:
            pass
        self.lock = threading.RLock()
        self.jobs = {}
        self.running = False
        self.condition = threading.Condition(self.lock)
        self.pending = self.active = self.latest = None
        self.cancelled = {}
        self.pending_details = set()
        self.closed = False
        self.worker = threading.Thread(target=self._work, daemon=True)
        self.worker.start()

    @staticmethod
    def available() -> dict:
        return available_tools()

    def start(self, main: str, engine: str, selection: str, proposal_id: str | None, revision: int | None, strict: bool = False, pages: bool = False) -> dict:
        if not isinstance(pages, bool):
            raise ReviewError("Rendered pages must be true or false.")
        if not isinstance(strict, bool):
            raise ReviewError("Stop on first error must be true or false.")
        if engine not in ENGINES:
            raise ReviewError("Unsupported LaTeX engine.")
        if selection not in {"working", "proposed", "accepted"}:
            raise ReviewError("Invalid preview selection.")
        self.store.repo.path(main)
        if not main.endswith(".tex"):
            raise ReviewError("Choose a .tex main document from this repository.")
        tools = self.available()
        if not tools["latexmk"] or engine not in tools["engines"]:
            raise ReviewError(f"PDF preview needs latexmk and {engine} on PATH. "
                              + tools["installation"]["text"] + " " + tools["installation"]["url"], 503)
        with self.lock, self.store.lock:
            if self.closed:
                raise ReviewError("The preview compiler has stopped.", 503)
            if selection != "working":
                proposal = self.store.get(proposal_id or "")
                if proposal["status"] != "reviewing" or proposal["revision"] != revision:
                    raise ReviewError("Reload this proposal before compiling it.", 409)
                self.store.verify_base(proposal)
            else:
                proposal_id = revision = None
            selected = self.store.render(proposal, selection) if selection != "working" else {}
            if main in selected and selected[main] is None:
                raise ReviewError("The selected main document is absent from this preview. Choose another main document.")
            if main not in self.store.repo.files() and main not in selected:
                raise ReviewError("Choose a .tex main document from this repository or its review patch.")
            stamp = self._source_stamp()
            context = self._context(main, engine, strict, tools)
            identity = (main, engine, selection, proposal_id, revision, strict, stamp,
                        tools["engine_paths"][engine], tools["latexmk"], digest(json.dumps(context, sort_keys=True)))
            previous = self.jobs.get(self.latest)
            if previous and previous["identity"] == identity and previous["status"] in {"running", "succeeded"} and (previous["status"] == "running" or
                    all(self._file_stamp(path) == value for path, value in previous.get("dependencies", {}).items())):
                if pages:
                    previous["want_pages"] = True
                    if previous["status"] != "running":
                        return self.details(previous["id"], pages=True)
                return dict(previous)
            job_id = uuid.uuid4().hex
            folder = self._checked(self.root / job_id)
            snapshot = folder / "source"
            snapshot.mkdir(parents=True)
            warnings = []
            try:
                with self.store.lock:
                    outputs, changes, clean_outputs = {}, [], {}
                    if selection != "working":
                        proposal = self.store.get(proposal_id or "")
                        if proposal["status"] != "reviewing" or proposal["revision"] != revision:
                            raise ReviewError("Reload this proposal before compiling it.", 409)
                        self.store.verify_base(proposal)
                        clean_outputs = self.store.render(proposal, selection)
                        outputs, changes = review_annotations(proposal, selection)
                    binary_paths = {f["path"] for f in proposal["files"] if f.get("kind") == "binary"} if selection != "working" else set()
                    total = 0
                    for name in self.store.repo.files(source_only=False):
                        path = self.store.repo.path(name, source_only=False)
                        size = path.stat().st_size
                        total += size
                        if size > 64 * 1024 * 1024 or total > 256 * 1024 * 1024:
                            raise ReviewError("Preview snapshot exceeds the 64 MB file / 256 MB project limit.")
                        target = snapshot / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(path, target)
                    total += sum((len(content_bytes(name, text, name in binary_paths)) if text is not None else 0)
                                 - ((snapshot / name).stat().st_size if (snapshot / name).exists() else 0)
                                 for name, text in outputs.items())
                    if total > 256 * 1024 * 1024:
                        raise ReviewError("Preview snapshot exceeds the 256 MB project limit after file operations.")
                    for name, text in outputs.items():
                        target = snapshot / name
                        if text is None:
                            target.unlink(missing_ok=True)
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(content_bytes(name, text, name in binary_paths))
                    marked = any(change["highlighted"] for change in changes)
                    if marked:
                        clean_outputs.setdefault(main, (snapshot / main).read_text(encoding="utf-8"))
                        for name, text in clean_outputs.items():
                            if text is None:
                                continue
                            backup = folder / "unmarked" / name
                            backup.parent.mkdir(parents=True, exist_ok=True)
                            backup.write_bytes(content_bytes(name, text, name in binary_paths))
                        # A separate line keeps a first-line comment from hiding the loader.
                        source = snapshot / main
                        source.write_text("\\RequirePackage{color}\n" + source.read_text(encoding="utf-8"), encoding="utf-8")
                    warnings.append("Preview uses tracked and nonignored files; symlinks and hidden files are omitted.")
                    if (self.store.repo.root / ".latexmkrc").exists():
                        warnings.append("Project .latexmkrc is not executed. Use the selected engine and standard latexmk rules.")
                    if stamp != self._source_stamp():
                        raise ReviewError("Repository files changed while preparing the preview. Try again.", 409)
            except Exception:
                shutil.rmtree(folder)
                raise
            job = {"id": job_id, "status": "running", "main": main, "engine": engine,
                   "directory": Path(main).parent.as_posix(),
                   "selection": selection, "proposal": proposal_id, "revision": revision,
                   "strict": strict, "engine_path": tools["engine_paths"][engine], "latexmk_path": tools["latexmk"],
                   "created": timestamp(), "warnings": warnings, "log": "Preparing LaTeX preview…"}
            job.update(changes=changes, marked=marked, line_offsets={main: 1} if marked else {},
                       synctex_path=tools.get("synctex"))
            context = self._context(main, engine, strict, tools)
            inputs = self._input_hashes(snapshot)
            workspace_key = digest(json.dumps(context, sort_keys=True))
            content_key = digest(json.dumps([workspace_key, inputs], sort_keys=True))
            job.update(identity=identity, phase="queued", workspace_key=workspace_key, content_key=content_key,
                       input_hashes=inputs, want_pages=pages, details_status="pending", pages=[], cache_hit=False,
                       renderer=tools.get("renderer"), render_attempted=False)
            self._cancel_locked("Superseded by a newer preview.")
            self.jobs[job_id] = job
            self.cancelled[job_id] = threading.Event()
            self.pending = self.latest = job_id
            self.running = True
            self._persist(job)
            self.condition.notify()
            return dict(job)

    def _source_stamp(self):
        """Invalidate warm builds when any snapshot input is changed or replaced."""
        entries = []
        for name in self.store.repo.files(source_only=False):
            stat = self.store.repo.path(name, source_only=False).stat()
            entries.append((name, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino))
        return hashlib.sha256(json.dumps(entries).encode()).hexdigest()

    def _cancel_locked(self, reason):
        for job_id in ({self.pending, self.active} | self.pending_details) - {None}:
            job = self.jobs[job_id]
            self.cancelled[job_id].set()
            if job["status"] == "running":
                job.update(status="cancelled", phase="cancelled", error=reason, pdf=None, pages=[])
            else:
                job.update(details_status="cancelled", phase="ready")
            self._persist(job)
        self.pending = None
        self.pending_details.clear()

    def cancel(self):
        with self.condition:
            self._cancel_locked("Preview cancelled.")
            self.running = self.active is not None
            self.condition.notify_all()

    def close(self):
        with self.condition:
            self.closed = True
            self._cancel_locked("Preview compiler stopped.")
            self.condition.notify_all()
        self.worker.join(timeout=15)

    def _work(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending is not None or self.pending_details or self.closed)
                if self.closed:
                    return
                compile_job = self.pending is not None
                job_id = self.pending if compile_job else self.pending_details.pop()
                if compile_job:
                    self.pending = None
                self.active = job_id
            if compile_job:
                self._compile(job_id)
            else:
                self._enrich(job_id)
            with self.condition:
                self.active = None
                self.running = self.pending is not None or bool(self.pending_details)
                self.condition.notify_all()

    def _check_cancelled(self, job):
        if (event := self.cancelled.get(job["id"])) and event.is_set():
            raise ReviewError("Preview cancelled.")

    def _run_process(self, job, command, *, timeout, **kwargs):
        self._check_cancelled(job)
        process = subprocess.Popen(command, start_new_session=True, **kwargs)
        deadline = time.monotonic() + timeout
        try:
            while True:
                self._check_cancelled(job)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ReviewError(f"Preview process exceeded {timeout} seconds.")
                try:
                    _, errors = process.communicate(timeout=min(.1, remaining))
                    self._check_cancelled(job)
                    return process.returncode, errors
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            stop_process_tree(process)
            process.communicate()
            raise

    def _persist(self, job):
        self._write_json(self.root / job["id"] / "job.json", job)

    def _checked(self, path):
        """Every cache artifact stays under the ordinary, nonsymlink build directory."""
        if self.root.parent.is_symlink() or self.root.is_symlink():
            raise ReviewError("Preview build directory was replaced by a symlink.")
        path = Path(path)
        try:
            relative = path.relative_to(self.root)
        except ValueError as exc:
            raise ReviewError("Preview artifact escapes the build directory.") from exc
        current = self.root
        for part in relative.parts:
            if part in {".", ".."}:
                raise ReviewError("Invalid preview artifact path.")
            current = current / part
            if current.is_symlink():
                raise ReviewError("Preview artifacts cannot be symlinks.")
        return path

    def _write_json(self, path, data):
        path = self._checked(path)
        temporary = self._checked(path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp"))
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
            self._checked(path)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def _read_json(self, path):
        path = self._checked(path)
        try:
            result = json.loads(path.read_text(encoding="utf-8"))
            return result if isinstance(result, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _file_stamp(path):
        try:
            stat = Path(path).stat()
            return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino]
        except OSError:
            return None

    def _context(self, main, engine, strict, tools):
        executables = {"engine": tools["engine_paths"][engine], "latexmk": tools["latexmk"]}
        executables.update({name: shutil.which(name) for name in ("bibtex", "biber", "makeindex")})
        environment = {key: value for key, value in os.environ.items() if key.startswith(("TEX", "BIB", "BST")) or
                       key in {"PATH", "LANG", "LC_ALL", "TZ", "SOURCE_DATE_EPOCH", "FORCE_SOURCE_DATE"}}
        return {"schema": 1, "main": main, "engine": engine, "strict": strict,
                "day": time.strftime("%Y-%m-%d"), "environment": environment,
                "tools": {key: [value, self._file_stamp(value) if value else None] for key, value in executables.items()}}

    def _input_hashes(self, folder):
        result = {}
        for path in sorted(folder.rglob("*")):
            self._checked(path)
            if path.is_file():
                result[path.relative_to(folder).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        return result

    def _copy_tree(self, source, target):
        self._checked(source)
        self._checked(target).mkdir(parents=True, exist_ok=True)
        for path in source.rglob("*"):
            self._checked(path)
            destination = self._checked(target / path.relative_to(source))
            if path.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            elif path.is_file():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)

    @contextmanager
    def _build_lock(self, job):
        path = self._checked(self.root / ".compile.lock")
        with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600), "r+b") as stream:
            if sys.platform == "win32":
                import msvcrt
                if path.stat().st_size == 0:
                    stream.write(b"0"); stream.flush()
            else:
                import fcntl
            deadline = time.monotonic() + self.timeout
            while True:
                self._check_cancelled(job)
                try:
                    if sys.platform == "win32":
                        stream.seek(0); msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, OSError):
                    if time.monotonic() >= deadline:
                        raise ReviewError("Another papre process is using this repository's build cache.")
                    time.sleep(.05)
            try:
                yield
            finally:
                if sys.platform == "win32":
                    stream.seek(0); msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_UN)

    @staticmethod
    def _valid_id(value):
        return isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)

    def _workspace(self, job):
        root = self._checked(self.root / "workspaces" / job["workspace_key"])
        root.mkdir(parents=True, exist_ok=True)
        state = self._read_json(root / "state.json")
        if state.get("dirty"):
            for name in ("source", "output"):
                target = self._checked(root / name)
                if target.exists():
                    shutil.rmtree(target)
            last = state.get("last_success")
            if self._valid_id(last):
                old = self._read_json(self.root / last / "job.json")
                if old.get("status") == "succeeded" and old.get("workspace_key") == job["workspace_key"]:
                    for name in ("source", "output"):
                        self._copy_tree(self.root / last / name, root / name)
                    state["inputs"] = old.get("effective_inputs", {})
                else:
                    state = {}
            else:
                state = {}
        for name in ("source", "output"):
            self._checked(root / name).mkdir(exist_ok=True)
        state["dirty"] = True
        self._write_json(root / "state.json", state)
        job["incremental"] = bool(state.get("last_success"))
        return root, state

    def _sync_inputs(self, job, root, previous):
        source = self.root / job["id"] / "source"
        inputs = self._input_hashes(source)
        target = root / "source"
        for name in set(previous) - set(inputs):
            self._checked(target / name).unlink(missing_ok=True)
        for name, checksum in inputs.items():
            destination = self._checked(target / name)
            if previous.get(name) != checksum or not destination.is_file() or hashlib.sha256(destination.read_bytes()).hexdigest() != checksum:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source / name, destination)
                # Changed bytes must look changed to timestamp-based build rules,
                # even when the manuscript was restored with preserved mtimes.
                os.utime(destination, None)
        job["effective_inputs"] = inputs
        return inputs

    def _dependencies(self, output, directory):
        paths = set()
        for path in output.rglob("*.fls"):
            self._checked(path)
            for line in path.read_text(errors="replace").splitlines():
                if line.startswith("INPUT "):
                    paths.add(line[6:])
        for path in output.rglob("*.fdb_latexmk"):
            self._checked(path)
            for line in path.read_text(errors="replace").splitlines():
                match = re.match(r'^  "([^"]+)" ', line)
                if match:
                    paths.add(match[1])
        dependencies = {}
        for name in paths:
            path = Path(name)
            path = path if path.is_absolute() else directory / path
            path = Path(os.path.abspath(path))
            if path.is_relative_to(self.root):
                continue
            stamp = self._file_stamp(path)
            if stamp is not None:
                dependencies[str(path)] = stamp
        return dependencies

    def _cached(self, job, index):
        identifier = index.get(job["content_key"])
        if not self._valid_id(identifier):
            return None
        cached = self._read_json(self.root / identifier / "job.json")
        if cached.get("status") != "succeeded" or cached.get("content_key") != job["content_key"] or not cached.get("dependencies"):
            return None
        if any(self._file_stamp(path) != stamp for path, stamp in cached["dependencies"].items()):
            return None
        pdf = self._checked(self.root / identifier / "output" / (Path(job["main"]).stem + ".pdf"))
        return cached if complete_pdf(pdf) else None

    def _compile(self, job_id: str):
        job = self.jobs[job_id]
        folder = self._checked(self.root / job_id)
        started = time.monotonic()
        try:
            with self._build_lock(job):
                self._check_cancelled(job)
                index = self._read_json(self.root / "cache.json")
                cached = self._cached(job, index)
                if cached:
                    self._copy_tree(self.root / cached["id"] / "output", folder / "output")
                    # A coloring fallback may have compiled different, unmarked inputs.
                    self._copy_tree(self.root / cached["id"] / "source", folder / "source")
                    for key in ("marked", "line_offsets", "synctex_source", "effective_inputs", "dependencies"):
                        job[key] = cached[key]
                    locations = {(c["path"], c["line"], c.get("deleted")): c for c in cached.get("changes", [])}
                    for change in job["changes"]:
                        old = locations.get((change["path"], change["line"], change.get("deleted")), {})
                        for key in ("page", "x", "y"):
                            if key in old:
                                change[key] = old[key]
                        if not job["marked"] and change["highlighted"]:
                            change.update(highlighted=False, note="Cached unmarked preview; coloring was disabled after a LaTeX error.")
                    job.update(cache_hit=True, incremental=False, pages_source=cached.get("pages_source", cached["id"]))
                    content = "Reused a successful preview with identical inputs and settings.\n" + cached.get("log", "")
                    (folder / "compile.log").write_text(content, encoding="utf-8")
                    code, diagnostics, has_pdf = 0, compile_diagnostics(""), True
                else:
                    workspace, state = self._workspace(job)
                    inputs = self._sync_inputs(job, workspace, state.get("inputs", {}))
                    directory = self._checked(workspace / "source" / job["directory"])
                    output = self._checked(workspace / "output")
                    job["synctex_source"] = str(workspace / "source")
                    env = dict(os.environ)
                    env.update(openin_any="p", openout_any="p", TEXMFOUTPUT=str(output))
                    command = [job["latexmk_path"], "-norc", ENGINES[job["engine"]], "-no-shell-escape",
                               "-interaction=nonstopmode", "-halt-on-error" if job["strict"] else "-f", "-file-line-error",
                               "-synctex=1", "-outdir=" + str(output), "./" + Path(job["main"]).name]
                    # latexmk checks timestamps; force a pass if a recorded external
                    # dependency was replaced while retaining its modification time.
                    if state.get("last_success"):
                        old = self._read_json(self.root / state["last_success"] / "job.json")
                        if any(self._file_stamp(path) != stamp for path, stamp in old.get("dependencies", {}).items()):
                            command.insert(1, "-g")
                    pdf = output / (Path(job["main"]).stem + ".pdf")
                    before_pdf = self._file_stamp(pdf)
                    job["phase"] = "compiling"
                    with (folder / "compile.log").open("wb") as log:
                        code, _ = self._run_process(job, command, timeout=self.timeout, cwd=directory, env=env,
                                                   stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
                    content = (folder / "compile.log").read_text(encoding="utf-8", errors="replace")
                    diagnostics = compile_diagnostics(content)
                    # A failed incremental build must not expose the previous PDF.
                    has_pdf = complete_pdf(pdf) and (not code and not diagnostics["error"] or self._file_stamp(pdf) != before_pdf)
                    if job["marked"] and (code or diagnostics["error"] or not has_pdf):
                        self._check_cancelled(job)
                        self._copy_tree(folder / "unmarked", folder / "source")
                        inputs = self._sync_inputs(job, workspace, inputs)
                        shutil.rmtree(output)
                        output.mkdir()
                        with (folder / "compile.log").open("wb") as log:
                            remaining = self.timeout - (time.monotonic() - started)
                            if remaining <= 0:
                                raise ReviewError(f"Preview process exceeded {self.timeout} seconds.")
                            code, _ = self._run_process(job, command, timeout=remaining, cwd=directory, env=env,
                                                       stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
                        content = (folder / "compile.log").read_text(encoding="utf-8", errors="replace")
                        diagnostics, has_pdf = compile_diagnostics(content), complete_pdf(pdf)
                        job.update(marked=False, line_offsets={})
                        for change in job["changes"]:
                            if change["highlighted"]:
                                change.update(highlighted=False, note="Coloring disabled after a LaTeX error; displaying the unmarked preview.")
                        job["warnings"].append("Pending edit coloring was disabled after a LaTeX error. The unmarked source was compiled instead.")
                    self._check_cancelled(job)
                    self._copy_tree(output, folder / "output")
                    job["dependencies"] = self._dependencies(output, directory)
                status = ("succeeded" if code == 0 and not diagnostics["error"] else "with_errors") if has_pdf else "failed"
                if status == "with_errors":
                    job["warnings"].append("LaTeX reported errors. This PDF may contain incomplete content or incorrect formatting. Read the compilation log.")
                with self.lock:
                    self._check_cancelled(job)
                    job.update(status=status, phase="ready" if has_pdf else "finished", log=content[-100000:],
                               seconds=round(time.monotonic() - started, 2), exit_code=code, **diagnostics,
                               details_status="pending" if has_pdf else "unavailable",
                               pdf="/api/previews/" + job_id + "/pdf" if has_pdf else None)
                    self._persist(job)
                    if status == "succeeded":
                        if not cached:
                            state.update(inputs=inputs, dirty=False, last_success=job_id)
                            self._write_json(workspace / "state.json", state)
                        index[job["content_key"]] = job_id
                        self._write_json(self.root / "cache.json", index)
            if has_pdf:
                self._enrich(job_id)
        except Exception as exc:
            with self.lock:
                if not self.cancelled[job_id].is_set():
                    if job.get("pdf"):
                        job.update(details_status="unavailable", phase="ready")
                        job["warnings"].append("Optional preview details failed: " + str(exc))
                    else:
                        log = self._checked(folder / "compile.log")
                        partial = log.read_text(errors="replace") if log.exists() else ""
                        job.update(status="failed", phase="finished", log=partial[-90000:] + "\n" + str(exc), pdf=None,
                                   **(compile_diagnostics(partial) | {"error": str(exc)}))
        finally:
            with self.lock:
                self._persist(job)

    def details(self, job_id: str, pages: bool = False) -> dict:
        """Request optional raster pages without recompiling or replacing the PDF."""
        if not isinstance(pages, bool):
            raise ReviewError("Rendered pages must be true or false.")
        with self.condition:
            job = self.get(job_id)
            if self.closed:
                raise ReviewError("The preview compiler has stopped.", 503)
            if not job.get("pdf"):
                raise ReviewError("Wait for a completed PDF before requesting rendered pages.", 409)
            if job_id != self.latest and (self.pending or self.active and self.active != job_id):
                raise ReviewError("A newer preview is being prepared.", 409)
            if job_id not in self.jobs:
                self.jobs[job_id] = job
                self.cancelled[job_id] = threading.Event()
            job = self.jobs[job_id]
            job["want_pages"] = job.get("want_pages", False) or pages
            if pages and not job.get("render_attempted"):
                if self.active != job_id:
                    self.cancelled[job_id].clear()
                    self.pending_details.add(job_id)
                job["details_status"] = "pending"
                self.running = True
                self._persist(job)
                self.condition.notify()
            return dict(job)

    def _enrich(self, job_id):
        job = self.jobs[job_id]
        try:
            self._check_cancelled(job)
            job["details_status"] = "running"
            pdf = self.pdf(job_id)
            started = time.monotonic()
            self._locate_changes(job, pdf)
            job["mapping_seconds"] = round(time.monotonic() - started, 2)
            with self.lock:
                self._check_cancelled(job)
                render = job.get("want_pages") and not job.get("render_attempted")
            if render:
                started = time.monotonic()
                source = job.get("pages_source")
                old = self._read_json(self.root / source / "job.json") if self._valid_id(source) else {}
                if old.get("pages") and old.get("render_attempted"):
                    self._copy_tree(self.root / source / "pages", self.root / job_id / "pages")
                    job["pages"] = [f"/api/previews/{job_id}/pages/{i}" for i in range(1, len(old["pages"]) + 1)]
                else:
                    job["pages"] = self._render_pages(job, pdf)
                job.update(render_attempted=True, render_seconds=round(time.monotonic() - started, 2))
            with self.condition:
                self._check_cancelled(job)
                job.update(details_status="ready", phase="ready")
                # A viewer switch may arrive just after the render decision above.
                if job.get("want_pages") and not job.get("render_attempted"):
                    job["details_status"] = "pending"
                    self.pending_details.add(job_id)
        except Exception as exc:
            with self.lock:
                if not self.cancelled[job_id].is_set():
                    job.update(details_status="unavailable", phase="ready")
                    job["warnings"].append("Optional preview details failed: " + str(exc))
        finally:
            with self.lock:
                self._persist(job)

    def _sync(self, job: dict, arguments: list[str]) -> list[dict]:
        env = {key: value for key, value in os.environ.items() if key not in {"SYNCTEX_EDITOR", "SYNCTEX_VIEWER"}}
        with tempfile.TemporaryFile(dir=self.root / job["id"]) as stream:
            code, _ = self._run_process(job, [job["synctex_path"], *arguments], timeout=2,
                                        cwd=self.root / job["id"] / "source" / job.get("directory", "."), env=env,
                                        stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.PIPE)
            stream.seek(0)
            return sync_records(stream.read(65536).decode(errors="replace")) if code == 0 else []

    def _locate_changes(self, job: dict, pdf: Path):
        if not job["changes"]:
            return
        if not job["synctex_path"]:
            job["warnings"].append("Install SyncTeX from your TeX distribution for PDF page locations and source navigation.")
            return
        deadline = time.monotonic() + 12
        with self.lock:
            job["phase"] = "locating changes"
        for change in job["changes"]:
            self._check_cancelled(job)
            if time.monotonic() >= deadline:
                job["warnings"].append("Some PDF locations are unavailable because source mapping reached its time limit.")
                break
            if change.get("page") or not change["path"].endswith(".tex"):
                continue
            line = change["line"] + job["line_offsets"].get(change["path"], 0)
            source = self._checked(Path(job.get("synctex_source", self.root / job["id"] / "source")) / change["path"])
            try:
                records = self._sync(job, ["view", "-i", f"{line}:0:{source}", "-o", str(pdf)])
                # Shipout can assign a new paragraph's line number to headers/footers
                # on the preceding page. A second source line disambiguates that noise.
                noisy = len(records) > 4 or any(float(r.get("H", "1")) == 0 for r in records)
                if noisy:
                    probe = max(change["end_line"], change["line"] + 1) + job["line_offsets"].get(change["path"], 0)
                    following = self._sync(job, ["view", "-i", f"{probe}:0:{source}", "-o", str(pdf)])
                    reference = next((r for r in following if "Page" in r and float(r.get("H", "0")) > 0), None)
                    if reference:
                        records.sort(key=lambda r: abs(int(r.get("Page", "0")) - int(reference["Page"])) * 100000 +
                                     abs(float(r.get("y", "0")) - float(reference.get("y", "0"))))
                for record in records:
                    if "Page" not in record or float(record.get("H", "0")) <= 0 or float(record.get("W", "0")) <= 0:
                        continue
                    page = int(record["Page"])
                    x, y = float(record.get("x", record.get("h", "nan"))), float(record.get("y", record.get("v", "nan")))
                    if page > 0 and math.isfinite(x) and math.isfinite(y):
                        change.update(page=page, x=x, y=y)
                        break
            except (OSError, ValueError, ReviewError):
                self._check_cancelled(job)
                # Missing SyncTeX data never prevents a PDF from being displayed.
                continue

    def source_at(self, job_id: str, page: int, x: float, y: float) -> dict:
        job = self.get(job_id)
        proposal = None
        if job.get("proposal"):
            proposal = self.store.get(job["proposal"])
            if proposal["revision"] != job["revision"]:
                raise ReviewError("This preview refers to an older review revision. Wait for the current preview.", 409)
            self.store.verify_base(proposal)
        if job.get("identity") and job["identity"][6] != self._source_stamp():
            raise ReviewError("Source changed since this preview was compiled. Compile again before editing.", 409)
        if not job.get("synctex_path"):
            raise ReviewError("SyncTeX source navigation is unavailable for this preview.", 409)
        if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= len(job.get("pages", [])):
            raise ReviewError("Choose a rendered PDF page.")
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or
               not 0 <= value <= 1 for value in (x, y)):
            raise ReviewError("Invalid PDF coordinates.")
        with self.page(job_id, str(page)).open("rb") as image:
            header = image.read(24)
        if header[:8] != b"\x89PNG\r\n\x1a\n":
            raise ReviewError("PDF page coordinates are unavailable.", 409)
        width, height = struct.unpack(">II", header[16:24])
        # Both renderer adapters use 120 dpi; SyncTeX coordinates use 72 dpi.
        point = f"{page}:{x * width * 72 / 120:.3f}:{y * height * 72 / 120:.3f}:{self.pdf(job_id)}"
        records = self._sync(job, ["edit", "-o", point])
        snapshot = self._checked(Path(job.get("synctex_source", self.root / job_id / "source")))
        for record in records:
            if "Input" not in record or "Line" not in record:
                continue
            source = Path(record["Input"])
            source = (source if source.is_absolute() else snapshot / job.get("directory", ".") / source).resolve()
            if not source.is_relative_to(snapshot.resolve()):
                continue
            path = str(source.relative_to(snapshot.resolve())).replace(os.sep, "/")
            try:
                line = int(record["Line"]) - job.get("line_offsets", {}).get(path, 0)
                before = self.store.repo.read_optional(path)
            except (ValueError, ReviewError):
                continue
            if line < 1:
                continue
            hunk_id, baseline_line = self._baseline_line(proposal, path, line, job["selection"])
            # SyncTeX sometimes attributes the first line of green text to the
            # preceding source line. Retain that link only at its PDF baseline,
            # rather than treating the entire surrounding paragraph as a hunk.
            nearby = [change for change in job.get("changes", []) if change["path"] == path and
                      change.get("page") == page and change.get("y") is not None and
                      abs(change["y"] - y * height * 72 / 120) < 6]
            if hunk_id is None and nearby:
                hunk_id = min(nearby, key=lambda c: abs(c["y"] - y * height * 72 / 120))["id"]
            if baseline_line > max(1, len((before or "").splitlines())) and hunk_id is None:
                continue
            if before is None and hunk_id is None:
                continue
            return {"proposal": job["proposal"], "revision": job["revision"], "hunk": hunk_id,
                    "path": path, "line": baseline_line, "base_digest": digest(before) if before is not None else None}
        raise ReviewError("There is no editable source at this PDF location.", 404)

    @staticmethod
    def _baseline_line(proposal: dict | None, path: str, line: int, selection: str) -> tuple[str | None, int]:
        """Undo selected hunk line offsets when mapping unchanged PDF text to source."""
        file = next((file for file in proposal["files"] if file["path"] == path), None) if proposal else None
        offset = 0
        for hunk in file["hunks"] if file else []:
            included = hunk["decision"] == "accepted" or selection == "proposed" and hunk["decision"] == "pending"
            length = len((hunk["new"] if included else hunk["old"]).splitlines(keepends=True))
            first = hunk["start"] + offset + 1
            if line < first:
                break
            if line < first + length:
                return hunk["id"], hunk["start"] + 1
            offset += length - (hunk["end"] - hunk["start"])
        return None, line - offset

    def _render_pages(self, job: dict, pdf: Path) -> list[str]:
        """Use installed CLI tools; the original PDF stays available even if rendering fails."""
        pages = self._checked(self.root / job["id"] / "pages")
        if pages.exists():
            shutil.rmtree(pages)
        pages.mkdir()
        tools = self.available()
        if tools["renderer"] == "pdftoppm":
            command = [tools["renderer_path"], "-f", "1", "-l", "50", "-r", "120", "-png", str(pdf), str(pages / "render")]
        elif tools["renderer"] == "gs":
            command = [tools["renderer_path"], "-dSAFER", "-dBATCH", "-dNOPAUSE", "-dFirstPage=1", "-dLastPage=50",
                       "-sDEVICE=png16m", "-r120", "-sOutputFile=" + str(pages / "render-%d.png"), str(pdf)]
        else:
            job["warnings"].append("Install Poppler (pdftoppm) or Ghostscript for rendered pages. Using your browser's PDF viewer.")
            return []
        try:
            with self.lock:
                self._check_cancelled(job)
                job["phase"] = "rendering"
            code, errors = self._run_process(job, command, timeout=45, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            if code:
                raise ReviewError("PDF page rendering failed: " + errors.decode(errors="replace")[-1000:])
            images = sorted(pages.glob("render-*.png"), key=lambda p: int(p.stem.rsplit("-", 1)[-1]))
            urls = []
            for index, image in enumerate(images, 1):
                image.replace(pages / f"page-{index}.png")
                urls.append(f"/api/previews/{job['id']}/pages/{index}")
            if len(urls) == 50:
                job["warnings"].append("The in-app preview displays the first 50 pages. Open the PDF for all pages.")
            return urls
        except (OSError, ReviewError) as exc:
            self._check_cancelled(job)
            job["warnings"].append(str(exc))
            return []

    def get(self, job_id: str) -> dict:
        if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
            raise ReviewError("Preview not found.", 404)
        with self.lock:
            if job_id in self.jobs:
                job = dict(self.jobs[job_id])
            else:
                path = self._checked(self.root / job_id / "job.json")
                if not path.is_file():
                    raise ReviewError("Preview not found.", 404)
                job = json.loads(path.read_text())
                if job["status"] == "running":
                    job.update(status="failed", log="Server restarted during compilation.", pdf=None)
                elif job.get("details_status") in {"pending", "running"}:
                    job.update(details_status="cancelled", phase="ready")
            if job["status"] == "running":
                log = self._checked(self.root / job_id / "compile.log")
                if log.exists():
                    job["log"] = log.read_text(errors="replace")[-100000:]
            return job

    def pdf(self, job_id: str) -> Path:
        job = self.get(job_id)
        if job["status"] not in {"succeeded", "with_errors"}:
            raise ReviewError("This build produced no preview PDF.", 404)
        return self._checked(self.root / job_id / "output" / (Path(job["main"]).stem + ".pdf"))

    def page(self, job_id: str, number: str) -> Path:
        job = self.get(job_id)
        if job["status"] not in {"succeeded", "with_errors"} or not number.isdigit() or not 1 <= int(number) <= len(job.get("pages", [])):
            raise ReviewError("Preview page not found.", 404)
        return self._checked(self.root / job_id / "pages" / f"page-{int(number)}.png")
