"""Local pacing adapter; the caller retains the inherited desk lock across transport."""
import argparse
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time

import desk


def _locked_directory(work, fd):
    directory = work / 'desk'
    expected = (directory / 'lock').stat(follow_symlinks=False)
    actual = os.fstat(fd)
    desk.require(stat.S_ISREG(expected.st_mode) and os.path.samestat(expected, actual),
                 'expected inherited shared desk lock descriptor')
    fields = (line.split() for line in Path(f'/proc/self/fdinfo/{fd}').read_text().splitlines())
    desk.require(any(p[:1] == ['lock:'] and p[2:5] == ['FLOCK', 'ADVISORY', 'WRITE'] for p in fields),
                 'inherited descriptor does not hold the exclusive desk flock')
    return directory


def main(argv=None, *, work=desk.WORK, clock=time.time):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, default=work)
    parser.add_argument('--lock-fd', type=int, required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('reserve').add_argument('action', choices=['beat', 'release'])
    commands.add_parser('complete').add_argument('serial', type=int)
    args = parser.parse_args(argv)
    try:
        directory = _locked_directory(args.work, args.lock_fd)
        authority = desk.authority(args.work)
        with desk._journal(directory) as db:
            if args.command == 'reserve':
                print(desk._reserve_gleam_desk_turn(db, args.action, authority['not_before'], clock()))
            else:
                desk._complete_gleam_desk_turn(db, args.serial, clock())
    except desk.DeskError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, ValueError):
        print('Gleam desk pacing unavailable; inspect local configuration and state', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
