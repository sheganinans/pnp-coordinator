import gleam/dynamic/decode.{type Decoder}
import gleam/dynamic.{type Dynamic}
import gleam/int
import gleam/option.{type Option, None, Some}
import gleam/result
import proof_runtime/intake_journal.{
  type Action, type Attempt, type Outcome, type ProveLevel, type Reply, Beat,
  Empty, Ended, Release, Renewed, Reply, Take, Taken, Throttled, level_name, poll_ms,
}
import proof_runtime/ordinary_desk.{
  type Grant, type Observation, type Origin, Loopback, Production,
}

const production = "https://pequalnp.com"
const unconfirmed = "Native desk response unconfirmed"

@external(erlang, "proof_provider_ffi", "intake_fixture_origin")
fn fixture_origin(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_handle")
pub fn valid_handle(value: String) -> Bool

/// Check the launcher's exact native owner root and inherited exclusive lock.
@external(erlang, "proof_provider_ffi", "intake_owner_locked")
pub fn owner_locked(root: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_gap_id")
pub fn valid_gap(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_lease_id")
pub fn valid_lease(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "intake_request")
fn request(
  origin: String,
  fixture: Bool,
  action: String,
  first: String,
  second: String,
  level: String,
) -> Result(#(Int, String, Option(Int)), String)

@external(erlang, "proof_provider_ffi", "desk_json")
fn decode_json(body: String) -> Result(Dynamic, Nil)

@external(erlang, "proof_provider_ffi", "intake_delay_ms")
fn delay_ms(value: Dynamic) -> Result(Int, Nil)

/// Check only the direct STOP marker of a separately trusted, externally
/// published accepted snapshot. Never pass a sandbox worktree or proof pin.
@external(erlang, "proof_provider_ffi", "intake_trusted_stop")
pub fn trusted_stop(worktree: String, live: Bool) -> Result(Bool, String)

pub fn origin(value: String) -> Result(Origin, String) {
  case value {
    "production" | "https://pequalnp.com" -> Ok(Production)
    _ ->
      case fixture_origin(value) {
        True -> Ok(Loopback(value))
        False -> Error("Expected the production desk or an HTTPS loopback origin")
      }
  }
}

/// A single bounded exchange. Commit these exact bytes before interpreting
/// them. No reply, including a transport error, authorizes re-sending.
pub fn send(
  origin: Origin,
  handle: String,
  model: String,
  attempt: Attempt,
) -> Result(#(Int, String, Option(Int)), String) {
  use _ <- result.try(require(valid_handle(handle)))
  case attempt.action, attempt.level {
    Take(False), Some(level) -> take_exchange(origin, "take", handle, model, level)
    Take(True), Some(level) -> take_exchange(origin, "take-another", handle, model, level)
    Beat(lease), None -> exchange(origin, "beat", lease, "", "")
    Release(lease, reason), None -> exchange(origin, "release", lease, reason, "")
    _, _ -> Error(unconfirmed)
  }
}

fn take_exchange(origin, action, handle, model, level) {
  use #(status, body, header) <- result.try(exchange(origin, action, handle, model, level_name(level)))
  Ok(#(status, body, take_retry_delay(handle, status, body, header)))
}

// A confirmed ordinary no-offer has no effect to recover. Its JSON wait
// is advisory; an HTTP Retry-After or non-200 response keeps its own floor.
@internal
pub fn take_retry_delay(handle: String, status: Int, body: String, header: Option(Int)) -> Option(Int) {
  let hint = case object(body) {
    Error(_) -> header
    Ok(value) -> case body_delay(value) {
      Ok(delay) if status == 200 -> case empty_binding(handle, value), ordinary_empty_hint(value) {
        Ok(Nil), Ok(True) -> header
        _, _ -> merge_delay(Ok(delay), header)
      }
      delay -> merge_delay(delay, header)
    }
  }
  case status, hint {
    429, None -> Some(30_000)
    _, None -> Some(poll_ms)
    _, Some(wait) -> Some(int.max(wait, poll_ms))
  }
}

fn merge_delay(body, header) {
  case body, header {
    Ok(delay), Some(wait) if delay > 0 -> Some(int.max(wait, delay))
    Ok(delay), None if delay > 0 -> Some(delay)
    _, _ -> header
  }
}

fn ordinary_empty_hint(value) {
  parse(value, {
    use gap <- decode.field("gap", decode.optional(decode.dynamic))
    use _ <- decode.optional_field("paused", False, decode.bool)
    use no_error <- decode.then(empty_field("error"))
    use no_gap_id <- decode.then(empty_field("gap_id"))
    use no_lease_id <- decode.then(empty_field("lease_id"))
    use no_grant <- decode.then(empty_field("grant"))
    decode.success(gap == None && no_error && no_gap_id && no_lease_id && no_grant)
  })
}

pub fn observe(origin: Origin, handle: String, grant: Grant) -> Result(Observation, String) {
  use _ <- result.try(require(valid_handle(handle) && valid_gap(grant.id)))
  use #(status, body, _) <- result.try(exchange(origin, "lease", grant.lease, "", ""))
  use _ <- result.try(require(status == 200))
  use observation <- result.try(ordinary_desk.decode_observation(body, grant.lease, grant.id, handle))
  use _ <- result.try(require(observation.terms == grant.terms))
  Ok(observation)
}

fn exchange(origin: Origin, action: String, first: String, second: String, level: String) {
  case origin {
    Production -> request(production, False, action, first, second, level)
    Loopback(url) -> request(url, True, action, first, second, level)
  }
}

/// Mutations must use the gap from the durable lease, not a value
/// discovered in their own response.
pub fn outcome_with_gap(
  handle: String,
  action: Action,
  reply: Reply,
  expected_gap: String,
) -> Result(Outcome, String) {
  use _ <- result.try(require(valid_handle(handle) && valid_gap(expected_gap)))
  case action {
    Beat(lease) -> {
      use _ <- result.try(mutation_binding(handle, lease, expected_gap, reply))
      use beat <- result.try(ordinary_desk.decode_beat(reply.status, reply.body, lease))
      case beat {
        ordinary_desk.Renewed(expires_at) -> Ok(Renewed(expires_at))
        ordinary_desk.BeatGone(_) -> Ok(Ended)
      }
    }
    Release(lease, reason) -> {
      use _ <- result.try(mutation_binding(handle, lease, expected_gap, reply))
      use _ <- result.try(ordinary_desk.decode_release(reply.status, reply.body, expected_gap, reason))
      Ok(Ended)
    }
    Take(_) -> Error(unconfirmed)
  }
}

/// A missing level is only for replay of a pre-selector reservation.
pub fn take_outcome(handle: String, level: Option(ProveLevel), reply: Reply) -> Result(Outcome, String) {
  use _ <- result.try(require(valid_handle(handle)))
  use value <- result.try(object(reply.body))
  case reply.status {
    200 -> {
      use gap <- result.try(parse(value, decode.at(["gap"], decode.optional(decode.dynamic))))
      case gap {
        None -> {
          // No special nearest-unit envelope is assumed. A selected take
          // must still match the ordinary null-gap, unleased response shape.
          use _ <- result.try(case level {
            None -> Ok(Nil)
            Some(_) -> ordinary_empty_hint(value) |> result.try(require)
          })
          empty_take(handle, value, reply, Empty)
        }
        Some(_) -> granted_take(handle, level, value, reply)
      }
    }
    429 -> empty_take(handle, value, reply, Throttled)
    _ -> Error(unconfirmed)
  }
}

fn empty_take(handle: String, value: Dynamic, reply: Reply, make: fn(Int) -> Outcome) {
  use _ <- result.try(empty_binding(handle, value))
  use body_wait <- result.try(body_delay(value))
  // Capture already merged the HTTP and body timing. Retain the captured
  // floor across restart, including floors recorded by an older owner.
  use wait <- result.try(case reply.retry_after_ms {
    None -> Ok(body_wait)
    Some(delay) if delay >= 0 -> Ok(delay)
    Some(_) -> Error(unconfirmed)
  })
  Ok(make(reply.received + wait))
}

fn empty_binding(handle: String, value: Dynamic) -> Result(Nil, String) {
  use valid <- result.try(parse(value, {
    use no_gap <- decode.then(empty_field("gap"))
    use no_lease <- decode.then(empty_field("lease"))
    use flag <- decode.then(grant_flag(False))
    use owner <- decode.then(owner_fields(handle))
    decode.success(no_gap && no_lease && flag && owner)
  }))
  require(valid)
}

/// Exact, independently digest-pinned local handoff from the bound desk owner.
@internal
pub fn ended_take_evidence(raw: String, config_sha256: String) -> Result(#(Int, String, String, Reply), String) {
  use value <- result.try(object(raw))
  use #(owner, attempt, captured, method, path, status, received, body) <- result.try(parse(value, {
    use owner <- decode.field("owner_config_sha256", decode.string)
    use attempt <- decode.field("attempt", decode.int)
    use captured <- decode.field("captured_sha256", decode.string)
    use method <- decode.field("method", decode.string)
    use path <- decode.field("path", decode.string)
    use status <- decode.field("status", decode.int)
    use received <- decode.field("received_ms", decode.int)
    use body <- decode.field("body", decode.string)
    decode.success(#(owner, attempt, captured, method, path, status, received, body))
  }))
  use _ <- result.try(require(owner == config_sha256 && attempt > 0 && method == "GET" && status == 200))
  Ok(#(attempt, captured, path, Reply(status, body, received, None)))
}

/// Offline-only settlement validator. A hard grant remains unsupported by
/// ordinary intake; no outcome produced here can admit or mutate a lease.
@internal
pub fn ended_hard_take(handle: String, path: String, captured: Reply, terminal: Reply) -> Result(String, String) {
  use _ <- result.try(require(valid_handle(handle) && captured.status == 200 && terminal.status == 200))
  use value <- result.try(object(captured.body))
  use grant <- result.try(ordinary_desk.decode_grant(captured.body))
  use _ <- result.try(require(grant.terms.level == "hard" && path == "/desk/lease?id=" <> grant.lease))
  use _ <- result.try(grant_binding(handle, value, grant))
  use _ <- result.try(body_delay(value))
  use captured_terms <- result.try(parse(value, decode.at(["lease", "terms"], decode.dynamic)))
  use issued <- result.try(parse(captured_terms, decode.at(["issued_at"], decode.string)))
  // A take receipt may omit a holder. The exact captured request belongs
  // to the bound owner journal; any holder aliases it supplies must agree.
  use binding <- result.try(parse(value, {
    use outer <- decode.then(settlement_binding(handle, grant))
    use gap <- decode.field("gap", settlement_binding(handle, grant))
    use lease <- decode.field("lease", {
      use inner <- decode.then(settlement_binding(handle, grant))
      use terms <- decode.field("terms", settlement_binding(handle, grant))
      use gap_alias <- decode.optional_field("gap", True, decode.one_of(
        decode.map(decode.string, fn(id) { id == grant.id }),
        [settlement_binding(handle, grant)],
      ))
      decode.success(inner && terms && gap_alias)
    })
    decode.success(outer && gap && lease)
  }))
  use _ <- result.try(require(binding))
  use observed <- result.try(ordinary_desk.decode_observation(terminal.body, grant.lease, grant.id, handle))
  use readback <- result.try(object(terminal.body))
  use valid <- result.try(parse(readback, {
    use binding <- decode.then(settlement_binding(handle, grant))
    use shard <- decode.then(unsharded())
    use terms <- decode.field("terms", decode.dynamic)
    use issued_at <- decode.field("issued_at", decode.string)
    decode.success(binding && shard && terms == captured_terms && issued_at == issued)
  }))
  use _ <- result.try(require(!observed.live && observed.terms == grant.terms && valid))
  Ok(grant.lease)
}

fn settlement_binding(handle: String, grant: Grant) -> Decoder(Bool) {
  use lease <- decode.then(exact_field("lease_id", grant.lease))
  use gap <- decode.then(exact_field("gap_id", grant.id))
  use owner <- decode.then(owner_fields(handle))
  use unknown_holder <- decode.then(empty_field("holder"))
  use kind <- decode.then(exact_field("kind", "prove"))
  use level <- decode.then(exact_field("level", "hard"))
  decode.success(lease && gap && owner && unknown_holder && kind && level)
}

fn granted_take(handle: String, level: Option(ProveLevel), value: Dynamic, reply: Reply) {
  use grant <- result.try(ordinary_desk.decode_grant(reply.body))
  use _ <- result.try(require(case level {
    Some(expected) -> grant.terms.level == level_name(expected)
    None -> grant.terms.level == "warmup" || grant.terms.level == "solid"
  }))
  use _ <- result.try(grant_binding(handle, value, grant))
  use _ <- result.try(body_delay(value))
  Ok(Taken(grant.lease, grant.id, reply.body, grant.terms.issued_at, grant.expires_at))
}

fn grant_binding(handle: String, value: Dynamic, grant: Grant) -> Result(Nil, String) {
  use valid <- result.try(parse(value, {
    use flag <- decode.then(grant_flag(True))
    use owner <- decode.then(owner_fields(handle))
    use shard <- decode.then(unsharded())
    use lease_id <- decode.then(exact_field("lease_id", grant.lease))
    use gap_id <- decode.then(exact_field("gap_id", grant.id))
    use gap <- decode.field("gap", grant_details(handle, grant.terms.level))
    use lease <- decode.field("lease", {
      use details <- decode.then(grant_details(handle, grant.terms.level))
      use gap <- decode.then(gap_fields(handle, grant.id))
      use terms <- decode.field("terms", grant_details(handle, grant.terms.level))
      decode.success(details && gap && terms)
    })
    decode.success(flag && owner && shard && lease_id && gap_id && gap && lease)
  }))
  require(valid)
}

fn body_delay(value: Dynamic) -> Result(Int, String) {
  use wait <- result.try(parse(value, {
    use wait <- decode.optional_field("retry_after_s", None, decode.map(decode.dynamic, Some))
    decode.success(wait)
  }))
  case wait {
    None -> Ok(0)
    Some(wait) -> delay_ms(wait) |> result.replace_error(unconfirmed)
  }
}

fn grant_details(handle: String, level: String) -> Decoder(Bool) {
  use flag <- decode.then(grant_flag(True))
  use owner <- decode.then(owner_fields(handle))
  use shard <- decode.then(unsharded())
  use kind <- decode.then(exact_field("kind", "prove"))
  use level <- decode.then(exact_field("level", level))
  decode.success(flag && owner && shard && kind && level)
}

fn mutation_binding(handle: String, lease: String, gap: String, reply: Reply) -> Result(Nil, String) {
  use _ <- result.try(require(valid_lease(lease) && { reply.status == 200 || reply.status == 410 }))
  use value <- result.try(object(reply.body))
  let nested_lease = {
    use id <- decode.field("id", decode.string)
    use owner <- decode.then(owner_fields(handle))
    use lease_id <- decode.then(exact_field("lease_id", lease))
    use gap <- decode.then(gap_fields(handle, gap))
    decode.success(id == lease && owner && lease_id && gap)
  }
  use valid <- result.try(parse(value, {
    use owner <- decode.then(owner_fields(handle))
    use outer_lease <- decode.then(exact_field("lease_id", lease))
    use inner_lease <- decode.optional_field("lease", True, decode.one_of(
      decode.map(decode.string, fn(id) { id == lease }),
      [nested_lease],
    ))
    use gap_binding <- decode.then(gap_fields(handle, gap))
    use released <- decode.then(exact_field("released", gap))
    use _ <- decode.optional_field("withdrawn", False, decode.bool)
    decode.success(owner && outer_lease && inner_lease && gap_binding && released)
  }))
  require(valid)
}

fn gap_fields(handle: String, gap: String) -> Decoder(Bool) {
  use by_id <- decode.then(exact_field("gap_id", gap))
  use named <- decode.optional_field("gap", True, decode.one_of(
    decode.map(decode.string, fn(id) { id == gap }),
    [{
      use id <- decode.field("id", decode.string)
      use owner <- decode.then(owner_fields(handle))
      decode.success(id == gap && owner)
    }],
  ))
  decode.success(by_id && named)
}

fn owner_fields(handle: String) -> Decoder(Bool) {
  use handle_field <- decode.then(exact_field("handle", handle))
  use owner <- decode.then(exact_field("owner", handle))
  use owner_handle <- decode.then(exact_field("owner_handle", handle))
  decode.success(handle_field && owner && owner_handle)
}

fn exact_field(name: String, expected: String) -> Decoder(Bool) {
  decode.optional_field(name, True, decode.map(decode.string, fn(value) { value == expected }), decode.success)
}

fn grant_flag(expected: Bool) -> Decoder(Bool) {
  decode.optional_field("granted", True, decode.map(decode.bool, fn(value) { value == expected }), decode.success)
}

fn empty_field(name: String) -> Decoder(Bool) {
  decode.optional_field(name, True, decode.map(decode.optional(decode.dynamic), fn(value) { value == None }), decode.success)
}

fn unsharded() -> Decoder(Bool) {
  use shard <- decode.then(empty_field("shard"))
  use shard_id <- decode.then(empty_field("shard_id"))
  use shard_index <- decode.then(empty_field("shard_index"))
  use shard_count <- decode.then(empty_field("shard_count"))
  use shard_total <- decode.then(empty_field("shard_total"))
  use sharded <- decode.optional_field("sharded", False, decode.bool)
  decode.success(shard && shard_id && shard_index && shard_count && shard_total && !sharded)
}

fn object(body: String) -> Result(Dynamic, String) {
  decode_json(body) |> result.replace_error(unconfirmed)
}

fn parse(value: Dynamic, decoder: Decoder(a)) -> Result(a, String) {
  decode.run(value, decoder) |> result.replace_error(unconfirmed)
}

fn require(valid: Bool) -> Result(Nil, String) {
  case valid {
    True -> Ok(Nil)
    False -> Error(unconfirmed)
  }
}
