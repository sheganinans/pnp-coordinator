import gleam/option.{None, Some}
import proof_runtime/ordinary_desk.{BeatGone, Grant, Lost, Observation, ReleaseGone, Renewed}

const lease = "00000000-0000-4000-8000-000000000017"
const gap = "L-meta-18823"
const stamp = "2030-01-01T00:00:00.123Z"
const issued = "2029-12-31T23:45:00.000Z"

fn terms(kind) {
  "{\"issued_at\":\"" <> issued <> "\",\"kind\":\"" <> kind
  <> "\",\"level\":\"solid\",\"points\":42,\"reductions_open\":false}"
}

fn grant(kind, statement, file) {
  "{\"gap\":{\"id\":\"" <> gap <> "\",\"file\":\"" <> file
  <> "\",\"module\":\"PEqualNP.Outside.L_meta_18823\",\"statement\":\"" <> statement
  <> "\",\"imports\":[\"PEqualNP.Defs\"]},\"lease\":{\"id\":\"" <> lease
  <> "\",\"expires_at\":\"" <> stamp <> "\",\"terms\":" <> terms(kind) <> "}}"
}

pub fn explicit_prove_receipt_binds_the_exact_file_and_term_test() {
  let path = "lean/PEqualNP/Outside/L_meta_18823.lean"
  let assert Ok(Grant(id: "L-meta-18823", statement: "True", expires_at: 1_893_456_000_123, ..)) =
    ordinary_desk.decode_grant(grant("prove", "True", path))
  let assert Error(_) = ordinary_desk.decode_grant(grant("refute", "True", path))
  let assert Error(_) = ordinary_desk.decode_grant(grant("search", "True", path))
  let assert Error(_) = ordinary_desk.decode_grant(grant("prove", "by trivial", path))
  let assert Error(_) = ordinary_desk.decode_grant(grant("prove", "True", "lean/PEqualNP/Outside/L_meta_1.lean"))
}

pub fn lease_readback_and_renewal_require_exact_identity_test() {
  let prefix = "{\"lease\":\"" <> lease <> "\",\"gap\":\"" <> gap <> "\",\"handle\":\"owner\","
    <> "\"issued_at\":\"" <> issued <> "\",\"terms\":" <> terms("prove") <> ","
  let live = prefix <> "\"live\":true,\"expires_at\":\"" <> stamp <> "\"}"
  let assert Ok(Observation(live: True, expires_at: Some(1_893_456_000_123), ..)) =
    ordinary_desk.decode_observation(live, lease, gap, "owner")
  let assert Error(_) = ordinary_desk.decode_observation(live, lease, gap, "wrong-owner")
  let assert Error(_) =
    ordinary_desk.decode_observation(live, "00000000-0000-4000-8000-000000000018", gap, "owner")
  let assert Error(_) =
    ordinary_desk.decode_observation(live, lease, "L-meta-18824", "owner")
  let assert Error(_) =
    ordinary_desk.decode_observation(
      "{\"id\":\"" <> lease <> "\",\"gap\":\"" <> gap <> "\",\"handle\":\"owner\",\"live\":true,\"expires_at\":\"" <> stamp <> "\"}",
      lease, gap, "owner",
    )
  let invalid_terms = prefix <> "\"live\":true,\"expires_at\":\"" <> stamp <> "\",\"terms\":" <> terms("search") <> "}"
  let assert Error(_) = ordinary_desk.decode_observation(invalid_terms, lease, gap, "owner")
  let assert Error(_) = ordinary_desk.decode_observation(prefix <> "\"live\":true}", lease, gap, "owner")
  let assert Ok(Observation(live: False, expires_at: None, ..)) =
    ordinary_desk.decode_observation(prefix <> "\"live\":false}", lease, gap, "owner")
  let beat = "{\"lease\":{\"id\":\"" <> lease <> "\",\"expires_at\":\"" <> stamp <> "\"}}"
  let assert Ok(Renewed(1_893_456_000_123)) = ordinary_desk.decode_beat(200, beat, lease)
  let assert Error(_) = ordinary_desk.decode_beat(200, beat, "00000000-0000-4000-8000-000000000018")
  let assert Ok(BeatGone(Lost)) = ordinary_desk.decode_beat(410, "{}", lease)
  let assert Error(_) = ordinary_desk.decode_release(200, "{}", gap, "other")
  let assert Ok(ReleaseGone(Lost)) = ordinary_desk.decode_release(410, "{}", gap, "other")
}
