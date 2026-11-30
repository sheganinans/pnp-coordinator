import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode.{type Decoder}
import gleam/int
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string
import proof_runtime/proof_inputs

const upstream = "open-goat/pequalnp-proofs"

const max_viewer_bytes = 65_536

const max_pull_bytes = 524_288

const max_file_response_bytes = 2_097_152

/// Trusted local inputs, not values to recover from a PR. `commit` and
/// `git_blob` must come from the exact checked, plain-file commit. The gap
/// determines its one allowed path; the gap and proof pin determine the donor
/// fork branch. `number` is the specific upstream PR under reconciliation.
pub type Expected {
  Expected(
    owner: String,
    gap: String,
    proof_pin: String,
    lease: String,
    commit: String,
    git_blob: String,
    number: Int,
  )
}

/// `ref` is the commit actually requested by the caller, not metadata
/// inferred from the response. The body alone cannot establish this pin.
pub type ContentsReadback {
  ContentsReadback(ref: String, body: String)
}

/// Bodies of successful authenticated GETs from the trusted GitHub transport:
/// `/user`, upstream `/pulls/{number}`, upstream `/pulls/{number}/files`
/// (first page, `per_page=2`), and, for a merge, upstream `/contents/{path}`
/// at the explicit commit `ref`. The caller verifies origin, request routing,
/// authentication, response status and completeness before supplying them.
pub type Readback {
  Readback(
    viewer: String,
    pull: String,
    files: String,
    contents: Option(ContentsReadback),
  )
}

/// A pending PR is not upstream acceptance. `MergedExact` records a merge
/// with the checked blob at its merge commit, not a separate checker verdict.
pub type Receipt {
  OpenPending(number: Int, url: String)
  MergedExact(number: Int, url: String, merge_commit: String)
}

/// Redacted failures never include a response body, lease, or account value.
pub type ReadbackError {
  InvalidExpectation
  ViewerUnconfirmed
  PullUnconfirmed
  AddedFileUnconfirmed
  MergeContentsUnconfirmed
}

type Ref {
  Ref(name: String, repo: String, sha: String)
}

type PullState {
  Open
  MergedAt(String)
}

@external(erlang, "proof_provider_ffi", "strict_json")
fn strict_json(body: String) -> Result(Dynamic, Nil)

@external(erlang, "proof_provider_ffi", "desk_gap_id")
fn valid_gap(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_lease_id")
fn valid_lease(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_handle")
fn valid_login(value: String) -> Bool

/// Check the identity and exact file in the supplied observations. This is a
/// pure readback validator; it neither verifies the transport nor grants
/// publication or lease authority, and it does not make the reads atomic.
pub fn confirm(
  expected: Expected,
  observed: Readback,
) -> Result(Receipt, ReadbackError) {
  use _ <- result.try(require(
    expected.number > 0
      && expected.number <= 9_223_372_036_854_775_807
      && valid_login(expected.owner)
      && valid_gap(expected.gap)
      && valid_lease(expected.lease)
      && proof_inputs.accepted_pin(expected.proof_pin)
      && proof_inputs.accepted_pin(expected.commit)
      && proof_inputs.accepted_pin(expected.git_blob),
    InvalidExpectation,
  ))
  let owner = string.lowercase(expected.owner)
  use viewer <- result.try(parse(
    observed.viewer,
    max_viewer_bytes,
    decode.at(["login"], decode.string),
    ViewerUnconfirmed,
  ))
  use _ <- result.try(require(matches_login(viewer, owner), ViewerUnconfirmed))

  let url = "https://github.com/" <> upstream <> "/pull/" <> int.to_string(expected.number)
  use state <- result.try(confirm_pull(expected, owner, url, observed.pull))
  let path = "lean/PEqualNP/Outside/" <> string.replace(expected.gap, "-", "_") <> ".lean"
  use files <- result.try(parse(
    observed.files,
    max_file_response_bytes,
    decode.list(file_decoder()),
    AddedFileUnconfirmed,
  ))
  use _ <- result.try(case files {
    [#(observed_path, "added", blob)] if observed_path == path && blob == expected.git_blob ->
      Ok(Nil)
    _ -> Error(AddedFileUnconfirmed)
  })

  case state {
    Open -> Ok(OpenPending(expected.number, url))
    MergedAt(commit) -> {
      use _ <- result.try(confirm_contents(observed.contents, path, commit, expected.git_blob))
      Ok(MergedExact(expected.number, url, commit))
    }
  }
}

fn confirm_pull(
  expected: Expected,
  owner: String,
  url: String,
  body: String,
) -> Result(PullState, ReadbackError) {
  let decoder = {
    use number <- decode.field("number", decode.int)
    use observed_url <- decode.field("html_url", decode.string)
    use author <- decode.then(decode.at(["user", "login"], decode.string))
    use base <- decode.field("base", ref_decoder())
    use head <- decode.field("head", ref_decoder())
    use description <- decode.field("body", decode.string)
    use count <- decode.field("changed_files", decode.int)
    use state <- decode.field("state", decode.string)
    use merged <- decode.field("merged", decode.bool)
    use merge <- decode.optional_field("merge_commit_sha", None, decode.optional(decode.string))
    decode.success(#(number, observed_url, author, base, head, description, count, state, merged, merge))
  }
  use #(number, observed_url, author, base, head, description, count, state, merged, merge) <-
    result.try(parse(body, max_pull_bytes, decoder, PullUnconfirmed))
  let branch = expected.gap <> "-" <> string.slice(expected.proof_pin, 0, 16)
  let fork = owner <> "/pequalnp-proofs"
  use _ <- result.try(require(
    number == expected.number
      && observed_url == url
      && matches_login(author, owner)
      && base.name == "main"
      && base.repo == upstream
      && proof_inputs.accepted_pin(base.sha)
      && head.name == branch
      && head.repo == fork
      && head.sha == expected.commit
      && lease_line_matches(description, expected.lease)
      && count == 1,
    PullUnconfirmed,
  ))
  case state, merged, merge {
    "open", False, _ -> Ok(Open)
    "closed", True, Some(commit) -> {
      use _ <- result.try(require(proof_inputs.accepted_pin(commit), PullUnconfirmed))
      Ok(MergedAt(commit))
    }
    _, _, _ -> Error(PullUnconfirmed)
  }
}

fn ref_decoder() -> Decoder(Ref) {
  use name <- decode.field("ref", decode.string)
  use repo <- decode.then(decode.at(["repo", "full_name"], decode.string))
  use sha <- decode.field("sha", decode.string)
  decode.success(Ref(name, repo, sha))
}

fn file_decoder() -> Decoder(#(String, String, String)) {
  use path <- decode.field("filename", decode.string)
  use status <- decode.field("status", decode.string)
  use blob <- decode.field("sha", decode.string)
  decode.success(#(path, status, blob))
}

fn confirm_contents(
  contents: Option(ContentsReadback),
  path: String,
  commit: String,
  blob: String,
) -> Result(Nil, ReadbackError) {
  case contents {
    Some(ContentsReadback(ref, body)) if ref == commit -> {
      let decoder = {
        use observed_path <- decode.field("path", decode.string)
        use kind <- decode.field("type", decode.string)
        use sha <- decode.field("sha", decode.string)
        decode.success(#(observed_path, kind, sha))
      }
      use #(observed_path, kind, sha) <-
        result.try(parse(body, max_file_response_bytes, decoder, MergeContentsUnconfirmed))
      require(observed_path == path && kind == "file" && sha == blob, MergeContentsUnconfirmed)
    }
    _ -> Error(MergeContentsUnconfirmed)
  }
}

fn matches_login(login: String, owner: String) -> Bool {
  valid_login(login) && string.lowercase(login) == owner
}

fn lease_line_matches(description: String, lease: String) -> Bool {
  let line = "Lease: " <> lease
  description == line
    || string.starts_with(description, line <> "\n")
    || string.starts_with(description, line <> "\r\n")
}

fn parse(body: String, limit: Int, decoder: Decoder(a), error: ReadbackError) -> Result(a, ReadbackError) {
  use _ <- result.try(require(string.byte_size(body) <= limit, error))
  use value <- result.try(strict_json(body) |> result.replace_error(error))
  decode.run(value, decoder) |> result.replace_error(error)
}

fn require(condition: Bool, error: ReadbackError) -> Result(Nil, ReadbackError) {
  case condition {
    True -> Ok(Nil)
    False -> Error(error)
  }
}
