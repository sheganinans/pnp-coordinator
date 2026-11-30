#!/usr/bin/env python3
"""Build a v1 first-read index from pinned Git blobs, not working-tree files.

Usage: python3 tools/build-first-read-index.py REPO FULL_PIN [--source-prefix lean]
Write stdout to a new immutable artifact next to the managed boot profile. The
runtime's first_read_index config takes its absolute path and exact SHA-256.
See the argument help for the JSON schema and declaration criterion.
"""
import argparse
import hashlib
import json
import re
import subprocess
import sys


MAX_SOURCE = 256 * 1024
MAX_STATEMENT = 20_000
MAX_ROWS = 12_000
MAX_INDEX = 4 * 1024 * 1024
OUTSIDE = b'PEqualNP/Outside/'
PIN = re.compile(r'[0-9a-f]{40}')
LEAF = re.compile(rb'L_[A-Za-z0-9_]{0,158}\.lean')
HEADER = re.compile(rb'^theorem PEqualNP\.Outside\.(L_[A-Za-z0-9_]{0,158}) :', re.MULTILINE)
SPECIAL = re.compile(rb'/\-|-\/|--|"|' + '«|»'.encode())
STRING_END = re.compile(rb'\\.|"', re.DOTALL)
DELIMITER = re.compile(rb':= by(?=[ \t\r]*(?:\n|$))')
TOKEN = re.compile(rb'\(|\)|\[|\]|\{|\}|\b(?:let|have|by)\b|' + '⟨|⟩'.encode())
PAIRS = {b'(': b')', b'[': b']', b'{': b'}', '⟨'.encode(): '⟩'.encode()}
SPACE = b' \r\n\t'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def masked_source(source):
    """Mask Lean comments, string literals and quoted identifiers, retaining byte offsets."""
    masked = bytearray(source)
    pos = 0
    while token := SPECIAL.search(source, pos):
        begin, pos = token.span()
        kind = token[0]
        if kind == b'/-':
            depth = 1
            while depth:
                end = SPECIAL.search(source, pos)
                if end is None:
                    return None
                pos = end.end()
                depth += (end[0] == b'/-') - (end[0] == b'-/')
        elif kind == b'--':
            newline = source.find(b'\n', pos)
            pos = len(source) if newline == -1 else newline
        elif kind == b'"':
            while (end := STRING_END.search(source, pos)) and end[0] != b'"':
                pos = end.end()
            if end is None:
                return None
            pos = end.end()
        elif kind == '«'.encode():
            end = source.find('»'.encode(), pos)
            if end == -1:
                return None
            pos = end + len('»'.encode())
        else:
            return None
        masked[begin:pos] = re.sub(rb'[^\n]', b' ', source[begin:pos])
    return masked


def declaration(source, stem):
    # The canonical qualified L_ declaration identifies the declaration *within*
    # the accepted file. Retrieval uses only the statement digest, never the name.
    masked = masked_source(source)
    if masked is None:
        return None
    matches = [match for match in HEADER.finditer(masked) if match[1] == stem]
    if len(matches) != 1:
        return None
    offset = matches[0].end()
    if source[matches[0].start():offset] != matches[0][0]:
        return None
    # Require an indented continuation and a bare `:= by` at line end. Reject
    # top-level `let`, `have`, and `by` (which can contain inner assignments) and unbalanced
    # delimiters. This is a conservative format recognizer, not a Lean parser.
    stack = []
    scanned = offset
    for marker in DELIMITER.finditer(masked, offset, offset + MAX_STATEMENT + len(b':= by\r\n')):
        end = marker.start()
        if end - offset > MAX_STATEMENT:
            return None
        for token in TOKEN.finditer(masked, scanned, end):
            word = token[0]
            if word in PAIRS:
                stack.append(PAIRS[word])
            elif word in (b'let', b'have', b'by'):
                if not stack:
                    return None
            elif not stack or stack.pop() != word:
                return None
        if stack:
            scanned = marker.end()
            continue
        raw = source[offset:end]
        masked_header = masked[offset:end]
        if raw != masked_header or re.search(rb'\n[^ \t\r\n]', masked_header):
            return None
        statement = raw.strip(SPACE)
        if not statement or b'\x00' in statement:
            return None
        return sha(statement), offset, end - offset
    return None


def committed_blobs(repo, pin, source_prefix):
    git = ['git', '-C', repo, '--no-replace-objects', '--literal-pathspecs']
    if subprocess.check_output([*git, 'rev-parse', '--verify', f'{pin}^{{commit}}']).strip() != pin.encode():
        raise ValueError('pin must name the exact source commit')
    root = (source_prefix.encode() + b'/' if source_prefix else b'') + OUTSIDE
    tree = subprocess.check_output([*git, 'ls-tree', '-lz', pin, '--', root])
    with subprocess.Popen([*git, 'cat-file', '--batch'], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as cat:
        writer, reader = cat.stdin, cat.stdout
        assert writer is not None and reader is not None
        for record in tree.split(b'\x00'):
            if not record:
                continue
            metadata, path = record.split(b'\t', 1)
            mode, kind, oid, size = metadata.split()
            leaf = path.removeprefix(root)
            if (mode not in (b'100644', b'100755') or kind != b'blob'
                    or not LEAF.fullmatch(leaf) or int(size) > MAX_SOURCE):
                continue
            writer.write(oid + b'\n')
            writer.flush()
            if reader.readline().split() != [oid, b'blob', size]:
                raise ValueError(f'could not read exact blob {oid.decode()}')
            source = reader.read(int(size))
            if len(source) != int(size) or reader.read(1) != b'\n':
                raise ValueError(f'truncated blob {oid.decode()}')
            try:
                source.decode('utf-8')
            except UnicodeDecodeError:
                continue
            yield leaf, source
        writer.close()
        if cat.wait():
            raise ValueError('git cat-file did not finish successfully')


def build(repo, pin, source_prefix):
    unique = {}
    for leaf, source in committed_blobs(repo, pin, source_prefix):
        found = declaration(source, leaf[:-5])
        if found is None:
            continue
        key, offset, length = found
        if key in unique:
            unique[key] = None
        else:
            unique[key] = dict(statement_sha256=key, example=(OUTSIDE + leaf).decode(),
                               example_sha256=sha(source), statement_offset=offset,
                               statement_length=length)
    # Apply limits only after detecting duplicates over the entire eligible corpus.
    entries = [row for _, row in sorted(unique.items()) if row is not None][:MAX_ROWS]
    while True:
        encoded = json.dumps(dict(version=1, pin=pin, entries=entries), separators=(',', ':')) + '\n'
        if len(encoded.encode()) <= MAX_INDEX:
            return encoded
        # Pathologically long filenames can exceed the byte limit before row count.
        entries = entries[:len(entries) * 9 // 10]


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'Schema: {"version":1,"pin":FULL_PIN,"entries":[{"statement_sha256":HEX, '
        '"example":"PEqualNP/Outside/L_....lean","example_sha256":HEX, '
        '"statement_offset":BYTE_OFFSET,"statement_length":BYTE_COUNT}]}. '
        'The range follows the declaration colon and ends before `:= by`. '
        'The key hashes the UTF-8 statement after trimming ASCII space, tab, CR and LF '
        'at its edges only. Duplicate eligible keys are omitted, then at most 12,000 '
        'entries are retained in digest order and the artifact is capped at 4 MiB.'))
    parser.add_argument('repo', help='Git checkout or bare object repository')
    parser.add_argument('pin', help='exact 40-character accepted source commit')
    parser.add_argument('--source-prefix', default='lean', help='repo-relative Lean source root (default: lean)')
    args = parser.parse_args()
    if not PIN.fullmatch(args.pin):
        parser.error('pin must be a lowercase 40-character Git commit SHA')
    if args.source_prefix and any(part in ('', '.', '..') for part in args.source_prefix.split('/')):
        parser.error('source prefix must be empty or a normalized repo-relative path')
    try:
        sys.stdout.write(build(args.repo, args.pin, args.source_prefix))
    except (subprocess.CalledProcessError, ValueError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
