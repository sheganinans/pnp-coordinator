import proof_runtime/console_facts
import gleam/dynamic/decode
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import proof_runtime/journal
import proof_runtime/store
import sqlight

@internal
pub type Timer {
  Timer(
    id: String,
    owner: String,
    due: Int,
    period: Int,
    handler: String,
    topic: String,
    body: String,
  )
}

@internal
pub type Route {
  Route(id: String, source: String, topic: String, target: String)
}

const schema = "
CREATE TABLE IF NOT EXISTS mail_timers(
  id TEXT NOT NULL, owner TEXT NOT NULL, due INTEGER NOT NULL,
  period INTEGER NOT NULL, handler TEXT NOT NULL, topic TEXT NOT NULL,
  body TEXT NOT NULL, PRIMARY KEY(owner,id));
CREATE TABLE IF NOT EXISTS mail_routes(
  id TEXT NOT NULL PRIMARY KEY, source TEXT NOT NULL,
  topic TEXT NOT NULL, target TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mail_event_receipts(
  source TEXT NOT NULL, topic TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL,
  PRIMARY KEY(source,topic,id));
"

const timer_columns = "id,owner,due,period,handler,topic,body"

const timer_match = " WHERE id=? AND owner=? AND due=? AND period=? AND handler=? AND topic=? AND body=?"

const database_error = "Mailbox journal database error"

fn query(db, sql, values, decoder) {
  journal.query(sql, db, values, decoder)
  |> result.map_error(fn(_) { database_error })
}

fn rows(db, sql, values, decoder) {
  // A database failure is not an empty queue. Stop the journal owner.
  let assert Ok(records) = query(db, sql, values, decoder)
  records
}

fn exec(db, sql) {
  journal.exec(sql, db)
  |> result.map_error(fn(_) { database_error })
}

fn row_int() {
  use value <- decode.field(0, decode.int)
  decode.success(value)
}

fn change(db, sql, values, missing) {
  use changed <- result.try(query(db, sql, values, row_int()))
  case changed {
    [_] -> Ok(Nil)
    _ -> Error(missing)
  }
}

fn timer_decoder() {
  use id <- decode.field(0, decode.string)
  use owner <- decode.field(1, decode.string)
  use due <- decode.field(2, decode.int)
  use period <- decode.field(3, decode.int)
  use handler <- decode.field(4, decode.string)
  use topic <- decode.field(5, decode.string)
  use body <- decode.field(6, decode.string)
  decode.success(Timer(id, owner, due, period, handler, topic, body))
}

fn timer_values(timer: Timer) {
  [
    sqlight.text(timer.id),
    sqlight.text(timer.owner),
    sqlight.int(timer.due),
    sqlight.int(timer.period),
    sqlight.text(timer.handler),
    sqlight.text(timer.topic),
    sqlight.text(timer.body),
  ]
}

fn route_decoder() {
  use id <- decode.field(0, decode.string)
  use source <- decode.field(1, decode.string)
  use topic <- decode.field(2, decode.string)
  use target <- decode.field(3, decode.string)
  decode.success(Route(id, source, topic, target))
}

@internal
pub fn init(db: store.Db) -> Result(Nil, String) {
  journal.transaction(db, fn() { exec(db, schema) })
}

@internal
pub fn put_timer(db: store.Db, timer: Timer) -> Result(Nil, String) {
  change(
    db,
    "INSERT INTO mail_timers(" <> timer_columns <> ")
     SELECT ?1,?2,?3,?4,?5,?6,?7
     WHERE EXISTS(SELECT 1 FROM mail_timers WHERE owner=?2 AND id=?1)
        OR ((SELECT count(*) FROM mail_timers)<64
        AND (SELECT count(*) FROM mail_timers WHERE owner=?2)<8)
     ON CONFLICT(owner,id) DO UPDATE SET due=excluded.due,period=excluded.period,
       handler=excluded.handler,topic=excluded.topic,body=excluded.body
     RETURNING 1",
    timer_values(timer),
    "Timer limit reached",
  )
}

@internal
pub fn delete_timer(db: store.Db, owner: String, id: String) -> Bool {
  rows(
    db,
    "DELETE FROM mail_timers WHERE owner=? AND id=? RETURNING 1",
    [sqlight.text(owner), sqlight.text(id)],
    row_int(),
  ) != []
}

@internal
pub fn timers(db: store.Db, owner: String) -> List(Timer) {
  case owner {
    "" ->
      rows(
        db,
        "SELECT " <> timer_columns <> " FROM mail_timers ORDER BY owner,id",
        [],
        timer_decoder(),
      )
    _ ->
      rows(
        db,
        "SELECT " <> timer_columns <> " FROM mail_timers WHERE owner=? ORDER BY id",
        [sqlight.text(owner)],
        timer_decoder(),
      )
  }
}

@internal
pub fn due(db: store.Db, now: Int) -> List(Timer) {
  rows(
    db,
    "SELECT " <> timer_columns <> " FROM mail_timers WHERE due<=? ORDER BY due,owner,id LIMIT 8",
    [sqlight.int(now)],
    timer_decoder(),
  )
}

/// The caller supplies at most one delivery per target scope.
@internal
pub fn consume(
  db: store.Db,
  timer: Timer,
  next_due: Option(Int),
  deliveries: List(#(String, String)),
  fired: Bool,
) -> Result(Nil, String) {
  consume_with(db, timer, next_due, fn() {
    use _ <- result.try(deliver_rows(db, deliveries))
    case fired {
      True -> console_facts.audit(db, "timer_fired", timer.owner <> "/" <> timer.id)
      False -> Nil
    }
    Ok(Nil)
  })
}

/// Run one local effect in the same transaction as consuming the exact tick.
@internal
pub fn consume_with(
  db: store.Db,
  timer: Timer,
  next_due: Option(Int),
  effect: fn() -> Result(Nil, String),
) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    let values = timer_values(timer)
    let #(sql, values) = case next_due {
      None -> #(
        "DELETE FROM mail_timers" <> timer_match <> " RETURNING 1",
        values,
      )
      Some(next) -> #(
        "UPDATE mail_timers SET due=?" <> timer_match <> " RETURNING 1",
        [sqlight.int(next), ..values],
      )
    }
    use _ <- result.try(change(db, sql, values, "Timer is stale"))
    effect()
  })
}

@internal
pub fn put_route(db: store.Db, route: Route) -> Result(Nil, String) {
  change(
    db,
    "INSERT INTO mail_routes(id,source,topic,target) SELECT ?1,?2,?3,?4
     WHERE EXISTS(SELECT 1 FROM mail_routes WHERE id=?1)
        OR (SELECT count(*) FROM mail_routes)<64
     ON CONFLICT(id) DO UPDATE SET source=excluded.source,topic=excluded.topic,target=excluded.target
     RETURNING 1",
    [
      sqlight.text(route.id),
      sqlight.text(route.source),
      sqlight.text(route.topic),
      sqlight.text(route.target),
    ],
    "Route limit reached",
  )
}

@internal
pub fn delete_route(db: store.Db, id: String) -> Bool {
  rows(
    db,
    "DELETE FROM mail_routes WHERE id=? RETURNING 1",
    [sqlight.text(id)],
    row_int(),
  ) != []
}

@internal
pub fn routes(db: store.Db) -> List(Route) {
  rows(
    db,
    "SELECT id,source,topic,target FROM mail_routes ORDER BY id",
    [],
    route_decoder(),
  )
}

/// Return False for an exact replay; the same key never accepts changed text.
/// Call within the transaction that delivers the matched rules.
@internal
pub fn claim_event(db, source, topic, id, digest) -> Result(Bool, String) {
  let key = [sqlight.text(source), sqlight.text(topic), sqlight.text(id)]
  let row = decode.field(0, decode.string, decode.success)
  use changed <- result.try(query(
    db, "INSERT INTO mail_event_receipts VALUES(?,?,?,?)
         ON CONFLICT DO NOTHING RETURNING digest",
    list.append(key, [sqlight.text(digest)]), row,
  ))
  case changed {
    [_] -> Ok(True)
    [] -> {
      use existing <- result.try(query(
        db, "SELECT digest FROM mail_event_receipts WHERE source=? AND topic=? AND id=?",
        key, row,
      ))
      case existing {
        [previous] if previous == digest -> Ok(False)
        _ -> Error("event ID was previously used with different text")
      }
    }
    _ -> Error("invalid event receipt")
  }
}

/// The caller supplies at most one delivery per target scope.
@internal
pub fn deliver(
  db: store.Db,
  deliveries: List(#(String, String)),
) -> Result(Nil, String) {
  case deliveries {
    [] -> Ok(Nil)
    _ -> journal.transaction(db, fn() { deliver_rows(db, deliveries) })
  }
}

fn deliver_rows(db, deliveries) {
  list.try_each(deliveries, fn(delivery) {
    let #(scope, text) = delivery
    store.deliver_observation(db, scope, text)
  })
}
