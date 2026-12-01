//// Internal bridge from the native desk owner to managed proof work.

import gleam/dynamic/decode.{type Decoder}
import gleam/json
import gleam/list
import gleam/result
import gleam/string
import proof_runtime/generation
import proof_runtime/handoff
import proof_runtime/ordinary_desk
import proof_runtime/os
import proof_runtime/protocol

/// Existing worker projection, not a stopped-scope disposition. Working
/// does not attest quiescence; Resolved does not attest what was cancelled.
pub type Progress {
  Working
  Checked(digest: String, pin: String, path: String)
  Finished(reason: String)
  Resolved
}

pub fn admission(
  grant: ordinary_desk.Grant,
  pin: String,
  live: Bool,
) -> #(String, String) {
  let scope = "lease-" <> os.sha256(grant.lease)
  let file = list.last(string.split(grant.path, "/")) |> result.unwrap("")
  let brief = "Prove the exact assigned statement. Allowed project imports: "
    <> string.join(grant.imports, ", ") <> ". Assignment: " <> grant.id
    <> ". Use submit for a candidate; the desk owner decides publication. To "
    <> "request handback without a submission, use finish with exactly one "
    <> "reason: hypothesis_too_weak, missing_lemma, statement_seems_false, "
    <> "does_not_elaborate, out_of_time, or other. Record evidence separately."
  let request = json.to_string(json.object([
    #("command", json.string("start")), #("grant", json.string(scope)),
    #("module", json.string(grant.module)), #("statement", json.string(grant.statement)),
    #("file", json.string(file)), #("prompt", json.string(brief)),
    #("proof_pin", json.string(pin)), #("live_handoff", json.bool(live)),
  ]))
  #(scope, request)
}

pub fn admit(router: String, identity: String, request: String) -> Result(Int, String) {
  use _ <- result.try(admission_scope(request))
  use raw <- result.try(handoff.admit_bound(router, identity, request))
  use lead <- result.try(reply_data(raw, decode.int))
  case lead > 0 {
    True -> Ok(lead)
    False -> Error("managed admission did not identify its lead")
  }
}

pub fn halt(
  router: String,
  identity: String,
  scope: String,
  request: String,
  reason: String,
) -> Result(Nil, String) {
  use bound_scope <- result.try(admission_scope(request))
  use _ <- result.try(case bound_scope == scope {
    True -> Ok(Nil)
    False -> Error("cannot halt work outside its exact admission scope")
  })
  use reply <- result.try(handoff.intake_halt(router, identity, scope, request, reason))
  use state <- result.try(reply_data(reply, decode.string))
  case state {
    "resolved" -> Ok(Nil)
    _ -> Error("managed halt did not confirm scope resolution")
  }
}

pub fn progress(router: String, scope: String) -> Result(Progress, String) {
  use _ <- result.try(require_scope(scope))
  use raw <- result.try(handoff.intake_progress(router, scope))
  reply_data(raw, {
    use state <- decode.field("state", decode.string)
    case state {
      "working" -> decode.success(Working)
      "resolved" -> decode.success(Resolved)
      "checked" -> {
        use digest <- decode.field("sha256", decode.string)
        use pin <- decode.field("proof_pin", decode.string)
        use path <- decode.field("path", decode.string)
        decode.success(Checked(digest, pin, path))
      }
      "finished" -> decode.field("reason", decode.string, fn(reason) {
        decode.success(Finished(reason))
      })
      _ -> decode.failure(Working, "native managed work state")
    }
  })
}

fn admission_scope(raw: String) -> Result(String, String) {
  use request <- result.try(protocol.parse_request(raw))
  let fields = {
    use scope <- decode.field("grant", decode.string)
    use live <- decode.field("live_handoff", decode.bool)
    decode.success(#(scope, live))
  }
  case request.command, decode.run(request.payload, fields) {
    "start", Ok(#(scope, _)) -> {
      use _ <- result.try(require_scope(scope))
      Ok(scope)
    }
    _, _ -> Error("native work requires its exact managed admission request")
  }
}

fn require_scope(scope: String) -> Result(Nil, String) {
  case string.starts_with(scope, "lease-")
    && generation.valid_fingerprint(string.drop_start(scope, 6)) {
    True -> Ok(Nil)
    False -> Error("expected a native lease scope")
  }
}

fn reply_data(raw: String, data: Decoder(a)) -> Result(a, String) {
  let decoder = {
    use ok <- decode.field("ok", decode.bool)
    case ok {
      True -> decode.field("data", data, fn(value) { decode.success(Ok(value)) })
      False -> decode.field("error", decode.string, fn(reason) { decode.success(Error(reason)) })
    }
  }
  json.parse(raw, decoder)
  |> result.replace_error("invalid managed operation reply")
  |> result.flatten
}
