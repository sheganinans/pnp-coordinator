"""Render one worker brief from a private desk receipt and a local upstream snapshot."""

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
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


def receipt_fields(path):
    return _receipt_fields(json.loads(path.read_bytes()))


def _receipt_fields(receipt):
    if not isinstance(receipt, dict) or not isinstance(receipt.get("lease"), dict):
        raise BriefError("expected a private {gap, lease} receipt")
    secret = receipt["lease"].get("id")
    gap = receipt.get("gap")
    if not isinstance(secret, str) or not secret.strip() or not isinstance(gap, dict):
        raise BriefError("missing lease ID or gap in receipt")
    if not isinstance(gap.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", gap["id"]):
        raise BriefError("invalid gap ID")
    module = gap.get("module")
    if not isinstance(module, str) or not re.fullmatch(r"PEqualNP\.Outside\." + STEM, module):
        raise BriefError("missing or invalid posted theorem module")
    if gap.get("file") != "lean/" + module.replace(".", "/") + ".lean":
        raise BriefError("posted module and canonical filename do not agree")
    if module.rsplit(".", 1)[1] != gap["id"].replace("-", "_") or not re.fullmatch(r"L-[a-z0-9]+(?:-[a-z0-9]+)+", gap["id"]):
        raise BriefError("gap ID does not match its theorem")
    kind = gap.get("kind", "check")
    if kind not in ("check", "refute"):
        raise BriefError("unrecognized checker mode")
    shard, count = receipt.get("shard"), receipt.get("shards")
    if shard is not None or count is not None or gap.get("shard_spec"):
        if not (type(shard) is int and type(count) is int and count > 0 and gap.get("shard_spec")):
            raise BriefError("incomplete search assignment; reconcile before dispatch")
        gap = {**gap, "search_assignment": {"shard": shard, "shards": count, "specification": gap["shard_spec"]}}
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
    return all(name in ("Mathlib", "PEqualNP.Defs") or name.startswith(("Mathlib.", "PEqualNP.Defs."))
               for name in imports)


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
    posted = " ".join(gap["statement"].split())
    already_present = False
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
                if path == gap["file"]:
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
    wanted = terms(statement)
    numbers = set(re.findall(r"\b\d+\b", statement))
    family = family_signature(statement)
    freq = Counter(term for item in examples for term in item.terms)
    weights = {term: 1 + math.log((1 + len(examples)) / (1 + n)) for term, n in freq.items()}
    unseen = 1 + math.log(1 + len(examples))

    def weight(names):
        return math.fsum(weights.get(t, unseen) for t in sorted(names))

    rows = []
    for item in examples:
        shared = wanted & item.terms
        same_family = family is not None and item.family == family
        if not (item.same_text or same_family or shared - COMMON or len(shared) >= 2):
            continue
        overlap = weight(shared) / max(1, weight(wanted | item.terms))
        numeric = len(numbers & item.numbers) / max(1, len(numbers | item.numbers))
        reasons = sorted(shared, key=lambda t: (-weights[t], t))[:5]
        if item.same_text:
            tier, why = 0, "same whitespace-normalized statement text"
        elif same_family:
            tier, why = 1, "same declaration shape with different numeric parameters"
        else:
            tier, why = 2, "shared names: " + ", ".join(reasons)
        rows.append((tier, -overlap, -numeric, item.path, item.line, clip(why, 160)))
    return [f"- `{path}:{line}` — {why}" for _, _, _, path, line, why in sorted(rows)[:3]]


@dataclass(frozen=True)
class _FrontierNote:
    title: str
    text: str
    anchors: tuple[tuple[str, str, str], ...]


def _reviewed_notes(ids, secret, gap, statement_sha, *, automatic):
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
        path = DEFAULT / "frontier.sqlite3"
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


def _automatic_frontier_section(checkout, commit, pin, ids, notes, blobs, limit):
    section = ["## Reviewed Frontier at preparation"]
    if pin is None:
        return [*section, "Local reviewed snapshot unavailable. Continue without it."]
    section.append(f"Reviewed snapshot: `{pin}`. Proof pin: `{commit}`. "
                   "These notes are advisory; recheck their applicability and limits.")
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
            section.append("Optional model comparison unavailable; no unchecked note was added.")
            break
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


def brief(args):
    # The sandboxed checker imports receipt_fields, not the renderer.
    import pair_promise

    receipt = json.loads(args.receipt.read_bytes())
    gap, secret = _receipt_fields(receipt)
    terms = receipt["lease"].get("terms")
    points = terms.get("points") if isinstance(terms, dict) else None
    points_display = str(points) if type(points) is int and points > 0 else "not posted"
    statement = gap["statement"]
    note_ids = tuple(dict.fromkeys(args.frontier_note))
    statement_sha = digest(statement.encode())
    automatic = (len(note_ids) < 3 and gap.get("kind", "check") == "check"
                 and "search_assignment" not in gap and only_core_imports(gap["imports"]))
    notes, auto_ids, frontier_pin = (_reviewed_notes(note_ids, secret, gap["id"], statement_sha, automatic=automatic)
                                     if note_ids or automatic else ({}, (), None))
    note_paths = {path for note in notes.values() for _, path, _ in note.anchors}
    replay = (pair_promise.match_statement(statement)
              if gap.get("kind", "check") == "check" and "search_assignment" not in gap
              and "PEqualNP.Defs" in gap["imports"] else None)
    if replay is not None:
        note_paths.update(pair_promise.ANCHORS)
    commit, present, examples, note_blobs = snapshot(
        args.checkout, args.ref, gap, note_paths, declaration_cache=getattr(args, "declaration_cache", None))
    sections = [f"# Proof assignment: {gap['id']}", f"Theorem: `{gap['module']}`  \nCanonical file: `{gap['file']}`",
                f"Proof repository snapshot: `{commit}`",
                f"Leased points: {points_display}.",
                "Permitted imports: `Mathlib`, `Mathlib.*`" + "".join(f", `{item}`" for item in gap["imports"]) + ".",
                "## Posted statement (verbatim)", fence(statement, "lean"),
                "Statement SHA-256 (UTF-8): `" + statement_sha + "`."]
    if gap.get("kind") == "refute":
        sections.append("Mode: refute. The checker expects the negation of the posted statement above.")
    if "search_assignment" in gap:
        sections.append("Search only the assigned range below. A witness needs a complete Lean candidate. "
                        "If the range was fully exhausted, return the program and its SHA-256 to Main; "
                        "a timeout or UNKNOWN is not exhaustion.\n" +
                        fence(json.dumps(gap["search_assignment"], ensure_ascii=False)))
    if present:
        sections.append("**Stop: the assigned path already exists at this commit. Return to the coordinator for reconciliation.**")
    else:
        sections.extend([
            "## Submission goal",
            "Produce a complete Lean candidate for the exact assigned statement, mode and canonical file, "
            "suitable for an upstream checker-accepted PR. Start with an applicable checked method or a concrete "
            "route to the whole target. Test the first changed hypothesis or bound early. Use a partial lemma, "
            "search result or near-witness only to advance that route; name the remaining bridge before investing "
            "further. If the first route fails and a viable alternative is evident, pursue it. On a reoffer, "
            "use the prior result instead of repeating the same attempt.",
            "If a complete or imminently PR-ready retained candidate matches this assignment, carry it into the "
            "normal pinned checker and publication path. As soon as its reusable premises are clear, implement "
            "them as private helpers in the same assigned file; do not publish them as separate unleased PRs.",
            "Scale effort with leased points and the likelihood the next step closes the proof. For higher "
            "credit, test a distinct credible route or delegate an independent load-bearing premise. For "
            "lower credit, favor an applicable checked method or a direct witness. Points can justify deeper "
            "work, not waiting, repeating failed searches, or lowering the proof standard.",
            "Once the available evidence supports an unresolved disposition and no concrete, feasible route to a "
            "complete candidate remains on this run, finish promptly with the honest desk reason and exact blocker. "
            "Do not run another search or formalize a paper-only partial result just to strengthen the disposition. "
            "Preserve what was checked and what remains open. A bounded exclusion or a search with no verdict does "
            "not prove the statement false. Stop on lease loss or confirmed settlement.",
        ])
        solver_bin = Path(__file__).resolve().parent / ".workdir" / "search-tools" / "pysat-1.9.dev25-r1" / "bin"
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
            "Leads and their specialists may use the shared CaDiCaL CLI or PySAT (CaDiCaL and Glucose backends) "
            "without asking Main. Pass the path and your scratch limits to any specialist who needs them. "
            "The shared installation is not scratch; do not modify it. If unavailable, continue without it.",
            fence(f"SAT_BIN={shlex.quote(str(solver_bin))}\n"
                  '"$SAT_BIN/cadical" --version\n'
                  '"$SAT_BIN/python" -c \'from pysat.card import CardEnc; from pysat.solvers import Solver\'', "sh"),
            "Run searches in assigned scratch with time, memory and trace-size bounds. Use `prlimit` on the "
            "search command or set `ulimit` inside a subshell; never set it in the persistent tool shell, "
            "where it can also cap later Lean builds. Save the command, "
            "solver/backend version, exact input or generator, and replay result. Replay a SAT witness against "
            "the posted semantics. UNKNOWN is not exhaustion; even checked UNSAT for a CNF is not a Lean proof "
            "of the posted statement.",
        ])
    sections.append("## Desk notes (advisory, not additional hypotheses)")
    for key, label in [("context", "Context"), ("dead", "Reported dead ends"), ("sketch", "Sketch")]:
        value = gap.get(key)
        if value not in (None, "", [], {}):
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
            sections.append(label + ":\n" + fence(clip(text, 900)))
    if not any(gap.get(key) for key in ("context", "dead", "sketch")):
        sections.append("None posted.")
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
    if choice := getattr(args, "frontier_premise", None):
        note_arg, premise = choice
        chosen = notes.get(int(note_arg)) if note_arg.isascii() and note_arg.isdecimal() and len(note_arg) <= 19 else None
        if (chosen and all(note_blobs.get(path) == blob for _, path, blob in chosen.anchors)
                and premise.strip() and len(premise.encode()) <= 512
                and all(ch.isprintable() for ch in premise) and secret not in premise and not UUID.search(premise)):
            sections.extend(["## Reviewed opportunity: first check",
                             "A transfer hypothesis, not proof or an additional desk condition. "
                             "Validate it against the exact posted statement before relying on it.", fence(premise)])
    sections.extend(["## Nearby proofs to inspect",
                     "Scope: ordinary `Outside/L_*.lean` proof files at the commit above. Use a trusted accepted upstream ref; tree membership is not a fresh checker verdict. Ranking prefers exact text, then the same numeric-parameter shape, then rare names and numeric overlap. None establishes proof equivalence.",
                     "\n".join(leads(examples, statement)) or "No meaningful declaration match found.",
                     "Read a lead with `git show COMMIT:PATH` (omit the line number). Verify the exact hypotheses "
                     "and replay the argument or certificate at this pin. Similarity alone does not justify reuse. "
                     "If a pinned accepted helper matches, you may port its necessary implementation into the "
                     "assigned file's helper namespace; independent reimplementation is not required. Attribute the "
                     "source commit and path, retain applicable notices, and identify adaptations in checker-safe "
                     "comments. Use only the posted dependency list and check the exact posted theorem.",
                     f"`Outside` may be sparse in the worktree. From `tree/`, search the full accepted corpus with "
                     f"`git grep -n -e PATTERN {commit} -- lean/PEqualNP/Outside`; plain filesystem search sees only "
                     f"materialized files. For a local read-only copy, use `git show {commit}:PATH > \"$SCRATCH/example.lean\"`.",
                     "## Optional frontier lookup",
                     "If mounted, `frontier_lookup` is read-only. For `structure`, `catalog`, and `commits`, use the exact proof "
                     f"pin `{commit}`, not a newer default. A proof card may be historical or bound to a different statement. "
                     "Continue without it if unavailable or unindexed; never "
                     "delay proof work for a lookup or summarizer, or request a new summary. When delegating, give "
                     "specialists only the relevant reviewed excerpt with its provenance, first premise and scope "
                     "limits by default, not the lookup tool."])
    if not present and gap.get("level") in ("hard", "open"):
        sections.extend([
            "## Hard/open delegation",
            "Identify the premise that controls whether the whole proof can close. Consider specialists "
            "for independent checks of that premise or a distinct route to a complete candidate; "
            "integrate their results yourself.",
        ])
    sections.extend(["## Return condition",
                     "The proof lead owns this run's private `work.md` after dispatch: record your actual omp job ID, "
                     "current phase, evidence links, next check, and actual completion or loss. Specialists do not edit it. "
                     "Do not put credentials, binding tokens, or lease UUIDs in the note. All other work belongs in assigned "
                     "scratch. Keep the posted statement unchanged and follow pinned `CONTRIBUTING.md`. From the proof "
                     "tree's `lean/`, use `../tools/build.sh --lake env lean \"$CANDIDATE\"` with the supplied environment and "
                     "absolute path. A successful build is not submission acceptance.",
                     "Use the exact-run completion tool as soon as you have a complete candidate; own routine build and proof "
                     "repairs. Local preflight is not an upstream checker verdict. If unresolved, record the supported disposition before "
                     "nonessential notes. Never give the tool to a specialist. Without it, return the complete candidate "
                     "and actual check result, or the exact blocker and applicable bounds, to Main. "
                     "No raw desk or GitHub actions."])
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
    parser.add_argument("--declaration-cache", type=Path, help="local rebuildable index of accepted Git declarations")
    parser.add_argument("--evidence", type=Path, help="one operator-reviewed, credential-free UTF-8 note, up to 64 KiB")
    parser.add_argument("--frontier-premise", nargs=2, metavar=("NOTE_ID", "CHECK"),
                        help="first check attached to an exact named grant; renders only with a pin-matched note")
    add_frontier_note_argument(parser)
    try:
        result = brief(parser.parse_args()).encode("utf-8")
    except BriefError as exc:
        parser.exit(2, f"brief: {exc}\n")
    except (ValueError, OSError, RecursionError):
        parser.exit(2, "brief: cannot read input; check local Git, receipt JSON and UTF-8 evidence\n")
    sys.stdout.buffer.write(result)


if __name__ == "__main__":
    main()
