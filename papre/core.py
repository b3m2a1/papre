"""Repository access, patch import, and durable review decisions."""
from __future__ import annotations

import difflib
import base64
import binascii
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid

SOURCE_SUFFIXES = {".tex", ".bib", ".sty", ".cls", ".bst"}
MAX_SOURCE = 2 * 1024 * 1024
MAX_MEDIA = 16 * 1024 * 1024
MEDIA_TYPES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
               '.gif': 'image/gif', '.webp': 'image/webp', '.avif': 'image/avif',
               '.bmp': 'image/bmp', '.svg': 'image/svg+xml', '.pdf': 'application/pdf'}


def media_type(name):
    if not isinstance(name, str):
        return None
    return MEDIA_TYPES.get(Path(name).suffix.lower())


def content_bytes(name, content, binary=False):
    if not isinstance(content, str):
        raise ReviewError('File content must use its text or encoded-binary format.')
    if not media_type(name) and not binary:
        return content.encode('utf-8')
    try:
        raw = base64.b64decode(content, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ReviewError('Invalid encoded binary content: ' + name) from exc
    if len(raw) > MAX_MEDIA:
        raise ReviewError('Binary files must be at most 16 MB: ' + name)
    return raw


def media_content(name, raw):
    """Store binary review baselines as JSON-safe data, separate from source text."""
    if len(raw) > MAX_MEDIA:
        raise ReviewError('Binary files must be at most 16 MB: ' + name)
    kind = media_type(name)
    valid = {'image/png': raw.startswith(b'\x89PNG\r\n\x1a\n'),
             'image/jpeg': raw.startswith(b'\xff\xd8\xff'),
             'image/gif': raw.startswith((b'GIF87a', b'GIF89a')),
             'image/webp': raw.startswith(b'RIFF') and raw[8:12] == b'WEBP',
             'image/avif': raw[4:8] == b'ftyp' and raw[8:12] in {b'avif', b'avis'},
             'image/bmp': raw.startswith(b'BM'),
             'application/pdf': raw.startswith(b'%PDF-') and b'%%EOF' in raw[-1024:]}.get(kind, False)
    if kind == 'image/svg+xml':
        import xml.etree.ElementTree as ET
        try:
            valid = b'<!DOCTYPE' not in raw.upper() and b'<!ENTITY' not in raw.upper() and ET.fromstring(raw).tag in {'svg', '{http://www.w3.org/2000/svg}svg'}
        except ET.ParseError:
            valid = False
    if not valid:
        raise ReviewError('File content does not match a supported image/PDF: ' + name)
    return base64.b64encode(raw).decode('ascii')


class ReviewError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def run_git(cwd: Path, *args: str, patch: str | None = None) -> subprocess.CompletedProcess:
    # Inherited GIT_DIR/GIT_WORK_TREE must not redirect operations elsewhere.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_CEILING_DIRECTORIES=str(cwd.resolve().parent))
    try:
        return subprocess.run(["git", "--no-optional-locks", *args], cwd=cwd, env=env,
                              input=patch.encode("utf-8") if patch is not None else None,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReviewError(f"Git could not complete this operation: {exc}", 500) from exc


def _media_patch(name, before, after, mode, binary=False):
    with tempfile.TemporaryDirectory(prefix='papre-diff-') as folder:
        root = Path(folder).resolve()
        if run_git(root, 'init', '-q').returncode:
            raise ReviewError('Git could not create an isolated asset-diff workspace.')
        (root / '.gitattributes').write_text('* binary\n')
        names = []
        for side, content in (('before', before), ('after', after)):
            if content is None:
                names.append('/dev/null')
                continue
            path = root / side / name
            if not path.resolve().is_relative_to(root / side):
                raise ReviewError('Asset diff paths must stay inside the isolated workspace.')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content_bytes(name, content, binary))
            path.chmod(0o755 if mode == '100755' else 0o644)
            names.append(side + '/' + name)
        result = run_git(root, '-c', 'core.quotePath=false', 'diff', '--no-index', '--no-ext-diff',
                         '--no-textconv', '--no-renames', '--binary', '--full-index', '--', *names)
        if result.returncode not in {0, 1}:
            raise ReviewError('Git could not export the image/PDF patch: ' + result.stderr.decode(errors='replace'))
        lines = result.stdout.decode('utf-8').splitlines(keepends=True)
        if not lines:
            return ''
        lines[0] = f'diff --git a/{name} b/{name}\n'
        for i, line in enumerate(lines):
            if line.startswith('--- ') and '/dev/null' not in line:
                lines[i] = '--- a/' + name + '\n'
            elif line.startswith('+++ ') and '/dev/null' not in line:
                lines[i] = '+++ b/' + name + '\n'
        return ''.join(lines)


def git_patch(changes: dict[str, tuple[str | None, str | None]], modes: dict | None = None, binary_paths=None) -> str:
    chunks = []
    for path, (before, after) in changes.items():
        if before == after:
            continue
        if media_type(path) or path in (binary_paths or ()):
            chunks.append(_media_patch(path, before, after, (modes or {}).get(path, '100644'), path in (binary_paths or ())))
            continue
        chunks.append(f"diff --git a/{path} b/{path}\n")
        if before is None:
            chunks.append(f"new file mode {(modes or {}).get(path, '100644')}\n")
        elif after is None:
            chunks.append(f"deleted file mode {(modes or {}).get(path, '100644')}\n")
        old, new = before or "", after or ""
        if not old and not new:
            continue  # Mode-only Git diffs represent creation/deletion of empty files.
        for line in difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                         fromfile="/dev/null" if before is None else "a/" + path,
                                         tofile="/dev/null" if after is None else "b/" + path):
            chunks.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(chunks)


class Repository:
    def __init__(self, root: Path, mode: str = "latex"):
        if not isinstance(mode, str) or mode not in {"latex", "code"}:
            raise ReviewError("Choose LaTeX or code review mode.")
        self.mode = mode
        self.root = root.resolve(strict=True)
        result = run_git(self.root, "rev-parse", "--show-toplevel")
        if result.returncode or Path(result.stdout.decode().strip()).resolve() != self.root:
            raise ReviewError("Choose the root of an existing local Git repository.")

    def path(self, name: str, source_only: bool = True) -> Path:
        if not isinstance(name, str) or not name or "\\" in name or any(ord(c) < 32 for c in name):
            raise ReviewError("Invalid repository file path.")
        parts = PurePosixPath(name).parts
        if parts and parts[0] == "review_queue":
            raise ReviewError("The review_queue is reserved for review artifacts.")
        if PurePosixPath(name).is_absolute() or any(p in {".", "..", ".git"} or p.startswith(".") for p in parts):
            raise ReviewError("Paths must stay inside the repository and cannot reference hidden files.")
        if name != PurePosixPath(name).as_posix():
            raise ReviewError("Use a normalized repository-relative file path.")
        path = self.root
        for index, part in enumerate(parts):
            path = path / part
            if index < len(parts) - 1 and path.exists() and not path.is_dir():
                raise ReviewError("A parent path is not a directory: " + name)
            if path.is_symlink():
                raise ReviewError(f"Symlinks are not supported: {name}")
        if not path.resolve().is_relative_to(self.root):
            raise ReviewError("Path escapes the repository.")
        return path

    def read(self, name: str, source_only: bool = True) -> str:
        path = self.path(name, source_only)
        if media_type(name):
            raise ReviewError("Use the image/PDF viewer for this file: " + name)
        if not path.is_file():
            raise ReviewError(f"Source file does not exist: {name}")
        if path.stat().st_size > MAX_SOURCE:
            raise ReviewError(f"Source file is larger than 2 MB: {name}")
        try:
            raw = path.read_bytes()
            if b"\x00" in raw:
                raise UnicodeError("binary content")
            text = raw.decode("utf-8")
        except UnicodeError as exc:
            raise ReviewError(f"Source must be UTF-8 text: {name}") from exc
        if "\r" in text:
            raise ReviewError(f"Convert {name} to LF line endings before reviewing patches.")
        return text

    def read_optional(self, name: str, binary: bool = False) -> str | None:
        """Keep a missing file distinct from an existing empty file."""
        path = self.path(name)
        if not path.exists():
            return None
        if media_type(name) or binary:
            if not path.is_file() or path.stat().st_size > MAX_MEDIA:
                raise ReviewError('Choose a regular image/PDF file up to 16 MB: ' + name)
            raw = path.read_bytes()
            return media_content(name, raw) if media_type(name) else base64.b64encode(raw).decode('ascii')
        return self.read(name)

    def file_mode(self, name: str) -> str:
        path = self.path(name)
        return "100755" if path.is_file() and path.stat().st_mode & 0o111 else "100644"

    def files(self, source_only: bool = True) -> list[str]:
        result = run_git(self.root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
        if result.returncode:
            raise ReviewError(result.stderr.decode(errors="replace"), 500)
        names = set(result.stdout.decode("utf-8").split("\x00")) - {""}
        files = []
        for name in sorted(names):
            if PurePosixPath(name).parts[0] == "review_queue":
                continue
            try:
                path = self.path(name, source_only)
                if path.is_file():
                    if source_only:
                        self.inspect(name)  # Keep file browsing separate from the text-only context picker.
                    files.append(name)
            except ReviewError:
                continue
        return files

    def inspect(self, name: str) -> dict:
        """Open an existing target read-only even if its suffix is not reviewable."""
        path = self.path(name, source_only=False)
        if not path.is_file():
            raise ReviewError('File does not exist in the repository: ' + name, 404)
        mime = media_type(name)
        if mime:
            self.read_optional(name)
            return {'path': name, 'kind': 'media', 'mime': mime, 'editable': False}
        if path.stat().st_size > MAX_MEDIA:
            raise ReviewError('File is larger than the 16 MB file-view limit: ' + name)
        raw = path.read_bytes()
        try:
            if len(raw) > MAX_SOURCE or b'\0' in raw:
                raise UnicodeError('binary content')
            raw.decode('utf-8')
        except UnicodeError:
            return {'path': name, 'kind': 'binary', 'mime': 'application/octet-stream',
                    'size': len(raw), 'editable': False}
        text = self.read(name, source_only=False)
        return {'path': name, 'kind': 'text', 'text': text, 'base_digest': digest(text), 'editable': True,
                'mode': 'latex' if self.mode == 'latex' and path.suffix.lower() in SOURCE_SUFFIXES else 'code'}

    def status(self) -> dict:
        status = run_git(self.root, "status", "--short").stdout.decode(errors="replace")
        branch = run_git(self.root, "rev-parse", "--abbrev-ref", "HEAD")
        head = run_git(self.root, "rev-parse", "--verify", "HEAD")
        return {"name": self.root.name, "root": str(self.root), "branch": branch.stdout.decode().strip()
                if branch.returncode == 0 else "unborn", "head": head.stdout.decode().strip()
                if head.returncode == 0 else None, "dirty": bool(status), "changes": status,
                "remotes": run_git(self.root, "remote").stdout.decode().splitlines()}


class ReviewStore:
    def __init__(self, repo: Repository, state: Path, allow_write: bool = False):
        self.repo, self.state, self.allow_write = repo, state.resolve(), allow_write
        if self.state.is_relative_to(repo.root):
            raise ReviewError("Review state must be outside the attached repository.")
        self.state.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.state / "reviews.sqlite3", check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS proposals (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, time TEXT, proposal TEXT, action TEXT, detail TEXT)")
        self.db.commit()

    def close(self):
        self.db.close()

    def _save(self, proposal: dict, action: str, detail: str = ""):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO proposals VALUES (?, ?)",
                            (proposal["id"], json.dumps(proposal, ensure_ascii=False)))
            self.db.execute("INSERT INTO events (time, proposal, action, detail) VALUES (?, ?, ?, ?)",
                            (timestamp(), proposal["id"], action, detail))

    def get(self, proposal_id: str) -> dict:
        with self.lock:
            row = self.db.execute("SELECT payload FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            if not row:
                raise ReviewError("Proposal not found.", 404)
            return json.loads(row[0])

    def list(self) -> list[dict]:
        with self.lock:
            proposals = [json.loads(row[0]) for row in self.db.execute("SELECT payload FROM proposals ORDER BY rowid DESC")]
            return [{k: p[k] for k in ("id", "title", "created", "status", "revision")}
                    | {"counts": self.counts(p)} for p in proposals]

    def public(self, proposal: dict) -> dict:
        """Send media URLs/metadata to the UI rather than binary blobs in JSON."""
        files = []
        for file in proposal['files']:
            if file.get('kind') not in {'media', 'binary'}:
                files.append(file | {'mode': 'latex' if self.repo.mode == 'latex' and Path(file['path']).suffix.lower() in SOURCE_SUFFIXES else 'code'})
                continue
            files.append(file | {'before': None if file['before'] is None else '',
                                 'hunks': [h | {'old': '', 'new': '', 'suggested': ''} for h in file['hunks']]})
        return {key: value for key, value in proposal.items() if key != 'recovery_after'} | {'files': files, 'counts': self.counts(proposal)}

    @staticmethod
    def counts(proposal: dict) -> dict:
        counts = {"pending": 0, "accepted": 0, "rejected": 0, "edited": 0, "total": 0}
        for file in proposal["files"]:
            for hunk in file["hunks"]:
                counts[hunk["decision"]] += 1
                counts["edited"] += hunk["new"] != hunk["suggested"]
                counts["total"] += 1
        return counts

    @staticmethod
    def _hunks(before: str, after: str, reason: str = "", offset: int = 0, force: bool = False) -> list[dict]:
        old_lines, new_lines = before.splitlines(keepends=True), after.splitlines(keepends=True)
        hunks = []
        for kind, i, j, a, b in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
            if kind == "equal":
                continue
            new = "".join(new_lines[a:b])
            hunks.append({"id": uuid.uuid4().hex[:12], "start": i + offset, "end": j + offset,
                          "old": "".join(old_lines[i:j]), "new": new, "suggested": new,
                          "context_before": "".join(old_lines[max(0, i - 2):i]),
                          "context_after": "".join(old_lines[j:j + 2]),
                          "decision": "pending", "reason": reason})
        if not hunks and force:
            hunks.append({"id": uuid.uuid4().hex[:12], "start": 0, "end": 0, "old": "", "new": "", "suggested": "",
                          "context_before": "", "context_after": "", "decision": "pending", "reason": reason})
        return hunks

    def source_region(self, name: str, line: int, proposal_id=None, revision=None, scope="paragraph", expected_digest=None) -> dict:
        """Return a source block bounded by existing review changes, never their updates."""
        with self.lock:
            proposal = None
            if proposal_id is not None:
                if not isinstance(proposal_id, str) or isinstance(revision, bool) or not isinstance(revision, int):
                    raise ReviewError("Choose a review and its current revision.")
                proposal = self.get(proposal_id)
                self._editable(proposal, revision)
                self.verify_base(proposal)
            before = self.repo.read(name)
            if expected_digest is not None and expected_digest != digest(before):
                raise ReviewError("Source changed since it was displayed. Refresh the file before editing.", 409)
            lines = before.splitlines(keepends=True)
            if isinstance(line, bool) or not isinstance(line, int) or not 1 <= line <= max(1, len(lines)):
                raise ReviewError("Choose an existing source line.")
            if not isinstance(scope, str) or scope not in {"paragraph", "section"}:
                raise ReviewError("Choose paragraph or section context.")
            index = line - 1
            file = next((file for file in proposal["files"] if file["path"] == name), None) if proposal else None
            if file and file.get("operation") == "delete":
                raise ReviewError("Accept to remove this file or reject to keep it; edit the deletion decision in the review.")
            low, high = 0, len(lines)
            for hunk in file["hunks"] if file else []:
                if hunk["start"] <= index < hunk["end"]:
                    return {"path": name, "line": line, "hunk": hunk["id"],
                            "proposal": proposal_id, "revision": revision}
                if hunk["end"] <= index:
                    low = max(low, hunk["end"])
                elif hunk["start"] > index:
                    high = min(high, hunk["start"])
            start, end = index, min(index + 1, len(lines))
            source_mode = "latex" if self.repo.mode == "latex" and Path(name).suffix.lower() in SOURCE_SUFFIXES else "code"
            if source_mode == "code":
                radius = 10 if scope == "paragraph" else 100
                start, end = max(0, index - radius), min(len(lines), index + radius + 1)
            elif scope == "paragraph":
                while start > 0 and lines[start - 1].strip():
                    start -= 1
                while end < len(lines) and lines[end].strip():
                    end += 1
            else:
                heading = re.compile(r"^\s*\\(?:part|chapter|section|subsection|subsubsection|paragraph|subparagraph)\*?(?:\[|\{)")
                while start > 0 and not heading.match(lines[start]):
                    start -= 1
                while end < len(lines) and not heading.match(lines[end]):
                    end += 1
            # Keep very long blocks manageable and keep every current hunk separate.
            start, end = max(start, low, index - 199), min(end, high, index + 201)
            return {"path": name, "line": line, "start": start, "end": end,
                    "before": "".join(lines[start:end]), "base_digest": digest(before), "scope": scope,
                    "proposal": proposal_id, "revision": revision, "mode": source_mode}

    def _source_edit(self, data: dict, proposal: dict | None) -> tuple[str, str, str, list[dict]]:
        name = data.get("path")
        before = self.repo.read(name)
        if data.get("base_digest") != digest(before):
            raise ReviewError("Source changed while this editor was open. Reopen the section before saving.", 409)
        lines = before.splitlines(keepends=True)
        start, end = data.get("start"), data.get("end")
        if any(isinstance(value, bool) or not isinstance(value, int) for value in (start, end)) or not 0 <= start <= end <= len(lines):
            raise ReviewError("Invalid source section range.")
        old, new = "".join(lines[start:end]), data.get("new")
        if data.get("before") != old:
            raise ReviewError("The section no longer matches its source. Reopen it before saving.", 409)
        if not isinstance(new, str) or len(new.encode()) > MAX_SOURCE or "\r" in new or "\x00" in new:
            raise ReviewError("Edited source must be LF text, at most 2 MB.")
        # A block editor must not accidentally join its last line to untouched text.
        if new and end < len(lines) and not new.endswith("\n"):
            new += "\n"
        file = next((file for file in proposal["files"] if file["path"] == name), None) if proposal else None
        if file and file.get("operation", "modify") != "modify":
            raise ReviewError("Review this file creation/deletion as one change instead of editing surrounding source.")
        for hunk in file["hunks"] if file else []:
            intersects = max(start, hunk["start"]) < min(end, hunk["end"])
            encloses_insertion = start < hunk["start"] < end and hunk["start"] == hunk["end"]
            if intersects or encloses_insertion:
                raise ReviewError("This section overlaps a current change. Edit that change instead.", 409)
        after = "".join(lines[:start]) + new + "".join(lines[end:])
        if len(after.encode()) > MAX_SOURCE:
            raise ReviewError("Edited source must be at most 2 MB.")
        hunks = self._hunks(old, new, "Edited surrounding source.", start)
        for fresh in hunks:
            for hunk in file["hunks"] if file else []:
                if fresh["start"] == fresh["end"] == hunk["start"] == hunk["end"]:
                    raise ReviewError("An insertion already exists at this line. Edit that change instead.", 409)
            fresh["context_before"] = "".join(lines[max(0, fresh["start"] - 2):fresh["start"]])
            fresh["context_after"] = "".join(lines[fresh["end"]:fresh["end"] + 2])
        return name, before, after, hunks

    def edit_source(self, data: dict, proposal_id=None, revision=None) -> dict:
        """Reconcile edits only into the review proposal; the repository stays untouched."""
        with self.lock:
            proposal = None
            if proposal_id is not None:
                if not isinstance(proposal_id, str) or isinstance(revision, bool) or not isinstance(revision, int):
                    raise ReviewError("Choose a review and its current revision.")
                proposal = self.get(proposal_id)
                self._editable(proposal, revision)
                self.verify_base(proposal)
            name, before, after, hunks = self._source_edit(data, proposal)
            if proposal is None:
                return self.create({name: after}, "Edit " + name, bases={name: before})
            if not hunks:
                return proposal
            file = next((file for file in proposal["files"] if file["path"] == name), None)
            if file is None:
                if len(proposal["files"]) >= 100:
                    raise ReviewError("A proposal can contain at most 100 files.")
                file = {"path": name, "base_digest": digest(before), "before": before, "hunks": []}
                proposal["files"].append(file)
            file["hunks"].extend(hunks)
            file["hunks"].sort(key=lambda h: (h["start"], h["end"]))
            if len(self.render(proposal, "all")[name].encode()) > MAX_SOURCE:
                raise ReviewError("The combined update is larger than 2 MB.")
            proposal["revision"] += 1
            self._save(proposal, "source-edit", f"{name}: {len(hunks)} new changes")
            return proposal

    def create(self, targets: dict[str, str | None], title: str, rationale: str = "", bases: dict | None = None,
               modes: dict | None = None, kinds: dict | None = None) -> dict:
        with self.lock:
            if not targets or len(targets) > 100:
                raise ReviewError("A proposal must contain between 1 and 100 changed files.")
            files = []
            for name, after in targets.items():
                asset = media_type(name)
                binary = (kinds or {}).get(name) == 'binary'
                if binary and after is not None:
                    content_bytes(name, after, binary=True)
                if asset and after is not None:
                    media_content(name, content_bytes(name, after))
                if not asset and not binary and after is not None and (not isinstance(after, str) or len(after.encode()) > MAX_SOURCE or "\r" in after or "\x00" in after):
                    raise ReviewError("Replacement content must be UTF-8 text with LF line endings, at most 2 MB.")
                before = self.repo.read_optional(name, binary=binary) if bases is None else bases[name]
                if bases is not None and self.repo.read_optional(name, binary=binary) != before:
                    raise ReviewError(f"{name} changed during patch import. Import it again.", 409)
                if before == after:
                    continue
                operation = "create" if before is None else "delete" if after is None else "modify"
                mode = (modes or {}).get(name, self.repo.file_mode(name))
                if mode not in {"100644", "100755"}:
                    raise ReviewError("Only regular files can be created or deleted.")
                hunks = self._hunks(before or "", after or "", rationale, force=operation != "modify")
                if hunks:
                    files.append({"path": name, "base_digest": digest(before) if before is not None else None,
                                  "before": before, "operation": operation, "file_mode": mode, "hunks": hunks,
                                  **({'kind': 'media' if asset else 'binary', 'mime': asset or 'application/octet-stream',
                                     'size_before': len(content_bytes(name, before, binary)) if before is not None else 0,
                                     'size_after': len(content_bytes(name, after, binary)) if after is not None else 0} if asset or binary else {})})
            if sum(len((f['before'] or '').encode()) + sum(len(h['new'].encode()) for h in f['hunks']) for f in files if f.get('kind') in {'media', 'binary'}) > 96 * 1024 * 1024:
                raise ReviewError('Review content exceeds the 96 MB encoded-content limit.')
            if not files:
                raise ReviewError("This patch does not change any source text or file existence.")
            proposal = {"id": uuid.uuid4().hex, "title": (title.strip() or "Imported patch")[:200],
                        "rationale": rationale[:10000], "created": timestamp(), "status": "reviewing",
                        "revision": 1, "files": files, "base_head": self.repo.status()["head"]}
            self._save(proposal, "import")
            return proposal

    def validated_patch(self, patch: str) -> tuple[str, dict]:
        if not isinstance(patch, str) or len(patch.encode()) > 8 * MAX_SOURCE:
            raise ReviewError("Patch must be text smaller than 16 MB.")
        stripped = patch.strip()
        if stripped.startswith("```") and stripped.endswith("```"):
            patch = "\n".join(stripped.splitlines()[1:-1]) + "\n"
        if not patch.endswith("\n"):
            patch += "\n"
        if "\nGIT binary patch\n" in patch.rsplit("\ndiff --git ", 1)[-1] and not patch.endswith("\n\n"):
            patch += "\n"
        seen_diff = False
        for line in patch.splitlines():
            if line.startswith('diff --git '):
                seen_diff = True
            if line == 'GIT binary patch' and not seen_diff:
                raise ReviewError('A binary payload must belong to a Git file diff.')
            if line.startswith(("Binary files ", "rename from ", "rename to ",
                                "copy from ", "copy to ", "old mode ", "new mode ")):
                raise ReviewError("Use regular file changes; no renames or mode changes. Binary files need a complete git diff --binary patch.")
        with self.lock, tempfile.TemporaryDirectory(prefix="import-", dir=self.state) as folder:
            sandbox = Path(folder)
            parsed = run_git(sandbox, "apply", "--numstat", "-z", "--recount", "-", patch=patch)
            if parsed.returncode:
                raise ReviewError("Invalid patch:\n" + parsed.stderr.decode(errors="replace"))
            files = {}
            for entry in parsed.stdout.decode("utf-8").split("\x00"):
                if not entry:
                    continue
                fields = entry.split("\t", 2)
                if len(fields) != 3 or not (all(value.isdigit() for value in fields[:2]) or fields[:2] == ["-", "-"]):
                    raise ReviewError("Only regular UTF-8 text patches are supported.")
                name = fields[2]
                self.repo.path(name)
                if name in files:
                    raise ReviewError("Use one diff section per file.")
                files[name] = {"operation": "modify", "mode": None, "binary": fields[:2] == ["-", "-"] and not media_type(name)}
            sections = len(re.findall(r'(?m)^diff --git ', patch))
            if sections and sections != len(files):
                raise ReviewError('Patch has incomplete or ignored file sections. Include complete diffs, using git diff --binary for assets.')
            if not 1 <= len(files) <= 100:
                raise ReviewError("Include between 1 and 100 supported file diffs.")
            summary = run_git(sandbox, "-c", "core.quotePath=false", "apply", "--summary", "--recount", "-", patch=patch)
            if summary.returncode:
                raise ReviewError("Invalid patch summary.")
            for line in summary.stdout.decode("utf-8").splitlines():
                match = re.fullmatch(r" (create|delete) mode ([0-7]{6}) (.+)", line)
                if not match or match[2] not in {"100644", "100755"} or match[3] not in files:
                    raise ReviewError("Only regular text changes, creations, and deletions are supported.")
                files[match[3]].update(operation=match[1], mode=match[2])
            for match in re.finditer(r'(?m)^(?:literal|delta) (\d+)$', patch):
                if int(match[1]) > MAX_MEDIA:
                    raise ReviewError('Image/PDF binary blocks must be at most 16 MB.')
            return patch, files

    def patch_file(self, patch, name, *, base=None, reverse=False):
        """Let Git reconstruct one file in isolation, without touching the worktree."""
        patch, specs = self.validated_patch(patch)
        self.repo.path(name)
        if name not in specs:
            raise ReviewError('Choose a file in this patch.', 404)
        spec = specs[name]
        pattern = ''.join({'[': '[[]', '*': '[*]', '?': '[?]'}.get(c, c) for c in name)
        with tempfile.TemporaryDirectory(prefix='patch-file-', dir=self.state) as folder:
            root = Path(folder)
            target = root / name
            if base is not None:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content_bytes(name, base, spec.get('binary', False)))
                target.chmod(0o755 if self.repo.file_mode(name) == '100755' else 0o644)
            command = ['apply', '--recount', '--whitespace=nowarn', '--include=' + pattern]
            if reverse:
                command.append('--reverse')
            result = run_git(root, *command, '-', patch=patch)
            if result.returncode:
                raise ReviewError('Cannot reconstruct this file from its patch: ' + result.stderr.decode(errors='replace'))
            mime = media_type(name)
            kind = 'media' if mime else 'binary' if spec.get('binary') else 'text'
            content, size = None, 0
            if target.exists():
                limit = MAX_MEDIA if kind != 'text' else MAX_SOURCE
                if not target.is_file() or target.is_symlink() or target.stat().st_size > limit:
                    raise ReviewError('The changed file is unsafe or exceeds its size limit.')
                raw = target.read_bytes(); size = len(raw)
                try:
                    content = media_content(name, raw) if mime else base64.b64encode(raw).decode('ascii') if kind == 'binary' else raw.decode('utf-8')
                except UnicodeError as exc:
                    raise ReviewError('A text patch must contain UTF-8; use git diff --binary for binary files.') from exc
            return {'path': name, 'kind': kind, 'mime': mime or 'application/octet-stream',
                    'operation': spec['operation'], 'size': size, 'content': content, 'editable': False,
                    'mode': 'latex' if self.repo.mode == 'latex' and Path(name).suffix.lower() in SOURCE_SUFFIXES else 'code'}

    def import_patch(self, patch: str, title: str, rationale: str = "") -> dict:
        patch, files = self.validated_patch(patch)
        with self.lock, tempfile.TemporaryDirectory(prefix="import-", dir=self.state) as folder:
            sandbox = Path(folder)
            bases = {name: self.repo.read_optional(name, binary=spec.get("binary", False)) for name, spec in files.items()}
            for name, text in bases.items():
                operation = files[name]["operation"]
                if operation == "create" and text is not None:
                    raise ReviewError(f"Cannot create {name}: a file already exists.", 409)
                if operation != "create" and text is None:
                    raise ReviewError(f"Source file does not exist: {name}")
                if text is not None:
                    target = sandbox / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content_bytes(name, text, files[name].get("binary", False)))
                    target.chmod(0o755 if self.repo.file_mode(name) == "100755" else 0o644)
            result = run_git(sandbox, "apply", "--recount", "--whitespace=nowarn", "-", patch=patch)
            if result.returncode:
                raise ReviewError("Patch could not be applied to the current source:\n" + result.stderr.decode(errors="replace"))
            targets, modes = {}, {}
            for name, spec in files.items():
                target = sandbox / name
                if spec["operation"] == "delete":
                    if target.exists():
                        raise ReviewError("The deletion patch did not remove the entire file.")
                    targets[name] = None
                    modes[name] = self.repo.file_mode(name)
                else:
                    if not target.is_file() or target.is_symlink():
                        raise ReviewError("Only regular UTF-8 text files are supported.")
                    try:
                        if target.stat().st_size > (MAX_MEDIA if media_type(name) or spec.get("binary") else MAX_SOURCE):
                            raise ReviewError('Patched file exceeds its size limit: ' + name)
                        raw = target.read_bytes()
                        targets[name] = media_content(name, raw) if media_type(name) else base64.b64encode(raw).decode("ascii") if spec.get("binary") else raw.decode("utf-8")
                    except UnicodeError as exc:
                        raise ReviewError("Patched source is not UTF-8.") from exc
                    modes[name] = spec["mode"] or self.repo.file_mode(name)
            return self.create(targets, title, rationale, bases, modes, {name: "binary" for name, spec in files.items() if spec.get("binary")})

    def import_json(self, data: dict, title: str, rationale: str = "") -> dict:
        """Portable LLM format: {edits: [{path, search, replace}]} with unique exact anchors."""
        if not isinstance(data, dict) or not isinstance(data.get("edits"), list) or not data["edits"]:
            raise ReviewError("JSON must contain a nonempty edits array.")
        bases, targets = {}, {}
        for edit in data["edits"]:
            if not isinstance(edit, dict) or not all(isinstance(edit.get(k), str) for k in ("path", "search", "replace")):
                raise ReviewError("Each edit needs string path, search, and replace fields.")
            name, search, replacement = edit["path"], edit["search"], edit["replace"]
            if name not in targets:
                bases[name] = targets[name] = self.repo.read(name)
            if not search or targets[name].count(search) != 1:
                raise ReviewError(f"Search text must match exactly once in {name}. Include more context.")
            targets[name] = targets[name].replace(search, replacement, 1)
        return self.create(targets, title or data.get("title", ""), rationale or data.get("rationale", ""), bases)

    def update(self, proposal_id: str, revision: int, decisions: list[dict]) -> dict:
        with self.lock:
            proposal = self.get(proposal_id)
            self._editable(proposal, revision)
            known = {h["id"]: h for f in proposal["files"] for h in f["hunks"]}
            media_ids = {h["id"] for f in proposal["files"] if f.get("kind") in {"media", "binary"} for h in f["hunks"]}
            operations = {h["id"]: f.get("operation", "modify") for f in proposal["files"] for h in f["hunks"]}
            if not isinstance(decisions, list) or not decisions:
                raise ReviewError("No review decisions provided.")
            for change in decisions:
                if not isinstance(change, dict) or change.get("id") not in known:
                    raise ReviewError("Unknown change.")
                hunk = known[change["id"]]
                decision = change.get("decision", hunk["decision"])
                if decision not in {"pending", "accepted", "rejected"}:
                    raise ReviewError("Invalid decision.")
                new = change.get("new", hunk["new"])
                if operations[hunk["id"]] == "delete" and new != "":
                    raise ReviewError("Accept to remove the file or reject to keep it; deletion content cannot be edited.")
                if hunk['id'] in media_ids and new != hunk['new']:
                    raise ReviewError('Accept or reject the entire binary file; binary content cannot be edited as text.')
                if hunk['id'] not in media_ids and (not isinstance(new, str) or len(new.encode()) > MAX_SOURCE or "\r" in new or "\x00" in new):
                    raise ReviewError("Edited source must be LF text, at most 2 MB.")
                hunk.update(decision=decision, new=new)
            proposal["revision"] += 1
            self._save(proposal, "review", f"{len(decisions)} changes")
            return proposal

    @staticmethod
    def _editable(proposal: dict, revision: int):
        if proposal["status"] != "reviewing":
            raise ReviewError("This proposal has already been applied or undone.", 409)
        if proposal["revision"] != revision:
            raise ReviewError("Review changed in another tab. Reload before continuing.", 409)

    def verify_base(self, proposal: dict):
        for file in proposal["files"]:
            current = self.repo.read_optional(file["path"], binary=file.get("kind") == "binary")
            if (digest(current) if current is not None else None) != file["base_digest"]:
                raise ReviewError(f"{file['path']} changed since import. Re-import against the current source.", 409)
            if file.get("operation") == "delete" and self.repo.file_mode(file["path"]) != file["file_mode"]:
                raise ReviewError(f"{file['path']} permissions changed since import. Re-import before deleting it.", 409)

    @staticmethod
    def render(proposal: dict, selection: str = "accepted") -> dict[str, str | None]:
        if selection not in {"accepted", "proposed", "all"}:
            raise ReviewError("Choose accepted, proposed, or all changes.")
        outputs = {}
        for file in proposal["files"]:
            operation = file.get("operation", "modify")
            if operation != "modify" or file.get("kind") in {"media", "binary"}:
                hunk = file["hunks"][0]
                include = selection == "all" or hunk["decision"] == "accepted" or (selection == "proposed" and hunk["decision"] == "pending")
                outputs[file["path"]] = (hunk["new"] if operation != "delete" else None) if include else file["before"]
                continue
            lines = file["before"].splitlines(keepends=True)
            parts, cursor = [], 0
            for hunk in file["hunks"]:
                parts.append("".join(lines[cursor:hunk["start"]]))
                include = selection == "all" or hunk["decision"] == "accepted" or (selection == "proposed" and hunk["decision"] == "pending")
                parts.append(hunk["new"] if include else hunk["old"])
                cursor = hunk["end"]
            parts.append("".join(lines[cursor:]))
            outputs[file["path"]] = "".join(parts)
        return outputs

    def patch(self, proposal: dict, selection: str = "accepted") -> str:
        output = self.render(proposal, selection)
        return git_patch({f["path"]: (f["before"], output[f["path"]]) for f in proposal["files"]},
                         {f["path"]: f.get("file_mode", "100644") for f in proposal["files"]},
                         {f["path"] for f in proposal["files"] if f.get("kind") == "binary"})

    def apply(self, proposal_id: str, revision: int) -> dict:
        with self.lock:
            if not self.allow_write:
                raise ReviewError("Repository is read-only. Restart with --allow-write to enable Apply and Undo.", 403)
            proposal = self.get(proposal_id)
            self._editable(proposal, revision)
            counts = self.counts(proposal)
            if counts["pending"]:
                raise ReviewError("Accept or reject every change before applying.", 409)
            self.verify_base(proposal)
            patch = self.patch(proposal)
            if not patch:
                raise ReviewError("No accepted text changes to apply.")
            checked = run_git(self.repo.root, "apply", "--check", "--whitespace=nowarn", "-", patch=patch)
            if checked.returncode:
                raise ReviewError(checked.stderr.decode(errors="replace"), 409)
            # Persist the recovery material BEFORE Git changes any worktree files.
            proposal["recovery_after"] = self.render(proposal)
            proposal["status"] = "applying"
            self._save(proposal, "apply-start")
            try:
                self.verify_base(proposal)
            except ReviewError:
                proposal["status"] = "reviewing"
                self._save(proposal, "apply-cancelled", "Source changed before apply")
                raise
            applied = run_git(self.repo.root, "apply", "--whitespace=nowarn", "-", patch=patch)
            if applied.returncode:
                proposal["status"] = "reviewing"
                self._save(proposal, "apply-failed", applied.stderr.decode(errors="replace"))
                raise ReviewError("Git could not apply changes. Review the working tree:\n" + applied.stderr.decode(errors="replace"), 409)
            proposal.update(status="applied", applied=timestamp(), revision=proposal["revision"] + 1)
            self._save(proposal, "apply")
            return proposal

    def undo(self, proposal_id: str, revision: int) -> dict:
        with self.lock:
            if not self.allow_write:
                raise ReviewError("Repository is read-only.", 403)
            proposal = self.get(proposal_id)
            if proposal["status"] != "applied" or proposal["revision"] != revision:
                raise ReviewError("Only the current applied proposal can be undone.", 409)
            after = proposal["recovery_after"]
            changed_files = [f for f in proposal["files"] if f["before"] != after[f["path"]]]
            for file in changed_files:
                if self.repo.read_optional(file["path"], binary=file.get("kind") == "binary") != after[file["path"]]:
                    raise ReviewError(f"{file['path']} changed after applying. Undo would overwrite newer work.", 409)
                if file.get("operation") == "create" and self.repo.file_mode(file["path"]) != file["file_mode"]:
                    raise ReviewError(f"{file['path']} permissions changed after applying. Undo would remove newer work.", 409)
            patch = git_patch({f["path"]: (after[f["path"]], f["before"]) for f in changed_files},
                              {f["path"]: f.get("file_mode", "100644") for f in changed_files},
                              {f["path"] for f in changed_files if f.get("kind") == "binary"})
            checked = run_git(self.repo.root, "apply", "--check", "--whitespace=nowarn", "-", patch=patch)
            if checked.returncode:
                raise ReviewError(checked.stderr.decode(errors="replace"), 409)
            proposal["status"] = "undoing"
            self._save(proposal, "undo-start")
            result = run_git(self.repo.root, "apply", "--whitespace=nowarn", "-", patch=patch)
            if result.returncode:
                proposal["status"] = "applied"
                self._save(proposal, "undo-failed")
                raise ReviewError(result.stderr.decode(errors="replace"), 409)
            proposal.update(status="undone", revision=proposal["revision"] + 1)
            self._save(proposal, "undo")
            return proposal

    def recover(self):
        """Classify an interrupted apply without ever guessing or overwriting files."""
        with self.lock:
            reader = Repository(self.repo.root, "code")
            for summary in self.list():
                proposal = self.get(summary["id"])
                status = proposal["status"]
                if status not in {"applying", "undoing"}:
                    continue
                try:
                    current = {f["path"]: reader.read_optional(f["path"], binary=f.get("kind") == "binary") for f in proposal["files"]}
                    before = {f["path"]: f["before"] for f in proposal["files"]}
                    after = proposal["recovery_after"]
                    if current == after:
                        proposal["status"] = "applied"
                    elif current == before:
                        proposal["status"] = "reviewing" if status == "applying" else "undone"
                    else:
                        proposal["status"] = "recovery-needed"
                except ReviewError:
                    proposal["status"] = "recovery-needed"
                proposal["revision"] += 1
                self._save(proposal, "recovered", proposal["status"])

    def events(self) -> list[dict]:
        with self.lock:
            return [{"time": t, "proposal": p, "action": a, "detail": d}
                    for t, p, a, d in self.db.execute(
                        "SELECT time, proposal, action, detail FROM events ORDER BY id DESC LIMIT 100")]
