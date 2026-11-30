import gleam/option.{None, Some}
import proof_runtime/ordinary_slot.{Intent, Publication, Publish, Release, Renew, Slot}
import sqlight

fn slot(lease, scope) {
  Slot(lease, "L-meta-1", scope, "owner", "exact-receipt", 400_000, False, None, None)
}

fn attach(db, lease, scope, now) {
  ordinary_slot.attach(db, slot(lease, scope), "fixture-registry", "start " <> scope, now)
}

pub fn ambiguous_renewal_is_not_a_fresh_send_or_proven_by_unchanged_expiry_test() {
  let assert Ok(db) = sqlight.open(":memory:")
  let assert Ok(Nil) = ordinary_slot.init(db)
  let assert Ok(Nil) = attach(db, "l1", "g1", 1000)
  let assert Error(_) = attach(db, "l2", "g2", 1000)
  let assert Ok(intent) = ordinary_slot.reserve(db, "l1", Renew, 1000)
  let assert Error(_) = ordinary_slot.reserve(db, "l1", Renew, 2000)
  let assert Error(_) = ordinary_slot.reserve(db, "l1", Release("other"), 2000)
  let assert Error(_) = ordinary_slot.renewed(db, intent, 400_000, False)
  let assert Ok([pending]) = ordinary_slot.pending(db, "l1")
  let assert True = pending == intent
  let assert Ok(Nil) = ordinary_slot.renewed(db, intent, 500_000, False)
  let assert Ok(Some(Slot(expires_at: 500_000, ..))) = ordinary_slot.held(db)
  let assert Ok([]) = ordinary_slot.pending(db, "l1")
}

pub fn unacknowledged_admission_keeps_its_exact_binding_and_owes_close_test() {
  let assert Ok(db) = sqlight.open(":memory:")
  let assert Ok(Nil) = ordinary_slot.init(db)
  let assert Ok(Nil) = attach(db, "l1", "g1", 1000)
  let assert Ok(Nil) = attach(db, "l1", "g1", 1001)
  let assert Error(_) =
    ordinary_slot.attach(db, slot("l1", "g1"), "fixture-registry", "start g1\n", 1001)
  let assert Ok(Nil) = ordinary_slot.ended(db, "l1")
  let assert Ok(Some(#("l1", "g1", "fixture-registry"))) = ordinary_slot.needs_close(db)
  let assert Error(_) = attach(db, "l2", "g2", 1002)
  let assert Ok(#("fixture-registry", "start g1")) = ordinary_slot.binding(db, "l1")
  let assert Ok(Nil) = ordinary_slot.close_confirmed(db, "l1")
  let assert Ok(Nil) = attach(db, "l2", "g2", 1002)
}

pub fn owner_transfer_cannot_be_rebound_or_reused_after_close_test() {
  let assert Ok(db) = sqlight.open(":memory:")
  let assert Error(_) = ordinary_slot.validate_schema(db)
  let assert Ok(Nil) = ordinary_slot.init(db)
  let assert Ok(Nil) = ordinary_slot.validate_schema(db)
  let id = "0123456789abcdef0123456789abcdef"
  let fixture = slot("l1", "g1")
  let value = Slot(..fixture, transfer_id: Some(id))
  let assert Ok(Nil) = ordinary_slot.attach(db, value, "registry", "start g1", 1000)
  let assert Ok(Nil) = ordinary_slot.attach(db, value, "registry", "start g1", 1001)
  let assert Ok(Some(Slot(transfer_id: Some(stored_id), ..))) = ordinary_slot.held(db)
  let assert True = stored_id == id
  let changed = Slot(..value, transfer_id: Some("1123456789abcdef0123456789abcdef"))
  let assert Error(_) = ordinary_slot.attach(db, changed, "registry", "start g1", 1001)
  let changed = Slot(..value, receipt_sha256: "different-receipt")
  let assert Error(_) = ordinary_slot.attach(db, changed, "registry", "start g1", 1001)
  let assert Ok(Nil) = ordinary_slot.ended(db, "l1")
  let assert Ok(Nil) = ordinary_slot.close_confirmed(db, "l1")
  let fixture = slot("l2", "g2")
  let reuse = Slot(..fixture, transfer_id: Some(id))
  let assert Error(_) = ordinary_slot.attach(db, reuse, "registry", "start g2", 1002)
}

pub fn unresolved_publication_allows_renewal_but_not_handback_or_a_new_slot_test() {
  let assert Ok(db) = sqlight.open(":memory:")
  let assert Ok(Nil) = ordinary_slot.init(db)
  let assert Ok(Nil) = attach(db, "l1", "g1", 1000)
  let assert Error(_) = ordinary_slot.reserve(db, "l1", Publish("d", "h"), 1000)
  let assert Ok(Nil) = ordinary_slot.mark_admitted(db, "l1")
  let assert Error(_) = ordinary_slot.reserve(db, "l1", Release("submitted"), 1000)
  let assert Ok(pr) = ordinary_slot.reserve(db, "l1", Publish("d", "h"), 1000)
  let assert Error(_) = ordinary_slot.reserve(db, "l1", Publish("d", "h"), 1001)
  let assert Error(_) = ordinary_slot.reserve(db, "l1", Release("other"), 1001)
  let assert Ok(_) = ordinary_slot.reserve(db, "l1", Renew, 1001)
  let assert Ok(Nil) = ordinary_slot.ended(db, "l1")
  let assert Ok(None) = ordinary_slot.held(db)
  let assert Ok([only_publication]) = ordinary_slot.pending(db, "l1")
  let assert True = only_publication == pr
  let assert Ok(Nil) = ordinary_slot.close_confirmed(db, "l1")
  let assert Error(_) = attach(db, "l2", "g2", 1002)
  let assert Ok(Nil) = ordinary_slot.published(db, pr, 42)
  let assert Error(_) = ordinary_slot.published(db, pr, 42)
  let assert Ok(Nil) = attach(db, "l2", "g2", 1002)
}

pub fn confirmed_publication_allows_only_submitted_release_test() {
  let assert Ok(db) = sqlight.open(":memory:")
  let assert Ok(Nil) = ordinary_slot.init(db)
  let assert Ok(Nil) = attach(db, "l1", "g1", 1000)
  let assert Ok(Nil) = ordinary_slot.mark_admitted(db, "l1")
  let assert Ok(pr) = ordinary_slot.reserve(db, "l1", Publish("d", "h"), 1000)
  let assert Ok(Nil) = ordinary_slot.published(db, pr, 42)
  let assert Ok(Some(Slot(published: Some(Publication("d", "h", 42)), ..))) = ordinary_slot.held(db)
  let assert Error(_) = ordinary_slot.reserve(db, "l1", Release("other"), 1001)
  let assert Ok(Intent(operation: Release("submitted"), ..)) =
    ordinary_slot.reserve(db, "l1", Release("submitted"), 1001)
}
