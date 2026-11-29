#!/usr/bin/env bash
# Stage the accepted parent and compatible definition artifacts, never the accepted proof.
set -eu
umask 077
exec python3 -I -S - "$@" <<'PY'
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

BASE = "d82dd4d5ddc53bfc09def53d92781e0ff866726f"
ACCEPTED = "fd256b1dee8977c116dace09b7a29f999f96a49b"
CANDIDATE = "L_meta_18823.lean"
PROOF_PATH = f"lean/PEqualNP/Outside/{CANDIDATE}"
THEOREM = "theorem PEqualNP.Outside.L_meta_18823 : ∀ (x1 x2 : Fin (13 : ℕ)), x1 ∈ PEqualNP.HeptadCover.singerLines3 x2 ↔ -x2 ∈ PEqualNP.HeptadCover.singerLines3 (-x1) := by"
PROMPT = f"import PEqualNP.Defs\n\n{THEOREM}\n"
PROBE = """Test whether the single closed pair can be proved by kernel `decide`.
Write the following text verbatim as Probe.lean with pnp_shell, then run
pnp_build on that file. Report the build verdict and the fact that one pair
does not prove the universal statement. Do not browse other proofs.

import PEqualNP.Defs

example : (1 : Fin 13) ∈ PEqualNP.HeptadCover.singerLines3 2 ↔
    -(2 : Fin 13) ∈ PEqualNP.HeptadCover.singerLines3 (-(1 : Fin 13)) := by decide
"""
PINS = ("lakefile.toml", "lake-manifest.json", "lean-toolchain")
GIT_ENV = {
    "PATH": os.environ["PATH"],
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "",
}

# Reuse Lake's version-specific hashes rather than assuming an olean next to
# today's source was built from that source. This hashes inputs; it never
# elaborates the historical candidate or loads the proof workspace.
HASHER = """import Lake.Build.Trace

def main (files : List String) : IO Unit := do
  for file in files do
    let hash ← Lake.computeFileHash ⟨file⟩ (text := file.endsWith ".lean")
    IO.println hash.hex
"""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(repo, *args, **kwargs):
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", repo, *args],
        env=GIT_ENV, stdout=subprocess.PIPE, check=True, **kwargs,
    ).stdout


def extract_parent(repo, output):
    with subprocess.Popen(
        ["git", "-C", repo, "archive", "--format=tar", BASE,
         *(f"lean/{name}" for name in PINS), "lean/PEqualNP/Defs.lean", "lean/PEqualNP/Defs"],
        env=GIT_ENV, stdout=subprocess.PIPE,
    ) as archive:
        # The immutable trusted tree contains no external paths. Preserve only
        # modes permitted by our umask, never archive ownership.
        subprocess.run(
            ["tar", "--extract", "--no-same-owner", "--no-same-permissions", "--directory", output],
            stdin=archive.stdout, env=GIT_ENV, check=True,
        )
        require(archive.wait() == 0, "git archive could not read the trusted parent")


def pinned_inputs(repo, runtime, project):
    for name in PINS:
        require((project / name).read_bytes() == (repo / "lean" / name).read_bytes(),
                f"donor's {name} differs from the historical parent")
    for name in ("lake-manifest.json", "lean-toolchain"):
        require((project / name).read_bytes() == (runtime / name).read_bytes(),
                f"runtime's {name} differs from the historical parent")
    version = re.fullmatch(r"leanprover/lean4:v(\d+\.\d+\.\d+)",
                           (runtime / "lean-toolchain").read_text().strip())
    require(version is not None, "unsupported Lean toolchain pin")
    lean = (runtime / "elan/toolchains" / ("leanprover--lean4---v" + version[1]) / "bin/lean").resolve(strict=True)
    require(lean.is_file() and os.access(lean, os.X_OK), "pinned real Lean executable is unavailable")
    require((repo / "lean/.lake/packages").resolve(strict=True) == runtime / "packages",
            "donor cache does not use the pinned runtime packages")

    paths = []
    # Lake puts dependencies before dependents in LEAN_PATH. Cli is a source
    # dependency which need not have any cached modules for this project.
    for package in reversed(json.loads((project / "lake-manifest.json").read_bytes())["packages"]):
        name = package["name"]
        require(re.fullmatch(r"[A-Za-z0-9_-]+", name), "unexpected package name in pinned manifest")
        pkg = runtime / "packages" / name
        require(git(pkg, "rev-parse", "--verify", "HEAD^{commit}").decode().strip() == package["rev"],
                f"package revision differs from pin: {name}")
        require(not git(pkg, "status", "--porcelain=v1", "--untracked-files=normal"),
                f"pinned package is dirty: {name}")
        root = pkg / ".lake/build/lib/lean"
        if name == "Cli" and not root.is_dir():
            continue
        require(root.is_dir(), f"pinned olean directory unavailable: {name}")
        paths.append(root)
    require((runtime / "packages/mathlib/.lake/build/lib/lean/Mathlib.olean").is_file(),
            "pinned Mathlib artifacts unavailable")
    return lean, version[1], paths


def stage_defs(repo, project, output, lean, version):
    rels = [Path("PEqualNP/Defs.lean")]
    rels += sorted(p.relative_to(project) for p in (project / "PEqualNP/Defs").rglob("*.lean"))
    require(len(rels) > 1, "staged definition sources missing")
    donor = repo / "lean/.lake/build/lib/lean"
    dest = output / "oleans"
    env = {"LC_ALL": "C.UTF-8", "HOME": str(output), "PATH": ""}
    reported = subprocess.check_output([lean, "--version"], cwd=output, env=env, text=True)
    commit = re.search(rf"\bversion {re.escape(version)},.*\bcommit ([0-9a-f]{{40}})", reported)
    require(commit is not None, "cannot establish the pinned Lean compiler version and commit")
    compiler = f"Lean {version}, commit {commit[1]}"

    expected = []
    for rel in rels:
        source = project / rel
        require(source.read_bytes() == (repo / "lean" / rel).read_bytes(),
                f"definition source differs from donor: {rel}")
        trace = json.loads((donor / rel.with_suffix(".trace")).read_bytes())
        require(trace["synthetic"] is False and trace["schemaVersion"] == "2025-09-10",
                f"unsupported cached trace: {rel}")
        inputs = dict(trace["inputs"])
        inputs_for_source = [v for k, v in inputs.items() if k.endswith("/lean/" + rel.as_posix())]
        require(compiler in inputs and len(inputs_for_source) == 1 and
                "Module.leanArgs: #[]" in inputs and "isModule: false" in inputs and
                "Package.id?: (some pequalnp)" in inputs and inputs["options"] == "00000000000006bb" and
                all(value == "00000000000006bb" for _, value in inputs["libs"]),
                f"unexpected definition build inputs: {rel}")
        olean = dest / rel.with_suffix(".olean")
        require(trace["outputs"]["m"] is False and len(trace["outputs"]["o"]) == 1,
                f"unexpected olean format: {rel}")
        artifacts = trace["outputs"]["o"][0]
        require(re.fullmatch(r"[0-9a-f]{16}\.olean", artifacts), f"unexpected olean trace hash: {rel}")
        olean.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(donor / rel.with_suffix(".olean"), olean)
        expected.extend([(source, inputs_for_source[0]), (olean, artifacts.removesuffix(".olean"))])

    helper = output / "CacheHashes.lean"
    try:
        helper.write_text(HASHER, encoding="utf-8")
        hashes = subprocess.check_output([lean, "--run", helper, *(p for p, _ in expected)],
                                         cwd=output, env=env, text=True).splitlines()
        require(len(hashes) == len(expected), "Lean did not report the expected cache hashes")
        for (path, wanted), found in zip(expected, hashes):
            require(found == wanted, f"cached definition provenance differs: {path.relative_to(output)}")
    finally:
        helper.unlink(missing_ok=True)
    return dest


def main():
    if len(sys.argv) != 4:
        sys.exit("usage: stage-replay.sh PROOF_REPO PINNED_RUNTIME OUTPUT_DIR")
    repo, runtime = (Path(path).resolve(strict=True) for path in sys.argv[1:3])
    requested = Path(sys.argv[3]).absolute()
    require(requested.name not in ("", ".", ".."), "expected a new output directory name")
    output = requested.parent.resolve(strict=True) / requested.name
    require(not any(output == root or root in output.parents for root in (repo, runtime)),
            "output must be outside the source and runtime roots")

    require(git(repo, "rev-list", "--parents", "--max-count=1", ACCEPTED).decode().split()
            == [ACCEPTED, BASE], "fixture's accepted parent differs from the pin")
    git(repo, "merge-base", "--is-ancestor", ACCEPTED, "refs/remotes/upstream/main")
    require(not git(repo, "ls-tree", BASE, "--", PROOF_PATH), "base already contains the candidate")
    require(git(repo, "diff-tree", "--no-commit-id", "-r", "--name-status", ACCEPTED).decode().splitlines()
            == [f"A\t{PROOF_PATH}"], "accepted revision does not add exactly the historical candidate")
    accepted = git(repo, "show", f"{ACCEPTED}:{PROOF_PATH}").decode().splitlines()
    require([line for line in accepted if line.startswith("import ")] == ["import PEqualNP.Defs"] and
            THEOREM in accepted, "operator-pinned statement differs from the accepted revision")

    output.mkdir(mode=0o700)
    try:
        extract_parent(repo, output)
        project = output / "lean"
        lean, version, lean_path = pinned_inputs(repo, runtime, project)
        lean_path.append(stage_defs(repo, project, output, lean, version))
        config = {
            "source": str(project), "lean": str(lean), "lean_path": [str(p) for p in lean_path],
            "prompt": PROMPT, "probe": PROBE, "base": BASE, "accepted": ACCEPTED, "candidate": CANDIDATE,
        }
        (output / "statement.lean").write_text(PROMPT, encoding="utf-8")
        (output / "replay.json").write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n",
                                            encoding="utf-8")
    except BaseException:
        shutil.rmtree(output)
        raise
    print(output / "replay.json")


try:
    main()
except (OSError, ValueError, subprocess.SubprocessError) as error:
    sys.exit(f"stage-replay.sh: {error}")
PY
