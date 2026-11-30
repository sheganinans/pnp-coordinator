import gleam/dynamic/decode.{type Decoder}
import gleam/dynamic.{type Dynamic}
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string

pub type Grant {
  Grant(
    id: String,
    path: String,
    module: String,
    statement: String,
    imports: List(String),
    lease: String,
    expires_at: Int,
    terms: Terms,
  )
}

pub type Terms {
  Terms(issued_at: Int, kind: String, level: String, points: Int, reductions_open: Bool)
}

pub type Origin {
  Production
  Loopback(String)
}

/// The lease state observed at the desk, not an acknowledgement of an
/// operation. Expiry values here, in Grant and in Beat are Unix milliseconds.
/// An ended lease does not establish that a pending beat or release landed.
pub type Observation {
  Observation(
    lease: String,
    gap: String,
    handle: String,
    expires_at: Option(Int),
    live: Bool,
    terms: Terms,
  )
}

pub type Loss {
  Withdrawn
  Lost
}

pub type Beat {
  Renewed(Int)
  BeatGone(Loss)
}

pub type Release {
  Released
  ReleaseGone(Loss)
}

const invalid_receipt = "Invalid or unsupported ordinary desk grant receipt"

const unconfirmed = "Desk response unconfirmed"

const invalid_binding = "Invalid desk lease binding"

@external(erlang, "proof_provider_ffi", "desk_request")
fn request(
  origin: String,
  fixture: Bool,
  action: String,
  lease: String,
  reason: String,
) -> Result(#(Int, String), String)

@external(erlang, "proof_provider_ffi", "desk_json")
fn decode_json(body: String) -> Result(Dynamic, Nil)

@external(erlang, "proof_provider_ffi", "desk_lease_id")
fn valid_lease(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_gap_id")
fn valid_gap(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_handle")
fn valid_handle(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_expiry")
fn expiry(value: String) -> Result(Int, Nil)

@external(erlang, "proof_provider_ffi", "desk_statement")
fn valid_statement(value: String) -> Bool

@external(erlang, "proof_provider_ffi", "desk_imports")
fn valid_imports(value: List(String)) -> Bool

@external(erlang, "proof_provider_ffi", "desk_release_reason")
fn valid_reason(value: String) -> Bool

/// Decode the owner's explicit receipt, never an intake request. The current
/// verifier uses the public `check` mode, so refute is not yet admissible.
/// Historical grants can omit gap.kind, but lease.terms.kind must say prove.
pub fn decode_grant(body: String) -> Result(Grant, String) {
  let decoder = {
    use gap <- decode.field("gap", gap_decoder())
    use lease <- decode.field("lease", lease_decoder())
    use terms <- decode.then(decode.at(["lease", "terms"], terms_decoder()))
    decode.success(#(gap, lease, terms))
  }
  use #(#(id, path, module, statement, imports, kind), #(lease, expires), terms) <-
    result.try(parse(body, decoder, invalid_receipt))
  use _ <- result.try(require(
    terms.kind == "prove"
      && { kind == None || kind == Some("prove") }
      && valid_gap(id)
      && valid_lease(lease),
    invalid_receipt,
  ))
  let stem = string.replace(id, "-", "_")
  use _ <- result.try(require(
    path == "lean/PEqualNP/Outside/" <> stem <> ".lean"
      && module == "PEqualNP.Outside." <> stem
      && valid_statement(statement)
      && valid_imports(imports),
    invalid_receipt,
  ))
  use expires_at <- result.try(expiry(expires) |> result.replace_error(invalid_receipt))
  use _ <- result.try(require(expires_at > terms.issued_at, invalid_receipt))
  Ok(Grant(id, path, module, statement, imports, lease, expires_at, terms))
}

fn gap_decoder() -> Decoder(#(String, String, String, String, List(String), Option(String))) {
  use id <- decode.field("id", decode.string)
  use path <- decode.field("file", decode.string)
  use module <- decode.field("module", decode.string)
  use statement <- decode.field("statement", decode.string)
  use imports <- decode.field("imports", decode.list(decode.string))
  use kind <- decode.optional_field("kind", None, decode.map(decode.string, Some))
  decode.success(#(id, path, module, statement, imports, kind))
}

fn lease_decoder() -> Decoder(#(String, String)) {
  use lease <- decode.field("id", decode.string)
  use expires <- decode.field("expires_at", decode.string)
  decode.success(#(lease, expires))
}

fn terms_decoder() -> Decoder(Terms) {
  use issued_at <- decode.field("issued_at", decode.string)
  use kind <- decode.field("kind", decode.string)
  use level <- decode.field("level", decode.string)
  use points <- decode.field("points", decode.int)
  use reductions_open <- decode.field("reductions_open", decode.bool)
  case expiry(issued_at) {
    Ok(at) if kind != "" && level != "" && points >= 0 ->
      decode.success(Terms(at, kind, level, points, reductions_open))
    _ -> decode.failure(Terms(0, kind, level, points, reductions_open), "desk lease terms")
  }
}

/// One read-only lookup. A non-200 reply or mismatched binding is unknown;
/// neither may be used to retire a pending mutation.
pub fn observe(
  origin: Origin,
  lease: String,
  gap: String,
  handle: String,
) -> Result(Observation, String) {
  use _ <- result.try(require(valid_gap(gap) && valid_handle(handle), invalid_binding))
  use #(status, body) <- result.try(exchange(origin, "lease", lease, ""))
  case status {
    200 -> observation(body, lease, gap, handle)
    _ -> Error(unconfirmed)
  }
}

/// Exact readback shape qualified against the production ordinary lease
/// endpoint. An intake receipt uses a different envelope.
pub fn decode_observation(
  body: String,
  lease: String,
  gap: String,
  handle: String,
) -> Result(Observation, String) {
  use _ <- result.try(require(
    valid_lease(lease) && valid_gap(gap) && valid_handle(handle),
    invalid_binding,
  ))
  observation(body, lease, gap, handle)
}

fn observation(
  body: String,
  lease: String,
  gap: String,
  handle: String,
) -> Result(Observation, String) {
  let decoder = {
    use observed_lease <- decode.field("lease", decode.string)
    use observed_gap <- decode.field("gap", decode.string)
    use observed_handle <- decode.field("handle", decode.string)
    use live <- decode.field("live", decode.bool)
    use expires <- decode.optional_field("expires_at", None, decode.optional(decode.string))
    use issued <- decode.field("issued_at", decode.string)
    use terms <- decode.field("terms", terms_decoder())
    decode.success(#(observed_lease, observed_gap, observed_handle, live, expires, issued, terms))
  }
  use #(observed_lease, observed_gap, observed_handle, live, expires, issued, terms) <-
    result.try(parse(body, decoder, unconfirmed))
  use issued_at <- result.try(expiry(issued) |> result.replace_error(unconfirmed))
  use _ <- result.try(require(
    observed_lease == lease && observed_gap == gap && observed_handle == handle
    && terms.kind == "prove" && terms.issued_at == issued_at,
    unconfirmed,
  ))
  use expires_at <- result.try(case expires, live {
    Some(stamp), _ -> {
      use end <- result.try(expiry(stamp) |> result.replace_error(unconfirmed))
      use _ <- result.try(require(end > issued_at, unconfirmed))
      Ok(Some(end))
    }
    None, False -> Ok(None)
    None, True -> Error(unconfirmed)
  })
  Ok(Observation(lease, gap, handle, expires_at, live, terms))
}

/// One heartbeat attempt. A valid renewal can carry an unchanged expiry
/// near the maximum lease duration; its timestamp is not proof of extra time.
pub fn beat(origin: Origin, lease: String) -> Result(Beat, String) {
  use #(status, body) <- result.try(exchange(origin, "beat", lease, ""))
  beat_reply(status, body, lease)
}

pub fn decode_beat(status: Int, body: String, lease: String) -> Result(Beat, String) {
  use _ <- result.try(require(valid_lease(lease), invalid_binding))
  beat_reply(status, body, lease)
}

fn beat_reply(status: Int, body: String, lease: String) -> Result(Beat, String) {
  case status {
    200 -> {
      let decoder = decode.at(["lease"], lease_decoder())
      use #(renewed, stamp) <- result.try(parse(body, decoder, unconfirmed))
      use _ <- result.try(require(renewed == lease, unconfirmed))
      expiry(stamp) |> result.map(Renewed) |> result.replace_error(unconfirmed)
    }
    410 -> Ok(BeatGone(loss(body)))
    _ -> Error(unconfirmed)
  }
}

/// One release attempt. Only a 200 acknowledging the exact gap and reason
/// confirms release. Neither 410 nor a subsequent ended readback does so.
pub fn release(
  origin: Origin,
  lease: String,
  gap: String,
  reason: String,
) -> Result(Release, String) {
  use _ <- result.try(require(valid_gap(gap), invalid_binding))
  use #(status, body) <- result.try(exchange(origin, "release", lease, reason))
  release_reply(status, body, gap, reason)
}

pub fn decode_release(
  status: Int,
  body: String,
  gap: String,
  reason: String,
) -> Result(Release, String) {
  use _ <- result.try(require(valid_gap(gap) && valid_reason(reason), invalid_binding))
  release_reply(status, body, gap, reason)
}

fn release_reply(status: Int, body: String, gap: String, reason: String) -> Result(Release, String) {
  case status {
    200 -> {
      let decoder = {
        use released <- decode.field("released", decode.string)
        use observed_reason <- decode.field("reason", decode.string)
        decode.success(#(released, observed_reason))
      }
      use #(released, observed_reason) <- result.try(parse(body, decoder, unconfirmed))
      use _ <- result.try(require(released == gap && observed_reason == reason, unconfirmed))
      Ok(Released)
    }
    410 -> Ok(ReleaseGone(loss(body)))
    _ -> Error(unconfirmed)
  }
}

fn loss(body: String) -> Loss {
  case parse(body, decode.at(["withdrawn"], decode.bool), unconfirmed) {
    Ok(True) -> Withdrawn
    _ -> Lost
  }
}

fn exchange(origin: Origin, action: String, lease: String, reason: String) -> Result(#(Int, String), String) {
  case origin {
    Production -> request("https://pequalnp.com", False, action, lease, reason)
    Loopback(origin) -> request(origin, True, action, lease, reason)
  }
}

fn parse(body: String, decoder: Decoder(a), error: String) -> Result(a, String) {
  use value <- result.try(decode_json(body) |> result.replace_error(error))
  decode.run(value, decoder) |> result.replace_error(error)
}

fn require(condition: Bool, error: String) -> Result(Nil, String) {
  case condition {
    True -> Ok(Nil)
    False -> Error(error)
  }
}
