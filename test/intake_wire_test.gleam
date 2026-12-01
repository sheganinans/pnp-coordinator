import gleam/option.{None, Some}
import proof_runtime/intake_journal.{
  Beat, Empty, Ended, Release, Renewed, Reply, Solid, Taken, Throttled, Warmup,
}
import proof_runtime/intake_wire
import proof_runtime/ordinary_desk.{Loopback, Production}

const lease = "00000000-0000-4000-8000-000000000017"
const gap = "L-meta-18823"
const stamp = "2030-01-01T00:00:00.123Z"
const issued = "2029-12-31T23:45:00.000Z"

fn grant(gap_fields, lease_fields, kind, level, prefix) {
  "{ " <> prefix <> "\"gap\":{" <> gap_fields <> "\"id\":\"" <> gap
  <> "\",\"file\":\"lean/PEqualNP/Outside/L_meta_18823.lean\","
  <> "\"module\":\"PEqualNP.Outside.L_meta_18823\",\"statement\":\"True\",\"imports\":[]},"
  <> "\"lease\":{" <> lease_fields <> "\"id\":\"" <> lease
  <> "\",\"expires_at\":\"" <> stamp <> "\",\"terms\":{\"issued_at\":\""
  <> issued <> "\",\"kind\":\"" <> kind <> "\",\"level\":\"" <> level
  <> "\",\"points\":42,\"reductions_open\":false}}}"
}

fn take(body) {
  intake_wire.take_outcome("owner", None, Reply(200, body, 10_000, None))
}

pub fn only_fixed_production_or_https_loopback_is_admitted_test() {
  let assert Ok(Production) = intake_wire.origin("production")
  let assert Ok(Loopback("https://127.0.0.1:8443")) = intake_wire.origin("https://127.0.0.1:8443")
  let assert Error(_) = intake_wire.origin("http://127.0.0.1:8443")
  let assert Error(_) = intake_wire.origin("https://127.0.0.1:65536")
  let assert Error(_) = intake_wire.origin("https://127.0.0.1/desk")
  let assert Error(_) = intake_wire.origin("https://pequalnp.com.attacker.test")
  let assert False = intake_wire.valid_handle("owner&kind=search")
}

pub fn take_requires_an_ordinary_exact_grant_and_retains_raw_bytes_test() {
  let raw = grant("", "\"handle\":\"owner\",", "prove", "solid", "\"granted\":true,")
  let assert Ok(Taken(lease: actual_lease, gap: actual_gap, raw: actual, expires_at: 1_893_456_000_123, ..)) = take(raw)
  let assert True = actual_lease == lease && actual_gap == gap && actual == raw
  let assert Ok(Taken(..)) = take(grant("", "", "prove", "warmup", ""))
  let assert Error(_) = take(grant("", "\"handle\":\"somebody-else\",", "prove", "solid", ""))
  let assert Error(_) = take(grant("\"shard\":\"part-1\",", "", "prove", "solid", ""))
  let assert Error(_) = take(grant("", "", "prove", "hard", ""))
  let assert Error(_) = take(grant("", "", "search", "solid", ""))
  let assert Error(_) = take(grant("", "", "prove", "solid", "\"granted\":false,"))
  let assert Error(_) = take(grant("", "", "prove", "solid", "\"granted\":1,"))
  let assert Error(_) = take(grant("", "\"id\":\"wrong\",", "prove", "solid", ""))
}

pub fn selected_take_accepts_only_its_bound_prove_level_test() {
  let solid = Reply(200, grant("", "", "prove", "solid", ""), 10_000, None)
  let warmup = Reply(200, grant("", "", "prove", "warmup", ""), 10_000, None)
  let contradictory = grant("\"level\":\"solid\",", "", "prove", "warmup", "")
  let outcome = fn(level, reply) { intake_wire.take_outcome("owner", level, reply) }
  let assert Ok(Taken(..)) = outcome(Some(Solid), solid)
  let assert Ok(Taken(..)) = outcome(Some(Warmup), warmup)
  let assert Error(_) = outcome(Some(Warmup), solid)
  let assert Error(_) = outcome(Some(Solid), warmup)
  let assert Error(_) = outcome(Some(Warmup), Reply(200, contradictory, 10_000, None))
}

pub fn selected_take_accepts_null_gap_metadata_but_not_an_unproven_no_lease_shape_test() {
  let outcome = intake_wire.take_outcome("owner", Some(Solid), _)
  // Synthetic metadata on the known empty envelope, not a desk contract.
  let empty = "{\"gap\":null,\"lease\":null,\"granted\":false,\"nearest\":{\"id\":\"L-meta-1\"}}"
  let gap_metadata = "{\"gap\":{\"id\":\"L-meta-1\"},\"lease\":null,\"note\":\"not leased\"}"
  let contradictory = "{\"gap\":null,\"lease_id\":\"" <> lease <> "\",\"granted\":false}"
  let assert Ok(Empty(40_000)) = outcome(Reply(200, empty, 10_000, Some(30_000)))
  let assert Error(_) = outcome(Reply(200, gap_metadata, 10_000, None))
  let assert Error(_) = outcome(Reply(200, contradictory, 10_000, None))
  let assert Error(_) = outcome(Reply(400, empty, 10_000, Some(30_000)))
}

pub fn quiet_take_replies_only_accept_noncontradictory_finite_delays_test() {
  let assert Ok(Empty(10_001)) = take("{\"gap\":null,\"retry_after_s\":0.0001}")
  let assert Ok(Throttled(15_000)) = intake_wire.take_outcome(
    "owner", None, Reply(429, "{\"retry_after_s\":3}", 10_000, Some(5000)),
  )
  let assert Error(_) = take("{\"gap\":null,\"retry_after_s\":\"30\"}")
  let assert Error(_) = take("{\"gap\":null,\"retry_after_s\":-1}")
  let assert Error(_) = take("{\"gap\":null,\"retry_after_s\":1,\"retry_after_s\":2}")
  let assert Error(_) = take("{\"gap\":null,\"lease\":{},\"granted\":false}")
  let assert Error(_) = take("{\"gap\":null,\"granted\":true}")
  let assert Error(_) = take("{}")
}

pub fn confirmed_ordinary_no_offers_use_fifteen_seconds_except_explicit_http_backpressure_test() {
  let quiet = "{\"gap\":null,\"retry_after_s\":300}"
  let retry = fn(status, body, header) { intake_wire.take_retry_delay("owner", status, body, header) }
  let assert Some(15_000) = retry(200, quiet, None)
  let assert Some(30_000) = retry(200, quiet, Some(30_000))
  let assert Some(450_000) = retry(200, quiet, Some(450_000))
  let assert Some(300_000) = retry(429, quiet, None)
  let assert Some(300_000) = retry(503, quiet, None)
  let assert Some(15_000) = retry(200, "{\"gap\":null,\"retry_after_s\":300,\"paused\":true}", None)
  let assert Some(300_000) = retry(200, "{\"gap\":null,\"retry_after_s\":300,\"paused\":\"unknown\"}", None)
  let assert Some(300_000) = retry(200, "{\"retry_after_s\":300}", None)
  let assert Some(300_000) = retry(200, "{\"gap\":null,\"retry_after_s\":300,\"lease_id\":\"unknown\"}", None)
  let assert Some(15_000) = retry(200, "{\"gap\":null,\"retry_after_s\":1800,\"paused\":true}", None)
  let assert Some(15_000) = retry(200, "{\"gap\":null,\"retry_after_s\":120}", None)
  let assert Some(15_000) = retry(200, "{\"gap\":null}", None)
}

pub fn mutation_acknowledgements_require_the_saved_exact_binding_test() {
  let beat = "{\"lease\":{\"id\":\"" <> lease <> "\",\"expires_at\":\"" <> stamp <> "\"}}"
  let assert Ok(Renewed(1_893_456_000_123)) = intake_wire.outcome_with_gap(
    "owner", Beat(lease), Reply(200, beat, 10_000, None), gap,
  )
  let release = "{\"released\":\"" <> gap <> "\",\"reason\":\"other\"}"
  let assert Ok(Ended) = intake_wire.outcome_with_gap(
    "owner", Release(lease, "other"), Reply(200, release, 10_000, None), gap,
  )
  let assert Error(_) = intake_wire.outcome_with_gap(
    "owner", Release(lease, "other"), Reply(200, release, 10_000, None), "L-meta-18824",
  )
  let assert Ok(Ended) = intake_wire.outcome_with_gap(
    "owner", Beat(lease), Reply(410, "{\"withdrawn\":true}", 10_000, None), gap,
  )
  let assert Error(_) = intake_wire.outcome_with_gap(
    "owner", Beat(lease), Reply(410, "{\"gap\":\"L-meta-18824\"}", 10_000, None), gap,
  )
  let assert Error(_) = intake_wire.outcome_with_gap(
    "owner", Beat(lease), Reply(410, "{\"lease\":\"wrong\"}", 10_000, None), gap,
  )
  let assert Error(_) = intake_wire.outcome_with_gap(
    "owner", Release(lease, "other"), Reply(410, "{\"handle\":\"other\"}", 10_000, None), gap,
  )
  let assert Error(_) = intake_wire.outcome_with_gap(
    "owner", Beat(lease), Reply(410, "{\"withdrawn\":true,\"withdrawn\":false}", 10_000, None), gap,
  )
}
