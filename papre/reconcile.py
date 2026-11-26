"""Prepare per-file patch reconciliation against current source; never write source."""
from __future__ import annotations

import bisect
import base64
import json
from pathlib import Path
import re
import tempfile

from .core import MAX_SOURCE, MAX_MEDIA, ReviewError, digest, run_git, media_type, content_bytes

CONFLICT = re.compile(r"(?m)^<<<<<<< Working tree.*\n")


def conflict(identifier, current, base, incoming):
    def line(text):
        return text + ("\n" if text and not text.endswith("\n") else "")
    return (f"<<<<<<< Working tree [{identifier}]\n" + line(current)
            + f"||||||| Patch base [{identifier}]\n" + line(base) + "=======\n"
            + line(incoming) + f">>>>>>> Patch update [{identifier}]\n")


def merge_text(store, current, base, incoming, identifier):
    with tempfile.TemporaryDirectory(prefix="merge-", dir=store.state) as folder:
        root = Path(folder)
        for name, text in [("current", current), ("base", base), ("incoming", incoming)]:
            (root / name).write_bytes(text.encode())
        result = run_git(root, "merge-file", "--diff3", "-p", "-L", f"Working tree [{identifier}]",
                         "-L", f"Patch base [{identifier}]", "-L", f"Patch update [{identifier}]",
                         "current", "base", "incoming")
        if result.returncode < 0 or result.returncode > 127:
            raise ReviewError("Git could not prepare the merge: " + result.stderr.decode(errors="replace"))
        return result.stdout.decode("utf-8")


def diff_hunks(text):
    hunks, path, active, old_path = [], None, None, None
    for line in text.splitlines(keepends=True):
        if line.startswith(("diff --git ", "--- ", "+++ ")):
            active = None
            if line.startswith("--- "):
                old_path = line[4:].rstrip("\n").split("\t", 1)[0]
            if line.startswith("+++ "):
                target = line[4:].rstrip("\n").split("\t", 1)[0]
                path = old_path[2:] if target == "/dev/null" and old_path else target[2:]
        elif line.startswith("@@ "):
            match = re.match(r"@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@", line)
            if not match or path is None:
                raise ReviewError("Cannot reconcile this diff hunk.")
            active = {"id": f"h{len(hunks)}", "path": path, "line": max(0, int(match[1]) - 1), "old": [], "new": []}
            hunks.append(active)
        elif active is not None:
            if line.startswith("\\ No newline at end of file"):
                for side in active["last"]:
                    active[side][-1] = active[side][-1].removesuffix("\n")
            elif line[:1] in {" ", "+", "-"}:
                sides = ["old", "new"] if line[0] == " " else ["old"] if line[0] == "-" else ["new"]
                for side in sides:
                    active[side].append(line[1:])
                active["last"] = sides
    return hunks


def occurrences(text, needle, partial=False):
    if not needle:
        return []
    starts, offset = [0], 0
    for line in text.splitlines(keepends=True):
        offset += len(line)
        starts.append(offset)
    found, cursor = [], 0
    while len(found) < 200:
        position = text.find(needle, cursor)
        if position < 0:
            break
        start = bisect.bisect_left(starts, position)
        if partial:
            found.append(bisect.bisect_right(starts, position) - 1)
        elif start < len(starts) and starts[start] == position and position + len(needle) in starts:
            found.append(start)
        cursor = position + 1
    return found


def _parse_payload(store, payload):
    stripped = payload.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        stripped = "\n".join(stripped.splitlines()[1:-1])
    is_json = stripped.startswith("{")
    specs = {}
    if is_json:
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ReviewError("Invalid JSON patch.") from exc
        if not isinstance(data, dict) or not isinstance(data.get("edits"), list) or not 1 <= len(data["edits"]) <= 100:
            raise ReviewError("JSON must contain a nonempty edits array, at most 100 edits.")
        hunks, paths = [], []
        for index, edit in enumerate(data["edits"]):
            if not isinstance(edit, dict) or not all(isinstance(edit.get(key), str) for key in ("path", "search", "replace")) or not edit["search"]:
                raise ReviewError("JSON edits need path, nonempty search, and replacement text.")
            store.repo.path(edit["path"])
            if edit["path"] not in paths:
                paths.append(edit["path"])
            hunks.append({"id": f"h{index}", "path": edit["path"], "line": 0,
                          "old": edit["search"].splitlines(keepends=True), "new": edit["replace"].splitlines(keepends=True)})
    else:
        clean, specs = store.validated_patch(payload)
        paths = list(specs)
        hunks = diff_hunks(clean)
    return is_json, specs, paths, hunks


def _text_file(store, name, specs, hunks, known, incoming_files, is_json, placements):
    current = store.repo.read_optional(name)
    hints = []
    operation = specs.get(name, {}).get("operation", "modify")
    result_exists = True
    if operation in {"create", "delete"}:
        old = known[name]["before"] if name in known else "".join("".join(h["old"]) for h in hunks if h["path"] == name)
        incoming = incoming_files.get(name) if name in known else (
            "".join("".join(h["new"]) for h in hunks if h["path"] == name) if operation == "create" else None)
        result_exists = incoming is not None
        if current is None or current == old or current == incoming:
            result = incoming or ""
        else:
            result = conflict(digest(name)[:12], current, old or "", incoming or "")
        method = "Review the entire file: choose whether it should exist after reconciliation."
    elif current is None:
        if name not in known:
            raise ReviewError(f"{name} no longer exists. A partial modification cannot reconstruct the entire file.")
        result = incoming_files[name]
        operation = "create"
        method = "The file is absent; the saved review provides its complete proposed content."
    elif name in known:
        result = merge_text(store, current, known[name]["before"], incoming_files[name], digest(name)[:12])
        method = "Three-way merge using the saved review baseline."
    else:
        lines = current.splitlines(keepends=True)
        regions = []
        for hunk in (h for h in hunks if h["path"] == name):
            old, new = "".join(hunk["old"]), "".join(hunk["new"])
            matches = occurrences(current, old, partial=is_json)
            chosen = placements.get(hunk["id"])
            confirmed = chosen is not None or len(matches) == 1
            if chosen is not None:
                if not isinstance(chosen, dict) or any(type(chosen.get(k)) is not int for k in ("start", "end")):
                    raise ReviewError("Choose integer start/end lines for this hunk.")
                start, end = chosen["start"], chosen["end"]
                if not 0 <= start <= end <= len(lines):
                    raise ReviewError("The selected target range is outside the current file.")
            else:
                start = matches[0] if len(matches) == 1 else min(hunk["line"], len(lines))
                end = min(len(lines), start + len(hunk["old"]))
            segment = "".join(lines[start:end])
            exact = segment == old
            if is_json and segment.count(old) == 1:
                new, old, exact = segment.replace(old, new, 1), segment, True
            if new and end < len(lines) and not new.endswith("\n"):
                new += "\n"
            update = new if exact and confirmed else conflict(hunk["id"], segment, old, new)
            regions.append((start, end, update))
            hints.append({"id": hunk["id"], "old": old, "incoming": new, "original_line": hunk["line"] + 1,
                          "start": start, "end": end, "candidates": [line + 1 for line in matches],
                          "confirmed": confirmed, "exact": exact})
        regions.sort(key=lambda region: (region[0], region[1]))
        parts, cursor = [], 0
        for start, end, update in regions:
            if start < cursor:
                raise ReviewError("Selected target regions overlap. Choose separate ranges for each hunk.")
            parts.extend(["".join(lines[cursor:start]), update])
            cursor = end
        parts.append("".join(lines[cursor:]))
        result = "".join(parts)
        method = "Matched patch context against the current file; confirm ambiguous or missing anchors."
    return {"path": name, "current": current or "", "current_exists": current is not None,
                      "base_digest": digest(current) if current is not None else None, "result": result,
                      "result_exists": result_exists, "operation": operation,
                      "file_mode": specs.get(name, {}).get("mode") or store.repo.file_mode(name),
                      "method": method, "hunks": hints, "conflicts": len(CONFLICT.findall(result))}


def _binary_file(store, payload, name, spec, known, incoming_files):
    path = store.repo.path(name)
    if path.exists() and (not path.is_file() or path.stat().st_size > MAX_MEDIA):
        raise ReviewError('The current file is not a regular file up to 16 MB.')
    current = base64.b64encode(path.read_bytes()).decode('ascii') if path.exists() else None
    operation = spec.get('operation', 'modify')
    kind = 'media' if media_type(name) else 'binary'
    old = known[name]['before'] if name in known else None
    incoming, available, safe, issue = None, True, False, ''
    try:
        if name in known:
            incoming = incoming_files[name]
            safe = current == old
        elif operation == 'delete':
            old = store.patch_file(payload, name, reverse=True)['content']
            safe = current is None or current == old
        elif operation == 'create':
            incoming = store.patch_file(payload, name)['content']
            safe = current is None
        else:
            incoming = store.patch_file(payload, name, base=current)['content']
            safe = True
    except ReviewError as exc:
        issue = str(exc)
        # A deletion can still be chosen explicitly without reconstructing its old blob.
        available = operation == 'delete'
    same = available and current == incoming
    resolution = 'current' if same else 'incoming' if safe and available else None
    if not issue and resolution is None:
        issue = 'The current file differs from the patch baseline. Choose which complete file to keep.'
    if not available:
        issue = 'The incoming file cannot be reconstructed from this patch and current source. Keep this file unchanged to continue with the other changes. ' + issue
    return {'path': name, 'kind': kind, 'mime': media_type(name) or 'application/octet-stream',
            'current': current or '', 'current_exists': current is not None,
            'base_digest': digest(current) if current is not None else None,
            'incoming': incoming, 'incoming_available': available, 'incoming_exists': available and incoming is not None,
            'incoming_digest': digest(incoming) if incoming is not None else None,
            'size_current': len(content_bytes(name, current, kind == 'binary')) if current is not None else 0,
            'size_incoming': len(content_bytes(name, incoming, kind == 'binary')) if incoming is not None else 0,
            'result': (incoming or '') if resolution == 'incoming' else (current or ''),
            'result_exists': incoming is not None if resolution == 'incoming' else current is not None,
            'operation': operation, 'file_mode': store.repo.file_mode(name) if current is not None else spec.get('mode') or '100644',
            'method': 'Already matches the patch; no file change is needed.' if same else 'Choose the current file or the complete incoming file.',
            'hunks': [], 'conflicts': 0, 'resolution': resolution, 'needs_choice': resolution is None, 'issue': issue}


def _blocked_text(store, name, spec, error):
    path = store.repo.path(name)
    try:
        current = store.repo.read_optional(name)
        checksum = digest(current) if current is not None else None
    except ReviewError:
        current = ''
        stat = path.stat() if path.exists() else None
        checksum = digest(json.dumps([stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino])) if stat else None
    return {'path': name, 'kind': 'text', 'current': current or '', 'current_exists': path.exists(),
            'base_digest': checksum, 'result': current or '', 'result_exists': path.exists(),
            'operation': spec.get('operation', 'modify'), 'file_mode': store.repo.file_mode(name),
            'method': 'This file could not be reconciled automatically. Keep it unchanged to continue with the other files.',
            'issue': str(error), 'blocked': True, 'resolution': None, 'needs_choice': True, 'hunks': [], 'conflicts': 0}


def prepare(store, payload, proposal=None, placements=None):
    placements = {} if placements is None else placements
    if not isinstance(placements, dict):
        raise ReviewError('Target line selections must be an object.')
    is_json, specs, paths, hunks = _parse_payload(store, payload)
    if not set(placements) <= {h['id'] for h in hunks}:
        raise ReviewError('Unknown patch hunk in target selection.')
    known = {file['path']: file for file in proposal['files']} if proposal else {}
    incoming = store.render(proposal, 'all' if store.counts(proposal)['pending'] else 'accepted') if proposal else {}
    files, text_total, binary_total = [], 0, 0
    for name in paths:
        spec = specs.get(name, {})
        try:
            if media_type(name) or spec.get('binary') or known.get(name, {}).get('kind') in {'media', 'binary'}:
                file = _binary_file(store, payload, name, spec, known, incoming)
            else:
                file = _text_file(store, name, specs, hunks, known, incoming, is_json, placements)
                file.update(kind='text', resolution='edited', needs_choice=False)
        except ReviewError as exc:
            if any(h['path'] == name and h['id'] in placements for h in hunks):
                raise
            file = _blocked_text(store, name, spec, exc)
        if file['kind'] == 'text':
            text_total += len(file['current'].encode()) + len(file['result'].encode())
        else:
            binary_total += len(file['current']) + len(file.get('incoming') or '')
        if text_total > 16 * MAX_SOURCE or binary_total > 96 * 1024 * 1024:
            raise ReviewError('Reconciliation context is too large. Split this patch into smaller reviews.')
        files.append(file)
    return files
