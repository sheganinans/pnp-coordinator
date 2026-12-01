//// Journal facts for the owner console. Projection belongs to the current loop.

import gleam/dynamic/decode
import gleam/int
import gleam/string
import proof_runtime/journal
import proof_runtime/store
import sqlight

pub type Event {
  Event(
    seq: Int,
    at: Int,
    scope: String,
    agent: Int,
    kind: String,
    detail: String,
    attempt: Int,
  )
}

const max_rowid = 9_223_372_036_854_775_807
const min_rowid = -9_223_372_036_854_775_808

// The Unix socket admits 4 MiB per frame. Leave room for the loop's reply
// envelope as well as the message object itself.
const max_payload_bytes = 4_193_280

fn query(db, sql, values, decoder) {
  // Like the store, fence the owner rather than masking journal failures.
  let assert Ok(rows) = journal.query(sql, db, values, decoder)
  rows
}

fn row_text() {
  use value <- decode.field(0, decode.string)
  decode.success(value)
}

fn event_decoder() {
  use seq <- decode.field(0, decode.int)
  use at <- decode.field(1, decode.int)
  use scope <- decode.field(2, decode.string)
  use agent <- decode.field(3, decode.int)
  use kind <- decode.field(4, decode.string)
  use detail <- decode.field(5, decode.string)
  use attempt <- decode.field(6, decode.int)
  decode.success(Event(seq, at, scope, agent, kind, detail, attempt))
}

pub fn cursor(db: store.Db) -> Int {
  let decoder = {
    use seq <- decode.field(0, decode.int)
    decode.success(seq)
  }
  let assert [seq] =
    query(db, "SELECT coalesce(max(seq),0) FROM events", [], decoder)
  seq
}

pub fn events(db: store.Db, after: Int, limit: Int) -> List(Event) {
  query(
    db,
    "SELECT seq,at,scope,agent,kind,detail,attempt FROM events
     WHERE seq>? ORDER BY seq LIMIT ?",
    [
      sqlight.int(int.clamp(after, min: min_rowid, max: max_rowid)),
      sqlight.int(int.clamp(limit, min: 0, max: 100)),
    ],
    event_decoder(),
  )
}

/// Only the dispatcher appends runtime audits, just as for other journal events.
pub fn audit(db: store.Db, kind: String, detail: String) -> Nil {
  store.note(db, "@runtime", 0, kind, detail)
}

// The verdict transition records the candidate event, the inbox-delivery
// event, then the finished event under one transaction. Older verdict rows
// don't carry an attempt ID, so require that exact sequence and identity.
const attempt_sql = "
  SELECT json_object(
    'id',t.id,'agent',a.id,'scope',a.scope,'lane',t.lane,'phase',t.phase,
    'started',t.started,'ended',t.ended,
    'metrics',json_object(
      'queue_ms',started.queue_ms,'run_ms',finished.run_ms,
      'peak_kib',finished.peak_kib,'input_tokens',finished.input_tokens,
      'output_tokens',finished.output_tokens,
      'cached_input_tokens',m.cached_input_tokens,
      'cache_write_tokens',m.cache_write_tokens,'first_token_ms',m.first_token_ms),
    'service_tier',json(CASE WHEN tier.requested IS NOT NULL THEN json_object(
      'requested',tier.requested,'readback',tier.readback) END),
    'provider_diagnostic',json((
      SELECT json_object('version',1,'code',d.detail) FROM events AS d
      WHERE d.attempt=t.id AND d.attempt>0 AND d.kind=?2
        AND d.scope=a.scope AND d.agent=a.id
    )),
    'candidate',json(CASE WHEN c.digest IS NOT NULL THEN json_object(
      'scope',c.scope,'digest',c.digest,'freeze_attempt',c.attempt) END)
  ) FROM attempts AS t JOIN agents AS a ON a.id=t.agent
  LEFT JOIN events AS started
    ON started.attempt=t.id AND started.attempt>0 AND started.kind='started'
  LEFT JOIN events AS finished
    ON finished.attempt=t.id AND finished.attempt>0 AND finished.kind='finished'
  LEFT JOIN model_metrics AS m ON m.attempt=t.id
  LEFT JOIN model_service_tiers AS tier ON tier.attempt=t.id
  LEFT JOIN events AS delivery
    ON t.lane='verify' AND delivery.seq=finished.seq-1
    AND delivery.scope=a.scope AND delivery.agent=a.id AND delivery.kind='message'
  LEFT JOIN events AS verdict
    ON verdict.seq=delivery.seq-1 AND verdict.scope=a.scope AND verdict.agent=a.id
    AND verdict.attempt IN (0,t.id)
    AND verdict.kind='candidate_' || finished.detail
  LEFT JOIN candidates AS c ON c.scope=a.scope AND c.digest=CASE
    WHEN t.lane='verify' THEN verdict.detail
    ELSE (SELECT digest FROM candidates WHERE attempt=t.id AND scope=a.scope
          ORDER BY digest LIMIT 1)
  END
  WHERE t.id=?1"

/// Report the exact attempt, not its prompts, tool output, or artifact path.
pub fn attempt(db: store.Db, id: Int) -> Result(String, String) {
  case id > 0 && id <= max_rowid {
    True ->
      case query(
        db,
        attempt_sql,
        [sqlight.int(id), sqlight.text(store.model_diagnostic_kind)],
        row_text(),
      ) {
        [value] -> bounded_payload(value, "attempt exceeds the console frame limit")
        _ -> Error("attempt not found")
      }
    False -> Error("attempt not found")
  }
}

/// Read an explicit message from the agent's inbox without marking it seen.
/// Socket ownership is checked by the host. Never silently truncate the body.
pub fn message(db: store.Db, agent: Int, id: Int) -> Result(String, String) {
  case id > 0 && id <= max_rowid && agent > 0 && agent <= max_rowid {
    True ->
      case
        query(
          db,
          "SELECT CASE WHEN length(CAST(body AS BLOB))<=? THEN
             json_object('id',id,'sender',sender,'body',body,'seen',seen) ELSE '' END
           FROM inbox WHERE id=? AND recipient=?",
          [sqlight.int(max_payload_bytes), sqlight.int(id), sqlight.int(agent)],
          row_text(),
        )
      {
        [value] -> bounded_payload(value, "message exceeds the console frame limit")
        _ -> Error("message not found")
      }
    False -> Error("message not found")
  }
}

fn bounded_payload(value: String, error: String) -> Result(String, String) {
  case value != "" && string.byte_size(value) <= max_payload_bytes {
    True -> Ok(value)
    False -> Error(error)
  }
}
