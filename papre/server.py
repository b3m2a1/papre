"""Paper Patch Review Editor's loopback HTTP API. Run with `papre --demo`."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import shutil
import threading
from urllib.parse import parse_qs, urlsplit, urlencode, quote

from .core import Repository, ReviewError, ReviewStore, digest, run_git, media_type, content_bytes
from .preview import PreviewManager
from .queue import PatchQueue
from .picker import pick_directory
from .system import default_state_dir, print_tool_status

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).resolve().parent / "static"
ASSETS = Path(__file__).resolve().parent / "assets"
ASSET_TYPES = {
    "papre-logo.svg": "image/svg+xml",
    "favicon.svg": "image/svg+xml",
    "favicon.ico": "image/vnd.microsoft.icon",
    "favicon-16.png": "image/png",
    "favicon-32.png": "image/png",
    "favicon-48.png": "image/png",
    "favicon-64.png": "image/png",
}
DEMO = Path(__file__).resolve().parent / "demo"


def detect_mode(root: Path) -> str:
    """Use LaTeX only for ordinary .tex files directly in the repository root."""
    try:
        has_tex = any(path.suffix == ".tex" and not path.name.startswith(".")
                      and not path.is_symlink() and path.is_file() for path in root.iterdir())
    except OSError as exc:
        raise ReviewError("Cannot read this directory.") from exc
    return "latex" if has_tex else "code"


PROMPT = """Review this scientific LaTeX manuscript for the requested changes.
Preserve all numerical values, scientific meaning, equations, citations, labels, and LaTeX commands
unless I explicitly ask to change them. Do not invent evidence or references. Explain uncertainty.
Return a standard unified diff against the supplied CURRENT working-tree text, using
--- a/path and +++ b/path headers and @@ hunks. For text file creation/deletion use
/dev/null on the absent side and standard Git new/deleted file mode headers.
Related UTF-8/LF data and code files can be included in the same review.
For binary file changes include a complete git diff --binary payload, not a difference notice.
Alternatively return valid JSON: {\"title\":\"…\",\"rationale\":\"…\",\"edits\":[
{\"path\":\"main.tex\",\"search\":\"exact unique source text\",\"replace\":\"replacement text\"}]}.
Escape LaTeX backslashes correctly in JSON. Keep the patch separate from your explanation.
Requested changes: [describe the edit here]
"""

CODE_PROMPT = """Review this code repository for the requested changes.
Preserve existing behavior unless I explicitly request a change. Explain tradeoffs and
uncertainty separately. Do not run, build, or deploy code as part of patch review.
Return a standard unified diff against the supplied CURRENT working-tree text, using
--- a/path and +++ b/path headers and @@ hunks. For UTF-8/LF text file creation/deletion,
use /dev/null on the absent side and regular Git new/deleted file mode headers.
Do not rename files, change existing modes, or modify hidden paths or review_queue.
Alternatively return valid JSON: {"title":"…","rationale":"…","edits":[
{"path":"src/main.py","search":"exact unique source text","replace":"replacement text"}]}.
Keep the patch separate from your explanation.
Requested changes: [describe the edit here]
"""


@dataclass
class RepositoryResources:
    store: ReviewStore
    queue: PatchQueue
    previews: PreviewManager | None


@dataclass
class BrowserSession:
    resources: RepositoryResources | None = None
    main: str = "main.tex"
    demo: bool = False
    mode: str = "latex"
    mode_preference: str = "auto"
    allow_write: bool = True
    id: str | None = None
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    lock: object = field(default_factory=threading.RLock)

    @property
    def store(self):
        return self.resources.store if self.resources else None

    @property
    def queue(self):
        return self.resources.queue if self.resources else None

    @property
    def previews(self):
        return self.resources.previews if self.resources else None

    @property
    def repo_key(self):
        if not self.store:
            return None
        suffix = ":code" if self.mode == "code" else ""
        return hashlib.sha256((str(self.store.repo.root) + suffix).encode()).hexdigest()


class ReviewHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, store=None, main="main.tex", demo=False, browse_root=None, state_base=None, browse_start=None, mode="auto"):
        if not isinstance(mode, str) or mode not in {"auto", "latex", "code"}:
            raise ReviewError("Choose automatic, LaTeX, or code review mode.")
        mode_preference = mode
        self.stores = []
        self.preview_managers = []
        super().__init__(address, Handler)
        self.lock = threading.RLock()
        self.browse_root = Path(browse_root).expanduser().resolve() if browse_root else None
        self.browse_start = Path(browse_start or self.browse_root or (store.repo.root if store else Path.cwd())).expanduser().resolve()
        self.picker_lock = threading.Lock()
        self.state_base = Path(state_base or default_state_dir()).resolve()
        self.resources = {}
        self.repository_locks = {}
        self.sessions = {}
        if store:
            mode = store.repo.mode
        elif mode == "auto":
            # Defer TeX discovery until a LaTeX repository is attached.
            mode = "code"
        allow_write = store.allow_write if store else True
        resources = self._resources(store.repo.root, mode, store) if store else None
        self.default = BrowserSession(resources=resources, main=main, demo=demo, mode=mode,
                                      mode_preference=mode_preference, allow_write=allow_write)

    # The default context keeps command-line and direct API usage compatible.
    @property
    def store(self):
        return self.default.store

    @property
    def queue(self):
        return self.default.queue

    @property
    def previews(self):
        return self.default.previews

    def _resources(self, root, mode, store=None):
        key = (root, mode)
        if key in self.resources:
            return self.resources[key]
        state_key = hashlib.sha256(str(root).encode()).hexdigest()[:16]
        state = next((resources.store.state for (path, _), resources in self.resources.items() if path == root),
                     self.state_base / "repositories" / state_key)
        store = store or ReviewStore(Repository(root, mode), state, True)
        store.lock = self.repository_locks.setdefault(root, store.lock)
        # HTTP Apply/Undo permission belongs to each browser, not the shared store.
        store.allow_write = True
        self.stores.append(store)
        with store.lock:
            store.recover()
            queue = PatchQueue(store)
        previews = PreviewManager(store) if mode == "latex" else None
        resources = RepositoryResources(store, queue, previews)
        self.resources[key] = resources
        if previews:
            self.preview_managers.append(previews)
        return resources

    def context(self, request_path):
        values = parse_qs(urlsplit(request_path).query).get("session", [])
        if not values:
            return self.default
        with self.lock:
            if len(values) != 1 or values[0] not in self.sessions:
                raise ReviewError("Browser session expired. Reload this window.", 404)
            return self.sessions[values[0]]

    def new_session(self, resume=None):
        if resume is not None and not isinstance(resume, str):
            raise ReviewError("Invalid browser session.")
        with self.lock:
            original = self.sessions.get(resume, self.default)
        with original.lock:
            # Fork even on reload: duplicated tabs must never share repository selection.
            context = BrowserSession(resources=original.resources, main=original.main, demo=original.demo,
                                     mode=original.mode, mode_preference=original.mode_preference,
                                     allow_write=original.allow_write, id=secrets.token_urlsafe(24))
        with self.lock:
            self.sessions[context.id] = context
        return self.session(context)

    def browse(self, value=None):
        path = Path(value or self.browse_start).expanduser().resolve()
        if self.browse_root and not path.is_relative_to(self.browse_root):
            raise ReviewError("Choose a directory inside the configured browser root.")
        if not path.is_dir():
            raise ReviewError("This directory does not exist or is not accessible.")
        try:
            children = sorted((p for p in path.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")),
                              key=lambda p: p.name.casefold())
        except OSError as exc:
            raise ReviewError("Cannot read this directory.") from exc
        return {"path": str(path), "parent": str(path.parent) if path not in (self.browse_root, path.parent) else None,
                "is_repo": (path / ".git").exists(), "detected_mode": detect_mode(path),
                "root": str(self.browse_root) if self.browse_root else None,
                "directories": [{"name": p.name, "path": str(p), "is_repo": (p / ".git").exists()} for p in children[:500]]}

    def choose_directory(self, value=None):
        if value is not None and not isinstance(value, str):
            raise ReviewError("Invalid directory path.")
        start = Path(self.browse(value)["path"])
        if not self.picker_lock.acquire(blocking=False):
            raise ReviewError("A folder picker is already open. Finish that selection first.", 409)
        try:
            selected = pick_directory(start)
            return {"cancelled": selected is None, "directory": self.browse(str(selected)) if selected else None}
        finally:
            self.picker_lock.release()

    def attach(self, path, allow_write=True, main="main.tex", mode=None, context=None):
        context = context or self.default
        mode = "auto" if mode is None else mode
        if not isinstance(path, str) or not isinstance(allow_write, bool) or not isinstance(main, str) or not isinstance(mode, str) or mode not in {"auto", "latex", "code"}:
            raise ReviewError("Invalid repository selection.")
        chosen = Path(path).expanduser().resolve()
        self.browse(str(chosen))
        mode_preference = mode
        mode = detect_mode(chosen) if mode == "auto" else mode
        repo = Repository(chosen, mode)
        with context.lock, self.lock:
            context.resources = self._resources(repo.root, mode)
            context.main, context.demo, context.mode = main, False, mode
            context.mode_preference = mode_preference
            context.allow_write = allow_write
            context.token = secrets.token_urlsafe(32)
        return self.session(context)

    def session(self, context=None):
        context = context or self.default
        with context.lock:
            store = context.store
            files, context_files = [], []
            for name in store.repo.files(source_only=False) if store else []:
                try:
                    info = store.repo.inspect(name)
                except ReviewError:
                    continue
                files.append(name)
                if info['kind'] == 'text':
                    context_files.append(name)
            main = (context.main if context.main in files else next((f for f in files if f.endswith(".tex")), "")) if context.mode == "latex" else ""
            return {"id": context.id, "mode": context.mode, "mode_preference": context.mode_preference,
                    "token": context.token, "repo": store.repo.status() if store else None,
                    "repo_key": context.repo_key,
                    "files": files, "context_files": context_files, "main": main, "allow_write": context.allow_write,
                    "demo": context.demo, "browse_root": str(self.browse_root) if self.browse_root else None,
                    "browse_start": str(self.browse_start), "compiler": PreviewManager.available() if context.mode == "latex" else None,
                    "queue": context.queue.list() if context.queue else {"entries": [], "archives": []},
                    "proposals": store.list() if store else []}

    def server_close(self):
        super().server_close()
        for manager in self.preview_managers:
            manager.close()
        for store in self.stores:
            store.close()


class Handler(BaseHTTPRequestHandler):
    server: ReviewHTTPServer

    def log_message(self, fmt, *args):
        # Do not log source contents, request bodies, or mutation tokens.
        print(f"{self.address_string()} {fmt % args}", flush=True)

    def _validate_request(self, mutate=False):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host") not in hosts:
            raise ReviewError("This server only accepts local requests.", 403)
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise ReviewError("Cross-site requests are not allowed.", 403)
        if mutate:
            origin = self.headers.get("Origin")
            if origin and origin not in {"http://" + host for host in hosts}:
                raise ReviewError("Invalid request origin.", 403)
            if not secrets.compare_digest(self.headers.get("X-Review-Token", ""), self.context.token):
                raise ReviewError("Reload this page before submitting changes.", 403)
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
                raise ReviewError("Expected a JSON request.", 415)
            key = self.headers.get("X-Repository-Key")
            if key and key != self.context.repo_key:
                raise ReviewError("The attached repository changed. Reload before continuing.", 409)

    def send(self, payload, status=200, content_type="application/json; charset=utf-8", extra=None):
        if not isinstance(payload, bytes):
            payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        nonce = getattr(self, "style_nonce", None)
        style_policy = "style-src 'self'" + (f" 'nonce-{nonce}'" if nonce else "") + "; "
        policy = ("default-src 'self'; script-src 'self'; " + style_policy +
                  "img-src 'self' data:; frame-src 'self'; object-src 'self'; base-uri 'none'; frame-ancestors 'self'")
        self.send_header("Content-Security-Policy", (extra or {}).get('Content-Security-Policy', policy))
        for key, value in (extra or {}).items():
            if key.lower() != 'content-security-policy':
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ReviewError("Invalid request length.") from exc
        if not 0 < length <= 20 * 1024 * 1024:
            raise ReviewError("Request must be between 1 byte and 20 MB.", 413)
        try:
            data = json.loads(self.rfile.read(length))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ReviewError("Invalid JSON request.") from exc
        if not isinstance(data, dict):
            raise ReviewError("Expected a JSON object.")
        return data

    def do_GET(self):
        self._handle(False)

    def do_POST(self):
        self._handle(True)

    def _handle(self, mutate):
        try:
            self.context = self.server.context(self.path)
            with self.context.lock:
                self._validate_request(mutate)
                self._post() if mutate else self._get()
        except ReviewError as exc:
            self.send({"error": str(exc)}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self.send({"error": f"Server error: {type(exc).__name__}: {exc}"}, 500)

    def _preview_enabled(self, path):
        if path.startswith("/api/previews"):
            if self.context.mode == "code":
                raise ReviewError("PDF compilation is disabled in code review mode.", 409)
            if not self.context.previews:
                raise ReviewError("Choose a repository first.", 409)

    def _preview(self, job):
        if not self.context.id:
            return job
        query = "?session=" + self.context.id
        return job | {"pdf": job["pdf"] + query if job.get("pdf") else None,
                      "pages": [url + query for url in job.get("pages", [])]}

    def _send_asset(self, name, content, kind, mime):
        extra = {}
        if kind == 'binary':
            extra['Content-Disposition'] = "attachment; filename*=UTF-8''" + quote(Path(name).name, safe='')
        elif mime == 'image/svg+xml':
            extra['Content-Security-Policy'] = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; frame-ancestors 'self'"
        return self.send(content_bytes(name, content, kind == 'binary'), content_type=mime, extra=extra)

    def _get(self):
        parsed = urlsplit(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        store = self.context.store
        self._preview_enabled(path)
        if path == "/api/session":
            return self.send(self.server.session(self.context))
        if path == "/api/directories":
            return self.send(self.server.browse(query.get("path", [None])[0]))
        if path == "/api/queue":
            return self.send(self.context.queue.list() if store else {"entries": [], "archives": []})
        if path == "/api/queue/text":
            if not store:
                raise ReviewError("Choose a repository first.", 409)
            return self.send({"text": self.context.queue.text(query.get("path", [""])[0])})
        if path.startswith('/api/queue/') and path.rsplit('/', 1)[-1] in {'inspect', 'file', 'asset'}:
            parts = path.split('/')
            if not store or len(parts) != 5:
                raise ReviewError('Choose a queued patch to inspect.', 404)
            if parts[4] == 'inspect':
                return self.send(self.context.queue.inspect(parts[3]))
            name, expected = query.get('path', [''])[0], query.get('hash', [''])[0]
            info = self.context.queue.changed_file(parts[3], name, expected)
            content = info.pop('content')
            if parts[4] == 'asset':
                if info['kind'] == 'text':
                    raise ReviewError('Open this file as text.', 404)
                return self._send_asset(name, content, info['kind'], info['mime'])
            if info['kind'] == 'text':
                info['text'] = content
            else:
                info['url'] = '/api/queue/' + parts[3] + '/asset?' + urlencode({'path': name, 'hash': expected,
                    **({'session': self.context.id} if self.context.id else {})})
            return self.send(info)
        if path == '/api/asset':
            if not store:
                raise ReviewError('Choose a repository first.', 409)
            name = query.get('path', [''])[0]
            info = store.repo.inspect(name)
            if info['kind'] == 'text':
                raise ReviewError('Choose a binary or image/PDF file.', 404)
            content = store.repo.read_optional(name, binary=info['kind'] == 'binary')
            return self._send_asset(name, content, info['kind'], info['mime'])
        if path == '/api/reconcile/asset':
            if not store:
                raise ReviewError('Choose a repository first.', 409)
            try:
                reference = json.loads(query.get('reference', [''])[0])
            except (ValueError, TypeError) as exc:
                raise ReviewError('Invalid reconciliation reference.') from exc
            info = self.context.queue.reconciliation_asset(reference, query.get('path', [''])[0],
                query.get('side', [''])[0], query.get('base', [''])[0])
            return self._send_asset(info['path'], info['content'], info['kind'], info['mime'])
        if path == "/api/file":
            if not store:
                raise ReviewError("Choose a repository first.", 409)
            name = query.get("path", [""])[0]
            info = store.repo.inspect(name)
            if info['kind'] in {'media', 'binary'}:
                info['url'] = '/api/asset?' + urlencode({'path': name, **({'session': self.context.id} if self.context.id else {})})
            return self.send(info)
        if path == "/api/proposals":
            return self.send(store.list() if store else [])
        if path == "/api/events":
            return self.send(store.events() if store else [])
        if path.startswith("/api/proposals/"):
            parts = path.split("/")
            proposal = store.get(parts[3])
            if len(parts) == 4:
                return self.send(store.public(proposal))
            if len(parts) == 5 and parts[4] == 'asset':
                name, side = query.get('path', [''])[0], query.get('side', [''])[0]
                file = next((f for f in proposal['files'] if f['path'] == name and f.get('kind') in {'media', 'binary'}), None)
                if file is None or side not in {'before', 'after'}:
                    raise ReviewError('Choose a reviewed image/PDF side.', 404)
                content = file['before'] if side == 'before' else (None if file.get('operation') == 'delete' else file['hunks'][0]['new'])
                if content is None:
                    raise ReviewError('The file is absent on this side.', 404)
                return self._send_asset(name, content, file['kind'], file['mime'])
            if len(parts) == 5 and parts[4] == "patch":
                selection = query.get("selection", ["accepted"])[0]
                patch = store.patch(proposal, selection)
                return self.send(patch.encode(), content_type="text/plain; charset=utf-8",
                                 extra={"Content-Disposition": 'attachment; filename="reviewed.patch"'})
            if len(parts) == 5 and parts[4] == "recovery":
                return self.send(json.dumps(proposal, indent=2).encode(),
                                 extra={"Content-Disposition": 'attachment; filename="review-recovery.json"'})
        if path.startswith("/api/previews/") and self.context.previews:
            parts = path.split("/")
            if len(parts) == 4:
                return self.send(self._preview(self.context.previews.get(parts[3])))
            if len(parts) == 5 and parts[4] == "pdf":
                return self.send(self.context.previews.pdf(parts[3]).read_bytes(), content_type="application/pdf")
            if len(parts) == 6 and parts[4] == "pages":
                return self.send(self.context.previews.page(parts[3], parts[5]).read_bytes(), content_type="image/png")
        if path == "/api/demo-patch" and self.context.demo:
            return self.send({"patch": (DEMO / ("code-example.patch" if self.context.mode == "code" else "example.patch")).read_text()})
        static_files = {"/": ("index.html", "text/html; charset=utf-8"),
                        "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                        "/components.js": ("components.js", "text/javascript; charset=utf-8"),
                        "/layout.js": ("layout.js", "text/javascript; charset=utf-8"),
                        "/editor.js": ("editor.js", "text/javascript; charset=utf-8"),
                        "/vendor/codemirror.js": ("vendor/codemirror.js", "text/javascript; charset=utf-8"),
                        "/style.css": ("style.css", "text/css; charset=utf-8")}
        if path in static_files:
            filename, content_type = static_files[path]
            payload = (STATIC / filename).read_bytes()
            if filename == "index.html":
                self.style_nonce = secrets.token_urlsafe(24)
                payload = payload.replace(b"__PAPRE_STYLE_NONCE__", self.style_nonce.encode())
            return self.send(payload, content_type=content_type)
        if path == "/favicon.ico":
            return self.send((ASSETS / "favicon.ico").read_bytes(), content_type=ASSET_TYPES["favicon.ico"])
        if path.startswith("/assets/"):
            filename = path.removeprefix("/assets/")
            if filename in ASSET_TYPES:
                return self.send((ASSETS / filename).read_bytes(), content_type=ASSET_TYPES[filename])
        raise ReviewError("Not found.", 404)

    def _post(self):
        data = self.body()
        path = urlsplit(self.path).path
        store = self.context.store
        self._preview_enabled(path)
        if path == "/api/sessions":
            if self.context is not self.server.default:
                raise ReviewError("Create browser sessions from the launch context.", 403)
            return self.send(self.server.new_session(data.get("resume")), 201)
        if path == "/api/directory-picker":
            return self.send(self.server.choose_directory(data.get("path")))
        if path == "/api/repository":
            return self.send(self.server.attach(data.get("path"), data.get("allow_write", self.context.allow_write), data.get("main", "main.tex"), data.get("mode"), self.context))
        if not store:
            raise ReviewError("Choose a repository first.", 409)
        if path.endswith(("/apply", "/undo")) and not self.context.allow_write:
            raise ReviewError("Apply and Undo are disabled in this browser session.", 403)
        if path == "/api/source-region":
            return self.send(store.source_region(data.get("path"), data.get("line"), data.get("proposal"),
                                                 data.get("revision"), data.get("scope", "paragraph"), data.get("base_digest")))
        if path == "/api/source-edit":
            return self.send(self.context.queue.edit_source(data))
        if path == "/api/import":
            title, rationale = data.get("title", ""), data.get("rationale", "")
            if not isinstance(title, str) or not isinstance(rationale, str):
                raise ReviewError("Title and rationale must be text.")
            if "edits" in data:
                text = json.dumps(data, indent=2, ensure_ascii=False)
            else:
                text = data.get("patch", "")
            return self.send(self.context.queue.enqueue(text, title, rationale, data.get("filename")), 201)
        if path == "/api/reconcile":
            return self.send(self.context.queue.reconcile(data.get("entry"), data.get("path"), data.get("placements")))
        if path == "/api/reconcile/save":
            return self.send(self.context.queue.save_reconciliation(data.get("reference"), data.get("bases"),
                                                                   data.get("results"), data.get("placements"), data.get("resolutions")))
        if path.startswith("/api/queue/"):
            parts = path.split("/")
            if len(parts) != 5:
                raise ReviewError("Not found.", 404)
            entry_id, action = parts[3:]
            queue = self.context.queue
            if action == "open":
                return self.send(queue.open(entry_id))
            if action == "review":
                return self.send(queue.review(entry_id, data.get("revision"), data.get("decisions")))
            if action == "skip":
                return self.send(queue.skip(entry_id))
            if action == "archive":
                return self.send(queue.archive(entry_id))
            if action in {"apply", "undo"}:
                return self.send(queue.apply(entry_id, data.get("revision"), undo=action == "undo"))
            raise ReviewError("Not found.", 404)
        if path == "/api/context":
            names = data.get("files", [])
            if not isinstance(names, list) or not names or len(names) > 100:
                raise ReviewError("Select at least one source file to copy.")
            text = CODE_PROMPT if self.context.mode == "code" else PROMPT
            for name in dict.fromkeys(names):
                text += f"\n--- CURRENT FILE: {name} ---\n" + store.repo.read(name) + "\n"
            if len(text.encode()) > 4 * 1024 * 1024:
                raise ReviewError("Selected source context is larger than 4 MB.")
            return self.send({"text": text})
        if path == "/api/previews/cancel":
            self.context.previews.cancel()
            return self.send({"cancelled": True})
        if path == "/api/previews":
            return self.send(self._preview(self.context.previews.start(data.get("main", ""), data.get("engine", "pdflatex"),
                             data.get("selection", "working"), data.get("proposal"), data.get("revision"), data.get("strict", False), data.get("pages", False))), 202)
        if path.startswith("/api/previews/") and path.endswith("/details"):
            parts = path.split("/")
            if len(parts) != 5:
                raise ReviewError("Not found.", 404)
            return self.send(self._preview(self.context.previews.details(parts[3], data.get("pages", False))), 202)
        if path.startswith("/api/previews/") and path.endswith("/source"):
            parts = path.split("/")
            if len(parts) != 5:
                raise ReviewError("Not found.", 404)
            return self.send(self.context.previews.source_at(parts[3], data.get("page"), data.get("x"), data.get("y")))
        if path.startswith("/api/proposals/"):
            parts = path.split("/")
            if len(parts) != 5:
                raise ReviewError("Not found.", 404)
            proposal_id, action = parts[3:]
            queued = next((row for row in self.context.queue._rows() if row["proposal"] == proposal_id), None)
            if queued:
                if action == "review":
                    result = self.context.queue.review(queued["id"], data.get("revision"), data.get("decisions"))
                elif action in {"apply", "undo"}:
                    result = self.context.queue.apply(queued["id"], data.get("revision"), undo=action == "undo")
                else:
                    raise ReviewError("Not found.", 404)
                return self.send(result["proposal"])
            if action == "review":
                proposal = store.update(proposal_id, data.get("revision"), data.get("decisions"))
            elif action == "apply":
                proposal = store.apply(proposal_id, data.get("revision"))
            elif action == "undo":
                proposal = store.undo(proposal_id, data.get("revision"))
            else:
                raise ReviewError("Not found.", 404)
            return self.send(store.public(proposal))
        raise ReviewError("Not found.", 404)

def make_demo(state_base: Path, mode="latex") -> Path:
    repo = state_base / ("demo-code-repo" if mode == "code" else "demo-repo")
    if repo.exists():
        return repo
    repo.mkdir(parents=True)
    for name in (("example.py", ".gitignore") if mode == "code" else ("main.tex", "references.bib", ".gitignore")):
        shutil.copyfile(DEMO / name, repo / name)
    for args in (("init",), ("symbolic-ref", "HEAD", "refs/heads/main"), ("add", "."),
                 ("-c", "user.name=Demo Author", "-c", "user.email=demo@example.invalid",
                  "-c", "core.hooksPath=/dev/null", "commit", "-m", "Initial demo manuscript")):
        result = run_git(repo, *args)
        if result.returncode:
            raise ReviewError("Cannot initialize demo repository: " + result.stderr.decode(errors="replace"))
    return repo


def main():
    parser = argparse.ArgumentParser(prog="papre", description="Paper Patch Review Editor: review LaTeX or code patches against local Git repositories.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--repo", type=Path, help="Root of an existing Git repository")
    group.add_argument("--demo", action="store_true", help="Create a demo repository in the review state directory")
    parser.add_argument("--mode", choices=("auto", "latex", "code"), default="auto",
                        help="Review mode (default: auto); LaTeX when the repository root has .tex files, otherwise code")
    parser.add_argument("--main", default="main.tex", help="Repository-relative main document")
    parser.add_argument("--port", type=int, default=8765)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--allow-write", dest="allow_write", action="store_true", help="Enable explicit Apply and Undo actions (default)")
    actions.add_argument("--read-only", dest="allow_write", action="store_false", help="Disable Apply and Undo actions")
    parser.set_defaults(allow_write=True)
    parser.add_argument("--state-dir", type=Path, help="Parent of review state folders, outside the attached repository")
    parser.add_argument("--browse-root", type=Path, help="Optional boundary for repository selection; by default any local directory is accessible")
    parser.add_argument("--check", action="store_true", help="Report tools for the chosen mode without starting a server")
    args = parser.parse_args()
    try:
        mode = args.mode
        if mode == "auto":
            mode = detect_mode(args.repo.expanduser().resolve()) if args.repo else ("latex" if args.demo or args.check else "code")
        if args.check:
            if mode == "code":
                print("Git: " + (shutil.which("git") or "not found"))
                print("Code review mode: PDF compilation disabled.")
            else:
                print_tool_status()
            return
        if not shutil.which("git"):
            raise ReviewError("Git is required. Install Git, add it to PATH, and restart papre.")
        state_base = (args.state_dir or default_state_dir()).expanduser().resolve()
        store = None
        if args.repo or args.demo:
            repo = Repository(make_demo(state_base, mode) if args.demo else args.repo.expanduser(), mode)
            key = hashlib.sha256(str(repo.root).encode()).hexdigest()[:16]
            state = state_base / "repositories" / key
            store = ReviewStore(repo, state, args.allow_write)
            store.recover()
        server = ReviewHTTPServer(("127.0.0.1", args.port), store, args.main, args.demo,
                                  args.browse_root, state_base, mode=args.mode)
        if store is None:
            server.default.allow_write = args.allow_write
        if args.demo and not server.queue.list()["entries"]:
            filename = "code-example.patch" if mode == "code" else "example.patch"
            server.queue.enqueue((DEMO / filename).read_text(), "Example code edits" if mode == "code" else "Example manuscript edits")
    except (ReviewError, OSError) as exc:
        parser.exit(1, f"Could not start: {exc}\n")
    print(f"Paper Patch Review Editor: http://127.0.0.1:{server.server_port}", flush=True)
    print(f"Repository: {store.repo.root if store else 'Choose in browser'}\nBrowser boundary: {server.browse_root or 'unrestricted'}", flush=True)
    if mode == "latex":
        compiler = PreviewManager.available()
        print("LaTeX engines: " + (", ".join(compiler["engines"]) or "none detected") +
              "; latexmk: " + ("available" if compiler["latexmk"] else "not found"), flush=True)
        if not compiler["can_compile"]:
            print(compiler["installation"]["text"] + " " + compiler["installation"]["url"], flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
