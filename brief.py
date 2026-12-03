"""Render one worker brief from a private desk receipt and a local upstream snapshot."""

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


STEM = r"L_[a-z0-9_]{1,160}"
UUID = re.compile(r"(?i)[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class BriefError(ValueError):
    pass


class UnsupportedCheckerMode(BriefError):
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


def checker_mode(kind):
    """Translate the explicit positive desk kind to the checker vocabulary."""
    return "check" if kind == "prove" else kind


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
    kind = checker_mode(gap.get("kind", "check"))
    if kind not in ("check", "refute"):
        raise UnsupportedCheckerMode("unrecognized checker mode")
    if gap.get("kind") == "prove":
        gap = {**gap, "kind": kind}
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


def _pinned_paths(checkout, ref, target, anchors):
    """Resolve a local pin and inspect only the target and explicit anchors."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1")
    git = ["git", "--literal-pathspecs", "-C", str(checkout)]

    def run(args, error):
        proc = subprocess.run(git + args, env=env, capture_output=True)
        if proc.returncode:
            raise BriefError(error)
        return proc.stdout

    if not ref or ":" in ref or "^{" in ref:
        raise BriefError("supply a local ref or commit, not a revision search")
    commit = run(["rev-parse", "--verify", "--end-of-options", ref + "^{commit}"],
                 "cannot resolve --ref to a local commit in --checkout").decode("ascii").strip()
    entries = run(["ls-tree", "-z", "--full-tree", commit, "--", target, *sorted(anchors - {target})],
                  "cannot read pinned target and anchors locally")
    present = False
    blobs = {}
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        meta, filename = entry.split(b"\t", 1)
        path = os.fsdecode(filename)
        mode, kind, oid = meta.split()
        present |= path == target
        if path in anchors and kind == b"blob" and mode in (b"100644", b"100755"):
            blobs[path] = oid.decode("ascii")
    return commit, present, blobs


@dataclass(frozen=True)
class _FrontierNote:
    title: str
    text: str
    anchors: tuple[tuple[str, str, str], ...]


def _reviewed_notes(ids, secret, gap, statement_sha):
    from contextlib import closing
    import sqlite3
    from frontier import DEFAULT, SHA, sources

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
            placeholders = ",".join("?" for _ in ids)
            card_filter = (
                " AND NOT EXISTS (SELECT 1 FROM proof_card c WHERE c.note=n.id "
                f"AND (c.gap<>? OR c.statement_sha<>? OR {newer}))" if has_cards else ""
            )
            rows = db.execute(
                f"SELECT n.id,n.title,n.text,n.evidence FROM note n WHERE n.id IN ({placeholders}) "
                f"AND {bounds}" + card_filter, (*ids, gap, statement_sha) if has_cards else ids).fetchall()
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        return {}

    selected = {}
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
    return selected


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


_TABLE_CIRCUIT_SIZE = re.compile(
    r"PEqualNP\.MetaComplexity\.HasCircuitSize (?P<n>[0-9]+) "
    r"\(PEqualNP\.MetaComplexity\.tableFun (?P=n) \[(?:(?:true|false)(?:, (?:true|false))*)?\]\) [0-9]+"
)


def _circuit_route(statement, match_pair):
    # Recognize full, explicit signatures only; a gap title, a nearby proof,
    # or an unrelated occurrence of a circuit name is not a premise.
    text = " ".join(statement.split())
    negative = text.startswith("¬")
    if negative:
        text = text[1:].lstrip()
        if text.startswith("(") and text.endswith(")"):
            text = text[1:-1].strip()
    pair = match_pair(text)
    if pair is None and not _TABLE_CIRCUIT_SIZE.fullmatch(text):
        return None, None
    if negative:
        return None, (
            "**Reduction-first lead:** Try transferring an applicable checked lower bound. Prove that the "
            "map from a purported circuit preserves the exact promise and outputs, stays within the allowed "
            "gate basis and fan-in, and incurs a gate cost that yields the required contradiction. "
            "Check the cheapest premise that could rule out the transfer before formalizing it."
        )
    return pair, (
        "**Alternate-witness lead:** If an earlier construction fails its first check, try a materially "
        "different construction rather than tweaking the same near-witness. Validate the basis, fan-in, "
        "wire and output semantics, and gate count. Independently replay every row required by the exact "
        "statement (including diagonal and ordered rows when posted). Submit only the complete Lean-checked candidate."
    )


def brief(args):
    # The sandboxed checker imports receipt_fields, not the renderer.
    import pair_promise

    receipt = json.loads(args.receipt.read_bytes())
    gap, secret = _receipt_fields(receipt)
    terms = receipt["lease"].get("terms")
    points = terms.get("points") if isinstance(terms, dict) else None
    if "level" not in gap and isinstance(terms, dict) and terms.get("level") in ("warmup", "solid", "hard", "open"):
        gap = {**gap, "level": terms["level"]}
    points_display = str(points) if type(points) is int and points > 0 else "not posted"
    statement = gap["statement"]
    note_ids = tuple(dict.fromkeys(args.frontier_note))
    statement_sha = digest(statement.encode())
    ordinary = gap.get("kind", "check") == "check" and "search_assignment" not in gap
    notes = _reviewed_notes(note_ids, secret, gap["id"], statement_sha) if note_ids else {}
    note_paths = {path for note in notes.values() for _, path, _ in note.anchors}
    replay = route = None
    if ordinary and any(name in gap["imports"] for name in ("PEqualNP.Defs", "PEqualNP.Defs.MetaComplexity")):
        replay, route = _circuit_route(statement, pair_promise.match_statement)
        # Keep the existing replay eligibility separate from advisory proof leads.
        if "PEqualNP.Defs" not in gap["imports"]:
            replay = None
    if replay is not None:
        note_paths.update(pair_promise.ANCHORS)
    commit, present, note_blobs = _pinned_paths(args.checkout, args.ref, gap["file"], note_paths)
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
            "Close the exact posted statement and mode with a complete one-file Lean candidate. "
            "Prefer an applicable checked proof or a direct construction. Test the first changed hypothesis, "
            "input or bound before formalizing. Keep reusable helpers in the assigned file, not in unleased PRs.",
            "Use a partial result only to reach the full proof: identify the missing bridge, and switch routes "
            "if the first premise fails and a viable alternative exists. Scale effort with leased points and "
            "the chance the next check will close the proof, not with tool use or time spent.",
            "Submit a complete candidate promptly. If no concrete route remains, finish with the honest desk "
            "reason and exact blocker before nonessential work. Record what was checked and its limits; a "
            "bounded exclusion or no verdict is not a refutation. Stop on lease loss or confirmed settlement, "
            "not merely because a competing PR is open.",
        ])
        sections.append(
            "If handed retained `work.md`, compare the neighboring prior `brief.md` with this exact "
            "statement SHA-256, mode, imports, and any assigned scope before carrying evidence forward. "
            "For a match, put the first failed premise and its exact replay or check citation and bounds "
            "in the current `work.md`; note what it rules out and choose the next discriminating check. "
            "Do not infer a prior verdict, repeat a search already excluded at the same bounds, or retry an "
            "unchanged near-witness. "
            "A bounded search miss, timeout, or UNKNOWN is not a refutation."
        )
        if route is not None:
            sections.append(route)
    if args.evidence:
        with args.evidence.open("rb") as src:
            data = src.read(65537)
        if len(data) > 65536:
            raise BriefError("evidence exceeds 64 KiB; select a shorter credential-free note")
        sections.extend(["## Operator-selected prior evidence (not independently verified)",
                         "Source SHA-256: `" + digest(data) + "`.", fence(clip(data.decode("utf-8"), 1800))])
    if note_ids:
        sections.extend(_frontier_section(note_ids, notes, note_blobs))
    index = getattr(args, "declaration_cache", None)
    if not present and index is not None:
        from donor_index import lookup

        if hits := lookup(index, commit, statement, gap["file"]):
            sections.extend(["## Nearby proofs to inspect",
                             "Matches are leads, not equivalences. Test the first premise that could rule out reuse.",
                             "\n".join(f"- `{path}:{line}` — {why}" for path, line, why in hits)])
    sections.extend(["## Search accepted proofs at this pin",
                     "Read a lead with `git show COMMIT:PATH` (omit the line number). Verify the exact hypotheses "
                     "and replay the argument or certificate at this pin. Similarity alone does not justify reuse. "
                     "If a pinned accepted helper matches, you may port its necessary implementation into the "
                     "assigned file's helper namespace; independent reimplementation is not required. Attribute the "
                     "source commit and path, retain applicable notices, and identify adaptations in checker-safe "
                     "comments. Use only the posted dependency list and check the exact posted theorem.",
                     f"`Outside` may be sparse in the worktree. From `tree/`, search the full accepted corpus with "
                     f"`git grep -n -e PATTERN {commit} -- lean/PEqualNP/Outside`; plain filesystem search sees only "
                     f"materialized files. For a local read-only copy, use `git show {commit}:PATH > \"$SCRATCH/example.lean\"`.",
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
            ("On hard/open work, consider an independent specialist when it could close the proof. "
             if gap.get("level") in ("hard", "open") else "") +
            "Delegate a question only if its answer could change your next move: verify one transfer premise, "
            "find a witness meeting a bound, or rule out a specific route. Give the exact hypotheses, mode, pin, "
            "writable scratch and stop condition; ask for evidence and what it establishes. "
            "Keep tightly coupled work with the lead. Do not pass completion tools.",
            "## Optional frontier lookup",
            f"If mounted, use `frontier_lookup` with the exact proof pin `{commit}` for `structure`, `catalog`, "
            "and `commits`. An unindexed pin or miss does not establish absence; proceed without waiting. "
            "Pass relevant excerpts and their limits to specialists, not the tool.",
        ])
        search_tools = Path(__file__).resolve().parent / ".workdir" / "search-tools"
        pysat = Path(os.environ.get("PNP_PYSAT_PYTHON", ""))
        # Keep the venv entrypoint, not the resolved interpreter behind its symlink.
        if not (pysat.is_absolute() and pysat.is_file() and os.access(pysat, os.X_OK)):
            pysat = None
        proof_bin = search_tools / "nix-21a67dc47014" / "bin"
        if replay is not None and all(note_blobs.get(path) == blob for path, blob in pair_promise.ANCHORS.items()):
            script = Path(pair_promise.__file__).resolve()
            command = 'timeout 15s prlimit --as=536870912: -- ' + shlex.join(
                [sys.executable, str(script), *map(str, replay)])
            sections.extend([
                "## Optional pair-promise witness replay",
                f"Accepted example: `{pair_promise.EXAMPLE}` at the proof pin above. "
                "The posted statement matches its singleton/pair evaluator shape and the pinned definitions match. "
                "Run from assigned scratch if this is a new route for this run:",
                fence(command, "sh"),
            ])
            if pysat is not None:
                shared_command = 'timeout 15s prlimit --as=536870912: -- env -u LD_LIBRARY_PATH ' + shlex.join(
                    [str(pysat), str(script), *map(str, replay), "--shared-dag"])
                sections.extend([
                    "If formula synthesis misses and a second search is warranted, try bounded shared-DAG synthesis "
                    "with the selected PySAT Python:",
                    fence(shared_command, "sh"),
                ])
            sections.extend([
                "A `witness` includes an explicit Lean circuit and a replay of every ordered pair. "
                "Use the example's proof pattern and submit only the exact Lean-checked candidate. "
                "`no_witness` or a timeout is not a circuit lower bound. ",
                "Do not repeat a retained run with identical inputs and bounds.",
            ])
        sections.extend([
            "## Optional local search tools",
            "Use search only when it can resolve a specific blocker on a viable proof route; it is not a required step.",
            "Use the available shared tools from assigned scratch without asking Main. Pass the exact path and "
            "scratch limits to specialists. Do not modify these installations or wait for a missing tool. "
            "Do not fall back to the raw Lean-bundled CaDiCaL CLI; it requires separate runtime qualification.",
        ])
        if pysat is not None:
            sections.extend([
                fence(f"PYSAT_PYTHON={shlex.quote(str(pysat))}", "sh"),
                "Use `env -u LD_LIBRARY_PATH \"$PYSAT_PYTHON\"` with `python-sat` 1.9.dev25 and the "
                "`cadical195` or `glucose4` Python backend. These are not the Lean-bundled CaDiCaL 2.1.2 CLI.",
            ])
        if proof_bin.is_dir() and os.access(proof_bin, os.X_OK):
            sections.extend([
                fence(f"PROOF_TOOLS_BIN={shlex.quote(str(proof_bin))}", "sh"),
                "`PROOF_TOOLS_BIN`: `yosys`/`yosys-abc` for candidate circuits, `z3`/`cvc5` for bit-vector "
                "or arithmetic constraints, nauty `labelg`/`bliss` for graph canonicalization, "
                "and `drat-trim`/`lrat-check` for CNF certificates.",
            ])
            solver_python = proof_bin / "solver-python"
            if solver_python.is_file() and os.access(solver_python, os.X_OK):
                sections.append(
                    'Use `"$PROOF_TOOLS_BIN/solver-python" search.py` for SymPy/FLINT, NetworkX, NumPy/SciPy, '
                    'HiGHS, PySAT, pycosat, Z3/cvc5 Python bindings or OR-Tools. BLAS/OpenMP start at one '
                    'thread; set solver-specific thread counts explicitly. This is for search, not the trusted checker.'
                )
        sections.extend([
            "Replay synthesized witnesses under the exact gate basis, size rule and posted semantics. "
            "Preserve marked vertices, colors and input roles when reducing graph symmetries.",
            "Run searches in assigned scratch with time, memory and trace-size bounds. Use `prlimit` on the "
            "search command or set `ulimit` inside a subshell; never set it in the persistent tool shell, "
            "where it can also cap later Lean builds. Save the command, "
            "solver/backend version, exact input or generator, and replay result. Replay a SAT witness against "
            "the posted semantics. UNKNOWN is not exhaustion; even checked UNSAT for a CNF is not a Lean proof "
            "of the posted statement.",
        ])
    sections.extend(["## Return condition",
                     "Keep the posted statement unchanged and follow pinned `CONTRIBUTING.md`. Use the completion "
                     "tool supplied in the launch when available. Without it, use the pinned diagnostic command "
                     "from the handoff, record the evidence in `work.md`, and return the complete candidate and "
                     "actual check result, or the exact blocker and bounds, to Main. "
                     "A diagnostic build is not checker acceptance. No raw desk or GitHub actions."])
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
    parser.add_argument("--declaration-cache", type=Path, help="optional read-only accepted declaration index")
    parser.add_argument("--evidence", type=Path, help="one operator-reviewed, credential-free UTF-8 note, up to 64 KiB")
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
