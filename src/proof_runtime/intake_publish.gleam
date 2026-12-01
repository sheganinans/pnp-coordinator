//// Owner-only publication for the exact kernel-checked ordinary grant.
//// A successful write reply is only a hint. The journal never grants a second
//// send for an unresolved phase, including when the corresponding GET is absent.

import gleam/bit_array
import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode.{type Decoder}
import gleam/int
import gleam/json
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string
import proof_runtime/journal
import proof_runtime/ordinary_pr_receipt
import proof_runtime/os
import proof_runtime/proof_inputs
import sqlight

pub type Candidate {
  Candidate(lease: String, gap: String, pin: String, path: String, digest: String)
}

/// Original ordinary identity plus the latest exactly confirmed head and blob.
pub type RepairBinding {
  RepairBinding(original: Candidate, number: Int, head: String, blob: String)
}

pub opaque type Config {
  Config(owner: String, key_file: String, source: String, guard: String,
    api: String, git: String, ca: Option(String), binding: String)
}

type Session
type Prepared

type Fence {
  Fence(candidate: Candidate, binding: String, commit: String, blob: String,
    phase: Phase, number: Option(Int))
}

type Phase {
  PushPending
  ForkConfirmed
  PullPending
  Confirmed
}

const upstream = "/repos/open-goat/pequalnp-proofs"
const repo = "/pequalnp-proofs"
const journal_error = "cannot access the publication journal"
const unresolved_push = "fork write is unresolved; the exact branch head was not confirmed"
const unresolved_pull = "PR write is unresolved; the exact upstream PR was not confirmed"

const schema = "
CREATE TABLE IF NOT EXISTS intake_publication (
  lease TEXT PRIMARY KEY NOT NULL,
  gap TEXT NOT NULL,
  pin TEXT NOT NULL,
  candidate_path TEXT NOT NULL,
  digest TEXT NOT NULL,
  binding TEXT NOT NULL,
  commit_sha TEXT NOT NULL,
  blob_sha TEXT NOT NULL,
  phase TEXT NOT NULL CHECK(phase IN ('push','fork','pull','confirmed')),
  pr_number INTEGER CHECK(pr_number > 0),
  CHECK(pr_number IS NULL OR phase IN ('pull','confirmed')),
  CHECK(phase != 'confirmed' OR pr_number IS NOT NULL)
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS intake_publication_outstanding
  ON intake_publication(gap) WHERE phase != 'confirmed';
"

@external(erlang, "proof_provider_ffi", "strict_json")
fn strict_json(body: String) -> Result(Dynamic, Nil)

@external(erlang, "proof_intake_publish_ffi", "endpoints")
fn endpoints(loopback: Option(String), ca: Option(String)) -> Result(#(String, String), String)

@external(erlang, "proof_intake_publish_ffi", "session")
fn session(api: String, git: String, key_file: String, ca: Option(String)) -> Result(Session, String)

@external(erlang, "proof_intake_publish_ffi", "checked_bytes")
fn checked_bytes(path: String, name: String, digest: String) -> Result(Nil, String)

@external(erlang, "proof_intake_publish_ffi", "with_prepared")
fn with_prepared(source: String, guard: String, owner: String, gap: String,
  pin: String, lease: String, path: String, digest: String, assignment: String,
  proceed: fn(Prepared, String, String) -> Result(a, String),
) -> Result(a, String)

@external(erlang, "proof_intake_publish_ffi", "preflight_source")
fn preflight_source(source: String, guard: String, pin: String) -> Result(Nil, String)

@external(erlang, "proof_intake_publish_ffi", "push")
fn push(session: Session, prepared: Prepared, owner: String, branch: String) -> Result(Nil, String)

@external(erlang, "proof_intake_publish_ffi", "push_repair")
fn push_repair(session: Session, prepared: Prepared, owner: String, branch: String,
  old_head: String) -> Result(Nil, String)

@external(erlang, "proof_intake_publish_ffi", "get")
fn http_get(session: Session, path: String) -> Result(#(Int, String, Bool), String)

@external(erlang, "proof_intake_publish_ffi", "post")
fn http_post(session: Session, path: String, body: String) -> Result(#(Int, String, Bool), String)

@external(erlang, "proof_provider_ffi", "desk_gap_id")
fn valid_gap(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_lease_id")
fn valid_lease(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_handle")
fn valid_owner(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_statement")
fn valid_statement(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_imports")
fn valid_imports(value: List(String)) -> Bool

/// The enclosing owner CLI must read this JSON from its owner-private config.
/// `guard` is the trusted pinned-guard adapter, not a proof worker command. It
/// receives mode, worktree, pin, gap, staged candidate, the read-only exact
/// assignment file and a shared private output directory. All three guard
/// invocations must succeed.
pub fn configure(raw: String) -> Result(Config, String) {
  let decoder = {
    use owner <- decode.field("owner", decode.string)
    use key_file <- decode.field("key_file", decode.string)
    use source <- decode.field("source", decode.string)
    use guard <- decode.field("guard", decode.string)
    use loopback <- decode.optional_field("loopback", None, decode.map(decode.string, Some))
    use ca <- decode.optional_field("ca_file", None, decode.map(decode.string, Some))
    decode.success(#(owner, key_file, source, guard, loopback, ca))
  }
  use #(owner, key_file, source, guard, loopback, ca) <- result.try(
    parse(raw, 16_384, decoder, "invalid owner publication configuration"),
  )
  use _ <- result.try(require(
    valid_owner(owner) && string.lowercase(owner) != "open-goat"
    && proof_inputs.valid_path(key_file) && proof_inputs.valid_path(source)
    && proof_inputs.valid_path(guard) && {
      case ca {
        None -> True
        Some(path) -> proof_inputs.valid_path(path)
      }
    },
    "invalid owner publication configuration",
  ))
  let owner = string.lowercase(owner)
  use #(api, git) <- result.try(endpoints(loopback, ca))
  let binding = json.array([owner, api, git, option.unwrap(ca, ""), source, guard], json.string)
    |> json.to_string
    |> os.sha256
  Ok(Config(owner, key_file, source, guard, api, git, ca, binding))
}

pub fn matches_owner(config: Config, handle: String, live: Bool) -> Bool {
  valid_owner(handle) && string.lowercase(handle) == config.owner && {
    case config.ca {
      None -> live
      Some(_) -> !live
    }
  }
}

/// Read-only capability check before arming a production ordinary owner.
pub fn preflight(config: Config, pin: String) -> Result(Nil, String) {
  use _ <- result.try(require(proof_inputs.accepted_pin(pin), "invalid publication proof pin"))
  use _ <- result.try(preflight_source(config.source, config.guard, pin))
  use transport, _viewer <- authenticated(config)
  confirm_fork(transport, config.owner)
}

pub fn init(db: sqlight.Connection) -> Result(Nil, String) {
  journal.exec(schema, db) |> result.replace_error(journal_error)
}

/// Includes an acknowledged branch without a confirmed PR. A crash before
/// sending, a refusal, or an absent readback does not settle a reserved write.
pub fn pending(db: sqlight.Connection, lease: String) -> Result(Bool, String) {
  use row <- result.try(load(db, lease))
  case row {
    None | Some(Fence(phase: Confirmed, ..)) -> Ok(False)
    Some(_) -> Ok(True)
  }
}

/// A stopped handback cannot replace either a confirmed or uncertain publication.
pub fn has_publication(db: sqlight.Connection, lease: String) -> Result(Bool, String) {
  load(db, lease) |> result.map(fn(row) { row != None })
}

pub fn outstanding(db: sqlight.Connection) -> Result(List(String), String) {
  journal.query(
    "SELECT lease FROM intake_publication WHERE phase != 'confirmed' ORDER BY lease",
    db, [], decode.field(0, decode.string, decode.success),
  ) |> result.replace_error(journal_error)
}

/// For a fenced, expired, or closed scope. Only authenticated GETs are
/// allowed; an exact fork head alone can never authorize opening a PR here.
pub fn reconcile(db: sqlight.Connection, config: Config, lease: String) -> Result(Option(Int), String) {
  use row <- result.try(load(db, lease))
  case row {
    Some(fence) if fence.binding != config.binding ->
      Error("publication is already bound to a different authority")
    Some(Fence(phase: Confirmed, number: Some(number), ..)) -> Ok(Some(number))
    None | Some(Fence(phase: ForkConfirmed, ..)) -> Ok(None)
    Some(fence) -> {
      use transport, viewer <- authenticated(config)
      case fence.phase {
        PushPending -> confirm_push(db, config, transport, fence)
          |> result.map(fn(_) { None })
        PullPending -> reconcile_pull(db, config, transport, viewer, fence)
        _ -> Error(journal_error)
      }
    }
  }
}

pub fn head(db: sqlight.Connection, lease: String, number: Int) -> Result(String, String) {
  use row <- result.try(load(db, lease))
  case row {
    Some(Fence(phase: Confirmed, number: Some(known), commit: commit, ..)) if known == number -> Ok(commit)
    _ -> Error("publication has no exact confirmed commit")
  }
}

/// Bind to the unique original ordinary publication, without changing its journal.
pub fn repair_binding(db: sqlight.Connection, config: Config, number: Int) -> Result(RepairBinding, String) {
  let error = "repair has no unique confirmed ordinary publication for this authority"
  use _ <- result.try(require(valid_number(number), error))
  let decoder = {
    use lease <- decode.field(0, decode.string)
    use gap <- decode.field(1, decode.string)
    use pin <- decode.field(2, decode.string)
    use path <- decode.field(3, decode.string)
    use digest <- decode.field(4, decode.string)
    use binding <- decode.field(5, decode.string)
    use head <- decode.field(6, decode.string)
    use blob <- decode.field(7, decode.string)
    decode.success(#(binding, RepairBinding(Candidate(lease, gap, pin, path, digest), number, head, blob)))
  }
  use rows <- result.try(journal.query(
    "SELECT lease,gap,pin,candidate_path,digest,binding,commit_sha,blob_sha
     FROM intake_publication WHERE phase='confirmed' AND pr_number=? LIMIT 2",
    db, [sqlight.int(number)], decoder,
  ) |> result.replace_error(journal_error))
  case rows {
    [#(binding, prior)] if binding == config.binding -> {
      use _ <- result.try(require(valid_repair_binding(prior), error))
      Ok(prior)
    }
    _ -> Error(error)
  }
}

/// `reserve` must atomically persist the proposed objects and grant at most one
/// send permit. After reservation even an error leaves the intent unresolved.
pub fn replace_repair(config: Config, prior: RepairBinding, replacement: Candidate,
  assignment: String, reserve: fn(String, String) -> Result(Nil, String),
  before_write: fn() -> Result(Nil, String),
) -> Result(Nil, String) {
  let original = prior.original
  let error = "repair must replace the checked bytes of the exact ordinary grant"
  use _ <- result.try(require(
    valid_repair_binding(prior) && valid_digest(replacement.digest)
    && proof_inputs.valid_path(replacement.path) && replacement.lease == original.lease
    && replacement.gap == original.gap && replacement.pin == original.pin
    && replacement.digest != original.digest, error,
  ))
  use exact <- result.try(exact_assignment(assignment, replacement))
  use transport, viewer <- authenticated(config)
  use prepared, commit, blob <- with_prepared(config.source, config.guard, config.owner,
    replacement.gap, replacement.pin, replacement.lease, replacement.path,
    replacement.digest, exact)
  use _ <- result.try(require(commit != prior.head && blob != prior.blob, error))
  use _ <- result.try(repair_gate(config, transport, viewer, prior))
  use _ <- result.try(before_write())
  use _ <- result.try(reserve(commit, blob))
  use _ <- result.try(repair_gate(config, transport, viewer, prior))
  use _ <- result.try(before_write())
  push_repair(transport, prepared, config.owner, branch(original), prior.head)
}

/// Only exact authenticated readback can settle the persisted repair intent.
pub fn reconcile_repair(config: Config, prior: RepairBinding, new_head: String,
  new_blob: String,
) -> Result(Bool, String) {
  use _ <- result.try(require(
    valid_repair_binding(prior) && proof_inputs.accepted_pin(new_head)
    && proof_inputs.accepted_pin(new_blob) && new_head != prior.head && new_blob != prior.blob,
    "invalid exact repair readback binding",
  ))
  use transport, viewer <- authenticated(config)
  use _ <- result.try(confirm_fork(transport, config.owner))
  use ref <- result.try(fork_ref(transport, config.owner, prior.original))
  case ref {
    Some(head) if head != new_head -> Ok(False)
    _ -> {
      use receipt <- result.try(repair_pull(config, transport, viewer,
        RepairBinding(..prior, head: new_head, blob: new_blob), True))
      use final_ref <- result.try(fork_ref(transport, config.owner, prior.original))
      case receipt {
        ordinary_pr_receipt.OpenPending(..) -> Ok(ref == Some(new_head) && final_ref == Some(new_head))
        // An exact merge may remove the branch. The merge contents must
        // independently confirm the replacement blob at the merge commit.
        ordinary_pr_receipt.MergedExact(..) -> Ok(final_ref == None || final_ref == Some(new_head))
      }
    }
  }
}

fn valid_repair_binding(prior: RepairBinding) -> Bool {
  let c = prior.original
  valid_number(prior.number) && valid_gap(c.gap) && valid_lease(c.lease)
  && proof_inputs.accepted_pin(c.pin) && valid_digest(c.digest)
  && proof_inputs.valid_path(c.path) && proof_inputs.accepted_pin(prior.head)
  && proof_inputs.accepted_pin(prior.blob)
}

fn valid_number(number: Int) -> Bool {
  number > 0 && number <= 9_223_372_036_854_775_807
}

fn repair_gate(config: Config, transport, viewer, prior: RepairBinding) {
  use _ <- result.try(check_upstream_base(transport, prior.original, True))
  use _ <- result.try(confirm_fork(transport, config.owner))
  use receipt <- result.try(repair_pull(config, transport, viewer, prior, False))
  use _ <- result.try(case receipt {
    ordinary_pr_receipt.OpenPending(..) -> Ok(Nil)
    _ -> Error("repair requires the exact ordinary PR to remain open")
  })
  use ref <- result.try(fork_ref(transport, config.owner, prior.original))
  require(ref == Some(prior.head), "fork branch no longer confirms the exact old repair head")
}

fn repair_pull(config: Config, transport, viewer, prior: RepairBinding, allow_merged: Bool) {
  let candidate = prior.original
  let error = "the exact ordinary PR head and file were not confirmed for repair"
  let path = upstream <> "/pulls/" <> int.to_string(prior.number)
  use pull <- result.try(complete_body(transport, path, error))
  use files <- result.try(complete_body(transport, path <> "/files?per_page=2", error))
  let expected = ordinary_pr_receipt.Expected(config.owner, candidate.gap,
    candidate.pin, candidate.lease, prior.head, prior.blob, prior.number)
  use contents <- result.try(case allow_merged {
    True -> read_merged_contents(transport, candidate, pull, complete_body)
    False -> Ok(None)
  })
  ordinary_pr_receipt.confirm(expected,
    ordinary_pr_receipt.Readback(viewer, pull, files, contents))
  |> result.replace_error(error)
}

/// Call from the single ordinary owner, outside a database transaction. Only
/// the successful INSERT/UPDATE reserving a wire action grants its send permit.
pub fn poll(db: sqlight.Connection, config: Config, candidate: Candidate,
  final_beat: fn() -> Result(Nil, String), before_write: fn() -> Result(Nil, String),
  assignment: String,
) -> Result(Int, String) {
  use _ <- result.try(require(
    valid_gap(candidate.gap) && valid_lease(candidate.lease)
    && proof_inputs.accepted_pin(candidate.pin) && valid_digest(candidate.digest)
    && proof_inputs.valid_path(candidate.path),
    "invalid checked publication candidate",
  ))
  use row <- result.try(load(db, candidate.lease))
  case row {
    Some(fence) if fence.candidate != candidate || fence.binding != config.binding ->
      Error("publication is already bound to a different checked candidate or authority")
    Some(Fence(phase: Confirmed, number: Some(number), ..)) -> Ok(number)
    Some(Fence(phase: Confirmed, ..)) -> Error(journal_error)
    _ -> {
      use transport, viewer <- authenticated(config)
      case row {
        None -> {
          use exact <- result.try(exact_assignment(assignment, candidate))
          start(db, config, transport, viewer, candidate, final_beat, before_write, exact)
        }
        Some(fence) -> case fence.phase {
          PushPending -> reconcile_push(db, config, transport, viewer, fence, final_beat, before_write)
          ForkConfirmed -> open_pull(db, config, transport, viewer, fence, final_beat, before_write)
          PullPending -> exact_pull(reconcile_pull(db, config, transport, viewer, fence))
          Confirmed -> Error(journal_error)
        }
      }
    }
  }
}

fn start(db, config: Config, transport, viewer, candidate: Candidate, final_beat, before_write, assignment) {
  use prepared, commit, blob <- with_prepared(config.source, config.guard, config.owner,
    candidate.gap, candidate.pin, candidate.lease, candidate.path, candidate.digest, assignment)
  use _ <- result.try(upstream_base(transport, candidate))
  use _ <- result.try(confirm_fork(transport, config.owner))
  use ref <- result.try(fork_ref(transport, config.owner, candidate))
  use _ <- result.try(require(ref == None, "publication fork branch already exists"))
  let fence = Fence(candidate, config.binding, commit, blob, PushPending, None)
  use _ <- result.try(before_write())
  use _ <- result.try(reserve_push(db, fence))
  use _ <- result.try(before_write())
  let _ = push(transport, prepared, config.owner, branch(candidate))
  reconcile_push(db, config, transport, viewer, fence, final_beat, before_write)
}

fn reconcile_push(db, config: Config, transport, viewer, fence: Fence, final_beat, before_write) {
  use confirmed <- result.try(confirm_push(db, config, transport, fence))
  use _ <- result.try(require(confirmed, unresolved_push))
  open_pull(db, config, transport, viewer, Fence(..fence, phase: ForkConfirmed), final_beat, before_write)
}

fn confirm_push(db, config: Config, transport, fence: Fence) {
  use ref <- result.try(fork_ref(transport, config.owner, fence.candidate))
  case ref {
    None -> Ok(False)
    Some(commit) if commit == fence.commit ->
      transition(db, fence.candidate.lease, "push", "fork", None)
      |> result.map(fn(_) { True })
    Some(_) -> Error(unresolved_push)
  }
}

fn open_pull(db, config: Config, transport, viewer, fence: Fence, final_beat, before_write) {
  let candidate = fence.candidate
  use _ <- result.try(checked_bytes(candidate.path, filename(candidate), candidate.digest))
  use _ <- result.try(upstream_base(transport, candidate))
  use ref <- result.try(fork_ref(transport, config.owner, candidate))
  use _ <- result.try(require(ref == Some(fence.commit), unresolved_push))
  use _ <- result.try(before_write())
  use _ <- result.try(final_beat())
  // Re-read after the potentially delayed desk beat. GitHub PR creation
  // has no atomic head-SHA precondition, so the donor fork must be exclusive.
  use ref <- result.try(fork_ref(transport, config.owner, candidate))
  use _ <- result.try(require(ref == Some(fence.commit), unresolved_push))
  use _ <- result.try(transition(db, candidate.lease, "fork", "pull", None))
  let payload = json.object([
    #("title", json.string("Prove " <> candidate.gap)),
    #("head", json.string(config.owner <> ":" <> branch(candidate))),
    #("base", json.string("main")),
    #("body", json.string("Lease: " <> candidate.lease)),
  ]) |> json.to_string
  use _ <- result.try(before_write())
  let number = case http_post(transport, upstream <> "/pulls", payload) {
    Ok(#(201, body, _)) -> {
      case parse(body, 524_288, number_field(), unresolved_pull) {
        Ok(number) if number > 0 && number <= 9_223_372_036_854_775_807 -> Some(number)
        _ -> None
      }
    }
    _ -> None
  }
  use _ <- result.try(remember_number(db, candidate.lease, number))
  exact_pull(reconcile_pull(db, config, transport, viewer, Fence(..fence, phase: PullPending, number: number)))
}

fn reconcile_pull(db, config: Config, transport, viewer, fence: Fence) {
  let candidate = fence.candidate
  use found <- result.try(case fence.number {
    Some(number) -> Ok(Some(number))
    None -> discover_pull(transport, config.owner, candidate)
  })
  case found {
    None -> Ok(None)
    Some(number) -> confirm_pull(db, config, transport, viewer, fence, number)
      |> result.map(Some)
  }
}

fn exact_pull(outcome) {
  use found <- result.try(outcome)
  case found {
    Some(number) -> Ok(number)
    None -> Error(unresolved_pull)
  }
}

fn confirm_pull(db, config: Config, transport, viewer, fence: Fence, number) {
  let candidate = fence.candidate
  let path = upstream <> "/pulls/" <> int.to_string(number)
  use pull <- result.try(body(transport, path, unresolved_pull))
  use files <- result.try(complete_body(transport, path <> "/files?per_page=2", unresolved_pull))
  use contents <- result.try(merged_contents(transport, candidate, pull))
  let expected = ordinary_pr_receipt.Expected(config.owner, candidate.gap,
    candidate.pin, candidate.lease, fence.commit, fence.blob, number)
  let observed = ordinary_pr_receipt.Readback(viewer, pull, files, contents)
  use _ <- result.try(ordinary_pr_receipt.confirm(expected, observed)
    |> result.replace_error(unresolved_pull))
  use _ <- result.try(transition(db, candidate.lease, "pull", "confirmed", Some(number)))
  Ok(number)
}

fn discover_pull(transport, owner, candidate) {
  let path = upstream <> "/pulls?state=all&base=main&head=" <> owner <> "%3A"
    <> branch(candidate) <> "&per_page=2"
  use raw <- result.try(complete_body(transport, path, unresolved_pull))
  use numbers <- result.try(parse(raw, 524_288, decode.list(number_field()), unresolved_pull))
  case numbers {
    [] -> Ok(None)
    [number] if number > 0 && number <= 9_223_372_036_854_775_807 -> Ok(Some(number))
    _ -> Error(unresolved_pull)
  }
}

fn merged_contents(transport, candidate, pull) {
  read_merged_contents(transport, candidate, pull, body)
}

fn read_merged_contents(transport, candidate, pull, read_body) {
  let decoder = {
    use merged <- decode.field("merged", decode.bool)
    use commit <- decode.optional_field("merge_commit_sha", None, decode.optional(decode.string))
    decode.success(#(merged, commit))
  }
  use state <- result.try(parse(pull, 524_288, decoder, unresolved_pull))
  case state {
    #(False, _) -> Ok(None)
    #(True, Some(commit)) -> {
      use _ <- result.try(require(proof_inputs.accepted_pin(commit), unresolved_pull))
      use data <- result.try(read_body(transport, upstream <> "/contents/" <> assigned_path(candidate)
        <> "?ref=" <> commit, unresolved_pull))
      Ok(Some(ordinary_pr_receipt.ContentsReadback(commit, data)))
    }
    _ -> Error(unresolved_pull)
  }
}

fn number_field() { decode.field("number", decode.int, decode.success) }

fn authenticated(config: Config, proceed) {
  use transport <- result.try(session(config.api, config.git, config.key_file, config.ca))
  use viewer <- result.try(authenticated_viewer(transport, config.owner))
  proceed(transport, viewer)
}

fn authenticated_viewer(transport, owner) {
  let error = "GitHub publication account was not confirmed"
  use raw <- result.try(body(transport, "/user", error))
  use login <- result.try(parse(raw, 65_536, decode.field("login", decode.string, decode.success), error))
  use _ <- result.try(require(valid_owner(login) && string.lowercase(login) == owner, error))
  Ok(raw)
}

fn confirm_fork(transport, owner) {
  let error = "configured GitHub repository is not the owner's writable upstream fork"
  let decoder = {
    use name <- decode.field("full_name", decode.string)
    use fork <- decode.field("fork", decode.bool)
    use parent <- decode.then(decode.at(["parent", "full_name"], decode.string))
    use write <- decode.then(decode.at(["permissions", "push"], decode.bool))
    decode.success(#(name, fork, parent, write))
  }
  use raw <- result.try(body(transport, "/repos/" <> owner <> repo, error))
  use #(name, fork, parent, write) <- result.try(parse(raw, 524_288, decoder, error))
  require(string.lowercase(name) == owner <> repo && fork && write && parent == "open-goat/pequalnp-proofs", error)
}

fn upstream_base(transport, candidate: Candidate) {
  check_upstream_base(transport, candidate, False)
}

fn check_upstream_base(transport, candidate: Candidate, require_absence: Bool) {
  let error = "upstream main does not confirm the pinned base and absent assigned file"
  use raw <- result.try(body(transport, upstream <> "/git/ref/heads/main", error))
  use main <- result.try(parse_ref(raw, "main", error))
  case main == candidate.pin {
    True if require_absence -> absent_assigned_file(transport, candidate, main, error)
    True -> Ok(Nil)
    False -> {
      let decoder = {
        use status <- decode.field("status", decode.string)
        use merge <- decode.then(decode.at(["merge_base_commit", "sha"], decode.string))
        decode.success(#(status, merge))
      }
      use compared <- result.try(body(transport,
        upstream <> "/compare/" <> candidate.pin <> "..." <> main <> "?per_page=1", error))
      use #(status, merge) <- result.try(parse(compared, 2_097_152, decoder, error))
      use _ <- result.try(require(status == "ahead" && merge == candidate.pin, error))
      absent_assigned_file(transport, candidate, main, error)
    }
  }
}

fn absent_assigned_file(transport, candidate, main, error) {
  case http_get(transport, upstream <> "/contents/" <> assigned_path(candidate) <> "?ref=" <> main) {
    Ok(#(404, _, True)) -> Ok(Nil)
    _ -> Error(error)
  }
}

fn fork_ref(transport, owner, candidate) {
  let name = branch(candidate)
  let path = "/repos/" <> owner <> repo <> "/git/ref/heads/" <> name
  case http_get(transport, path) {
    Ok(#(404, _, True)) -> Ok(None)
    Ok(#(200, raw, True)) -> parse_ref(raw, name, unresolved_push) |> result.map(Some)
    _ -> Error(unresolved_push)
  }
}

fn parse_ref(raw, branch, error) {
  let decoder = {
    use name <- decode.field("ref", decode.string)
    use kind <- decode.then(decode.at(["object", "type"], decode.string))
    use sha <- decode.then(decode.at(["object", "sha"], decode.string))
    decode.success(#(name, kind, sha))
  }
  use #(name, kind, sha) <- result.try(parse(raw, 65_536, decoder, error))
  use _ <- result.try(require(name == "refs/heads/" <> branch && kind == "commit" && proof_inputs.accepted_pin(sha), error))
  Ok(sha)
}

fn body(transport, path, error) {
  case http_get(transport, path) {
    Ok(#(200, raw, _)) -> Ok(raw)
    _ -> Error(error)
  }
}

fn complete_body(transport, path, error) {
  case http_get(transport, path) {
    Ok(#(200, raw, True)) -> Ok(raw)
    _ -> Error(error)
  }
}

fn parse(raw: String, limit: Int, decoder: Decoder(a), error: String) -> Result(a, String) {
  use _ <- result.try(require(string.byte_size(raw) <= limit, error))
  use value <- result.try(strict_json(raw) |> result.replace_error(error))
  decode.run(value, decoder) |> result.replace_error(error)
}

fn require(ok: Bool, error: String) -> Result(Nil, String) {
  case ok {
    True -> Ok(Nil)
    False -> Error(error)
  }
}

fn branch(candidate: Candidate) -> String {
  candidate.gap <> "-" <> string.slice(candidate.pin, 0, 16)
}

fn filename(candidate: Candidate) -> String {
  string.replace(candidate.gap, "-", "_") <> ".lean"
}

fn assigned_path(candidate: Candidate) -> String {
  "lean/PEqualNP/Outside/" <> filename(candidate)
}

fn exact_assignment(raw: String, candidate: Candidate) -> Result(String, String) {
  let decoder = decode.field("gaps", decode.list({
    use gap <- decode.field("id", decode.string)
    use file <- decode.field("file", decode.string)
    use module_name <- decode.field("module", decode.string)
    use statement <- decode.field("statement", decode.string)
    use imports <- decode.field("imports", decode.list(decode.string))
    use kind <- decode.field("kind", decode.string)
    decode.success(#(gap, file, module_name, statement, imports, kind))
  }), decode.success)
  let error = "invalid exact upstream guard assignment"
  use gaps <- result.try(parse(raw, 131_072, decoder, error))
  case gaps {
    [#(gap, file, module_name, statement, imports, "check")] -> {
      use _ <- result.try(require(
        gap == candidate.gap && file == assigned_path(candidate)
        && module_name == "PEqualNP.Outside." <> string.replace(gap, "-", "_")
        && valid_statement(statement) && valid_imports(imports), error,
      ))
      Ok(json.object([
        #("gaps", json.preprocessed_array([json.object([
          #("id", json.string(gap)),
          #("file", json.string(file)),
          #("module", json.string(module_name)),
          #("statement", json.string(statement)),
          #("imports", json.array(imports, json.string)),
          #("kind", json.string("check")),
        ])])),
      ]) |> json.to_string)
    }
    _ -> Error(error)
  }
}

fn valid_digest(value) {
  string.byte_size(value) == 64 && lower_hex(bit_array.from_string(value))
}

fn lower_hex(bytes) {
  case bytes {
    <<>> -> True
    <<c, rest:bytes>> if c >= 48 && c <= 57 || c >= 97 && c <= 102 ->
      lower_hex(rest)
    _ -> False
  }
}

fn load(db, lease) {
  let decoder = {
    use gap <- decode.field(0, decode.string)
    use pin <- decode.field(1, decode.string)
    use path <- decode.field(2, decode.string)
    use digest <- decode.field(3, decode.string)
    use binding <- decode.field(4, decode.string)
    use commit <- decode.field(5, decode.string)
    use blob <- decode.field(6, decode.string)
    use phase <- decode.field(7, decode.string)
    use number <- decode.field(8, decode.optional(decode.int))
    let candidate = Candidate(lease, gap, pin, path, digest)
    case phase {
      "push" -> decode.success(Fence(candidate, binding, commit, blob, PushPending, number))
      "fork" -> decode.success(Fence(candidate, binding, commit, blob, ForkConfirmed, number))
      "pull" -> decode.success(Fence(candidate, binding, commit, blob, PullPending, number))
      "confirmed" -> decode.success(Fence(candidate, binding, commit, blob, Confirmed, number))
      _ -> decode.failure(Fence(candidate, binding, commit, blob, PushPending, number), expected: "publication phase")
    }
  }
  use rows <- result.try(journal.query(
    "SELECT gap,pin,candidate_path,digest,binding,commit_sha,blob_sha,phase,pr_number
     FROM intake_publication WHERE lease=?", db, [sqlight.text(lease)], decoder,
  ) |> result.replace_error(journal_error))
  case rows {
    [] -> Ok(None)
    [fence] -> Ok(Some(fence))
    _ -> Error(journal_error)
  }
}

fn reserve_push(db, fence: Fence) {
  let c = fence.candidate
  changed(db, "INSERT INTO intake_publication
    (lease,gap,pin,candidate_path,digest,binding,commit_sha,blob_sha,phase)
    VALUES(?,?,?,?,?,?,?,?,'push') ON CONFLICT DO NOTHING RETURNING 1",
    [sqlight.text(c.lease), sqlight.text(c.gap), sqlight.text(c.pin), sqlight.text(c.path),
     sqlight.text(c.digest), sqlight.text(fence.binding), sqlight.text(fence.commit), sqlight.text(fence.blob)])
}

fn transition(db, lease, from, to, number) {
  changed(db, "UPDATE intake_publication SET phase=?,pr_number=?
    WHERE lease=? AND phase=? AND (pr_number IS NULL OR pr_number=?) RETURNING 1",
    [sqlight.text(to), sqlight.nullable(sqlight.int, number), sqlight.text(lease),
     sqlight.text(from), sqlight.nullable(sqlight.int, number)])
}

fn remember_number(db, lease, number) {
  case number {
    None -> Ok(Nil)
    Some(number) -> changed(db, "UPDATE intake_publication SET pr_number=?
      WHERE lease=? AND phase='pull' AND pr_number IS NULL RETURNING 1",
      [sqlight.int(number), sqlight.text(lease)])
  }
}

fn changed(db, statement, args) {
  use rows <- result.try(journal.query(statement, db, args, decode.field(0, decode.int, decode.success))
    |> result.replace_error(journal_error))
  case rows {
    [1] -> Ok(Nil)
    _ -> Error("publication journal phase already reserved or settled")
  }
}
