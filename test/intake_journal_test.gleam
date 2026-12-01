import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode
import gleam/json
import gleam/list
import gleam/option.{None, Some}
import gleam/string
import proof_runtime/intake_journal.{
  Attempt, Beat, Empty, Ended, Lease, Release, Renewed, Reply, Solid, Take,
  Taken, Throttled, Warmup,
}
import proof_runtime/intake_owner
import proof_runtime/intake_wire
import proof_runtime/journal
import proof_runtime/os
import sqlight

@external(erlang, "proof_generation_ffi", "new_identity")
fn new_identity() -> String

@external(erlang, "file", "del_dir_r")
fn remove_fixture(path: String) -> Dynamic

fn memory() {
  let assert Ok(db) = sqlight.open(":memory:")
  let assert Error(_) = intake_journal.validate(db)
  let assert Ok(Nil) = intake_journal.init(db, 1000)
  let assert Ok(Nil) = intake_journal.validate(db)
  db
}

fn grant(db, another, lease, gap, sent, expires_at) {
  let raw = "exact fixture receipt for " <> lease
  let assert Ok(attempt) = intake_journal.reserve(db, Take(another), sent)
  let assert Ok(Nil) = intake_journal.capture(db, attempt.id, Reply(200, raw, sent + 100, None))
  let assert Ok(Nil) = intake_journal.apply(db, attempt.id, Taken(lease, gap, raw, sent, expires_at))
  attempt
}

fn projection(db) {
  let assert Ok(status) = intake_journal.status(db)
  let assert Ok(values) = json.parse(json.to_string(status), {
    use armed <- decode.field("armed", decode.bool)
    use stopped <- decode.field("stopped", decode.bool)
    use capacity <- decode.field("capacity", decode.int)
    use charged <- decode.field("charged", decode.int)
    use pending <- decode.field("pending", decode.int)
    use turn <- decode.field("turn_at", decode.int)
    use intake <- decode.field("intake_at", decode.int)
    decode.success(#(armed, stopped, capacity, charged, pending, turn, intake))
  })
  values
}

pub fn fifth_reservation_survives_process_loss_and_captured_reply_replays_once_test() {
  let root = "/tmp/gleam-intake-fixture-" <> new_identity()
  let path = root <> "/journal.sqlite3"
  let assert Ok(Nil) = os.mkdir_private(root)
  let assert Ok(db) = sqlight.open(path)
  let assert Ok(Nil) = sqlight.exec("PRAGMA foreign_keys=ON", db)
  let assert Ok(Nil) = intake_journal.init(db, 1000)
  let assert Ok(None) = intake_journal.plan(db, 1000)
  let assert Ok(Nil) = intake_journal.set_armed(db, True)
  let assert Ok(None) = intake_journal.plan(db, 999)
  let assert Ok(Some(Take(False))) = intake_journal.plan(db, 1000)
  let _ = grant(db, False, "lease-1", "gap-1", 1000, 800_000)
  let _ = grant(db, True, "lease-2", "gap-2", 6100, 800_000)
  let _ = grant(db, True, "lease-3", "gap-3", 11_200, 800_000)
  let _ = grant(db, True, "lease-4", "gap-4", 16_300, 800_000)
  let assert Ok(None) = intake_journal.plan(db, 21_399)
  let assert Ok(Attempt(id: fifth, reply: None, ..)) = intake_journal.reserve(db, Take(True), 21_400)
  let assert #(True, False, 5, 5, 1, 26_400, 0) = projection(db)
  let assert Ok(Nil) = sqlight.close(db)

  let assert Ok(db) = sqlight.open(path)
  let assert Ok(Nil) = intake_journal.validate(db)
  let assert Ok(Nil) = intake_journal.init(db, 0)
  let assert Ok([Attempt(id: survived, action: Take(True), sent: 21_400, reply: None, level: Some(Solid))]) =
    intake_journal.pending(db)
  let assert True = survived == fifth
  let raw = "private fifth grant receipt"
  let outcome = Taken("lease-5", "gap-5", raw, 21_400, 800_000)
  let assert Error(_) = intake_journal.apply(db, fifth, outcome)
  let assert Ok(None) = intake_journal.plan(db, 26_400)
  let assert Error(_) = intake_journal.reserve(db, Take(True), 26_400)
  let captured = Reply(200, raw, 25_000, None)
  let assert Ok(Nil) = intake_journal.capture(db, fifth, captured)
  let assert Ok(Nil) = sqlight.close(db)

  let assert Ok(db) = sqlight.open(path)
  let assert Ok(Nil) = intake_journal.validate(db)
  let assert Ok([Attempt(id: saved_id, reply: Some(saved_reply), ..)]) = intake_journal.pending(db)
  let assert True = saved_id == fifth && saved_reply == captured
  let assert Error(_) = intake_journal.capture(db, fifth, Reply(200, "changed", 25_001, None))
  let assert Ok(Nil) = intake_journal.capture(db, fifth, captured)
  let assert Error(_) = intake_journal.apply(db, fifth, Taken("lease-5", "gap-5", "changed", 21_400, 800_000))
  let assert Error(_) = intake_journal.apply(db, fifth, Renewed(900_000))
  let assert Ok(Nil) = intake_journal.apply(db, fifth, outcome)
  let assert Ok(Nil) = intake_journal.apply(db, fifth, outcome)
  let assert Error(_) = intake_journal.apply(db, fifth, Empty(31_000))
  let assert Ok([]) = intake_journal.pending(db)
  let assert Ok([_, _, _, _, Lease(id: "lease-5", raw: saved_raw, ..)]) = intake_journal.leases(db)
  let assert True = saved_raw == raw
  let assert Ok(status) = intake_journal.status(db)
  let status = json.to_string(status)
  let assert Error(_) = json.parse(status, decode.field("lease", decode.string, decode.success))
  let assert Error(_) = json.parse(status, decode.field("reply", decode.string, decode.success))
  let assert #(True, False, 5, 5, 0, 30_000, 0) = projection(db)
  let assert Error(_) = intake_journal.reserve(db, Take(True), 30_000)
  let assert Ok(Nil) = sqlight.close(db)
  let _ = remove_fixture(root)
}

pub fn intake_hint_is_durable_and_release_bypasses_but_advances_shared_floor_test() {
  let db = memory()
  let assert Ok(Nil) = intake_journal.set_armed(db, True)
  let _ = grant(db, False, "lease-1", "gap-1", 1000, 700_000)
  let assert Ok(attempt) = intake_journal.reserve(db, Take(True), 6100)
  let assert Ok(Nil) = intake_journal.capture(db, attempt.id, Reply(429, "throttle", 6300, Some(40_000)))
  let assert #(True, False, 5, 2, 1, 11_300, 46_300) = projection(db)
  let assert Ok(Nil) = intake_journal.apply(db, attempt.id, Throttled(61_000))
  let assert #(True, False, 5, 1, 0, 11_300, 61_000) = projection(db)

  let assert Error(_) = intake_journal.reserve(db, Beat("lease-1"), 11_299)
  let assert Ok(beat) = intake_journal.reserve(db, Beat("lease-1"), 11_300)
  let assert Ok(Nil) = intake_journal.capture(db, beat.id, Reply(200, "beat", 15_000, Some(900_000)))
  let assert Ok(Nil) = intake_journal.apply(db, beat.id, Renewed(710_000))
  let assert #(True, False, 5, 1, 0, 20_000, 61_000) = projection(db)

  let assert Error(_) = intake_journal.reserve(db, Release("lease-1", "other"), 17_000)
  let assert Ok(False) = intake_journal.release_queued(db, "lease-1")
  let assert Ok(Nil) = intake_journal.queue_release(db, "lease-1", "other")
  let assert Ok(Nil) = intake_journal.queue_release(db, "lease-1", "other")
  let assert Error(_) = intake_journal.queue_release(db, "lease-1", "out_of_time")
  let assert Ok(Some(Release("lease-1", "other"))) = intake_journal.plan(db, 17_000)
  let assert Ok(release) = intake_journal.reserve(db, Release("lease-1", "other"), 17_000)
  let assert Ok(True) = intake_journal.release_queued(db, "lease-1")
  let assert Error(_) = intake_journal.reserve(db, Release("lease-1", "other"), 17_001)
  let assert Ok(Nil) = intake_journal.capture(db, release.id, Reply(200, "release", 24_000, Some(900_000)))
  let assert Ok(True) = intake_journal.release_queued(db, "lease-1")
  let assert Ok(Nil) = intake_journal.apply(db, release.id, Ended)
  let assert Ok([Lease(id: "lease-1", terminal: True, halted: False, ..)]) = intake_journal.leases(db)
  let assert Error(_) = intake_journal.confirm_closed(db, "lease-1")
  let assert #(True, False, 5, 1, 0, 29_000, 61_000) = projection(db)
  let assert Ok(None) = intake_journal.plan(db, 60_999)
  let assert Ok(Some(Take(False))) = intake_journal.plan(db, 61_000)
}

pub fn ordinary_empty_hint_paces_the_next_reservation_at_fifteen_seconds_test() {
  let db = memory()
  let assert Ok(Nil) = intake_journal.set_armed(db, True)
  let assert Ok(attempt) = intake_journal.reserve(db, Take(False), 1000)
  let body = "{\"gap\":null,\"retry_after_s\":300}"
  let hint = intake_wire.take_retry_delay("owner", 200, body, None)
  let reply = Reply(200, body, 1100, hint)
  let assert Ok(Nil) = intake_journal.capture(db, attempt.id, reply)
  let assert Ok(None) = intake_journal.plan(db, 16_099)
  let assert Ok([Attempt(reply: Some(saved), level: Some(Solid) as level, ..)]) = intake_journal.pending(db)
  let assert Ok(outcome) = intake_wire.take_outcome("owner", level, saved)
  let assert Ok(Nil) = intake_journal.apply(db, attempt.id, outcome)
  let assert Error(_) = intake_journal.reserve(db, Take(False), 16_099)
  let assert Ok(Attempt(level: Some(Warmup), ..)) = intake_journal.reserve(db, Take(False), 16_100)
  let assert Ok(Nil) = sqlight.close(db)
}

pub fn selected_scope_survives_reopen_without_reinterpreting_a_legacy_hard_hold_test() {
  let root = "/tmp/proof-intake-test-" <> new_identity()
  let path = root <> "/journal.sqlite3"
  let assert Ok(Nil) = os.mkdir_private(root)
  let assert Ok(db) = sqlight.open(path)
  let assert Ok(Nil) = intake_journal.init(db, 1000)
  // Construct a pre-selector journal with a captured, unsettled hard grant.
  let assert Ok(Nil) = sqlight.exec(
    "DROP TABLE intake_take_levels;
     INSERT INTO intake_attempts(id,kind,another,sent,reply_status,reply_body,received,retry_ms)
     VALUES(17,'take',1,1000,200,
       '{\"gap\":{\"id\":\"L-meta-17\",\"kind\":\"prove\",\"level\":\"hard\",\"file\":\"lean/PEqualNP/Outside/L_meta_17.lean\",\"module\":\"PEqualNP.Outside.L_meta_17\",\"statement\":\"True\",\"imports\":[]},\"lease\":{\"id\":\"00000000-0000-4000-8000-000000000017\",\"expires_at\":\"2030-01-01T00:00:00Z\",\"terms\":{\"issued_at\":\"2029-12-31T23:45:00Z\",\"kind\":\"prove\",\"level\":\"hard\",\"points\":42,\"reductions_open\":false}}}',1100,15000);
     UPDATE intake_control SET armed=1,turn_at=6100,intake_at=16100;",
    db,
  )
  let assert Ok(Nil) = intake_journal.validate(db)
  let assert Ok(Nil) = intake_journal.init_take_levels(db)
  let assert Ok(Attempt(id: selected, level: Some(Solid), ..)) =
    intake_journal.reserve(db, Take(True), 16_100)
  let wrong_body =
    "{\"gap\":{\"id\":\"L-meta-18\",\"file\":\"lean/PEqualNP/Outside/L_meta_18.lean\","
    <> "\"module\":\"PEqualNP.Outside.L_meta_18\",\"statement\":\"True\",\"imports\":[]},"
    <> "\"lease\":{\"id\":\"00000000-0000-4000-8000-000000000018\",\"expires_at\":\"2030-01-01T00:00:00Z\","
    <> "\"terms\":{\"issued_at\":\"2029-12-31T23:45:00Z\",\"kind\":\"prove\",\"level\":\"warmup\","
    <> "\"points\":42,\"reductions_open\":false}}}"
  let wrong = Reply(200, wrong_body, 16_200, Some(15_000))
  let assert Ok(Nil) = intake_journal.capture(db, selected, wrong)
  let assert Ok(Nil) = sqlight.close(db)

  let assert Ok(db) = sqlight.open(path)
  let assert Ok(Nil) = intake_journal.init_take_levels(db)
  let assert Ok([
    Attempt(id: 17, level: None, reply: Some(hard), ..),
    Attempt(id: saved, level: Some(Solid) as level, reply: Some(reply), ..),
  ]) = intake_journal.pending(db)
  let assert True = saved == selected && reply == wrong
  let assert Error(_) = intake_wire.take_outcome("owner", None, hard)
  let assert Ok(Taken(..)) = intake_wire.take_outcome("owner", Some(Warmup), reply)
  let assert Error(_) = intake_wire.take_outcome("owner", level, reply)
  let assert #(True, False, 5, 2, 2, 21_200, 31_200) = projection(db)
  let assert Ok(None) = intake_journal.plan(db, 31_199)
  let assert Ok(Attempt(level: Some(Warmup), ..)) =
    intake_journal.reserve(db, Take(True), 31_200)
  let assert Ok(Nil) = sqlight.close(db)
  let _ = remove_fixture(root)
}

pub fn repacing_requires_the_exact_confirmed_latest_empty_and_preserves_its_outcome_test() {
  let db = memory()
  let assert Ok(Nil) = intake_journal.set_armed(db, True)
  let assert Ok(attempt) = intake_journal.reserve(db, Take(False), 1000)
  let body = "{\"gap\":null,\"paused\":true,\"retry_after_s\":1800}"
  let assert Ok(Nil) = intake_journal.capture(db, attempt.id, Reply(200, body, 1100, Some(1_800_000)))
  let assert Error(_) = intake_journal.repace_empty(db, attempt.id)
  let original = Empty(1_801_100)
  let assert Ok(Nil) = intake_journal.apply(db, attempt.id, original)
  let assert Error(_) = intake_journal.repace_empty(db, attempt.id + 1)
  let assert Ok(Nil) = intake_journal.repace_empty(db, attempt.id)
  let assert Ok(None) = intake_journal.plan(db, 16_099)
  let assert Ok(Some(Take(False))) = intake_journal.plan(db, 16_100)
  let assert Error(_) = intake_journal.repace_empty(db, attempt.id)
  let assert Ok(Nil) = intake_journal.apply(db, attempt.id, original)
  let assert Error(_) = intake_journal.apply(db, attempt.id, Empty(16_100))
  let assert Ok(Nil) = sqlight.close(db)
}

pub fn exact_end_retains_original_uncertainty_and_close_does_not_touch_new_generation_test() {
  let db = memory()
  let assert Ok(Nil) = intake_journal.set_armed(db, True)
  let old_take = grant(db, False, "old-lease", "same-gap", 1000, 90_000)
  let assert Ok(Nil) = intake_journal.mark_admitted(db, "old-lease")
  let assert Ok(Nil) = intake_journal.queue_release(db, "old-lease", "out_of_time")
  let assert Ok(old_release) = intake_journal.reserve(db, Release("old-lease", "out_of_time"), 3000)
  let assert Error(_) = intake_journal.reserve(db, Beat("old-lease"), 90_000)
  let assert Error(_) = intake_journal.observed_end(db, "same-gap")
  let assert Ok(Nil) = intake_journal.mark_halted(db, "old-lease")
  let assert Error(_) = intake_journal.confirm_closed(db, "old-lease")
  let assert Ok([Lease(terminal: False, halted: True, ..)]) = intake_journal.leases(db)
  let assert #(True, False, 5, 1, 1, 8000, 0) = projection(db)
  let assert Ok(Nil) = intake_journal.observed_end(db, "old-lease")
  let assert Ok([Attempt(id: original, reply: None, ..)]) = intake_journal.pending(db)
  let assert True = original == old_release.id
  let assert Ok([Lease(terminal: True, halted: True, ..)]) = intake_journal.leases(db)
  let assert Ok(Nil) = intake_journal.confirm_closed(db, "old-lease")
  let assert Ok([]) = intake_journal.leases(db)
  let assert Ok(Some(Take(False))) = intake_journal.plan(db, 90_000)
  let _ = grant(db, False, "new-lease", "same-gap", 90_000, 800_000)
  let assert Ok(Nil) = intake_journal.apply(db, old_take.id,
    Taken("old-lease", "same-gap", "exact fixture receipt for old-lease", 1000, 90_000))
  let assert Ok(Some(Lease(id: "old-lease", terminal: True, ..))) = intake_journal.find_lease(db, "old-lease")
  let assert Ok([Lease(id: "new-lease", terminal: False, halted: False, ..)]) = intake_journal.leases(db)
  let assert Ok(False) = intake_journal.release_queued(db, "new-lease")
  let assert Ok(Nil) = intake_journal.capture(db, old_release.id, Reply(410, "ended", 100_000, None))
  let assert Ok(Nil) = intake_journal.apply(db, old_release.id, Ended)
  let assert Ok([Lease(id: "new-lease", terminal: False, halted: False, ..)]) = intake_journal.leases(db)
  let assert Ok([]) = intake_journal.pending(db)
}

pub fn only_trusted_stop_latches_and_previously_queued_release_remains_eligible_test() {
  let db = memory()
  let assert Ok(Nil) = intake_journal.set_armed(db, True)
  let _ = grant(db, False, "release-lease", "gap-1", 1000, 900_000)
  let _ = grant(db, True, "held-lease", "gap-2", 6100, 900_000)
  let assert Ok(attempt) = intake_journal.reserve(db, Take(True), 11_200)
  let assert Ok(Nil) = intake_journal.capture(db, attempt.id, Reply(403, "STOP", 12_000, None))
  let assert Error(_) = intake_journal.apply(db, attempt.id, Empty(12_000))
  let assert Ok(False) = intake_journal.stopped(db)
  let assert Ok(Nil) = intake_journal.queue_release(db, "release-lease", "other")
  let assert Ok(Nil) = intake_journal.latch_stop(db)
  let assert Error(_) = intake_journal.set_armed(db, True)
  let assert Error(_) = intake_journal.queue_release(db, "held-lease", "other")
  let assert Error(_) = intake_journal.reserve(db, Beat("held-lease"), 17_000)
  let assert Ok(Some(Release("release-lease", "other"))) = intake_journal.plan(db, 12_000)
  let assert Ok(_) = intake_journal.reserve(db, Release("release-lease", "other"), 12_000)
  let assert Ok(None) = intake_journal.plan(db, 500_000)
  let assert Ok(True) = intake_journal.stopped(db)
  let assert #(False, True, 5, 3, 2, 17_000, 0) = projection(db)
}

pub fn due_beat_precedes_take_unchanged_readback_stays_pending_and_fixed_expiry_waits_test() {
  let db = memory()
  let assert Ok(Nil) = intake_journal.set_armed(db, True)
  let _ = grant(db, False, "lease-1", "gap-1", 1000, 331_000)
  let assert Ok(Some(Take(True))) = intake_journal.plan(db, 300_999)
  let assert Ok(Some(Beat("lease-1"))) = intake_journal.plan(db, 301_000)
  let assert Error(_) = intake_journal.reserve(db, Take(True), 301_000)
  let assert Ok(Nil) = intake_journal.set_armed(db, False)
  let assert Ok(Some(Beat("lease-1"))) = intake_journal.plan(db, 301_000)
  let assert Ok(beat) = intake_journal.reserve(db, Beat("lease-1"), 301_000)
  let assert Error(_) = intake_journal.observed_renewal(db, "unknown", 331_100, 301_100)
  let assert Error(_) = intake_journal.observed_renewal(db, "lease-1", 331_000, 301_100)
  let assert Error(_) = intake_journal.observed_renewal(db, "lease-1", 331_100, 300_999)
  let assert Ok([pending]) = intake_journal.pending(db)
  let assert True = pending == beat
  let assert Ok(Nil) = intake_journal.observed_renewal(db, "lease-1", 331_100, 301_250)
  let assert Ok([Lease(last_beat: Some(301_000), expires_at: 331_100, ..)]) = intake_journal.leases(db)
  let assert Error(_) = intake_journal.apply(db, beat.id, Renewed(331_100))
  let assert Ok([]) = intake_journal.pending(db)
  let assert Ok(Some(Beat("lease-1"))) = intake_journal.plan(db, 306_000)
  let assert Ok(direct) = intake_journal.reserve(db, Beat("lease-1"), 306_000)
  let assert Ok(Nil) = intake_journal.capture(db, direct.id, Reply(200, "fixed expiry", 306_100, None))
  let assert Ok(Nil) = intake_journal.apply(db, direct.id, Renewed(331_100))
  let assert Ok(Nil) = intake_journal.apply(db, direct.id, Renewed(331_100))
  let assert Ok(None) = intake_journal.plan(db, 311_100)
  let assert Ok(None) = intake_journal.plan(db, 331_100)
  let assert Error(_) = intake_journal.reserve(db, Beat("lease-1"), 331_100)
  let assert Error(_) = intake_journal.confirm_closed(db, "lease-1")
  let assert Ok([Lease(expires_at: 331_100, terminal: False, halted: False, ..)]) = intake_journal.leases(db)
  let assert #(False, False, 5, 1, 0, 311_100, 0) = projection(db)
}

// Synthetic bytes in the owner-captured take and authoritative GET shapes.
const hard_id = "00000000-0000-4000-8000-000000000017"
const hard_gap = "L-meta-18823"
const hard_issued = "1970-01-01T00:00:01.000Z"
const hard_expires = "1970-01-01T00:00:10.000Z"

fn hard_terms() {
  "{\"issued_at\":\"" <> hard_issued <> "\",\"kind\":\"prove\",\"level\":\"hard\","
  <> "\"points\":42,\"reductions_open\":false}"
}

fn hard_body() {
  " {\"gap\":{\"id\":\"" <> hard_gap <> "\",\"file\":\"lean/PEqualNP/Outside/L_meta_18823.lean\","
  <> "\"module\":\"PEqualNP.Outside.L_meta_18823\",\"statement\":\"True\",\"imports\":[]},"
  <> "\"lease\":{\"id\":\"" <> hard_id <> "\",\"expires_at\":\"" <> hard_expires
  <> "\",\"terms\":" <> hard_terms() <> "}}"
}

fn terminal_path() {
  "/desk/lease?id=" <> hard_id
}

fn terminal_body() {
  "{\"lease\":\"" <> hard_id <> "\",\"gap\":\"" <> hard_gap <> "\",\"handle\":\"owner\","
  <> "\"issued_at\":\"" <> hard_issued <> "\",\"terms\":" <> hard_terms()
  <> ",\"live\":false}"
}

fn verify_ended(captured, terminal) {
  intake_wire.ended_hard_take("owner", terminal_path(), captured, terminal)
}

pub fn ended_take_requires_an_explicit_later_exact_http_200_end_test() {
  let captured = Reply(200, hard_body(), 6200, None)
  let terminal = Reply(200, terminal_body(), 45_000, None)
  let assert Error(_) = intake_wire.take_outcome("owner", None, captured)
  let assert Ok(lease) = verify_ended(captured, terminal)
  let assert True = lease == hard_id

  // A plausible live reply is not terminal, even well after the original expiry.
  let live = string.replace(
    terminal.body, "\"live\":false", "\"live\":true,\"expires_at\":\"" <> hard_expires <> "\"",
  )
  let assert Error(_) = verify_ended(captured, Reply(..terminal, body: live))
  let assert Error(_) = verify_ended(captured, Reply(..terminal, status: 404, body: "{}"))
  let assert Error(_) = verify_ended(captured, Reply(..terminal, status: 410, body: "{}"))
  let assert Error(_) = intake_wire.ended_hard_take("other", terminal_path(), captured, terminal)
  let assert Error(_) = intake_wire.ended_hard_take("owner", "/desk/lease?id=other", captured, terminal)

  list.each([
    #("\"handle\":\"owner\",", ""),
    #(",\"live\":false", ""),
    #("\"live\":false", "\"live\":false,\"live\":false"),
    #("\"live\":false", "\"live\":\"false\""),
    #("\"points\":42", "\"points\":42,\"points\":43"),
    #("\"points\":42", "\"points\":43"),
    #("\"reductions_open\":false", "\"reductions_open\":true"),
    #("\"points\":42", "\"points\":42,\"extra\":1"),
    #(hard_issued, "1970-01-01T00:00:01.000001Z"),
    #(hard_id, "00000000-0000-4000-8000-000000000018"),
    #(hard_gap, "L-meta-18824"),
    #("\"handle\":\"owner\"", "\"handle\":\"owner\",\"owner\":\"other\""),
    #("\"handle\":\"owner\"", "\"handle\":\"owner\",\"lease_id\":\"other\""),
    #("\"handle\":\"owner\"", "\"handle\":\"owner\",\"gap_id\":\"other\""),
  ], fn(change) {
    let body = string.replace(terminal.body, change.0, change.1)
    let assert Error(_) = verify_ended(captured, Reply(..terminal, body: body))
  })
  list.each([
    #("\"level\":\"hard\"", "\"level\":\"solid\""),
    #("\"kind\":\"prove\"", "\"kind\":\"refute\""),
    #("\"points\":42", "\"points\":42,\"shard_id\":\"part-1\""),
    #("\"points\":42", "\"points\":42,\"owner_handle\":\"other\""),
    #("\"points\":42", "\"points\":42,\"gap_id\":\"L-meta-18824\""),
    #("\"terms\":", "\"handle\":\"other\",\"terms\":"),
    #("\"terms\":", "\"granted\":false,\"terms\":"),
    #("\"terms\":", "\"id\":\"" <> hard_id <> "\",\"terms\":"),
    #("\"terms\":", "\"terms\":!"),
  ], fn(change) {
    let body = string.replace(captured.body, change.0, change.1)
    let assert Error(_) = verify_ended(Reply(..captured, body: body), terminal)
  })
}

pub fn ended_take_evidence_requires_the_bound_owner_and_strict_envelope_test() {
  let bound = os.sha256("bound owner fixture")
  let captured = os.sha256(hard_body())
  let raw = json.to_string(json.object([
    #("owner_config_sha256", json.string(bound)), #("attempt", json.int(2)),
    #("captured_sha256", json.string(captured)), #("method", json.string("GET")),
    #("path", json.string(terminal_path())),
    #("status", json.int(200)), #("received_ms", json.int(45_000)),
    #("body", json.string(terminal_body())),
  ]))
  let assert Ok(#(2, cap, path, Reply(200, body, 45_000, None))) = intake_wire.ended_take_evidence(raw, bound)
  let assert True = cap == captured && path == terminal_path() && body == terminal_body()
  let assert Error(_) = intake_wire.ended_take_evidence(raw, os.sha256("other owner"))
  let assert Error(_) = intake_wire.ended_take_evidence(string.replace(raw, "\"GET\"", "\"POST\""), bound)
  let duplicated = string.replace(raw, "\"status\":200", "\"status\":200,\"status\":200")
  let assert Error(_) = intake_wire.ended_take_evidence(duplicated, bound)
  let assert Error("native intake mutation owner lacks the exact inherited journal lock") =
    intake_owner.run("/absent-fixture-lock", ["settle-ended-take", "/absent", "bad digest"])
}

fn hard_reservation(db, sent) {
  let assert Ok(attempt) = intake_journal.reserve(db, Take(True), sent)
  let captured = Reply(200, hard_body(), sent + 100, Some(30_000))
  let assert Ok(Nil) = intake_journal.capture(db, attempt.id, captured)
  Attempt(..attempt, reply: Some(captured))
}

fn settle_hard(db, id, raw, terminal, evidence) {
  intake_journal.settle_ended_take(
    db, id, os.sha256(raw), os.sha256("bound owner fixture"), os.sha256(evidence), terminal,
    verify_ended,
  )
}

pub fn ended_take_failure_rollback_and_reopen_preserve_every_other_charge_test() {
  let root = "/tmp/gleam-intake-ended-fixture-" <> new_identity()
  let path = root <> "/journal.sqlite3"
  let assert Ok(Nil) = os.mkdir_private(root)
  let assert Ok(db) = sqlight.open(path)
  let assert Ok(Nil) = intake_journal.init(db, 1000)
  let assert Ok(Nil) = intake_journal.set_armed(db, True)
  let _ = grant(db, False, "retained", "retained-gap", 1000, 800_000)
  let assert Ok(Nil) = intake_journal.mark_admitted(db, "retained")
  let assert Ok(leases) = intake_journal.leases(db)
  let assert Attempt(id: attempt, reply: Some(captured), ..) = hard_reservation(db, 6100)
  let assert Ok(unrelated) = intake_journal.reserve(db, Take(True), 36_300)
  let assert Ok(expected_pending) = intake_journal.pending(db)
  let before = projection(db)
  let terminal = Reply(200, terminal_body(), 45_000, None)
  let settle = fn(db) { settle_hard(db, attempt, captured.body, terminal, "trusted evidence") }
  let assert Error(_) = settle_hard(db, attempt, captured.body <> " ", terminal, "trusted evidence")
  let assert Error(_) = settle_hard(db, attempt, captured.body, Reply(..terminal, received: 6200), "trusted evidence")
  let assert Error(_) = settle_hard(db, unrelated.id, captured.body, terminal, "trusted evidence")

  let assert Ok(Nil) = sqlight.exec(
    "CREATE TEMP TRIGGER fail_ended AFTER UPDATE OF outcome ON intake_attempts
     BEGIN SELECT RAISE(ABORT,'fixture write failure'); END",
    db,
  )
  let assert Error(_) = settle(db)
  let assert True = projection(db) == before
  let assert Ok(Nil) = sqlight.exec("DROP TRIGGER fail_ended", db)

  // Simulate disposal of an uncommitted write, then recover by exact retry.
  let assert Ok(Nil) = journal.begin_event(db)
  let assert Ok(Nil) = settle(db)
  let assert Ok(Nil) = sqlight.close(db)
  let assert Ok(db) = sqlight.open(path)
  let assert Ok(Nil) = intake_journal.validate(db)
  let assert True = projection(db) == before
  let assert True = intake_journal.pending(db) == Ok(expected_pending)
  let assert Ok(Nil) = settle(db)
  let assert Ok(Nil) = sqlight.close(db)
  let assert Ok(db) = sqlight.open(path)
  let assert Ok(Nil) = settle(db)
  let assert Error(_) = settle_hard(db, attempt, captured.body, terminal, "different evidence")
  let assert Error(_) = settle_hard(db, attempt, captured.body, Reply(..terminal, body: " " <> terminal.body), "trusted evidence")
  let assert Error(_) = intake_journal.apply(db, attempt, Empty(46_000))
  let assert Error(_) = intake_journal.capture(db, attempt, Reply(..captured, body: "replacement"))
  let assert Ok(Nil) = intake_journal.capture(db, attempt, captured)
  let #(armed, stopped, capacity, charged, pending, turn, intake) = before
  let assert True = projection(db) == #(armed, stopped, capacity, charged - 1, pending - 1, turn, intake)
  let assert True = intake_journal.leases(db) == Ok(leases)
  let assert True = intake_journal.pending(db) == Ok([unrelated])
  let assert Ok([#("ended-grant-never-admitted", raw, captured_sha, readback, readback_sha)]) = journal.query(
    "SELECT json_extract(outcome,'$[0]'),reply_body,json_extract(outcome,'$[2]'),
            json_extract(outcome,'$[8]'),json_extract(outcome,'$[7]')
     FROM intake_attempts WHERE id=?",
    db, [sqlight.int(attempt)], {
      use tag <- decode.field(0, decode.string)
      use raw <- decode.field(1, decode.string)
      use captured_sha <- decode.field(2, decode.string)
      use readback <- decode.field(3, decode.string)
      use readback_sha <- decode.field(4, decode.string)
      decode.success(#(tag, raw, captured_sha, readback, readback_sha))
    },
  )
  let assert True = raw == captured.body && captured_sha == os.sha256(raw)
    && readback == terminal.body && readback_sha == os.sha256(readback)
  let assert Ok(Nil) = sqlight.close(db)
  let _ = remove_fixture(root)
}

pub fn ended_take_refuses_any_other_recorded_association_test() {
  let db = memory()
  let assert Ok(Nil) = intake_journal.set_armed(db, True)
  let _ = grant(db, False, hard_id, hard_gap, 1000, 800_000)
  let attempt = hard_reservation(db, 6100)
  let terminal = Reply(200, terminal_body(), 45_000, None)
  let before = projection(db)
  let assert Error(_) = settle_hard(db, attempt.id, hard_body(), terminal, "trusted evidence")
  let assert True = projection(db) == before
  let assert Ok(Nil) = sqlight.close(db)

  let db = memory()
  let assert Ok(Nil) = intake_journal.set_armed(db, True)
  let attempt = hard_reservation(db, 1000)
  let assert Ok(other) = intake_journal.reserve(db, Take(True), 32_000)
  let escaped = "{\"lease\":{\"id\":\"\\u0030" <> string.drop_start(hard_id, 1) <> "\"}}"
  let assert Ok(Nil) = intake_journal.capture(db, other.id, Reply(200, escaped, 32_100, None))
  let before = projection(db)
  let assert Error(_) = settle_hard(db, attempt.id, hard_body(), terminal, "trusted evidence")
  let assert True = projection(db) == before
  let assert Ok(Nil) = sqlight.close(db)
}


pub fn ended_take_settles_before_selector_startup_without_rebinding_old_attempts_test() {
  let root = "/tmp/gleam-intake-pre-selector-" <> new_identity()
  let path = root <> "/journal.sqlite3"
  let assert Ok(Nil) = os.mkdir_private(root)
  let assert Ok(db) = sqlight.open(path)
  let assert Ok(Nil) = intake_journal.init(db, 1000)
  let assert Ok(Nil) = sqlight.exec(
    "DROP TABLE intake_take_levels;
     INSERT INTO intake_attempts(id,kind,another,sent) VALUES(1,'take',0,1000),(2,'take',1,6100);
     UPDATE intake_control SET armed=1,turn_at=11100,intake_at=36200;",
    db,
  )
  let captured = Reply(200, hard_body(), 6200, Some(30_000))
  let assert Ok([2]) = journal.query(
    "UPDATE intake_attempts SET reply_status=200,reply_body=?,received=6200,retry_ms=30000
     WHERE id=2 RETURNING id",
    db, [sqlight.text(captured.body)], {
      use id <- decode.field(0, decode.int)
      decode.success(id)
    },
  )
  let terminal = Reply(200, terminal_body(), 45_000, None)
  let settle = fn(db) { settle_hard(db, 2, captured.body, terminal, "trusted evidence") }
  let assert Ok(Nil) = intake_journal.validate(db)
  let before = projection(db)
  let assert Ok(Nil) = settle(db)
  let #(armed, stopped, capacity, charged, pending, turn, intake) = before
  let after = #(armed, stopped, capacity, charged - 1, pending - 1, turn, intake)
  let assert True = projection(db) == after
  let assert Ok([]) = intake_journal.leases(db)
  let assert Ok(Nil) = sqlight.close(db)

  let assert Ok(db) = sqlight.open(path)
  let assert Ok(Nil) = intake_journal.validate(db)
  let assert Ok(Nil) = settle(db)
  let assert True = projection(db) == after
  let assert Ok([0]) = journal.query(
    "SELECT count(*) FROM sqlite_schema WHERE name='intake_take_levels'", db, [],
    {
      use count <- decode.field(0, decode.int)
      decode.success(count)
    },
  )
  let assert Ok(Nil) = intake_journal.init_take_levels(db)
  let assert Ok([Attempt(id: 1, level: None, reply: None, ..)]) = intake_journal.pending(db)
  let assert Ok(Some(Take(True))) = intake_journal.plan(db, 300_000)
  let assert Ok(Attempt(level: Some(Solid), ..)) = intake_journal.reserve(db, Take(True), 300_000)
  let assert Ok(Nil) = settle(db)
  let assert Ok(Nil) = sqlight.close(db)
  let _ = remove_fixture(root)
}
