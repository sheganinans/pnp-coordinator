"""Render one worker brief from a private desk receipt and a local upstream snapshot."""

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
from time import monotonic


OUTSIDE = "lean/PEqualNP/Outside/"
STEM = r"L_[a-z0-9_]{1,160}"
UUID = re.compile(r"(?i)[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Don't let ubiquitous imports, binder names, or elementary types select an exemplar.
STOP = set("""theorem lemma by fun forall exists let have show from in if then else
    match with true false True False Prop Type Nat Int Bool Fin List Set Finset
    PEqualNP Mathlib OfNat ofNat Decidable decide""".split())
COMMON = set("val card size length mem univ map filter true false eval getD".split())
IDENT = re.compile(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*")
NUMERAL = re.compile(r"(?<![\w.'#])\d+(?![\w.'])")


def family_signature(text):
    # This is deliberately a lexical hint, not a Lean parser. Do not
    # wildcard quoted data, comments, dotted literals, or identifier suffixes.
    if any(marker in text for marker in ('"', "`", "/-", "--", "«")):
        return None
    text = " ".join(text.split())
    # Ignore one balanced outer grouping around a standalone negation's body.
    if text.startswith(("¬ (", "¬(")) and text.endswith(")"):
        body = text[text.index("(") + 1:-1]
        depth = 0
        for ch in body:
            depth += (ch == "(") - (ch == ")")
            if depth < 0:
                break
        if depth == 0:
            text = "¬ " + body.strip()
    shape, count = NUMERAL.subn("#", text)
    return shape if count else None


class BriefError(ValueError):
    pass


class _SelectFrontierNote(argparse.Action):
    def __call__(self, parser, namespace, value, option_string=None):
        selected = getattr(namespace, self.dest)
        if len(selected) == 3:
            raise argparse.ArgumentError(self, "select at most three reviewed notes")
        if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
            raise argparse.ArgumentError(self, "expected a positive decimal SQLite note ID")
        setattr(namespace, self.dest, (*selected, int(value)))


def add_frontier_note_argument(parser):
    parser.add_argument("--frontier-note", action=_SelectFrontierNote, default=(), metavar="ID",
                        help="include a reviewed frontier note by numeric ID (repeat up to three times)")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def clip(text, limit):
    return text if len(text) <= limit else text[:limit] + "\n[… truncated]"


def fence(text, language=""):
    # A selected note cannot close the fence and introduce worker instructions.
    ticks = "`" * max(3, 1 + max(map(len, re.findall(r"`+", text)), default=0))
    return ticks + language + "\n" + text + ("" if text.endswith("\n") else "\n") + ticks


def receipt_mode(gap):
    """Translate the desk's ordinary receipt label, not lease terms or theorem polarity."""
    kind = gap.get("kind", "check")
    return "check" if kind == "prove" else kind


def receipt_fields(path, *, value_filename=None, confirm_refute=False):
    raw = path.read_bytes()
    receipt = json.loads(raw)
    gap, secret = _receipt_fields(receipt, value_filename=value_filename)
    if receipt["gap"].get("kind") == "search":
        raise BriefError("explicit search requires the coordinator's exact witness binding")
    return (_as_written(raw, gap) if confirm_refute else gap), secret


def _as_written(raw, gap):
    if gap.get("kind") != "refute":
        return gap
    from _upstream_controls import observe_refute

    if observe_refute(raw).mode != "check":
        raise BriefError("authoritative refute mode conflicts with the as-written rule")
    return {**gap, "kind": "check", "reductions": False}


def _receipt_fields(receipt, *, value_filename=None):
    if not isinstance(receipt, dict) or not isinstance(receipt.get("lease"), dict):
        raise BriefError("expected a private {gap, lease} receipt")
    secret = receipt["lease"].get("id")
    gap = receipt.get("gap")
    if not isinstance(secret, str) or not secret.strip() or not isinstance(gap, dict):
        raise BriefError("missing lease ID or gap in receipt")
    if not isinstance(gap.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", gap["id"]):
        raise BriefError("invalid gap ID")
    if gap.get("kind") == "value":
        import value_grant

        if receipt.get("shard") is not None or receipt.get("shards") is not None or gap.get("shard_spec"):
            raise BriefError("value grants do not support search shards")
        try:
            value_grant.validate(gap)
            if value_filename is not None:
                gap = value_grant.instantiate(gap, value_filename)
        except ValueError as exc:
            raise BriefError(str(exc)) from None
        return gap, secret
    if value_filename is not None:
        raise BriefError("candidate value basename requires a value receipt")
    module = gap.get("module")
    if not isinstance(module, str) or not re.fullmatch(r"PEqualNP\.Outside\." + STEM, module):
        raise BriefError("missing or invalid posted theorem module")
    if gap.get("file") != "lean/" + module.replace(".", "/") + ".lean":
        raise BriefError("posted module and canonical filename do not agree")
    if module.rsplit(".", 1)[1] != gap["id"].replace("-", "_") or not re.fullmatch(r"L-[a-z0-9]+(?:-[a-z0-9]+)+", gap["id"]):
        raise BriefError("gap ID does not match its theorem")
    kind = receipt_mode(gap)
    shard, count, spec = receipt.get("shard"), receipt.get("shards"), gap.get("shard_spec")
    search = kind == "search" or shard is not None or count is not None or bool(spec)
    if search:
        if (kind not in ("check", "search") or type(shard) is not int or type(count) is not int
                or count <= 0 or not 0 <= shard <= count or not isinstance(spec, str) or not spec.strip()
                or len(spec) > 8192 or "\0" in spec):
            raise BriefError("incomplete or unsupported search assignment; reconcile before dispatch")
        if secret in spec:
            raise BriefError("search assignment contains private receipt data")
        gap = {**gap, "kind": "check", "search_assignment": {
            "shard": shard, "shards": count, "specification": spec}}
    elif kind not in ("check", "refute"):
        raise BriefError("unrecognized checker mode")
    elif gap.get("kind") == "prove":
        gap = {**gap, "kind": kind}
    if not isinstance(gap.get("statement"), str) or not gap["statement"].strip():
        raise BriefError("missing posted Lean statement")
    imports = gap.get("imports")
    if not isinstance(imports, list) or len(imports) > 64 or not all(
        isinstance(item, str) and len(item) <= 192
        and re.fullmatch(r"[A-Za-z_][\w']*(?:\.[A-Za-z_][\w']*)*", item) for item in imports
    ):
        raise BriefError("missing or invalid posted import list")
    return gap, secret


def only_core_imports(imports):
    """Outside files are not needed in the working tree for these imports."""
    # LinkN2 is a base-library module; the upstream guard refuses base -> Outside imports.
    return all(name in ("Mathlib", "PEqualNP.Defs", "PEqualNP.Library.LRAT.LinkN2")
               or name.startswith(("Mathlib.", "PEqualNP.Defs.")) for name in imports)


@dataclass
class Example:
    path: str
    line: int
    terms: set[str]
    numbers: set[str]
    same_text: bool
    family: str | None


def terms(text):
    binders = {word for group in re.findall(r"[(⦃{∀∃]\s*([\w' ]+)\s*:", text) for word in group.split()}
    names = {m.rsplit(".", 1)[-1] for m in IDENT.findall(text)}
    return {name for name in names - STOP - binders if len(name) >= 3 and not re.fullmatch(r"[A-Za-z]_?\d+", name)}


def _declaration(path, data):
    # Cache only the accepted declaration, never the grant or full proof body.
    name = path.removeprefix("lean/").removesuffix(".lean").replace("/", ".").encode()
    decl = re.search(rb"(?m)^theorem[ \t]+" + re.escape(name) + rb"(?=[\s:({])", data)
    if not decl:
        return None
    tail = data[decl.end():]
    end = re.search(rb":=\s*by\b", tail) or re.search(rb":=", tail)
    if not end:
        return None
    signature = tail[:end.start()].strip().removeprefix(b":").decode("utf-8", errors="replace")
    return 1 + data.count(b"\n", 0, decl.start()), signature


def _example(path, line, signature, posted):
    return Example(path, line, terms(signature),
                   set(re.findall(r"\b\d+\b", signature)), " ".join(signature.split()) == posted,
                   family_signature(signature))


DECLARATIONS = """CREATE TABLE IF NOT EXISTS declaration_v1 (
    path TEXT PRIMARY KEY, blob BLOB NOT NULL, line INTEGER, signature TEXT) WITHOUT ROWID"""


@contextmanager
def _declaration_index(path):
    db = None
    try:
        if path is not None:
            try:
                db = sqlite3.connect(path, timeout=0)
                db.execute("PRAGMA journal_mode=WAL")
                db.execute(DECLARATIONS)
                db.execute("BEGIN")
            except sqlite3.Error:
                if db is not None:
                    db.close()
                db = None
        yield db
    finally:
        if db is not None:
            db.close()


def snapshot(checkout, ref, gap, note_paths=(), *, declaration_cache=None):
    # Read only Git objects; disable promisor fetching and replacement refs even in partial clones.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1")
    git = ["git", "-C", str(checkout)]

    def run(args, error):
        proc = subprocess.run(git + args, env=env, capture_output=True)
        if proc.returncode:
            raise BriefError(error)
        return proc.stdout

    if not ref or ":" in ref or "^{" in ref:
        raise BriefError("supply a local ref or commit, not a revision search")
    commit = run(["rev-parse", "--verify", "--end-of-options", ref + "^{commit}"],
                 "cannot resolve --ref to a local commit in --checkout").decode("ascii").strip()
    tree = run(["ls-tree", "-rz", "--full-tree", commit, "--", OUTSIDE],
               "cannot read pinned proof tree locally")
    if gap.get("kind") == "value":
        import value_grant

        already_present = value_grant.accepted_path(gap, checkout, commit, env=env) is not None
        posted = " ".join(gap["template"].split())
    else:
        already_present = False
        posted = " ".join(gap["statement"].split())
    examples = []
    note_blobs = {}
    # Reviewed replay semantics can depend on definitions outside the corpus.
    extra = sorted(path for path in note_paths if not path.startswith(OUTSIDE))
    if extra:
        for entry in run(["ls-tree", "-rz", "--full-tree", commit, "--", *extra],
                         "cannot read pinned definition anchors").split(b"\0"):
            if entry:
                meta, filename = entry.split(b"\t", 1)
                mode, kind, oid = meta.split()
                if kind == b"blob" and mode == b"100644":
                    note_blobs[os.fsdecode(filename)] = oid.decode("ascii")
    new_rows = []
    with (_declaration_index(declaration_cache) as index,
          subprocess.Popen(git + ["cat-file", "--batch-command"], env=env, stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc):
        assert proc.stdin is not None and proc.stdout is not None
        try:
            for entry in tree.split(b"\0"):
                if not entry:
                    continue
                meta, filename = entry.split(b"\t", 1)
                path = os.fsdecode(filename)
                mode, kind, oid = meta.split()
                if path in note_paths and kind == b"blob" and mode in (b"100644", b"100755"):
                    note_blobs[path] = oid.decode("ascii")
                if path == gap.get("file"):
                    already_present = True
                    continue
                if mode != b"100644" or kind != b"blob" or not re.fullmatch(OUTSIDE + STEM + r"\.lean", path):
                    continue
                stored = None
                if index is not None:
                    try:
                        stored = index.execute("SELECT line,signature FROM declaration_v1 WHERE path=? AND blob=?",
                                               (path, oid)).fetchone()
                    except sqlite3.Error:
                        index = None  # Recompute from accepted Git if the non-authoritative cache is unavailable.
                # Keep local availability checks on hits without inflating proof bodies.
                proc.stdin.write((b"contents " if stored is None else b"info ") + oid + b"\n")
                proc.stdin.flush()
                header = proc.stdout.readline().split()
                if len(header) != 3 or header[:2] != [oid, b"blob"]:
                    raise BriefError("pinned proof blob unavailable locally; no network fallback")
                if stored is None:
                    data = proc.stdout.read(int(header[2]))
                    if proc.stdout.read(1) != b"\n":
                        raise BriefError("incomplete pinned proof blob")
                    stored = _declaration(path, data) or (None, None)
                    if index is not None:
                        new_rows.append((path, oid, *stored))
                line, signature = stored
                if line is not None:
                    examples.append(_example(path, line, signature, posted))
        finally:
            proc.stdin.close()
        if proc.wait() != 0:
            raise BriefError("cannot read pinned proof corpus")
        if index is not None and new_rows:
            index.rollback()  # Release the read snapshot before the short bulk update.
            try:
                with index:
                    index.executemany("INSERT OR REPLACE INTO declaration_v1 VALUES (?,?,?,?)", new_rows)
            except sqlite3.Error:
                pass  # The exact pinned brief is already derived; don't wait on the cache.
    return commit, already_present, examples, note_blobs


def leads(examples, statement):
    if not examples:
        return []
    wanted = terms(statement)
    numbers = set(re.findall(r"\b\d+\b", statement))
    family = family_signature(statement)
    count = len(examples)
    average_length = sum(len(item.terms) for item in examples) / count or 1.0
    freq = Counter(term for item in examples for term in item.terms if term in wanted)
    idf = {term: math.log((count + 1) / (n + 0.5)) for term, n in freq.items()}
    k1, b = 1.2, 0.75

    def candidates():
        for item in examples:
            shared = wanted & item.terms
            same_family = family is not None and item.family == family
            if not (item.same_text or same_family or shared - COMMON):
                continue
            # The declaration index uses unique identifiers, so term frequency is binary.
            norm = k1 * (1 - b + b * len(item.terms) / average_length)
            score = math.fsum(idf[term] for term in shared) * (k1 + 1) / (1 + norm)
            numeric = len(numbers & item.numbers) / max(1, len(numbers | item.numbers))
            key = (not item.same_text, -score, not same_family, -numeric, item.path, item.line)
            yield key, item, same_family, shared

    result = []
    for _, item, same_family, shared in heapq.nsmallest(5, candidates(), key=lambda row: row[0]):
        if item.same_text:
            why = "same whitespace-normalized statement text"
        elif same_family:
            why = "same declaration shape with different numeric parameters"
        else:
            reasons = sorted(shared, key=lambda term: (-idf[term], term))[:5]
            why = "shared names: " + ", ".join(reasons)
        result.append(f"- `{item.path}:{item.line}` — {clip(why, 160)}")
    return result


@dataclass(frozen=True)
class _FrontierNote:
    title: str
    text: str
    anchors: tuple[tuple[str, str, str], ...]


def _reviewed_notes(ids, secret, gap, statement_sha, *, automatic, root=None):
    # The frontier writer imports this module. Neither that import nor the
    # journal is needed to validate the receipt or build a proof.
    from contextlib import closing
    import sqlite3
    from frontier import DEFAULT, SHA, sources

    selected, auto, pin = {}, (), None
    bounds = ("length(CAST(n.title AS BLOB))<=560 AND length(CAST(n.text AS BLOB))<=8192 "
              "AND length(CAST(n.evidence AS BLOB))<=8192")
    newer = ("EXISTS (SELECT 1 FROM proof_card newer WHERE newer.gap=c.gap "
             "AND newer.method=c.method AND newer.note>c.note)")
    try:
        path = (DEFAULT if root is None else root) / "frontier.sqlite3"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            db.execute("BEGIN")
            has_cards = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='proof_card'").fetchone() is not None
            rows = []
            if ids:
                placeholders = ",".join("?" for _ in ids)
                card_filter = (
                    " AND NOT EXISTS (SELECT 1 FROM proof_card c WHERE c.note=n.id "
                    f"AND (c.gap<>? OR c.statement_sha<>? OR {newer}))" if has_cards else ""
                )
                rows.extend(db.execute(
                    f"SELECT n.id,n.title,n.text,n.evidence FROM note n WHERE n.id IN ({placeholders}) "
                    f"AND {bounds}" + card_filter, (*ids, gap, statement_sha) if has_cards else ids))
            if automatic:
                state = db.execute("SELECT value FROM state WHERE name='accepted_tip'").fetchone()
                candidate = json.loads(state[0]) if state else None
                if isinstance(candidate, str) and candidate != "0" * 40 and SHA.fullmatch(candidate):
                    pin = candidate
                if has_cards and pin is not None:
                    candidates = db.execute(
                        "SELECT n.id,n.title,n.text,n.evidence FROM proof_card c JOIN note n ON n.id=c.note "
                        f"WHERE c.gap=? AND c.statement_sha=? AND NOT {newer} AND {bounds} "
                        "ORDER BY c.note DESC LIMIT 12", (gap, statement_sha)).fetchall()
                    auto = tuple(row[0] for row in candidates if row[0] not in ids)
                    rows.extend(row for row in candidates if row[0] not in ids)
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        return selected, (), None

    for note_id, title, text, encoded in rows:
        if not all(isinstance(value, str) and value.strip() for value in (title, text, encoded)):
            continue
        rendered = title + "\n\n" + text
        if len(rendered.encode("utf-8")) > 3072 or secret in rendered or UUID.search(rendered) or CONTROL.search(rendered):
            continue
        try:
            evidence = json.loads(encoded)
        except (ValueError, RecursionError):
            continue
        if not isinstance(evidence, list) or not 1 <= len(evidence) <= 8:
            continue
        anchors = []
        for entry in evidence:
            if not isinstance(entry, dict) or entry.get("kind") != "accepted":
                break
            pin, path, blob = (entry.get(key) for key in ("tip", "path", "blob"))
            if (not all(isinstance(oid, str) and oid != "0" * 40 and SHA.fullmatch(oid) for oid in (pin, blob))
                    or not isinstance(path, str) or not sources.is_proof_path(path)):
                break
            anchors.append((pin, path, blob))
        else:
            # Free-form notes can mix claims from multiple sources. Do not
            # drop an advisory citation and then present the prose as accepted-backed.
            selected[note_id] = _FrontierNote(title, text, tuple(dict.fromkeys(anchors)))
    return selected, auto, pin


def _allows_automatic_cards(gap):
    return (gap.get("kind", "check") == "check" and "search_assignment" not in gap
            and only_core_imports(gap["imports"]))


def _compatible_cards(checkout, commit, ids, notes, blobs, limit):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1")
    deadline = monotonic() + 0.75
    model_matches = {commit: True}
    selected = []
    for ident in ids:
        note = notes.get(ident)
        if note is None or any(blobs.get(path) != blob for _, path, blob in note.anchors):
            continue
        try:
            for anchor, _, _ in note.anchors:
                if anchor not in model_matches:
                    # Reject changed local definitions, Lean toolchain, or dependencies.
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    model_matches[anchor] = subprocess.run(
                        ["git", "-C", str(checkout), "diff", "--quiet", "--no-ext-diff", anchor, commit,
                         "--", "lean", ":(exclude)lean/PEqualNP/Outside"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, timeout=remaining,
                    ).returncode == 0
                if not model_matches[anchor]:
                    break
            else:
                selected.append(ident)
                if len(selected) == limit:
                    break
        except (OSError, subprocess.TimeoutExpired):
            return selected, False
    return selected, True


def _automatic_frontier_section(checkout, commit, pin, ids, notes, blobs, limit):
    section = ["## Reviewed Frontier at preparation"]
    if pin is None:
        return [*section, "Local reviewed snapshot unavailable. Continue without it."]
    section.append(f"Reviewed snapshot: `{pin}`. Proof pin: `{commit}`. "
                   "These notes are advisory; recheck their applicability and limits.")
    selected, complete = _compatible_cards(checkout, commit, ids, notes, blobs, limit)
    if not complete:
        section.append("Optional model comparison unavailable; no unchecked note was added.")
    if selected:
        section.extend(_frontier_section(selected, notes, blobs)[1:])
    else:
        section.append("No compatible reviewed card was selected for this exact statement.")
    return section


def _frontier_section(ids, notes, blobs):
    sections = [
        "## Operator-selected reviewed frontier notes",
        "Reference only: these are transfer leads, not proofs or additional lease hypotheses. "
        "Recheck the first applicability premise and scope against the posted statement. "
        "Matching source bytes at this proof pin do not verify the argument or its dependencies.",
    ]
    for note_id in ids:
        note = notes.get(note_id)
        if note is None:
            sections.append(f"- Frontier note {note_id}: unavailable (no eligible local reviewed note).")
            continue
        if any(blobs.get(path) != blob for _, path, blob in note.anchors):
            sections.append(f"- Frontier note {note_id}: unavailable (source missing or changed at this proof pin).")
            continue
        anchors = "\n".join(f"- Accepted pin `{pin}`; path `{path}`; blob `{blob}`."
                            for pin, path, blob in note.anchors)
        sections.extend([f"### Frontier note {note_id}\n{anchors}", fence(note.title + "\n\n" + note.text)])
    return sections


def _value_target(gap, commit, statement_sha, *, present):
    basename_form = gap["file_form"].rsplit("/", 1)[1]
    module_form = "PEqualNP.Outside." + basename_form.removesuffix(".lean")
    sections = [
        f"Canonical file form: `{gap['file_form']}` (no file assigned until k is chosen).",
        f"Module and theorem form: `{module_form}`.",
        "## Posted template (verbatim)",
        fence(gap["template"], "lean"),
        "Template SHA-256 (UTF-8): `" + statement_sha + "`.",
        f"Replace all {gap['value_holes']} occurrences of `@@VALUE@@` with the same plain decimal k "
        f"from 0 through {gap['value_max']} inclusive (no leading zero except `0`). "
        "Do not otherwise change the statement. The upstream goal is the least k for which the "
        "statement holds. The range is only a bound, not evidence of optimality; a proof at one k "
        "does not rule out smaller values.",
    ]
    if not present:
        sections.extend([
            "## Value proof and submission",
            f"Replace `<k>` in `{basename_form}` by the same numeral. Put the complete Lean proof "
            f"in that file in scratch, with helpers inside `namespace {module_form}` … `end {module_form}` "
            f"after substitution, and put the fully qualified `theorem {module_form}` last at top level.",
            f"For a diagnostic, copy that candidate to its canonical path under the assigned `tree/` "
            f"at `{commit}`. Use the handoff's `proof.sh` with `PNP_TREE=\"$RUN/tree\"` and `build +MODULE`, "
            "replacing `MODULE` with the derived module. This is not submission verification.",
            "Call the scoped `submit` with `filename` equal to the canonical scratch basename (no directories) "
            "and `sha256` equal to the hash of that file's exact bytes. Submit one file, not a set of alternatives.",
        ])
    for key, label in (("value_max_why", "Posted bound rationale"), ("size_in_words", "Posted size convention"),
                       ("unlocks", "Posted motivation")):
        if text := gap.get(key):
            text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, sort_keys=True)
            sections.append(label + " (advisory):\n" + fence(clip(text, 900)))
    return sections


def brief(args, *, cut=False, search=False):
    # The sandboxed checker imports receipt_fields, not the renderer.
    import pair_promise

    raw = args.receipt.read_bytes()
    receipt = json.loads(raw)
    gap, secret = _receipt_fields(receipt)
    gap = _as_written(raw, gap)
    if cut and (gap.get("reductions") is not True or gap.get("kind") != "check" or "search_assignment" in gap):
        raise BriefError("cut brief requires an exact prepared reduction parent")
    if search and (cut or "search_assignment" not in gap):
        raise BriefError("search witness brief requires an exact prepared shard")
    terms = receipt["lease"].get("terms")
    points = terms.get("points") if isinstance(terms, dict) else None
    points_display = str(points) if type(points) is int and points > 0 else "not posted"
    is_value = gap.get("kind") == "value"
    statement = gap["template"] if is_value else gap["statement"]
    note_ids = () if is_value or cut else tuple(dict.fromkeys(args.frontier_note))
    statement_sha = digest(statement.encode())
    automatic = not cut and len(note_ids) < 3 and _allows_automatic_cards(gap)
    notes, auto_ids, frontier_pin = (_reviewed_notes(note_ids, secret, gap["id"], statement_sha, automatic=automatic)
                                     if note_ids or automatic else ({}, (), None))
    note_paths = {path for note in notes.values() for _, path, _ in note.anchors}
    replay = (pair_promise.match_statement(statement)
              if not cut and gap.get("kind", "check") == "check" and "search_assignment" not in gap
              and "PEqualNP.Defs" in gap["imports"] else None)
    if replay is not None:
        note_paths.update(pair_promise.ANCHORS)
    commit, present, examples, note_blobs = snapshot(
        args.checkout, args.ref, gap, note_paths, declaration_cache=getattr(args, "declaration_cache", None))
    sections = [f"# Proof assignment: {gap['id']}", f"Proof repository snapshot: `{commit}`",
                f"Leased points: {points_display}.",
                "Permitted imports: `Mathlib`, `Mathlib.*`" + "".join(f", `{item}`" for item in gap["imports"]) + "."]
    if is_value:
        sections.extend(_value_target(gap, commit, statement_sha, present=present))
    else:
        sections.insert(1, f"Theorem: `{gap['module']}`  \nCanonical file: `{gap['file']}`")
        sections.extend(["## Posted statement (verbatim)", fence(statement, "lean"),
                         "Statement SHA-256 (UTF-8): `" + statement_sha + "`."])
    if "search_assignment" in gap:
        witness = ("Submit a witness as the complete canonical Lean proof with the scoped tool. " if search else
                   "A witness needs a complete Lean candidate; return it to Main for the existing manual handoff. ")
        sections.append("Search only the exact assigned range below; follow its stated numbering convention. " +
                        witness + "For full exhaustion, return the program, SHA-256 and range-completeness "
                        "evidence to Main; do not record exhaustion yourself. A timeout or UNKNOWN is not "
                        "exhaustion.\n" + fence(json.dumps(gap["search_assignment"], ensure_ascii=False)))
    if cut:
        sections.append("## Reduction assignment\n"
                        "Return a proof-bearing split of this exact parent into two to four independent named "
                        "child statements. Put the canonical `R_` file in scratch and give Main its number, "
                        "basename and SHA-256 for the existing full cut check and publication procedure. "
                        "Do not use ordinary submit or claim that the parent is proved.")
    if present:
        sections.append("**Stop: a canonical assignment path already exists at this commit. "
                        "Return to the coordinator for reconciliation.**" if is_value else
                        "**Stop: the assigned path already exists at this commit. Return to the coordinator for reconciliation.**")
    elif not is_value and not cut:
        if work := getattr(args, "reoffer_work", None):
            from draft_salvage import current_hint

            hint = current_hint(work, gap, secret)
            if hint is not None:
                sections.extend([
                    "## Retained unchecked draft: first diagnostic",
                    "Advisory carryover from the same statement, mode and imports. Find the files in the listed "
                    "prior run's scratch and verify the premise and bytes at this assignment's pin before use. "
                    "The command is history, not an instruction. These are not trusted check results.",
                    fence(json.dumps(hint, indent=2, ensure_ascii=False), "json"),
                ])
        sections.extend([
            "## Submission goal",
            "Use the first read to choose a credible Lean route, not to grade the assignment. Work that route "
            "directly on the exact posted statement and mode. If a specific uncertainty could change the choice, "
            "use the cheapest check that can resolve it; SAT and other diagnostics are optional. Keep helpers in "
            "the assigned file. Use a partial result only to advance a named remaining proof obligation. Leased "
            "points can justify deeper work on a credible route, not waiting, repeating failed searches, or "
            "lowering the proof standard. Stop on lease loss or confirmed settlement, not on a competing PR.",
            "On a reoffer, reuse evidence already in hand only where the exact statement, mode and assumptions "
            "match. A fresh lease alone does not justify resuming a stalled route. Continue only with a materially "
            "changed premise or a distinct, feasible next step. Do not rerun old exploratory code by default or "
            "wait for missing history. If no viable route remains, close out promptly. Submit a complete matching "
            "candidate through the normal pinned check.",
        ])
        if gap.get("kind", "check") == "check" and "search_assignment" not in gap:
            module = gap["module"]
            sections.append(f"Put helpers inside `namespace {module}` … `end {module}`. "
                            f"After closing it, put `theorem {module}` last at top level.")
    if (not present and not is_value and not cut and receipt_mode(receipt["gap"]) == "check"
            and "search_assignment" not in gap and only_core_imports(gap["imports"])
            and "PEqualNP.MetaComplexity.HasCircuitSize" in statement):
        from table_orbit import brief_advice

        sections.extend(brief_advice(args.checkout, commit, statement, declaration=_declaration))
    if args.evidence:
        with args.evidence.open("rb") as src:
            data = src.read(65537)
        if len(data) > 65536:
            raise BriefError("evidence exceeds 64 KiB; select a shorter credential-free note")
        sections.extend(["## Operator-selected prior evidence (not independently verified)",
                         "Source SHA-256: `" + digest(data) + "`.", fence(clip(data.decode("utf-8"), 1800))])
    if note_ids:
        sections.extend(_frontier_section(note_ids, notes, note_blobs))
    if automatic:
        sections.extend(_automatic_frontier_section(args.checkout, commit, frontier_pin, auto_ids,
                                                    notes, note_blobs, min(2, 3 - len(note_ids))))
    sections.extend(["## Optional nearby proof leads",
                     "Up to five leads at the accepted pin, exact text first. Inspect only those that could remove a blocker.",
                     "\n".join(leads(examples, statement)) or "No meaningful declaration match found.",
                     "Before reuse, check the hypotheses and exact theorem. You may port a matching helper into "
                     "the assigned namespace using only posted dependencies; credit its commit and path, keep "
                     "applicable notices, and note adaptations in checker-safe comments.",
                     f"`Outside` may be sparse. Use `git grep -n -e PATTERN {commit} -- lean/PEqualNP/Outside` "
                     f"or `git show {commit}:PATH > \"$SCRATCH/example.lean\"`.",
                     ])
    sections.append("## Desk notes (advisory, not additional hypotheses)")
    for key, label in [("context", "Context"), ("dead", "Reported dead ends"), ("sketch", "Sketch")]:
        value = gap.get(key)
        if value not in (None, "", [], {}):
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
            sections.append(label + ":\n" + fence(clip(text, 900)))
    if not any(gap.get(key) for key in ("context", "dead", "sketch")):
        sections.append("None posted.")
    if not present:
        sections.extend([
            "## Optional delegation",
            ("For hard/open work, consider a specialist for an independent check that could close the proof. "
             if gap.get("level") in ("hard", "open") else "") +
            "Delegate only to resolve a specific blocker. Give the exact hypotheses, mode, pin, scratch and stop "
            "condition. Share relevant checked evidence and its limits. Integrate results yourself; keep tightly "
            "coupled work and the completion tool with you.",
        ])
        search_tools = Path(__file__).resolve().parent / ".workdir" / "search-tools"
        solver_bin = search_tools / "pysat-1.9.dev25-r1" / "bin"
        proof_bin = search_tools / "nix-21a67dc47014" / "bin"
        if replay is not None and all(note_blobs.get(path) == blob for path, blob in pair_promise.ANCHORS.items()):
            script = Path(pair_promise.__file__).resolve()
            command = 'timeout 15s prlimit --as=536870912: -- ' + shlex.join(
                [sys.executable, str(script), *map(str, replay)])
            shared_command = 'timeout 15s prlimit --as=536870912: -- ' + shlex.join(
                [str(solver_bin / "python"), str(script), *map(str, replay), "--shared-dag"])
            sections.extend([
                "## Optional pair-promise witness replay",
                f"Accepted example: `{pair_promise.EXAMPLE}` at the proof pin above. "
                "The posted statement matches its singleton/pair evaluator shape and the pinned definitions match. "
                "Run from assigned scratch if this is a new route for this run:",
                fence(command, "sh"),
                "If formula synthesis misses and a second search is warranted, try bounded shared-DAG synthesis "
                "with the shared SAT Python:",
                fence(shared_command, "sh"),
                "A `witness` includes an explicit Lean circuit and a replay of every ordered pair. "
                "Use the example's proof pattern and submit only the exact Lean-checked candidate. "
                "`no_witness` or a timeout is not a circuit lower bound. ",
                "Do not repeat a retained run with identical inputs and bounds.",
            ])
        sections.extend([
            "## Optional local search tools",
            "Use a solver only when its result could change a concrete proof decision.",
            "Leads and specialists may use these shared tools from scratch without asking Main. "
            "Pass the relevant path and scratch limits to any specialist who needs them. "
            "Do not modify these installations or wait for a missing tool.",
            fence(f"SAT_BIN={shlex.quote(str(solver_bin))}\n"
                  f"PROOF_TOOLS_BIN={shlex.quote(str(proof_bin))}", "sh"),
            "`SAT_BIN`: CaDiCaL and PySAT (CaDiCaL/Glucose). `PROOF_TOOLS_BIN`: "
            "`yosys`/`yosys-abc` for candidate circuits, `z3`/`cvc5` for bit-vector or arithmetic constraints, "
            "nauty `labelg`/`bliss` for graph canonicalization, and `drat-trim`/`lrat-check` for CNF certificates.",
            "Replay synthesized witnesses under the exact gate basis, size rule and posted semantics. "
            "Preserve marked vertices, colors and input roles when reducing graph symmetries.",
            "Run searches in assigned scratch with time, memory and trace-size bounds. Use `prlimit` on the "
            "search command or set `ulimit` inside a subshell; never set it in the persistent tool shell, "
            "where it can also cap later Lean builds. Save the command, "
            "solver/backend version, exact input or generator, and replay result. Replay a SAT witness against "
            "the posted semantics. UNKNOWN is not exhaustion; even checked UNSAT for a CNF is not a Lean proof "
            "of the posted statement.",
            "## Lean diagnostics",
            "Coordinate with specialists: run at most one heavy local Lean diagnostic at a time for this grant. "
            "Prefer the smallest check that can change the proof route. Once the lifecycle checker takes a "
            "frozen candidate, retain diagnostic logs and stop overlapping worker-owned builds for this grant. "
            "Do not rebuild those bytes or start a heavy alternate for this grant while the frozen check is "
            "pending. Leave the lifecycle checker running; reason or inspect sources instead.",
        ])
    sections.extend(["## Return condition",
                     ("Return a complete cut to Main for exact full verification and publication. "
                      "Do not use ordinary submit or release it as reduced yourself." if cut else
                      "Return a complete witness to Main; the scoped tool does not accept a legacy shard witness."
                      if "search_assignment" in gap and not search else
                      "Submit a complete eligible candidate promptly with the exact-run completion tool. Own routine "
                      "repairs; local preflight is not upstream acceptance. Never pass the tool to a specialist. "
                      "Without it, return the candidate and actual check result, or the supported unresolved reason "
                      "and blocker, to Main.") + " No raw desk or GitHub actions.",
                     "Follow pinned `CONTRIBUTING.md`. Use the least work that solves the task: go direct or reuse "
                     "sufficient evidence. Rewrite for a concrete saving in whole-check time or memory. Substitute "
                     "a short diagnostic of the same bottleneck for a likely stalled run only if cheaper and "
                     "decision-changing. A small pass is not a full verdict. Skip default profiling and duplicate builds.",
                     "If a route stalls, continue only with a specific, feasible step that could clear the blocker or "
                     "change the disposition. Otherwise call `finish` promptly with the supported reason and evidence "
                     "already in hand. Use `out_of_time` when time rules out a viable next step, not merely because "
                     "a probe timed out. `statement_seems_false` needs affirmative evidence against the exact claim; "
                     "`UNKNOWN` and an incomplete exclusion are not enough. Do not add a probe, wait for approval, "
                     "or hand off the stalled proof. Stop on lease loss or confirmed settlement. Retain checked "
                     "components and the first unclosed obligation in `work.md`; draft salvage is optional and only "
                     "for artifacts already in hand."])
    if getattr(args, "reoffer_work", None) and not present and not cut and "search_assignment" not in gap:
        sections.append(
            "For unresolved ordinary work, flag an already-retained complete unchecked draft in `work.md` only "
            "if its diagnostic log and a successful component log for an incorporated part already exist in scratch. "
            "Use one `Draft salvage: ` line in the first 8 KiB with JSON: `candidate`, `candidate_sha256`, `log`, "
            "`log_sha256`, `component_log`, `component_log_sha256`, `verdict` (`diagnostic-passed`, "
            "`diagnostic-failed`, `interrupted`, or `no-verdict`), `last_command`, `checked_components`, and "
            "`next_check`. Use scratch basenames, exact SHA-256 digests, and short credential-free text. "
            "Do not start another build to qualify or delay finishing or submitting.")
    result = "\n\n".join(sections) + "\n"
    if secret in result or UUID.search(result):
        raise BriefError("selected material contains a private identifier; no brief emitted")
    if CONTROL.search(result):
        raise BriefError("selected material contains control characters; no brief emitted")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True, help="local proof repository (not coordinator state)")
    parser.add_argument("--ref", required=True, help="local trusted accepted upstream ref or commit")
    parser.add_argument("--receipt", type=Path, required=True, help="private raw desk JSON; never give this file to the worker")
    parser.add_argument("--cut-brief", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--search-witness-brief", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--declaration-cache", type=Path, help="local rebuildable index of accepted Git declarations")
    parser.add_argument("--reoffer-work", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--evidence", type=Path, help="one operator-reviewed, credential-free UTF-8 note, up to 64 KiB")
    add_frontier_note_argument(parser)
    try:
        args = parser.parse_args()
        result = brief(args, cut=args.cut_brief, search=args.search_witness_brief).encode("utf-8")
    except BriefError as exc:
        parser.exit(2, f"brief: {exc}\n")
    except (ValueError, OSError, RecursionError):
        parser.exit(2, "brief: cannot read input; check local Git, receipt JSON and UTF-8 evidence\n")
    sys.stdout.buffer.write(result)


if __name__ == "__main__":
    main()
