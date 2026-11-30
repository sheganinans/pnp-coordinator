//// Single-slot lease and mutation authority. No transport or retry runs here.

import gleam/dynamic/decode
import gleam/int
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import proof_runtime/journal
import sqlight

pub type Slot {
  Slot(
    lease: String,
    gap: String,
    scope: String,
    handle: String,
    receipt_sha256: String,
    expires_at: Int,
    admitted: Bool,
    published: Option(Publication),
    transfer_id: Option(String),
  )
}

pub type Publication {
  Publication(digest: String, head: String, number: Int)
}

pub type Operation {
  Renew
  Publish(digest: String, head: String)
  Release(reason: String)
}

pub type Intent {
  Intent(id: Int, lease: String, operation: Operation, reserved_at: Int)
}

const schema = "
CREATE TABLE IF NOT EXISTS ordinary_leases (
  lease TEXT PRIMARY KEY NOT NULL,
  gap TEXT NOT NULL,
  scope TEXT UNIQUE NOT NULL,
  handle TEXT NOT NULL,
  receipt_sha256 TEXT NOT NULL,
  expires_at INTEGER NOT NULL,
  admitted INTEGER NOT NULL DEFAULT 0 CHECK(admitted IN(0,1)),
  ended INTEGER NOT NULL DEFAULT 0 CHECK(ended IN(0,1)),
  router_nonce TEXT NOT NULL,
  admission_raw TEXT NOT NULL,
  transfer_id TEXT UNIQUE CHECK(
    transfer_id IS NULL OR (length(transfer_id)=32 AND transfer_id NOT GLOB '*[^0-9a-f]*')
  ),
  close_confirmed INTEGER NOT NULL DEFAULT 0 CHECK(close_confirmed IN(0,1)),
  proof_sha256 TEXT,
  head_sha TEXT,
  pr_number INTEGER,
  CHECK(close_confirmed=0 OR ended=1),
  CHECK((proof_sha256 IS NULL AND head_sha IS NULL AND pr_number IS NULL)
     OR (proof_sha256 IS NOT NULL AND head_sha IS NOT NULL AND pr_number > 0))
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS ordinary_one_slot ON ordinary_leases(close_confirmed)
  WHERE close_confirmed=0;
CREATE TABLE IF NOT EXISTS ordinary_intents (
  id INTEGER PRIMARY KEY,
  lease TEXT NOT NULL REFERENCES ordinary_leases(lease),
  kind TEXT NOT NULL CHECK(kind IN('renew','publish','release')),
  a TEXT NOT NULL,
  b TEXT NOT NULL,
  reserved_at INTEGER NOT NULL,
  result TEXT
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS ordinary_one_pending_kind ON ordinary_intents(lease,kind) WHERE result IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ordinary_one_publication ON ordinary_intents(kind) WHERE kind='publish' AND result IS NULL;
PRAGMA user_version=1;
"

@internal
pub fn init(db: sqlight.Connection) -> Result(Nil, String) {
  journal.exec(schema, db) |> result.replace_error("cannot initialize ordinary slot journal")
}

@internal
pub fn validate_schema(db: sqlight.Connection) -> Result(Nil, String) {
  case journal.query("PRAGMA user_version", db, [], row_id()) {
    Ok([1]) -> Ok(Nil)
    _ -> Error("unsupported ordinary slot journal schema")
  }
}

fn row_id() { decode.field(0, decode.int, decode.success) }

fn changed(db, statement, args, error) {
  use rows <- result.try(journal.query(statement, db, args, row_id())
    |> result.replace_error("ordinary slot journal unavailable"))
  case rows {
    [value] -> Ok(value)
    _ -> Error(error)
  }
}

fn slot_decoder() {
  use lease <- decode.field(0, decode.string)
  use gap <- decode.field(1, decode.string)
  use scope <- decode.field(2, decode.string)
  use handle <- decode.field(3, decode.string)
  use hash <- decode.field(4, decode.string)
  use exp <- decode.field(5, decode.int)
  use admitted <- decode.field(6, sqlight.decode_bool())
  use digest <- decode.field(7, decode.optional(decode.string))
  use head <- decode.field(8, decode.optional(decode.string))
  use number <- decode.field(9, decode.optional(decode.int))
  use transfer_id <- decode.field(10, decode.optional(decode.string))
  let publication = case digest, head, number {
    Some(digest), Some(head), Some(number) -> Some(Publication(digest, head, number))
    _, _, _ -> None
  }
  decode.success(Slot(lease, gap, scope, handle, hash, exp, admitted, publication, transfer_id))
}

@internal
pub fn held(db: sqlight.Connection) -> Result(Option(Slot), String) {
  use rows <- result.try(journal.query(
    "SELECT lease,gap,scope,handle,receipt_sha256,expires_at,admitted,proof_sha256,head_sha,
            pr_number,transfer_id
     FROM ordinary_leases WHERE ended=0 LIMIT 2", db, [], slot_decoder(),
  ) |> result.replace_error("ordinary slot journal unavailable"))
  case rows {
    [] -> Ok(None)
    [slot] -> Ok(Some(slot))
    _ -> Error("multiple ordinary slots are held")
  }
}

/// After exact live readback and handoff authorization, persist the managed
/// start request and registry identity together with the lease.
@internal
pub fn attach(
  db: sqlight.Connection,
  slot: Slot,
  router_nonce: String,
  admission_raw: String,
  now: Int,
) -> Result(Nil, String) {
  use _ <- result.try(case router_nonce != "" && admission_raw != "" {
    True -> Ok(Nil)
    False -> Error("ordinary managed binding is incomplete")
  })
  journal.transaction(db, fn() {
    use current <- result.try(held(db))
    case current {
      Some(current) if current.lease == slot.lease && current.receipt_sha256 == slot.receipt_sha256
        && current.scope == slot.scope && current.handle == slot.handle && current.gap == slot.gap
        && current.transfer_id == slot.transfer_id -> {
        use stored <- result.try(binding(db, slot.lease))
        case stored == #(router_nonce, admission_raw) {
          True -> Ok(Nil)
          False -> Error("ordinary lease already has different managed binding terms")
        }
      }
      Some(_) -> Error("ordinary slot already owns a lease")
      None if slot.expires_at <= now -> Error("cannot adopt an expired lease")
      None -> {
        changed(db,
          "INSERT INTO ordinary_leases(lease,gap,scope,handle,receipt_sha256,expires_at,router_nonce,admission_raw,transfer_id)
           SELECT ?,?,?,?,?,?,?,?,? WHERE NOT EXISTS(
             SELECT 1 FROM ordinary_intents WHERE kind='publish' AND result IS NULL
           )
           ON CONFLICT DO NOTHING RETURNING 1",
          [sqlight.text(slot.lease), sqlight.text(slot.gap), sqlight.text(slot.scope),
           sqlight.text(slot.handle), sqlight.text(slot.receipt_sha256), sqlight.int(slot.expires_at),
           sqlight.text(router_nonce), sqlight.text(admission_raw),
           sqlight.nullable(sqlight.text, slot.transfer_id)],
          "the transfer, lease or scope was consumed, or an earlier close or publication is unresolved",
        ) |> result.map(fn(_) { Nil })
      }
    }
  })
}

/// The binding remains available after lease end and close confirmation.
@internal
pub fn binding(db: sqlight.Connection, lease: String) -> Result(#(String, String), String) {
  let row = {
    use nonce <- decode.field(0, decode.string)
    use raw <- decode.field(1, decode.string)
    decode.success(#(nonce, raw))
  }
  use rows <- result.try(journal.query(
    "SELECT router_nonce,admission_raw FROM ordinary_leases WHERE lease=?",
    db, [sqlight.text(lease)], row,
  ) |> result.replace_error("cannot read ordinary managed binding"))
  case rows {
    [binding] -> Ok(binding)
    [] -> Error("ordinary lease has no managed binding")
    _ -> Error("multiple bindings for ordinary lease")
  }
}

/// Every ended bound lease requires close even when admission was not
/// acknowledged. The registry may have reserved or delivered the start.
@internal
pub fn needs_close(db: sqlight.Connection) -> Result(Option(#(String, String, String)), String) {
  let row = {
    use lease <- decode.field(0, decode.string)
    use scope <- decode.field(1, decode.string)
    use nonce <- decode.field(2, decode.string)
    decode.success(#(lease, scope, nonce))
  }
  use rows <- result.try(journal.query(
    "SELECT lease,scope,router_nonce FROM ordinary_leases
     WHERE ended=1 AND close_confirmed=0 LIMIT 2",
    db, [], row,
  ) |> result.replace_error("cannot read ordinary managed close fence"))
  case rows {
    [close] -> Ok(Some(close))
    [] -> Ok(None)
    _ -> Error("multiple ordinary scopes require close")
  }
}

/// Only call after the original registry has revoked admission and the
/// exact managed scope is confirmed closed or absent.
@internal
pub fn close_confirmed(db: sqlight.Connection, lease: String) -> Result(Nil, String) {
  changed(db,
    "UPDATE ordinary_leases SET close_confirmed=1
     WHERE lease=? AND ended=1 RETURNING 1",
    [sqlight.text(lease)], "ordinary lease is not ended and bound",
  ) |> result.map(fn(_) { Nil })
}

@internal
pub fn mark_admitted(db: sqlight.Connection, lease: String) -> Result(Nil, String) {
  changed(db,
    "UPDATE ordinary_leases SET admitted=1 WHERE lease=? AND ended=0 RETURNING 1",
    [sqlight.text(lease)], "ordinary lease is not held",
  ) |> result.map(fn(_) { Nil })
}

fn operation_fields(op: Operation) -> #(String, String, String) {
  case op {
    Renew -> #("renew", "", "")
    Publish(digest, head) -> #("publish", digest, head)
    Release(reason) -> #("release", reason, "")
  }
}

@internal
pub fn pending(db: sqlight.Connection, lease: String) -> Result(List(Intent), String) {
  let row = {
    use id <- decode.field(0, decode.int)
    use kind <- decode.field(1, decode.string)
    use a <- decode.field(2, decode.string)
    use b <- decode.field(3, decode.string)
    use at <- decode.field(4, decode.int)
    let op = case kind {
      "renew" -> Renew
      "publish" -> Publish(a, b)
      "release" -> Release(a)
      _ -> panic as "invalid ordinary mutation kind"
    }
    decode.success(Intent(id, lease, op, at))
  }
  journal.query(
    "SELECT id,kind,a,b,reserved_at FROM ordinary_intents WHERE lease=? AND result IS NULL ORDER BY id",
    db, [sqlight.text(lease)], row,
  ) |> result.replace_error("cannot read ordinary mutation fences")
}

fn allowed(slot: Slot, op: Operation, now: Int) -> Bool {
  slot.expires_at > now && case op, slot.published {
    Renew, _ -> True
    Publish(_, _), None -> slot.admitted
    Release("submitted"), Some(_) -> True
    Release(reason), None -> ordinary_handback(reason)
    _, _ -> False
  }
}

fn ordinary_handback(reason: String) -> Bool {
  case reason {
    "hypothesis_too_weak" | "missing_lemma" | "statement_seems_false"
    | "does_not_elaborate" | "out_of_time" | "other" -> True
    _ -> False
  }
}

/// A successful fresh reservation is the only permission to send. Getting
/// an existing pending intent back is never permission to send it again.
@internal
pub fn reserve(db: sqlight.Connection, lease: String, op: Operation, now: Int) -> Result(Intent, String) {
  journal.transaction(db, fn() {
    use slot <- result.try(held(db))
    use _ <- result.try(case slot {
      Some(s) ->
        case s.lease == lease && allowed(s, op, now) {
          True -> Ok(Nil)
          False -> Error("lease or publication does not authorize that operation")
        }
      None -> Error("lease or publication does not authorize that operation")
    })
    use existing <- result.try(pending(db, lease))
    use _ <- result.try(case list.any(existing, fn(intent) {
      // A PR with an unknown acknowledgement must not prevent renewals.
      // An in-flight renewal must settle before starting a new publication.
      case op, intent.operation {
        Renew, Publish(_, _) -> False
        _, _ -> True
      }
    }) {
      True -> Error("ordinary mutation already reserved; reconcile read-only")
      False -> Ok(Nil)
    })
    let #(kind, a, b) = operation_fields(op)
    use id <- result.try(changed(db,
      "INSERT INTO ordinary_intents(lease,kind,a,b,reserved_at) VALUES(?,?,?,?,?)
       ON CONFLICT DO NOTHING RETURNING id",
      [sqlight.text(lease), sqlight.text(kind), sqlight.text(a), sqlight.text(b), sqlight.int(now)],
      "ordinary mutation already reserved; reconcile read-only",
    ))
    Ok(Intent(id, lease, op, now))
  })
}

fn settle(db, intent: Intent, outcome) {
  let #(kind, a, b) = operation_fields(intent.operation)
  changed(db,
    "UPDATE ordinary_intents SET result=? WHERE id=? AND lease=? AND kind=?
     AND a=? AND b=? AND reserved_at=? AND result IS NULL RETURNING id",
    [sqlight.text(outcome), sqlight.int(intent.id), sqlight.text(intent.lease),
     sqlight.text(kind), sqlight.text(a), sqlight.text(b), sqlight.int(intent.reserved_at)],
    "mutation receipt no longer matches the reserved intent",
  ) |> result.map(fn(_) { Nil })
}

/// Readback must have independently corroborated exact lease, owner and gap.
/// A merely live but unchanged lease cannot reconcile an ambiguous beat.
@internal
pub fn renewed(db: sqlight.Connection, intent: Intent, expiry: Int, direct: Bool) -> Result(Nil, String) {
  case intent.operation {
    Renew -> journal.transaction(db, fn() {
      use _ <- result.try(settle(db, intent, "live"))
      changed(db,
        "UPDATE ordinary_leases SET expires_at=? WHERE lease=? AND ended=0
         AND (?=1 OR expires_at<?) AND expires_at<=? AND ? > ? RETURNING 1",
        [sqlight.int(expiry), sqlight.text(intent.lease), sqlight.int(case direct { True -> 1 False -> 0 }),
         sqlight.int(expiry), sqlight.int(expiry), sqlight.int(expiry), sqlight.int(intent.reserved_at)],
        "renewal was not confirmed for the held lease",
      ) |> result.map(fn(_) { Nil })
    })
    _ -> Error("not a renewal intent")
  }
}

/// Stop the lease after authoritative readback. This does not claim our
/// request was what ended it. Preserve a pending publication for recovery.
@internal
pub fn ended(db: sqlight.Connection, lease: String) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    use unresolved <- result.try(pending(db, lease))
    use _ <- result.try(list.try_each(unresolved, fn(intent) {
      case intent.operation {
        Publish(_, _) -> Ok(Nil)
        _ -> settle(db, intent, "lease_ended")
      }
    }))
    close_slot(db, lease)
  })
}

/// An exact successful release acknowledgement is stronger evidence than
/// observing that a lease has ended. Keep the distinction in the journal.
@internal
pub fn released(db: sqlight.Connection, intent: Intent) -> Result(Nil, String) {
  case intent.operation {
    Release(_) -> journal.transaction(db, fn() {
      use _ <- result.try(settle(db, intent, "released"))
      close_slot(db, intent.lease)
    })
    _ -> Error("not a release intent")
  }
}

fn close_slot(db, lease) {
  changed(db, "UPDATE ordinary_leases SET ended=1 WHERE lease=? AND ended=0 RETURNING 1",
    [sqlight.text(lease)], "ordinary lease is not held") |> result.map(fn(_) { Nil })
}

/// Call only with exact upstream evidence: fixed author, base, Lease line,
/// checked head and one added blob. This records a PR, not acceptance.
@internal
pub fn published(db: sqlight.Connection, intent: Intent, number: Int) -> Result(Nil, String) {
  case intent.operation, number > 0 && number <= 9_223_372_036_854_775_807 {
    Publish(digest, head), True -> journal.transaction(db, fn() {
      use _ <- result.try(settle(db, intent, "pr:" <> int.to_string(number)))
      changed(db,
        "UPDATE ordinary_leases SET proof_sha256=?,head_sha=?,pr_number=? WHERE lease=?
         AND pr_number IS NULL RETURNING 1",
        [sqlight.text(digest), sqlight.text(head), sqlight.int(number), sqlight.text(intent.lease)],
        "publication was already recorded or the lease is unknown",
      ) |> result.map(fn(_) { Nil })
    })
    _, _ -> Error("invalid publication receipt")
  }
}
