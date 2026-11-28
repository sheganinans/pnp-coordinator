"""Hand public review proposals to Lead; record only an exact approved synthesis."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

import frontier
import frontier_dependency_review as review
import frontier_sources as sources

MAIL = Path('/usr/local/lib/pnp-coordination/coord_mail.py')
MAILBOX = Path('/var/lib/pnp-coordination/mailbox')
LEAD_DIR = Path('/var/lib/pnp-coordination/lead-patches')
SCOPES = Path(__file__).resolve().parent / 'ops'
LENSES = ('dependency', 'methods', 'boundaries')
PROPOSAL = re.compile(r'ops-frontier-proposal-[0-9a-f]{40}')
APPROVAL = re.compile(r'lead-frontier-note-[a-z0-9-]{1,44}')
HASH = re.compile(r'sha256:[0-9a-f]{64}')
MAX_BYTES = 16 * 1024


class EditorialError(RuntimeError):
    """An editorial claim is absent, unverifiable, or outside the proposal."""


def _digest(raw):
    return sha256(raw).hexdigest()


def _body(value):
    return (review.encode(value) + '\n').encode()


def _read_file(path, limit=MAX_BYTES):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise EditorialError('expected an exact regular editorial artifact')
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise EditorialError('editorial artifact exceeds its byte limit')
    return raw


def _artifact(directory, key, raw):
    try:
        directory.mkdir(mode=0o755)
    except FileExistsError:
        pass
    else:
        directory.chmod(0o755)  # Lead is a separate OS user; no other state is exposed here.
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise EditorialError('expected the Ops-owned public proposal directory')
    path = directory / f'{key}.json'
    fd, temporary = tempfile.mkstemp(dir=directory, prefix='.proposal-')
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o644)  # Only the validated, public capsule is shared.
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if _read_file(path) != raw:
                raise EditorialError('proposal ID already names different bytes') from None
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        os.unlink(temporary)
    return path


def _mail(root, *args):
    try:
        proc = subprocess.run([sys.executable, str(MAIL), '--root', str(root), 'ops', *args],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=12, check=True)
        return review.decode(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise EditorialError('durable Lead mailbox operation failed') from None


def _source_id(identifier):
    if not isinstance(identifier, str):
        raise EditorialError('invalid exact source ID')
    pin, sep, rest = identifier.partition(':')
    path, at, blob = rest.rpartition('@')
    if not sep or not at or not review.exact_pin(pin) or not review.exact_pin(blob) or not sources.is_frontier_path(path):
        raise EditorialError('invalid exact source ID')
    return pin, path, blob


def _capsule(scope, row):
    result, proof, evidence = (review.decode(row[key]) for key in ('result', 'model', 'evidence'))
    if (proof.get('model') != review.MODEL or proof.get('fallback_observed') is not False
            or proof.get('tool_calls_observed') != 0 or proof.get('completed_assistant_messages') != 1
            or proof.get('stop_reason') != 'stop'):
        raise EditorialError('unverified model result cannot become an editorial proposal')
    review.validate_result(result, {'batch': row['batch'], 'evidence': evidence})
    if result['action'] != 'triage' or not all(review.exact_pin(row[k]) for k in ('before_pin', 'at_pin')):
        raise EditorialError('invalid recurring review proposal')
    cited = []
    for entry in evidence:
        if entry['id'] not in result['evidence_ids']:
            continue
        pin, path, blob = _source_id(entry['id'])
        if pin not in (row['before_pin'], row['at_pin']):
            raise EditorialError('proposal cites outside its pinned review range')
        lines = entry.get('lines')
        if lines is not None and (not isinstance(lines, list) or len(lines) != 2
                or any(type(n) is not int or n < 1 for n in lines) or lines[0] > lines[1]):
            raise EditorialError('invalid public excerpt range')
        cited.append({'id': entry['id'], 'pin': pin, 'path': path, 'blob': blob, 'role': entry['role'], 'lines': lines})
    return {'source': 'accepted-git-only', 'kind': 'unreviewed-frontier-proposal', 'scope': scope.name,
            'attempt': row['id'], 'before': row['before_pin'], 'at': row['at_pin'], 'result': result, 'evidence': cited}


def deliver(data, mailbox, *, dry=False):
    collection = data / 'collection'
    counts = {'candidates': 0, 'already_sent': 0, 'sent': []}
    for lens in LENSES:
        scope = review.load_scope(SCOPES / f'frontier-{lens}-scope.json')
        with review.state_db(data / f'{lens}-review', collection, scope) as db:
            rows = [] if db is None else db.execute(
                "SELECT * FROM attempt WHERE mode='recurring' AND status='triage' ORDER BY id").fetchall()
        for row in rows:
            capsule = _capsule(scope, row)
            raw = _body(capsule)
            digest = _digest(raw)
            key = f'ops-frontier-proposal-{digest[:40]}'
            counts['candidates'] += 1
            own = mailbox / 'ops'
            artifact = own / '.frontier-proposals' / f'{key}.json'
            queued = own / f'{key}.json'
            if queued.exists():
                if _read_file(artifact) != raw:
                    raise EditorialError('already queued proposal evidence disagrees with its exact ID')
                counts['already_sent'] += 1
            elif not dry:
                _artifact(artifact.parent, key, raw)
                message = _mail(mailbox, 'send', key, 'result',
                                f'Unreviewed {scope.name} proposal for final synthesis; not an approved note.',
                                '--ref', f'{artifact} sha256:{digest}', '--action',
                                'Check the accepted evidence, combine overlapping proposals, and approve a note only if it changes a decision.')
                if message != {'sent': key}:
                    raise EditorialError('proposal delivery is not confirmed; exact ID remains retryable')
                counts['sent'].append(key)
    return counts


def _basis_evidence(mailbox, keys):
    evidence = set()
    own = mailbox / 'ops'
    for key in keys:
        raw = _read_file(own / '.frontier-proposals' / f'{key}.json')
        digest = _digest(raw)
        if key != f'ops-frontier-proposal-{digest[:40]}':
            raise EditorialError('proposal content does not match its exact ID')
        sent = review.decode(_read_file(own / f'{key}.json', 4096))
        if (sent.get('id') != key or sent.get('sender') != 'ops' or sent.get('kind') != 'result'
                or sent.get('ref') != f'{own / ".frontier-proposals" / (key + ".json")} sha256:{digest}'):
            raise EditorialError('proposal was not sent through the trusted Ops mailbox')
        capsule = review.decode(raw)
        if capsule.get('kind') != 'unreviewed-frontier-proposal' or capsule.get('source') != 'accepted-git-only':
            raise EditorialError('approval must be based on accepted-only recurring proposals')
        evidence.update(item['id'] for item in capsule['evidence'])
    return evidence


def publish(archive, mailbox, lead_dir, reply):
    """Commit one approved append (or explicit successor) and its delivery keys together."""
    if not APPROVAL.fullmatch(reply):
        raise EditorialError('expected an exact Lead editorial decision ID')
    message = _mail(mailbox, 'read', reply)
    ref = message.get('ref', '')
    if (message.get('id') != reply or message.get('sender') != 'lead' or message.get('kind') != 'decision'
            or message.get('action') != 'record-frontier-note' or not HASH.fullmatch(ref)):
        raise EditorialError('missing explicit Lead note approval')
    raw = _read_file(lead_dir / f'{reply}.json')
    digest = _digest(raw)
    if ref != f'sha256:{digest}':
        raise EditorialError('approved synthesis digest does not match the Lead artifact')
    doc = review.decode(raw)
    if not isinstance(doc, dict) or set(doc) != {'title', 'text', 'basis', 'sources', 'replaces'}:
        raise EditorialError('invalid approved synthesis fields')
    keys, refs, replaces = (doc[k] for k in ('basis', 'sources', 'replaces'))
    if (not review.public_text(doc['title'], 140) or not review.public_text(doc['text'], 7900, multiline=True)
            or not isinstance(keys, list) or not 1 <= len(keys) <= 8
            or not all(isinstance(k, str) and PROPOSAL.fullmatch(k) for k in keys) or len(set(keys)) != len(keys)
            or message.get('reply_to') not in keys or not isinstance(refs, list) or not 1 <= len(refs) <= 8
            or (replaces is not None and (type(replaces) is not int or replaces < 1))):
        raise EditorialError('approved synthesis lacks bounded exact basis or note text')
    parsed = [_source_id(r) for r in refs]
    if len(set(refs)) != len(refs) or not set(refs) <= _basis_evidence(mailbox, keys):
        raise EditorialError('approved sources must be cited by the exact delivered proposals')
    anchors = []
    for pin, path, blob in parsed:
        anchor = f'{pin}:{path}'
        if frontier.pinned_source(archive, anchor)['blob'] != blob:
            raise EditorialError('approved proof blob no longer resolves at its accepted pin')
        anchors.append(anchor)
    if not (archive / 'frontier.sqlite3').is_file():
        raise EditorialError('expected the retained shared note archive')
    text = (f'Supersedes Frontier note {replaces}.\n\n' if replaces is not None else '') + doc['text']
    with tempfile.NamedTemporaryFile('w', encoding='utf-8') as file:
        file.write(text)
        file.flush()
        with frontier.journal(archive, write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS review_editor_note (decision TEXT PRIMARY KEY, digest TEXT NOT NULL, note INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS review_editor_basis (proposal TEXT PRIMARY KEY, decision TEXT NOT NULL)')
            prior = db.execute('SELECT digest,note FROM review_editor_note WHERE decision=?', (reply,)).fetchone()
            if prior:
                if prior['digest'] != digest:
                    raise EditorialError('already published approval has a different synthesis digest')
                return prior['note'], True
            if any(db.execute('SELECT 1 FROM review_editor_basis WHERE proposal=?', (k,)).fetchone() for k in keys):
                raise EditorialError('a basis proposal has already been incorporated into a note')
            if replaces is not None and not db.execute('SELECT 1 FROM note WHERE id=?', (replaces,)).fetchone():
                raise EditorialError('cannot replace an unknown note')
            note = frontier.record(db, archive, doc['title'], Path(file.name), [], anchors)
            db.execute('INSERT INTO review_editor_note VALUES (?,?,?)', (reply, digest, note))
            db.executemany('INSERT INTO review_editor_basis VALUES (?,?)', ((k, reply) for k in keys))
            return note, False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('status', 'once', 'watch', 'publish'))
    parser.add_argument('--archive', type=review.absolute_path, required=True)
    parser.add_argument('--mailbox', type=review.absolute_path, default=MAILBOX)
    parser.add_argument('--lead-dir', type=review.absolute_path, default=LEAD_DIR)
    parser.add_argument('--reply')
    args = parser.parse_args()
    if (args.command == 'publish') != bool(args.reply):
        parser.error('--reply is required for publish and invalid for other commands')
    os.umask(0o077)
    try:
        if args.command == 'publish':
            note, existing = publish(args.archive, args.mailbox, args.lead_dir, args.reply)
            print(review.encode({'note': note, 'already_published': existing}))
        elif args.command in ('once', 'status'):
            print(review.encode(deliver(args.archive, args.mailbox, dry=args.command == 'status')))
        else:
            ready = False
            while True:
                result = deliver(args.archive, args.mailbox)
                if not ready:
                    print('frontier editor ready', flush=True)
                    ready = True
                for key in result['sent']:
                    print(f'frontier editorial proposal sent {key}', flush=True)
                time.sleep(15)
    except (EditorialError, review.ReviewFence, review.ModelRejected, sources.SourceError, ValueError) as exc:
        parser.exit(2, f'frontier review editor: {exc}\n')
    except (OSError, sqlite3.Error, KeyError, TypeError, AttributeError):
        parser.exit(1, 'frontier review editor: invalid or unavailable local state\n')
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
