import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode
import gleam/json
import gleam/option.{None, Some}
import proof_runtime/intake_journal.{
  Attempt, Beat, Empty, Ended, Lease, Release, Renewed, Reply, Take, Taken,
  Throttled,
}
import proof_runtime/intake_wire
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
  let assert Ok([Attempt(id: survived, action: Take(True), sent: 21_400, reply: None)]) = intake_journal.pending(db)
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
  let assert Ok([Attempt(reply: Some(saved), ..)]) = intake_journal.pending(db)
  let assert Ok(outcome) = intake_wire.outcome("owner", Take(False), saved)
  let assert Ok(Nil) = intake_journal.apply(db, attempt.id, outcome)
  let assert Error(_) = intake_journal.reserve(db, Take(False), 16_099)
  let assert Ok(_) = intake_journal.reserve(db, Take(False), 16_100)
  let assert Ok(Nil) = sqlight.close(db)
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
