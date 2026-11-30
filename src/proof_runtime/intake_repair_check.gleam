//// Stage and verify a manually authorized replacement without opening a worker.

import gleam/int
import gleam/result
import gleam/string
import proof_runtime/generation
import proof_runtime/ordinary_desk
import proof_runtime/os
import proof_runtime/proof_inputs
import proof_runtime/sandbox

@external(erlang, "proof_os_ffi", "check_private_tree")
fn check_private_tree(path: String) -> Result(Nil, String)

@external(erlang, "proof_os_ffi", "mkdir_fresh_private")
fn mkdir_fresh_private(path: String) -> Result(Nil, String)

@external(erlang, "proof_os_ffi", "frozen_sha256")
fn frozen_sha256(path: String) -> Result(String, String)

/// The caller binds inputs to the authorized pin and allocates a fresh
/// `STATE/candidates/<positive decimal id>` path for publisher compatibility.
/// The verifier checks path provenance and freshness; only the frozen file
/// is passed to Lean and the pinned checker.
pub fn verify(
  inputs: proof_inputs.Inputs,
  grant: ordinary_desk.Grant,
  candidate_dir: String,
  relative_file: String,
  digest: String,
  private_run_root: String,
) -> Result(String, String) {
  use _ <- result.try(proof_inputs.validate(inputs)
    |> result.replace_error("repair verification infrastructure: invalid pinned inputs"))
  use _ <- result.try(require(proof_inputs.accepted_pin(inputs.pin),
    "repair verification infrastructure: invalid proof pin"))
  let stem = string.replace(grant.id, "-", "_")
  let name = stem <> ".lean"
  use _ <- result.try(require(stem != "" && !string.contains(stem, "/")
    && !string.contains(stem, "\u{0}") && !string.contains(stem, "\n")
    && relative_file == name && grant.path == "lean/PEqualNP/Outside/" <> name
    && grant.module == "PEqualNP.Outside." <> stem
    && generation.valid_fingerprint(digest),
    "repair source: expected the assigned basename and exact SHA-256"))
  use _ <- result.try(check_private_tree(candidate_dir)
    |> result.replace_error("repair source: candidate directory is not owner-private or trusted"))
  use _ <- result.try(mkdir_fresh_private(private_run_root)
    |> result.replace_error("repair verification infrastructure: run directory is not fresh and private"))
  use #(frozen, actual) <- result.try(os.freeze(candidate_dir, name, private_run_root)
    |> result.map_error(freeze_error))
  use _ <- result.try(require(frozen == private_run_root <> "/" <> name,
    "repair verification infrastructure: frozen path did not match"))
  use _ <- result.try(require(actual == digest, "repair source: SHA-256 did not match"))
  use _ <- result.try(require_frozen_digest(frozen, digest))
  let verdict = sandbox.run(inputs.environment, private_run_root, sandbox.Verify, [
    name, grant.module, grant.statement,
  ])
  use _ <- result.try(require_frozen_digest(frozen, digest))
  // Verify reports classified outcomes, not the raw exit of either child.
  case verdict.status {
    0 -> Ok(frozen)
    1 -> Error("repair proof rejected by the pinned checker")
    2 -> Error("repair source did not compile")
    status -> Error("repair verification infrastructure: sandbox status " <> int.to_string(status))
  }
}

fn require_frozen_digest(path: String, digest: String) -> Result(Nil, String) {
  case frozen_sha256(path) {
    Ok(actual) if actual == digest -> Ok(Nil)
    _ -> Error("repair verification infrastructure: frozen bytes or provenance did not match")
  }
}

fn freeze_error(reason: String) -> String {
  case reason {
    "freeze: scratch_unavailable" | "freeze: candidate_not_regular_or_missing"
    | "freeze: candidate_too_large" | "freeze: candidate_read_failed" ->
      "repair source: cannot read the exact regular candidate"
    _ -> "repair verification infrastructure: unable to freeze candidate"
  }
}

fn require(condition: Bool, error: String) -> Result(Nil, String) {
  case condition {
    True -> Ok(Nil)
    False -> Error(error)
  }
}
