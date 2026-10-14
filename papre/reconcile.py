"""Prepare explicit patch reconciliation against current text; never write source."""
from __future__ import annotations

import bisect
import json
from pathlib import Path
import re
import tempfile

from .core import MAX_SOURCE, ReviewError, digest, run_git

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
    hunks, path, active = [], None, None
    for line in text.splitlines(keepends=True):
        if line.startswith(("diff --git ", "--- ", "+++ ")):
            active = None
            if line.startswith("+++ "):
                path = line[4:].rstrip("\n").split("\t", 1)[0][2:]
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
    if not hunks:
        raise ReviewError("No diff hunks to reconcile.")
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


def prepare(store, payload, proposal=None, placements=None):
    placements = {} if placements is None else placements
    if not isinstance(placements, dict):
        raise ReviewError("Target line selections must be an object.")
    stripped = payload.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        stripped = "\n".join(stripped.splitlines()[1:-1])
    is_json = stripped.startswith("{")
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
        clean, paths = store.validated_patch(payload)
        hunks = diff_hunks(clean)
    known = {file["path"]: file for file in proposal["files"]} if proposal else {}
    incoming_files = store.render(proposal, "all" if store.counts(proposal)["pending"] else "accepted") if proposal else {}
    ids = {hunk["id"] for hunk in hunks}
    if not set(placements) <= ids:
        raise ReviewError("Unknown patch hunk in target selection.")
    files, total = [], 0
    for name in paths:
        current = store.repo.read(name)
        hints = []
        if name in known:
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
        total += len(current.encode()) + len(result.encode())
        if total > 16 * MAX_SOURCE:
            raise ReviewError("Reconciliation context exceeds 32 MB. Split this patch into smaller reviews.")
        files.append({"path": name, "current": current, "base_digest": digest(current), "result": result,
                      "method": method, "hunks": hints, "conflicts": len(CONFLICT.findall(result))})
    return files
