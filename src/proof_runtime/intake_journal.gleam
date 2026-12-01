//// Single-owner SQLite authority for ordinary intake. Only a fresh
//// reservation authorizes a wire mutation; replay uses the captured reply.

import gleam/dynamic/decode
import gleam/int
import gleam/json
import gleam/option.{type Option, None, Some}
import gleam/result
import proof_runtime/journal
import proof_runtime/os
import sqlight

pub type Action {
  Take(another: Bool)
  Beat(lease: String)
  Release(lease: String, reason: String)
}

pub type ProveLevel {
  Solid
  Warmup
}

pub fn level_name(level: ProveLevel) -> String {
  case level {
    Solid -> "solid"
    Warmup -> "warmup"
  }
}

fn decode_level(level) {
  case level {
    "solid" -> Ok(Solid)
    "warmup" -> Ok(Warmup)
    _ -> Error(Nil)
  }
}

pub type Reply {
  Reply(status: Int, body: String, received: Int, retry_after_ms: Option(Int))
}

pub type Attempt {
  Attempt(id: Int, action: Action, sent: Int, reply: Option(Reply), level: Option(ProveLevel))
}

pub type Outcome {
  Taken(lease: String, gap: String, raw: String, issued_at: Int, expires_at: Int)
  Empty(not_before: Int)
  Throttled(not_before: Int)
  Renewed(expires_at: Int)
  Ended
}

pub type Lease {
  Lease(
    id: String,
    gap: String,
    raw: String,
    issued_at: Int,
    expires_at: Int,
    last_beat: Option(Int),
    admitted: Bool,
    terminal: Bool,
    halted: Bool,
  )
}

const capacity = 5
const turn_ms = 5000
pub const poll_ms = 15_000
const max_stamp = 9_223_372_036_854_775_807

const schema = "
CREATE TABLE intake_control (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  version INTEGER NOT NULL CHECK(version=1),
  armed INTEGER NOT NULL DEFAULT 0 CHECK(armed IN(0,1)),
  stopped INTEGER NOT NULL DEFAULT 0 CHECK(stopped IN(0,1)),
  turn_at INTEGER NOT NULL CHECK(turn_at>=0),
  intake_at INTEGER NOT NULL DEFAULT 0 CHECK(intake_at>=0),
  CHECK(stopped=0 OR armed=0)
) STRICT;
CREATE TABLE intake_leases (
  lease TEXT PRIMARY KEY NOT NULL,
  gap TEXT NOT NULL,
  take_attempt INTEGER NOT NULL UNIQUE REFERENCES intake_attempts(id),
  issued_at INTEGER NOT NULL CHECK(issued_at>=0),
  expires_at INTEGER NOT NULL CHECK(expires_at>issued_at),
  last_beat INTEGER CHECK(last_beat>=0),
  admitted INTEGER NOT NULL DEFAULT 0 CHECK(admitted IN(0,1)),
  terminal INTEGER NOT NULL DEFAULT 0 CHECK(terminal IN(0,1)),
  halted INTEGER NOT NULL DEFAULT 0 CHECK(halted IN(0,1)),
  closed INTEGER NOT NULL DEFAULT 0 CHECK(closed IN(0,1)),
  release_reason TEXT,
  CHECK(closed=0 OR (terminal=1 AND halted=1))
) STRICT;
CREATE TABLE intake_attempts (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  lease TEXT REFERENCES intake_leases(lease),
  another INTEGER CHECK(another IN(0,1)),
  reason TEXT,
  sent INTEGER NOT NULL CHECK(sent>=0),
  reply_status INTEGER CHECK(reply_status BETWEEN 100 AND 599),
  reply_body TEXT,
  received INTEGER CHECK(received>=0),
  retry_ms INTEGER CHECK(retry_ms>=0),
  outcome TEXT,
  recovered INTEGER NOT NULL DEFAULT 0 CHECK(recovered IN(0,1)),
  CHECK((kind='take' AND lease IS NULL AND another IS NOT NULL AND reason IS NULL)
     OR (kind='beat' AND lease IS NOT NULL AND another IS NULL AND reason IS NULL)
     OR (kind='release' AND lease IS NOT NULL AND another IS NULL AND reason IS NOT NULL)),
  CHECK((reply_status IS NULL AND reply_body IS NULL AND received IS NULL AND retry_ms IS NULL)
     OR (reply_status IS NOT NULL AND reply_body IS NOT NULL AND received IS NOT NULL)),
  CHECK(recovered=0 OR (kind='beat' AND outcome IS NOT NULL)),
  CHECK(outcome IS NULL OR reply_status IS NOT NULL OR recovered=1)
) STRICT;
CREATE UNIQUE INDEX intake_one_lease_mutation ON intake_attempts(lease)
  WHERE outcome IS NULL AND lease IS NOT NULL;
CREATE INDEX intake_open_attempts ON intake_attempts(id) WHERE outcome IS NULL;
CREATE INDEX intake_open_leases ON intake_leases(closed) WHERE closed=0;
"

const lease_columns =
  "l.lease,l.gap,a.reply_body,l.issued_at,l.expires_at,l.last_beat,l.admitted,l.terminal,l.halted"

const lease_source =
  " FROM intake_leases AS l JOIN intake_attempts AS a ON a.id=l.take_attempt "

const attempt_columns =
  "id,kind,lease,another,reason,sent,reply_status,reply_body,received,retry_ms"

const attempt_source =
  " FROM intake_attempts LEFT JOIN intake_take_levels ON attempt_id=id "

const missing_lease = "intake lease is not in the journal"
const missing_attempt = "intake attempt is not in the journal"
const unavailable = "intake journal unavailable"
const unauthorized = "intake action is not eligible for reservation"

fn stamp(value: Int) -> Bool {
  value >= 0 && value <= max_stamp
}

fn require(condition, error) {
  case condition {
    True -> Ok(Nil)
    False -> Error(error)
  }
}

fn bit(value: Bool) -> Int {
  case value {
    True -> 1
    False -> 0
  }
}

fn row_int() {
  decode.field(0, decode.int, decode.success)
}

fn row_text() {
  decode.field(0, decode.string, decode.success)
}

fn query(db, statement, values, decoder) {
  journal.query(statement, db, values, decoder)
  |> result.replace_error(unavailable)
}

fn single(rows, error) {
  case rows {
    [one] -> Ok(one)
    _ -> Error(error)
  }
}

fn changed(db, statement, values, error) {
  use rows <- result.try(query(db, statement, values, row_int()))
  single(rows, error)
}

fn update(db, statement, values, error) {
  changed(db, statement, values, error) |> result.map(fn(_) { Nil })
}

pub fn init(db: sqlight.Connection, initial_floor: Int) -> Result(Nil, String) {
  use _ <- result.try(require(stamp(initial_floor), "invalid initial intake floor"))
  journal.transaction(db, fn() {
    use tables <- result.try(query(
      db,
      "SELECT count(*) FROM sqlite_schema WHERE name IN
       ('intake_control','intake_leases','intake_attempts','intake_one_lease_mutation',
        'intake_open_attempts','intake_open_leases')",
      [],
      row_int(),
    ))
    use _ <- result.try(case tables {
      [0] -> {
        use _ <- result.try(journal.exec(schema, db) |> result.replace_error(unavailable))
        update(
          db,
          "INSERT INTO intake_control(singleton,version,turn_at) VALUES(1,1,?) RETURNING 1",
          [sqlight.int(initial_floor)],
          unavailable,
        )
      }
      [6] -> validate(db)
      _ -> Error("incomplete intake journal schema")
    })
    init_take_levels(db)
  })
}

/// Additive startup step under the exclusive owner lock. Existing takes
/// intentionally have no selector binding; never backfill their history.
@internal
pub fn init_take_levels(db: sqlight.Connection) -> Result(Nil, String) {
  use _ <- result.try(journal.exec(
    "CREATE TABLE IF NOT EXISTS intake_take_levels (
       attempt_id INTEGER PRIMARY KEY REFERENCES intake_attempts(id),
       level TEXT NOT NULL CHECK(level IN ('solid','warmup'))
     ) STRICT",
    db,
  )
  |> result.replace_error(unavailable))
  query(
    db,
    "SELECT " <> attempt_columns <> ",level" <> attempt_source <> "LIMIT 0",
    [],
    attempt_decoder(),
  )
  |> result.map(fn(_) { Nil })
}

pub fn validate(db: sqlight.Connection) -> Result(Nil, String) {
  use _ <- result.try(query(
    db,
    "SELECT " <> lease_columns <> ",l.closed,l.release_reason" <> lease_source <> "LIMIT 0",
    [],
    lease_decoder(),
  ))
  use _ <- result.try(query(
    db,
    "SELECT " <> attempt_columns <> ",NULL,outcome,recovered FROM intake_attempts LIMIT 0",
    [],
    attempt_decoder(),
  ))
  use indexes <- result.try(query(
    db,
    "SELECT count(*) FROM sqlite_schema WHERE type='index' AND
       ((tbl_name='intake_attempts' AND name IN('intake_one_lease_mutation','intake_open_attempts'))
        OR (tbl_name='intake_leases' AND name='intake_open_leases'))",
    [],
    row_int(),
  ))
  use _ <- result.try(require(indexes == [3], "incomplete intake journal schema"))
  use current <- result.try(state(db))
  require(current.charged <= capacity, "intake journal exceeds capacity")
}

pub fn set_armed(db: sqlight.Connection, armed: Bool) -> Result(Nil, String) {
  update(
    db,
    "UPDATE intake_control SET armed=? WHERE singleton=1 AND version=1
     AND (stopped=0 OR ?=0) RETURNING 1",
    [sqlight.int(bit(armed)), sqlight.int(bit(armed))],
    "intake cannot arm after STOP",
  )
}

/// Only a trusted, independently authorized STOP observation may call this.
/// A failed or malformed desk exchange is not STOP evidence.
pub fn latch_stop(db: sqlight.Connection) -> Result(Nil, String) {
  update(
    db,
    "UPDATE intake_control SET stopped=1,armed=0 WHERE singleton=1 AND version=1 RETURNING 1",
    [],
    unavailable,
  )
}

pub fn clear_stop(db: sqlight.Connection) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    use current <- result.try(state(db))
    use _ <- result.try(require(current.stopped && current.charged == 0 && current.pending == 0,
      "STOP requires exact settlement of all leases, worker closes, and pending desk effects"))
    update(db, "UPDATE intake_control SET stopped=0 WHERE singleton=1 RETURNING 1", [], unavailable)
  })
}

pub fn stopped(db: sqlight.Connection) -> Result(Bool, String) {
  use rows <- result.try(query(
    db,
    "SELECT stopped FROM intake_control WHERE singleton=1 AND version=1",
    [],
    decode.field(0, sqlight.decode_bool(), decode.success),
  ))
  single(rows, "unsupported intake journal schema")
}

pub fn turn_ready(db: sqlight.Connection, now: Int) -> Result(Bool, String) {
  use current <- result.try(state(db))
  Ok(!current.stopped && now >= current.turn_at)
}

type State {
  State(
    armed: Bool,
    stopped: Bool,
    turn_at: Int,
    intake_at: Int,
    held: Int,
    charged: Int,
    pending_takes: Int,
    pending: Int,
  )
}

fn state(db) {
  let row = {
    use armed <- decode.field(0, sqlight.decode_bool())
    use stopped <- decode.field(1, sqlight.decode_bool())
    use turn_at <- decode.field(2, decode.int)
    use intake_at <- decode.field(3, decode.int)
    use held <- decode.field(4, decode.int)
    use charges <- decode.field(5, decode.int)
    use pending_takes <- decode.field(6, decode.int)
    use pending <- decode.field(7, decode.int)
    decode.success(State(armed, stopped, turn_at, intake_at, held, charges + pending_takes, pending_takes, pending))
  }
  use rows <- result.try(query(
    db,
    "SELECT armed,stopped,turn_at,intake_at,held,charges,takes,pending
     FROM intake_control
     CROSS JOIN (
       SELECT count(*) AS charges, count(CASE WHEN terminal=0 THEN 1 END) AS held
       FROM intake_leases WHERE closed=0
     )
     CROSS JOIN (
       SELECT count(*) AS pending, count(CASE WHEN kind='take' THEN 1 END) AS takes
       FROM intake_attempts WHERE outcome IS NULL
     )
     WHERE singleton=1 AND version=1",
    [],
    row,
  ))
  single(rows, "unsupported intake journal schema")
}

pub fn status(db: sqlight.Connection) -> Result(json.Json, String) {
  use current <- result.try(state(db))
  Ok(json.object([
    #("armed", json.bool(current.armed)),
    #("stopped", json.bool(current.stopped)),
    #("capacity", json.int(capacity)),
    #("charged", json.int(current.charged)),
    #("pending", json.int(current.pending)),
    #("pending_takes", json.int(current.pending_takes)),
    #("turn_at", json.int(current.turn_at)),
    #("intake_at", json.int(current.intake_at)),
  ]))
}

fn lease_decoder() {
  use id <- decode.field(0, decode.string)
  use gap <- decode.field(1, decode.string)
  use raw <- decode.field(2, decode.string)
  use issued_at <- decode.field(3, decode.int)
  use expires_at <- decode.field(4, decode.int)
  use last_beat <- decode.field(5, decode.optional(decode.int))
  use admitted <- decode.field(6, sqlight.decode_bool())
  use terminal <- decode.field(7, sqlight.decode_bool())
  use halted <- decode.field(8, sqlight.decode_bool())
  decode.success(Lease(id, gap, raw, issued_at, expires_at, last_beat, admitted, terminal, halted))
}

/// Live occupancy and terminal leases still owing exact worker close.
pub fn leases(db: sqlight.Connection) -> Result(List(Lease), String) {
  query(
    db,
    "SELECT " <> lease_columns <> lease_source <> "WHERE l.closed=0 ORDER BY l.rowid",
    [],
    lease_decoder(),
  )
}

/// Historical rows remain available for decoding an old captured reply.
pub fn find_lease(db: sqlight.Connection, lease: String) -> Result(Option(Lease), String) {
  use rows <- result.try(query(
    db,
    "SELECT " <> lease_columns <> lease_source <> "WHERE l.lease=?",
    [sqlight.text(lease)],
    lease_decoder(),
  ))
  optional_row(rows)
}

fn optional_row(rows) {
  case rows {
    [] -> Ok(None)
    [value] -> Ok(Some(value))
    _ -> Error(unavailable)
  }
}

fn attempt_decoder() {
  use id <- decode.field(0, decode.int)
  use kind <- decode.field(1, decode.string)
  use lease <- decode.field(2, decode.optional(decode.string))
  use another <- decode.field(3, decode.optional(sqlight.decode_bool()))
  use reason <- decode.field(4, decode.optional(decode.string))
  use sent <- decode.field(5, decode.int)
  use status <- decode.field(6, decode.optional(decode.int))
  use body <- decode.field(7, decode.optional(decode.string))
  use received <- decode.field(8, decode.optional(decode.int))
  use retry <- decode.field(9, decode.optional(decode.int))
  use selected <- decode.field(10, decode.optional(decode.string))
  let action = case kind, lease, another, reason {
    "take", None, Some(another), None -> Ok(Take(another))
    "beat", Some(lease), None, None -> Ok(Beat(lease))
    "release", Some(lease), None, Some(reason) -> Ok(Release(lease, reason))
    _, _, _, _ -> Error(Nil)
  }
  let level = case selected, action {
    None, _ -> Ok(None)
    Some(text), Ok(Take(_)) -> result.map(decode_level(text), Some)
    Some(_), _ -> Error(Nil)
  }
  case action, status, body, received, retry, level {
    Ok(action), None, None, None, None, Ok(level) ->
      decode.success(Attempt(id, action, sent, None, level))
    Ok(action), Some(status), Some(body), Some(received), retry, Ok(level) ->
      decode.success(Attempt(id, action, sent, Some(Reply(status, body, received, retry)), level))
    _, _, _, _, _, _ ->
      decode.failure(Attempt(id, Take(False), sent, None, None), "intake attempt")
  }
}

pub fn pending(db: sqlight.Connection) -> Result(List(Attempt), String) {
  query(
    db,
    "SELECT " <> attempt_columns <> ",level" <> attempt_source <> "WHERE outcome IS NULL ORDER BY id",
    [],
    attempt_decoder(),
  )
}

// Point lookups use only the base journal: local settlement and repacing
// can run before the selector table is installed. Replay uses pending.
fn read_attempt(db, id) {
  let row = {
    use attempt <- decode.then(attempt_decoder())
    use outcome <- decode.field(11, decode.optional(decode.string))
    decode.success(#(attempt, outcome))
  }
  use rows <- result.try(query(
    db,
    "SELECT " <> attempt_columns <> ",NULL,outcome FROM intake_attempts WHERE id=?",
    [sqlight.int(id)],
    row,
  ))
  single(rows, missing_attempt)
}

const no_pending_lease_mutation =
  "NOT EXISTS(SELECT 1 FROM intake_attempts AS a WHERE a.lease=l.lease AND a.outcome IS NULL)"

const release_condition = "l.closed=0 AND l.terminal=0 AND l.release_reason IS NOT NULL AND "

const beat_condition =
  "l.closed=0 AND l.terminal=0 AND l.expires_at>? AND l.release_reason IS NULL AND "

fn next_release(db) {
  let row = {
    use lease <- decode.field(0, decode.string)
    use reason <- decode.field(1, decode.string)
    decode.success(Release(lease, reason))
  }
  use rows <- result.try(query(
    db,
    "SELECT l.lease,l.release_reason FROM intake_leases AS l WHERE " <> release_condition
      <> no_pending_lease_mutation <> " ORDER BY l.rowid LIMIT 1",
    [],
    row,
  ))
  optional_row(rows)
}

fn next_beat(db, now) {
  // If the desk acknowledged a beat inside this fixed expiry's emergency
  // window, don't keep renewing the same lease every shared turn.
  let due = "CASE WHEN l.last_beat>=l.expires_at-30000 THEN l.last_beat+300000
    ELSE MIN(COALESCE(l.last_beat,l.issued_at)+300000,l.expires_at-30000) END"
  use rows <- result.try(query(
    db,
    "SELECT l.lease FROM intake_leases AS l WHERE " <> beat_condition
      <> no_pending_lease_mutation <> " AND (" <> due <> ")<=?"
      <> " ORDER BY " <> due <> ",l.rowid LIMIT 1",
    [sqlight.int(now), sqlight.int(now)],
    row_text(),
  ))
  use lease <- result.try(optional_row(rows))
  Ok(option.map(lease, Beat))
}

pub fn plan(db: sqlight.Connection, now: Int) -> Result(Option(Action), String) {
  use _ <- result.try(require(stamp(now), "invalid intake clock"))
  use current <- result.try(state(db))
  plan_at(db, current, now)
}

fn plan_at(db, current: State, now) {
  use release <- result.try(next_release(db))
  case release {
    Some(_) -> Ok(release)
    None if current.stopped || now < current.turn_at -> Ok(None)
    None -> {
      use beat <- result.try(next_beat(db, now))
      case beat {
        Some(_) -> Ok(beat)
        None if current.armed && now >= current.intake_at && current.charged < capacity -> {
          use ready <- result.try(pending_poll_ready(db, current.pending_takes, now))
          case ready {
            True -> Ok(Some(Take(current.held + current.pending_takes > 0)))
            False -> Ok(None)
          }
        }
        None -> Ok(None)
      }
    }
  }
}

fn pending_poll_ready(db, pending_takes, now) {
  case pending_takes {
    0 -> Ok(True)
    _ -> query(
      db,
      "SELECT 1 FROM intake_attempts
       WHERE kind='take' AND outcome IS NULL AND reply_status IS NULL AND sent>? LIMIT 1",
      [sqlight.int(now - poll_ms)],
      row_int(),
    ) |> result.map(fn(rows) { rows == [] })
  }
}

fn eligible(db, current: State, action, now) {
  case action {
    Take(_) -> {
      use planned <- result.try(plan_at(db, current, now))
      // An exclusive successor may need another=1 even with no local grants,
      // to avoid returning a receipt from an unresolved predecessor take.
      require(planned == Some(action) || { action == Take(True) && planned == Some(Take(False)) }, unauthorized)
    }
    Beat(lease) -> {
      use _ <- result.try(require(!current.stopped && now >= current.turn_at, unauthorized))
      use rows <- result.try(query(
        db,
        "SELECT 1 FROM intake_leases AS l WHERE " <> beat_condition
          <> no_pending_lease_mutation <> " AND l.lease=?",
        [sqlight.int(now), sqlight.text(lease)],
        row_int(),
      ))
      require(rows == [1], unauthorized)
    }
    Release(lease, reason) -> {
      use rows <- result.try(query(
        db,
        "SELECT 1 FROM intake_leases AS l WHERE " <> release_condition
          <> no_pending_lease_mutation <> " AND l.lease=? AND l.release_reason=?",
        [sqlight.text(lease), sqlight.text(reason)],
        row_int(),
      ))
      require(rows == [1], unauthorized)
    }
  }
}

fn advance_turn(db, at) {
  update(
    db,
    "UPDATE intake_control SET turn_at=MAX(turn_at,?) WHERE singleton=1 AND version=1 RETURNING 1",
    [sqlight.int(int.min(max_stamp, at + turn_ms))],
    unavailable,
  )
}

fn advance_intake(db, at) {
  update(
    db,
    "UPDATE intake_control SET intake_at=MAX(intake_at,?) WHERE singleton=1 AND version=1 RETURNING 1",
    [sqlight.int(at)],
    unavailable,
  )
}

/// Repace only the latest settled, body-timed HTTP 200 empty. Keep the exact
/// original reply and outcome, transport floor, gates, and all other history.
@internal
pub fn repace_empty(db: sqlight.Connection, id: Int) -> Result(Nil, String) {
  update(
    db,
    "UPDATE intake_control
     SET intake_at=(SELECT received FROM intake_attempts WHERE id=?)+?
     WHERE singleton=1 AND armed=1 AND stopped=0
       AND NOT EXISTS(SELECT 1 FROM intake_leases WHERE closed=0)
       AND NOT EXISTS(SELECT 1 FROM intake_attempts WHERE outcome IS NULL)
       AND EXISTS(
         SELECT 1 FROM intake_attempts
         WHERE id=? AND id=(SELECT max(id) FROM intake_attempts)
           AND kind='take' AND reply_status=200 AND retry_ms>?
           AND json_extract(reply_body,'$.retry_after_s')*1000=retry_ms
           AND received+retry_ms=intake_at
           AND outcome=json_array('empty',intake_at)
       )
     RETURNING 1",
    [sqlight.int(id), sqlight.int(poll_ms), sqlight.int(id), sqlight.int(poll_ms)],
    "expected the latest confirmed HTTP 200 body-timed no-offer with no outstanding work",
  )
}

fn reserve_take_level(db, id) {
  // Alternate reservations, not outcomes. Beats/releases and pre-selector
  // takes have no rows here and cannot affect the next level.
  use rows <- result.try(query(
    db,
    "INSERT INTO intake_take_levels(attempt_id,level)
     VALUES(?,COALESCE((SELECT CASE level WHEN 'solid' THEN 'warmup' ELSE 'solid' END
                       FROM intake_take_levels ORDER BY attempt_id DESC LIMIT 1),'solid'))
     RETURNING level",
    [sqlight.int(id)],
    row_text(),
  ))
  use text <- result.try(single(rows, unavailable))
  decode_level(text) |> result.replace_error(unavailable)
}

pub fn reserve(db: sqlight.Connection, action: Action, now: Int) -> Result(Attempt, String) {
  use _ <- result.try(require(stamp(now), "invalid intake clock"))
  journal.transaction(db, fn() {
    use current <- result.try(state(db))
    use _ <- result.try(eligible(db, current, action, now))
    let #(kind, lease, another, reason) = case action {
      Take(another) -> #("take", None, Some(bit(another)), None)
      Beat(lease) -> #("beat", Some(lease), None, None)
      Release(lease, reason) -> #("release", Some(lease), None, Some(reason))
    }
    use id <- result.try(changed(
      db,
      "INSERT INTO intake_attempts(kind,lease,another,reason,sent) VALUES(?,?,?,?,?) RETURNING id",
      [
        sqlight.text(kind),
        sqlight.nullable(sqlight.text, lease),
        sqlight.nullable(sqlight.int, another),
        sqlight.nullable(sqlight.text, reason),
        sqlight.int(now),
      ],
      unauthorized,
    ))
    use level <- result.try(case action {
      Take(_) -> result.map(reserve_take_level(db, id), Some)
      _ -> Ok(None)
    })
    use _ <- result.try(advance_turn(db, now))
    Ok(Attempt(id, action, now, None, level))
  })
}

pub fn capture(db: sqlight.Connection, id: Int, reply: Reply) -> Result(Nil, String) {
  let valid_hint = case reply.retry_after_ms {
    None -> True
    Some(delay) -> stamp(delay)
  }
  use _ <- result.try(require(
    reply.status >= 100 && reply.status <= 599 && stamp(reply.received) && valid_hint,
    "invalid intake reply metadata",
  ))
  journal.transaction(db, fn() {
    use #(attempt, _) <- result.try(read_attempt(db, id))
    case attempt.reply {
      Some(stored) -> require(stored == reply, "intake attempt already has a different reply")
      None -> {
        use _ <- result.try(update(
          db,
          "UPDATE intake_attempts SET reply_status=?,reply_body=?,received=?,retry_ms=?
           WHERE id=? AND reply_status IS NULL RETURNING 1",
          [
            sqlight.int(reply.status), sqlight.text(reply.body), sqlight.int(reply.received),
            sqlight.nullable(sqlight.int, reply.retry_after_ms), sqlight.int(id),
          ],
          missing_attempt,
        ))
        use _ <- result.try(advance_turn(db, reply.received))
        case attempt.action, reply.retry_after_ms {
          Take(_), Some(delay) -> advance_intake(db, int.min(max_stamp, reply.received + delay))
          _, _ -> Ok(Nil)
        }
      }
    }
  })
}

// Compare against the captured bytes separately so the outcome key stays small.
// The original timestamps stay comparable even after a later renewal.
fn outcome_key(outcome) {
  let fields = case outcome {
    Taken(lease, gap, _, issued_at, expires_at) -> [
      json.string("taken"), json.string(lease), json.string(gap), json.int(issued_at), json.int(expires_at),
    ]
    Empty(not_before) -> [json.string("empty"), json.int(not_before)]
    Throttled(not_before) -> [json.string("throttled"), json.int(not_before)]
    Renewed(expires_at) -> [json.string("renewed"), json.int(expires_at)]
    Ended -> [json.string("ended")]
  }
  json.to_string(json.array(fields, fn(field) { field }))
}

/// Close one captured take charge without changing receipt bytes or pacing.
/// Evidence lives in the distinct outcome; old owners see a settled attempt
/// without a lease, so there is no schema migration or second write to recover.
@internal
pub fn settle_ended_take(
  db: sqlight.Connection,
  id: Int,
  captured_digest: String,
  owner_config_digest: String,
  evidence_digest: String,
  terminal: Reply,
  verify: fn(Reply, Reply) -> Result(String, String),
) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    use #(attempt, stored) <- result.try(read_attempt(db, id))
    use captured <- result.try(case attempt.action, attempt.reply {
      Take(_), Some(Reply(status: 200, ..) as captured) -> Ok(captured)
      _, _ -> Error("settlement requires a captured HTTP 200 take")
    })
    use _ <- result.try(require(
      os.sha256(captured.body) == captured_digest,
      "captured take bytes differ from the bound digest",
    ))
    use _ <- result.try(require(
      captured.received >= attempt.sent && stamp(terminal.received)
      && terminal.received > captured.received && terminal.status == 200
      && terminal.retry_after_ms == None,
      "settlement requires a later HTTP 200 desk readback",
    ))
    use lease <- result.try(verify(captured, terminal))
    let key = json.to_string(json.array([
      json.string("ended-grant-never-admitted"),
      json.string(lease),
      json.string(captured_digest),
      json.string(owner_config_digest),
      json.string(evidence_digest),
      json.int(terminal.status),
      json.int(terminal.received),
      json.string(os.sha256(terminal.body)),
      json.string(terminal.body),
    ], fn(field) { field }))
    case stored {
      Some(stored) -> require(stored == key, "intake attempt already has a different outcome or evidence")
      // JSON atoms catch escaped/repeated aliases in other captures. If an
      // unresolved 200 is malformed, it cannot rule out the same lease.
      None -> update(
        db,
        "UPDATE intake_attempts SET outcome=?
         WHERE id=? AND outcome IS NULL
           AND NOT EXISTS (SELECT 1 FROM intake_leases WHERE lease=? OR take_attempt=intake_attempts.id)
           AND NOT EXISTS (
             SELECT 1 FROM intake_attempts AS other
             WHERE other.id<>intake_attempts.id AND (
               other.lease=? OR (
                 other.kind='take' AND (
                   EXISTS (SELECT 1 FROM json_tree(
                     CASE WHEN json_valid(other.reply_body) THEN other.reply_body END
                   ) WHERE atom=?)
                   OR instr(other.reply_body,?)>0
                   OR (other.outcome IS NULL AND other.reply_status=200 AND NOT json_valid(other.reply_body))
                 )
               )
             )
           )
         RETURNING 1",
        [
          sqlight.text(key), sqlight.int(id), sqlight.text(lease), sqlight.text(lease),
          sqlight.text(lease), sqlight.text(lease),
        ],
        "another recorded lease association or ambiguous captured take blocks settlement",
      )
    }
  })
}

pub fn apply(db: sqlight.Connection, id: Int, outcome: Outcome) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    use #(attempt, stored) <- result.try(read_attempt(db, id))
    use reply <- result.try(case attempt.reply {
      Some(reply) -> Ok(reply)
      None -> Error("intake attempt has no captured reply")
    })
    use _ <- result.try(case outcome {
      Taken(_, _, raw, _, _) -> require(raw == reply.body, "grant bytes do not match the captured intake reply")
      _ -> Ok(Nil)
    })
    let key = outcome_key(outcome)
    case stored {
      Some(stored) -> require(stored == key, "intake attempt already has a different outcome")
      None -> {
        use _ <- result.try(settle(db, attempt, reply, outcome))
        update(
          db,
          "UPDATE intake_attempts SET outcome=? WHERE id=? AND outcome IS NULL RETURNING 1",
          [sqlight.text(key), sqlight.int(id)],
          missing_attempt,
        )
      }
    }
  })
}

fn settle(db, attempt: Attempt, reply: Reply, outcome) {
  case attempt.action, reply.status, outcome {
    Take(_), 200, Taken(lease, gap, raw, issued_at, expires_at) -> {
      use _ <- result.try(require(
        lease != "" && gap != "" && raw != "" && stamp(issued_at) && stamp(expires_at)
          && expires_at > issued_at,
        "invalid intake grant",
      ))
      update(
        db,
        "INSERT INTO intake_leases(lease,gap,take_attempt,issued_at,expires_at) VALUES(?,?,?,?,?)
         ON CONFLICT DO NOTHING RETURNING 1",
        [sqlight.text(lease), sqlight.text(gap), sqlight.int(attempt.id), sqlight.int(issued_at), sqlight.int(expires_at)],
        "desk returned an already recorded lease",
      )
    }
    Take(_), 200, Empty(not_before) | Take(_), 429, Throttled(not_before) -> {
      use _ <- result.try(require(stamp(not_before), "invalid intake retry deadline"))
      advance_intake(db, not_before)
    }
    Beat(lease), 200, Renewed(expires_at) -> {
      use _ <- result.try(require(stamp(expires_at) && expires_at > attempt.sent, "invalid beat expiry"))
      update(
        db,
        "UPDATE intake_leases SET
           expires_at=CASE WHEN terminal=0 THEN ? ELSE expires_at END,
           last_beat=CASE WHEN terminal=0 THEN ? ELSE last_beat END
         WHERE lease=? AND expires_at<=? RETURNING 1",
        [sqlight.int(expires_at), sqlight.int(int.max(reply.received, attempt.sent)),
          sqlight.text(lease), sqlight.int(expires_at)],
        "beat would shorten or does not match the exact recorded lease",
      )
    }
    Beat(lease), 410, Ended | Release(lease, _), 200, Ended | Release(lease, _), 410, Ended ->
      observed_end(db, lease)
    _, _, _ -> Error("captured intake outcome does not match its reserved action")
  }
}

/// An exact read can recover an uncertain beat only if the expiry advanced.
/// It does not supply the direct acknowledgement required for a final beat.
pub fn observed_renewal(
  db: sqlight.Connection,
  lease: String,
  expires_at: Int,
  received: Int,
) -> Result(Nil, String) {
  use _ <- result.try(require(stamp(expires_at) && stamp(received), "invalid observed intake renewal"))
  journal.transaction(db, fn() {
    let by_pending = "FROM intake_attempts WHERE kind='beat' AND lease=? AND outcome IS NULL AND sent<=?"
    use sent <- result.try(query(
      db,
      "SELECT sent " <> by_pending,
      [sqlight.text(lease), sqlight.int(received)],
      row_int(),
    ))
    use sent <- result.try(single(sent, "no exact pending beat to recover"))
    use _ <- result.try(update(
      db,
      "UPDATE intake_leases SET expires_at=?,last_beat=? WHERE lease=?
       AND terminal=0 AND expires_at<? RETURNING 1",
      [sqlight.int(expires_at), sqlight.int(sent), sqlight.text(lease), sqlight.int(expires_at)],
      "exact readback has not advanced a live intake lease",
    ))
    update(
      db,
      "UPDATE intake_attempts SET outcome='observed-renewal',recovered=1
       WHERE id=(SELECT id " <> by_pending <> ") RETURNING 1",
      [sqlight.text(lease), sqlight.int(received)],
      "no exact pending beat to recover",
    )
  })
}

pub fn mark_admitted(db: sqlight.Connection, lease: String) -> Result(Nil, String) {
  update(
    db,
    "UPDATE intake_leases SET admitted=1 WHERE lease=? AND (admitted=1 OR
     (terminal=0 AND halted=0 AND release_reason IS NULL AND EXISTS(
       SELECT 1 FROM intake_control WHERE singleton=1 AND version=1 AND stopped=0))) RETURNING 1",
    [sqlight.text(lease)],
    "intake lease cannot be admitted",
  )
}

pub fn mark_halted(db: sqlight.Connection, lease: String) -> Result(Nil, String) {
  update(
    db,
    "UPDATE intake_leases SET halted=1 WHERE lease=? RETURNING 1",
    [sqlight.text(lease)],
    missing_lease,
  )
}

pub fn confirm_closed(db: sqlight.Connection, lease: String) -> Result(Nil, String) {
  update(
    db,
    "UPDATE intake_leases SET closed=1 WHERE lease=? AND terminal=1 AND halted=1 RETURNING 1",
    [sqlight.text(lease)],
    "intake lease has not ended and confirmed worker halt",
  )
}

@external(erlang, "proof_provider_ffi", "desk_release_reason")
fn valid_release_reason(reason: String) -> Bool

pub fn queue_release(db: sqlight.Connection, lease: String, reason: String) -> Result(Nil, String) {
  use _ <- result.try(require(valid_release_reason(reason), "invalid intake release reason"))
  update(
    db,
    "UPDATE intake_leases SET release_reason=? WHERE lease=? AND terminal=0 AND
     (release_reason=? OR (release_reason IS NULL AND EXISTS(
       SELECT 1 FROM intake_control WHERE singleton=1 AND version=1 AND stopped=0))) RETURNING 1",
    [sqlight.text(reason), sqlight.text(lease), sqlight.text(reason)],
    "intake release is not authorized or already has a different reason",
  )
}

/// Verify the original applied native take, not merely a digest of a grant
/// supplied by the operator. Do not reinterpret or settle an unknown effect.
pub fn stopped_take(db: sqlight.Connection, lease: String, attempt: Int) -> Result(String, String) {
  use rows <- result.try(query(
    db,
    "SELECT a.reply_body" <> lease_source <>
      "WHERE l.lease=? AND a.id=? AND l.admitted=1
       AND a.kind='take' AND a.reply_status=200 AND a.outcome IS NOT NULL",
    [sqlight.text(lease), sqlight.int(attempt)],
    decode.field(0, decode.string, decode.success),
  ))
  single(rows, "stopped handback requires the exact captured and applied take")
}

pub fn stopped_handback(db: sqlight.Connection, lease: String) -> Result(Option(String), String) {
  use _ <- result.try(journal.exec(
    "CREATE TABLE IF NOT EXISTS intake_stopped_handbacks (
       lease TEXT PRIMARY KEY REFERENCES intake_leases(lease),
       operation_sha256 TEXT NOT NULL
     ) STRICT", db,
  ) |> result.replace_error("cannot initialize stopped handback receipt table"))
  use rows <- result.try(query(
    db,
    "SELECT operation_sha256 FROM intake_stopped_handbacks WHERE lease=?",
    [sqlight.text(lease)],
    decode.field(0, decode.string, decode.success),
  ))
  optional_row(rows)
}

pub fn queue_stopped_handback(
  db: sqlight.Connection,
  lease: String,
  operation: String,
  reason: String,
) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    use _ <- result.try(update(
      db,
      "INSERT INTO intake_stopped_handbacks(lease,operation_sha256)
       SELECT l.lease,? FROM intake_leases AS l
       WHERE l.lease=? AND l.closed=0 AND l.terminal=0 AND l.halted=1
       AND l.admitted=1 AND l.release_reason IS NULL AND l.expires_at>? AND "
       <> no_pending_lease_mutation <> " RETURNING 1",
      [sqlight.text(operation), sqlight.text(lease), sqlight.int(os.millis())],
      "stopped handback is no longer eligible for a fresh release",
    ))
    queue_release(db, lease, reason)
  })
}

/// A classified handback fences local work independently of wire settlement.
pub fn release_queued(db: sqlight.Connection, lease: String) -> Result(Bool, String) {
  use rows <- result.try(query(
    db,
    "SELECT release_reason IS NOT NULL FROM intake_leases WHERE lease=?",
    [sqlight.text(lease)],
    decode.field(0, sqlight.decode_bool(), decode.success),
  ))
  single(rows, missing_lease)
}

/// Authoritative exact desk observation by the caller. Neither local expiry
/// nor a failed exchange qualifies. Keep every uncertain attempt untouched.
pub fn observed_end(db: sqlight.Connection, lease: String) -> Result(Nil, String) {
  update(
    db,
    "UPDATE intake_leases SET terminal=1 WHERE lease=? RETURNING 1",
    [sqlight.text(lease)],
    missing_lease,
  )
}
