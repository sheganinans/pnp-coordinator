//// Lifecycle of one explicitly handed-over ordinary prove lease.
//// No intake, scheduler, or production authority is established here.

import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import proof_runtime/ordinary_desk as desk
import proof_runtime/ordinary_slot as slot
import proof_runtime/os
import sqlight

pub type Outcome {
  Renewed(expires_at: Int)
  Released
  Ended
}

/// Adopt only after the same handoff checks, with the registry identity and
/// exact managed start request committed together with the lease.
@internal
pub fn attach(
  db: sqlight.Connection,
  origin: desk.Origin,
  handle: String,
  scope: String,
  grant: desk.Grant,
  receipt_sha256: String,
  transfer_id: Option(String),
  router_nonce: String,
  admission_raw: String,
) -> Result(Nil, String) {
  use _ <- result.try(case origin, transfer_id {
    desk.Production, None -> Error("production requires an owner-published transfer")
    _, _ -> Ok(Nil)
  })
  use observed <- result.try(desk.observe(origin, grant.lease, grant.id, handle))
  let now = os.millis()
  case observed.live, observed.expires_at {
    True, Some(expiry) if expiry > now && expiry >= grant.expires_at && observed.terms == grant.terms -> {
      let live = slot.Slot(
        grant.lease, grant.id, scope, handle, receipt_sha256, expiry, False, None, transfer_id,
      )
      slot.attach(db, live, router_nonce, admission_raw, now)
    }
    _, _ -> Error("handed-over lease is not confirmed live on the same terms")
  }
}

@internal
pub fn renew(db: sqlight.Connection, origin: desk.Origin, now: Int) -> Result(Outcome, String) {
  use held <- result.try(held_slot(db))
  use intent <- result.try(slot.reserve(db, held.lease, slot.Renew, now))
  use reply <- result.try(desk.beat(origin, held.lease))
  case reply {
    desk.Renewed(expiry) -> {
      use _ <- result.try(slot.renewed(db, intent, expiry, True))
      Ok(Renewed(expiry))
    }
    desk.BeatGone(_) -> mark_ended(db, held.lease)
  }
}

@internal
pub fn release(
  db: sqlight.Connection, origin: desk.Origin, reason: String, now: Int,
) -> Result(Outcome, String) {
  use held <- result.try(held_slot(db))
  use intent <- result.try(slot.reserve(db, held.lease, slot.Release(reason), now))
  use reply <- result.try(desk.release(origin, held.lease, held.gap, reason))
  case reply {
    desk.Released -> {
      use _ <- result.try(slot.released(db, intent))
      Ok(Released)
    }
    desk.ReleaseGone(_) -> mark_ended(db, held.lease)
  }
}

/// Observe the exact lease, never resend the prior mutation. When a release
/// was ambiguous, a readback can establish that the lease ended but not why.
@internal
pub fn reconcile(db: sqlight.Connection, origin: desk.Origin, now: Int) -> Result(Outcome, String) {
  use held <- result.try(held_slot(db))
  use pending <- result.try(slot.pending(db, held.lease))
  use observed <- result.try(desk.observe(origin, held.lease, held.gap, held.handle))
  case observed.live, observed.expires_at {
    False, _ -> mark_ended(db, held.lease)
    True, Some(expiry) if expiry > now -> {
      case list.find(pending, fn(intent) { intent.operation == slot.Renew }) {
        Ok(intent) -> {
          use _ <- result.try(slot.renewed(db, intent, expiry, False))
          Ok(Renewed(expiry))
        }
        Error(_) -> Error("live observation does not settle a pending release or publication")
      }
    }
    _, _ -> Error("desk did not provide a confirmed live expiry")
  }
}

fn held_slot(db: sqlight.Connection) -> Result(slot.Slot, String) {
  use value <- result.try(slot.held(db))
  case value {
    Some(held) -> Ok(held)
    None -> Error("ordinary slot holds no lease")
  }
}

fn mark_ended(db: sqlight.Connection, lease: String) -> Result(Outcome, String) {
  use _ <- result.try(slot.ended(db, lease))
  Ok(Ended)
}
