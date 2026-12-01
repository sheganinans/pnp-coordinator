import gleam/int
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string

pub type Config {
  Config(
    source: String,
    lean: String,
    lean_paths: List(String),
    tools: List(String),
    checker: String,
  )
}

pub type Class {
  Cheap
  ReadOnly
  Diagnostic
  Solver
  Build
  Verify
}

pub type Outcome {
  Outcome(status: Int, output: String, duration_ms: Int, peak_kib: Int)
}

pub type VerifyPhases {
  VerifyPhases(
    terminal_phase: String,
    build_ran: Bool,
    replay_ran: Bool,
    build_wall_ms: Option(Int),
    replay_wall_ms: Option(Int),
  )
}

type NativeTimings =
  Option(#(Bool, Bool, Int, Int))

@external(erlang, "proof_sandbox_ffi", "execute")
fn execute(
  wall_ms: Int,
  output_bytes: Int,
  address_mib: Int,
  args: List(String),
  fault: Int,
  timed: Bool,
) -> #(Int, Int, Int, Int, String, String, NativeTimings)

@external(erlang, "proof_sandbox_ffi", "monotonic_ms")
fn monotonic_ms() -> Int

@external(erlang, "proof_sandbox_ffi", "is_directory")
fn is_directory(path: String) -> Bool

@external(erlang, "proof_sandbox_ffi", "is_regular")
fn is_regular(path: String) -> Bool

@external(erlang, "proof_sandbox_ffi", "exists")
fn exists(path: String) -> Bool

@external(erlang, "proof_sandbox_ffi", "list_directory")
fn list_directory(path: String) -> Result(List(String), Nil)

@external(erlang, "proof_sandbox_ffi", "system_executable")
fn system_executable(name: String) -> Result(String, Nil)

/// Run argv without interpreting it as shell text. For a shell snippet pass
/// ["bash", "--noprofile", "--norc", "-c", command].
///
/// ReadOnly ignores scratch and runs from the pinned, read-only /proof.
///
/// Verify takes [filename, qualified_module, exact_statement]. Its scratch
/// must be a private candidate directory never mounted in a Shell invocation.
/// Verify statuses: 0 accepted by checklemma, 1 rejected by checklemma,
/// 2 source did not compile, 3 infrastructure/checker fault, 124 deadline,
/// 125 output limit, 130 cancellation. Ordinary commands retain exit codes.
/// `peak_kib` is Linux wait4's largest observed process RSS, not aggregate RAM.
pub fn run(
  config: Config,
  scratch: String,
  class: Class,
  args: List(String),
) -> Outcome {
  run_with_output(config, scratch, class, args, None, False, only_outcome)
}

/// Run the same trusted Verify, with observations from the native driver when
/// available. A wall time includes supervisor startup and cleanup; `*_ran`
/// means the launcher was forked, not that Lean or checklemma issued a verdict.
@internal
pub fn run_verify(
  config: Config,
  scratch: String,
  args: List(String),
) -> #(Outcome, Option(VerifyPhases)) {
  run_with_output(config, scratch, Verify, args, None, True, fn(outcome, phase, timings) {
    #(outcome, option.map(timings, fn(timing) {
      let #(build_ran, replay_ran, build_ms, replay_ms) = timing
      let #(terminal_phase, build_wall_ms, replay_wall_ms) = case phase {
        1 -> #("build", Some(build_ms), None)
        2 -> #("replay", Some(build_ms), Some(replay_ms))
        _ -> #("setup", None, None)
      }
      VerifyPhases(terminal_phase, build_ran, replay_ran, build_wall_ms, replay_wall_ms)
    }))
  })
}

fn only_outcome(outcome: Outcome, _: Int, _: NativeTimings) -> Outcome {
  outcome
}

/// Run only the pinned Lean compile, with private scratch read-only and exactly
/// three fixed writable artifact files. Other commands get no build mount.
pub fn build(
  config: Config,
  scratch: String,
  output: String,
  file: String,
) -> Outcome {
  run_with_output(config, scratch, Build, [file], Some(output), False, only_outcome)
}

fn run_with_output(
  config: Config,
  scratch: String,
  class: Class,
  args: List(String),
  output: Option(String),
  timed: Bool,
  report: fn(Outcome, Int, NativeTimings) -> a,
) -> a {
  let started = monotonic_ms()
  let fault = case class {
    Verify -> 3
    _ -> 126
  }
  let reply = case plan(config, scratch, class, args, output) {
    Error(message) -> #(1, fault, 0, 0, "sandbox: " <> message <> "\n", "", None)
    Ok(argv) -> {
      let #(wall_ms, output_bytes, address_mib) = limits(class)
      execute(wall_ms, output_bytes, address_mib, argv, fault, timed)
    }
  }
  let #(reason, status, phase, peak, build_output, checker_output, timings) = reply
  let verdict = case class, reason, phase, status, args {
    _, 2, _, _, _ -> 124
    _, 3, _, _, _ -> 125
    _, 4, _, _, _ -> 130
    Verify, 0, 1, 1, [_, module_name, _] ->
      case compiler_rejected(build_output, module_name) {
        True -> 2
        False -> 3
      }
    Verify, 0, 2, 0, [_, module_name, _] ->
      case
        has_line_prefix(
          checker_output,
          "ACCEPTED (check): " <> module_name <> ";",
        )
      {
        True -> 0
        False -> 3
      }
    Verify, 0, 2, 1, _ ->
      case has_line_prefix(checker_output, "REJECTED (") {
        True -> 1
        False -> 3
      }
    Verify, _, _, _, _ -> 3
    _, _, _, _, _ -> status
  }
  let output = case build_output <> checker_output, reason {
    "", 2 -> "sandbox: deadline exceeded\n"
    "", 3 -> "sandbox: output limit exceeded\n"
    "", 4 -> "sandbox: cancelled\n"
    text, _ -> text
  }
  report(Outcome(verdict, output, monotonic_ms() - started, peak), phase, timings)
}

fn limits(class: Class) -> #(Int, Int, Int) {
  case class {
    Cheap | ReadOnly -> #(10_000, 64 * 1024, 1024)
    // Pinned Lean 4.36 reserves 1 GiB of address space per C++ thread stack.
    Diagnostic -> #(60_000, 64 * 1024, 8192)
    Solver -> #(180_000, 128 * 1024, 4096)
    // Compiling with two Lean workers and #eval needs more stack mappings.
    Build -> #(180_000, 128 * 1024, 16_384)
    // The exact checker imports independent environments and maps the
    // compiled library several times; do not confuse address space with RSS.
    Verify -> #(600_000, 256 * 1024, 32_768)
  }
}

fn plain_arg(value: String) -> Bool {
  !string.contains(value, "\u{0}")
}

fn relative_parts(path: String) -> Bool {
  plain_arg(path)
  && list.all(string.split(path, "/"), fn(part) {
    part != "" && part != "." && part != ".."
  })
}

fn absolute(path: String) -> Bool {
  string.starts_with(path, "/") && relative_parts(string.drop_start(path, 1))
}

fn directory(path: String) -> Bool {
  absolute(path) && is_directory(path)
}

fn toolchain(lean: String) -> Result(String, String) {
  case
    absolute(lean) && string.ends_with(lean, "/bin/lean") && is_regular(lean)
  {
    True -> {
      let root = string.drop_end(lean, 9)
      case directory(root <> "/lib/lean") && is_regular(root <> "/bin/lake") {
        True -> Ok(root)
        False -> Error("pinned Lean sysroot must contain lib/lean and bin/lake")
      }
    }
    False -> Error("lean must be the absolute pinned bin/lean executable")
  }
}

fn plan(
  config: Config,
  scratch: String,
  class: Class,
  args: List(String),
  output: Option(String),
) -> Result(List(String), String) {
  case
    { class == ReadOnly || directory(scratch) }
    && list.all(config.lean_paths, directory)
    && list.all(args, plain_arg)
  {
    False ->
      Error(
        "expected staged olean roots, valid argv and the required private directory",
      )
    True -> {
      use root <- result.try(toolchain(config.lean))
      let roots = indexed(config.lean_paths, "/oleans/")
      let base = common_mounts(root, roots)
      case class, args {
        Verify, [filename, module_name, statement] ->
          verify_plan(
            config,
            scratch,
            roots,
            base,
            filename,
            module_name,
            statement,
          )
        Verify, _ ->
          Error("verify expects filename, module and the exact statement")
        Build, [file] ->
          case output {
            Some(output) ->
              case
                string.byte_size(file) <= 100
                && directory(output)
                && relative_parts(file)
                && !string.contains(file, "/")
                && string.ends_with(file, ".lean")
              {
                True ->
                  run_plan(config, scratch, class, roots, base, [
                    "/bin/bash", "--noprofile", "--norc", "-ec", compile_build(),
                    "pnp-build", "./" <> file,
                  ], Some(output))
                False -> Error("build requires a top-level .lean file and private output directory")
              }
            None -> Error("build requires a bound private output directory")
          }
        Build, _ -> Error("build expects exactly one scratch filename")
        _, [cmd, ..] if cmd != "" ->
          run_plan(config, scratch, class, roots, base, args, None)
        _, _ -> Error("expected nonempty argv")
      }
    }
  }
}

fn indexed(paths: List(String), prefix: String) -> List(#(String, String)) {
  list.index_map(paths, fn(path, index) {
    #(path, prefix <> int.to_string(index))
  })
}

fn ro_mounts(paths: List(#(String, String))) -> List(String) {
  list.flat_map(paths, fn(pair) { ["--ro-bind", pair.0, pair.1] })
}

fn common_mounts(root: String, roots: List(#(String, String))) -> List(String) {
  let args = [
    "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
    "--new-session", "--clearenv", "--hostname", "pnp-proof", "--cap-drop",
    "ALL", "--dev", "/dev", "--proc", "/proc", "--size", "134217728", "--tmpfs",
    "/tmp", "--dir", "/tmp/home", "--ro-bind", root, "/toolchain",
  ]
  let libraries =
    list.flat_map(
      ["/lib", "/lib64", "/usr/lib", "/usr/lib64", "/nix/store"],
      fn(path) { ["--ro-bind-try", path, path] },
    )
  list.flatten([args, libraries, ro_mounts(roots)])
}

fn environment(path: List(String), lean_path: List(String)) -> List(String) {
  list.flat_map(
    [
      #("HOME", "/tmp/home"),
      #("TMPDIR", "/tmp"),
      #("LC_ALL", "C"),
      #("TERM", "dumb"),
      #("PATH", string.join(path, ":")),
      #("LEAN_SYSROOT", "/toolchain"),
      #("LEAN_PATH", string.join(lean_path, ":")),
      #("LAKE_ARTIFACT_CACHE", "false"),
    ],
    fn(pair) { ["--setenv", pair.0, pair.1] },
  )
}

fn system_bins(names: List(String), path: String) -> List(#(String, String)) {
  list.filter_map(names, fn(name) {
    result.map(system_executable(name), fn(host) {
      #(host, path <> "/" <> name)
    })
  })
}

fn run_plan(
  config: Config,
  scratch: String,
  class: Class,
  roots: List(#(String, String)),
  base: List(String),
  argv: List(String),
  output: Option(String),
) -> Result(List(String), String) {
  case
    directory(config.source) && list.all(config.tools, directory),
    system_executable("bash")
  {
    True, Ok(bash) -> {
      let tools = indexed(config.tools, "/tools/")
      let bins =
        system_bins(
          [
            "awk", "basename", "cat", "chmod", "cmp", "cp", "cut", "date",
            "diff", "dirname", "env", "file", "find", "git", "grep", "head",
            "id", "ls", "mkdir", "mv", "od", "printf", "printenv", "pwd",
            "python3", "readlink", "realpath", "rg", "rm", "sed", "seq", "sleep",
            "sort", "stat", "tail", "tee", "touch", "tr", "uniq", "wc", "xargs",
            "yes",
          ],
          "/bin",
        )
      let path = [
        "/toolchain/bin",
        "/bin",
        ..list.map(tools, fn(pair) { pair.1 })
      ]
      let env = environment(path, list.map(roots, fn(pair) { pair.1 }))
      let #(scratch_mount, cwd) = case class, output {
        ReadOnly, _ -> #([], "/proof")
        Build, Some(output) -> #(
          [
            "--ro-bind", scratch, "/scratch",
            "--ro-bind", output, "/build-output",
            ..list.flat_map(
              ["result.olean", "result.olean.server", "result.olean.private"],
              fn(file) {
                ["--bind", output <> "/" <> file, "/build-output/" <> file]
              },
            )
          ],
          "/scratch",
        )
        _, _ -> #(["--bind", scratch, "/scratch"], "/scratch")
      }
      let mounts = [
        "--ro-bind", config.source, "/proof", "--symlink", "/bin/bash",
        "/bin/sh", "--symlink", "/bin/env", "/usr/bin/env", "--symlink",
        "/toolchain/bin/lean", "/bin/lean", "--symlink", "/toolchain/bin/lake",
        "/bin/lake",
      ]
      let git = [
        "--setenv", "GIT_CONFIG_NOSYSTEM", "1", "--setenv", "GIT_CONFIG_GLOBAL",
        "/dev/null", "--setenv", "GIT_TERMINAL_PROMPT", "0", "--setenv",
        "PYTHONDONTWRITEBYTECODE", "1",
      ]
      Ok(
        list.flatten([
          ["run"],
          base,
          mounts,
          scratch_mount,
          ro_mounts([#(bash, "/bin/bash"), ..bins]),
          ro_mounts(tools),
          env,
          git,
          ["--remount-ro", "/", "--chdir", cwd, "--"],
          argv,
        ]),
      )
    }
    _, _ ->
      Error(
        "expected a staged read-only source tree, trusted tool directories and system bash",
      )
  }
}

fn compile_build() -> String {
  "/toolchain/bin/lean -j 2 -o /tmp/result.olean \"$1\"
[[ -f /tmp/result.olean && ! -L /tmp/result.olean && -s /tmp/result.olean ]] || exit 126
for suffix in '' .server .private; do
  source=/tmp/result.olean$suffix
  if [[ -f \"$source\" && ! -L \"$source\" ]]; then
    /bin/cat -- \"$source\" > /build-output/result.olean$suffix
  fi
done"
}

fn verify_plan(
  config: Config,
  scratch: String,
  roots: List(#(String, String)),
  base: List(String),
  filename: String,
  module_name: String,
  statement: String,
) -> Result(List(String), String) {
  let file = case string.starts_with(filename, "/scratch/") {
    True -> string.drop_start(filename, 9)
    False -> filename
  }
  let parts = string.split(module_name, ".")
  case
    relative_parts(file)
    && string.ends_with(file, ".lean")
    && absolute(config.checker)
    && is_regular(config.checker)
    && string.byte_size(statement) > 0
    && string.byte_size(statement) <= 65_536,
    parts,
    list.all(parts, identifier)
  {
    True, [package, next, ..rest], True
      if package == "PEqualNP" || package == "CheckerSuite"
    -> {
      use projection <- result.try(
        project_package(roots, package, [next, ..rest]),
      )
      let path = "/frozen/" <> string.join(parts, "/") <> ".lean"
      let olean = "/candidate/" <> string.join(parts, "/") <> ".olean"
      let lean_path = list.map(roots, fn(pair) { pair.1 })
      let build_env = environment(["/toolchain/bin", "/build-bin"], lean_path)
      let check_env =
        environment(["/toolchain/bin"], ["/candidate", ..lean_path])
      let build_tools = system_bins(["bash", "cat"], "/build-bin")
      case build_tools {
        [_, _] -> {
          let build =
            list.flatten([
              base,
              build_env,
              ro_mounts(build_tools),
              [
                "--ro-bind",
                "@source",
                path,
                "--bind",
                "@olean",
                "/export/result.olean",
                "--bind",
                "@server",
                "/export/result.olean.server",
                "--bind",
                "@private",
                "/export/result.olean.private",
                "--remount-ro",
                "/",
                "--chdir",
                "/frozen",
                "--",
                "/build-bin/bash",
                "--noprofile",
                "--norc",
                "-ec",
                compile_frozen(),
                "verify-build",
                path,
              ],
            ])
          let checker =
            list.flatten([
              base,
              projection,
              check_env,
              [
                "--ro-bind",
                "@statement",
                "/trusted/statement.txt",
                "--ro-bind",
                config.checker,
                "/trusted/checklemma",
                "--ro-bind",
                "@olean",
                olean,
                "--ro-bind-try",
                "@server",
                olean <> ".server",
                "--ro-bind-try",
                "@private",
                olean <> ".private",
                "--remount-ro",
                "/",
                "--chdir",
                "/tmp",
                "--",
                "/trusted/checklemma",
                module_name,
                "/trusted/statement.txt",
                "check",
              ],
            ])
          Ok(
            list.flatten([
              [
                "verify",
                scratch,
                file,
                statement,
                int.to_string(list.length(build)),
              ],
              build,
              ["--checker"],
              checker,
            ]),
          )
        }
        _ ->
          Error("verify needs system bash and cat to export compiled artifacts")
      }
    }
    _, _, _ ->
      Error(
        "verify needs a scratch-relative Lean file, project module, trusted checker and statement",
      )
  }
}

fn compile_frozen() -> String {
  "/toolchain/bin/lean --root=/frozen -j 2 -o /tmp/result.olean \"$1\"
for suffix in '' .server .private; do
  source=/tmp/result.olean$suffix
  if [[ -f \"$source\" && ! -L \"$source\" ]]; then
    /build-bin/cat -- \"$source\" > /export/result.olean$suffix
  fi
done"
}

fn identifier(value: String) -> Bool {
  case string.to_utf_codepoints(value) {
    [first, ..rest] ->
      ascii_letter(string.utf_codepoint_to_int(first))
      && list.all(rest, fn(c) {
        let n = string.utf_codepoint_to_int(c)
        ascii_letter(n) || n >= 48 && n <= 57 || n == 95
      })
    _ -> False
  }
}

fn ascii_letter(n: Int) -> Bool {
  n >= 65 && n <= 90 || n >= 97 && n <= 122
}

// Lean resolves a package root before an individual olean. Merely appending
// an isolated candidate root cannot work when a pinned root owns PEqualNP.
// Project that same trusted package at /candidate, linking pinned siblings
// to their read-only mounts. Insert only the one generated module, and never
// mask an existing pinned module or expose the compiler's writable directory.
fn project_package(
  roots: List(#(String, String)),
  package: String,
  tail: List(String),
) -> Result(List(String), String) {
  let chosen =
    list.find(roots, fn(pair) {
      is_directory(pair.0 <> "/" <> package)
      || exists(pair.0 <> "/" <> package <> ".olean")
    })
  let target = "/candidate/" <> package
  case chosen {
    Error(_) -> Ok(["--dir", target])
    Ok(#(host, mounted)) -> {
      let from = host <> "/" <> package
      let link = mounted <> "/" <> package
      use branches <- result.try(project_branch(from, link, target, tail))
      let root_files =
        list.flat_map(
          [".olean", ".olean.private", ".olean.server", ".ir", ".ir.sig"],
          fn(suffix) {
            case exists(from <> suffix) {
              True -> ["--symlink", link <> suffix, target <> suffix]
              False -> []
            }
          },
        )
      Ok(list.append(root_files, branches))
    }
  }
}

fn project_branch(
  host: String,
  mounted: String,
  target: String,
  tail: List(String),
) -> Result(List(String), String) {
  case is_directory(host), tail {
    False, _ ->
      case exists(host) {
        True ->
          Error("generated module path conflicts with a pinned cache entry")
        False -> Ok(["--dir", target])
      }
    True, _ -> {
      use names <- result.try(result.replace_error(
        list_directory(host),
        "could not read pinned package root",
      ))
      case tail {
        [module_name] -> {
          let suffixes = [
            ".olean",
            ".olean.private",
            ".olean.server",
            ".ir",
            ".ir.sig",
          ]
          case
            list.any(suffixes, fn(suffix) {
              list.contains(names, module_name <> suffix)
            })
          {
            True ->
              Error("generated module would shadow an immutable pinned module")
            False -> Ok(["--dir", target, ..links(names, mounted, target)])
          }
        }
        [next, following, ..rest] -> {
          use branch <- result.try(
            project_branch(
              host <> "/" <> next,
              mounted <> "/" <> next,
              target <> "/" <> next,
              [following, ..rest],
            ),
          )
          let siblings = list.filter(names, fn(name) { name != next })
          Ok(
            list.flatten([
              ["--dir", target],
              links(siblings, mounted, target),
              branch,
            ]),
          )
        }
        [] -> Error("missing generated module basename")
      }
    }
  }
}

fn links(names: List(String), mounted: String, target: String) -> List(String) {
  list.flat_map(names, fn(name) {
    ["--symlink", mounted <> "/" <> name, target <> "/" <> name]
  })
}

fn has_line_prefix(text: String, prefix: String) -> Bool {
  list.any(string.split(text, "\n"), fn(line) {
    string.starts_with(line, prefix)
  })
}

fn compiler_rejected(output: String, module_name: String) -> Bool {
  let relative = string.replace(module_name, ".", "/") <> ".lean:"
  list.any(string.split(output, "\n"), fn(line) {
    string.starts_with(line, "error: /frozen/" <> relative)
    || string.starts_with(line, "error: " <> relative)
    || {
      {
        string.starts_with(line, "/frozen/" <> relative)
        || string.starts_with(line, relative)
      }
      && string.contains(line, ": error:")
    }
  })
}
