import gleam/dynamic/decode
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import proof_runtime/console_facts
import proof_runtime/journal
import proof_runtime/os
import proof_runtime/store
import sqlight

@internal
pub type Watch {
  Watch(
    id: Int,
    kind: String,
    value: String,
    cursor: String,
    baseline: Int,
    due: Int,
  )
}

@internal
pub type Write {
  Write(key: String, kind: String, payload: String)
}

// AUTOINCREMENT fences completions for deleted watches even after a re-add.
// A NULL URL is a reservation that may already have mutated GitHub.
const schema = "
CREATE TABLE IF NOT EXISTS github_binding(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  scope TEXT NOT NULL, repository TEXT NOT NULL, actor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS github_watches(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL, value TEXT NOT NULL, cursor TEXT NOT NULL DEFAULT '',
  baseline INTEGER NOT NULL, due INTEGER NOT NULL, UNIQUE(kind,value));
CREATE TABLE IF NOT EXISTS github_watch_health(
  watch_id INTEGER PRIMARY KEY REFERENCES github_watches(id) ON DELETE CASCADE,
  checked_at INTEGER NOT NULL, success_at INTEGER, problem TEXT);
CREATE TABLE IF NOT EXISTS github_deliveries(event_key TEXT NOT NULL PRIMARY KEY);
CREATE TABLE IF NOT EXISTS github_writes(
  key TEXT NOT NULL PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, url TEXT,
  disposition TEXT NOT NULL DEFAULT 'pending'
    CHECK(disposition IN ('pending','confirmed','not_sent')));
CREATE UNIQUE INDEX IF NOT EXISTS github_single_pending_write
  ON github_writes((1)) WHERE disposition='pending';
"

const watch_columns = "id,kind,value,cursor,baseline,due"

const database_error = "GitHub journal database error"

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

fn row_text() {
  use value <- decode.field(0, decode.string)
  decode.success(value)
}

fn watch_decoder() {
  use id <- decode.field(0, decode.int)
  use kind <- decode.field(1, decode.string)
  use value <- decode.field(2, decode.string)
  use cursor <- decode.field(3, decode.string)
  use baseline <- decode.field(4, decode.int)
  use due <- decode.field(5, decode.int)
  decode.success(Watch(id, kind, value, cursor, baseline, due))
}

fn write_decoder() {
  use key <- decode.field(0, decode.string)
  use kind <- decode.field(1, decode.string)
  use payload <- decode.field(2, decode.string)
  decode.success(Write(key, kind, payload))
}

fn one(records: List(a)) -> Option(a) {
  case records {
    [] -> None
    [record] -> Some(record)
    _ -> panic as "GitHub journal expected at most one row"
  }
}

@internal
pub fn bind(
  db: store.Db,
  scope: String,
  repository: String,
  actor: String,
) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    use _ <- result.try(exec(db, schema))
    let identity = [sqlight.text(scope), sqlight.text(repository), sqlight.text(actor)]
    use _ <- result.try(query(
      db,
      "INSERT INTO github_binding(singleton,scope,repository,actor) VALUES(1,?,?,?)
       ON CONFLICT(singleton) DO NOTHING",
      identity,
      decode.dynamic,
    ))
    use matches <- result.try(query(
      db,
      "SELECT singleton FROM github_binding WHERE singleton=1 AND scope=? AND repository=? AND actor=?",
      identity,
      row_int(),
    ))
    case matches {
      [1] -> Ok(Nil)
      _ -> Error("GitHub journal is bound to a different supervisor, repository, or actor")
    }
  })
}

@internal
pub fn add(db: store.Db, kind: String, value: String, now: Int) -> Result(Int, String) {
  journal.transaction(db, fn() {
    let kind = sqlight.text(kind)
    let value = sqlight.text(value)
    use existing <- result.try(query(
      db,
      "SELECT id FROM github_watches WHERE kind=? AND value=?",
      [kind, value],
      row_int(),
    ))
    case one(existing) {
      Some(id) -> Ok(id)
      None -> {
        use inserted <- result.try(query(
          db,
          "INSERT INTO github_watches(kind,value,baseline,due)
           SELECT ?1,?2,?3,?3 WHERE (SELECT count(*) FROM github_watches)<16
           RETURNING id",
          [kind, value, sqlight.int(now)],
          row_int(),
        ))
        case inserted {
          [id] -> Ok(id)
          _ -> Error("GitHub watch limit reached")
        }
      }
    }
  })
}

@internal
pub fn remove(db: store.Db, id: Int) -> Bool {
  case
    rows(
      db,
      "DELETE FROM github_watches WHERE id=? RETURNING id",
      [sqlight.int(id)],
      row_int(),
    )
  {
    [_] -> True
    _ -> False
  }
}

@internal
pub fn watches(db: store.Db) -> List(Watch) {
  rows(
    db,
    "SELECT " <> watch_columns <> " FROM github_watches ORDER BY id",
    [],
    watch_decoder(),
  )
}

@internal
pub fn due(db: store.Db, now: Int) -> Option(Watch) {
  rows(
    db,
    "SELECT " <> watch_columns <> " FROM github_watches WHERE due<=? ORDER BY due,id LIMIT 1",
    [sqlight.int(now)],
    watch_decoder(),
  )
  |> one
}

@internal
pub fn advance(
  db: store.Db,
  watch: Watch,
  scope: String,
  cursor: String,
  due: Int,
  deliveries: List(#(String, String)),
  problem: Option(String),
  report: Bool,
) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    use updated <- result.try(query(
      db,
      "UPDATE github_watches SET cursor=?,due=? WHERE id=? AND cursor=? AND due=?
       AND EXISTS(SELECT 1 FROM github_binding WHERE singleton=1 AND scope=?)
       RETURNING id",
      [
        sqlight.text(cursor),
        sqlight.int(due),
        sqlight.int(watch.id),
        sqlight.text(watch.cursor),
        sqlight.int(watch.due),
        sqlight.text(scope),
      ],
      row_int(),
    ))
    case updated {
      [_] -> {
        let now = os.millis()
        let reason = case problem {
          Some(text) -> sqlight.text(text)
          None -> sqlight.null()
        }
        use _ <- result.try(query(
          db,
          "INSERT INTO github_watch_health(watch_id,checked_at,success_at,problem)
           VALUES(?1,?2,CASE WHEN ?3 IS NULL THEN ?2 END,?3)
           ON CONFLICT(watch_id) DO UPDATE SET checked_at=excluded.checked_at,
             success_at=coalesce(excluded.success_at,github_watch_health.success_at),
             problem=excluded.problem RETURNING 1",
          [sqlight.int(watch.id), sqlight.int(now), reason],
          row_int(),
        ))
        use _ <- result.try(list.try_each(deliveries, fn(delivery) {
          let #(key, body) = delivery
          use inserted <- result.try(query(
            db,
            "INSERT INTO github_deliveries(event_key) VALUES(?)
             ON CONFLICT(event_key) DO NOTHING RETURNING 1",
            [sqlight.text(key)],
            row_int(),
          ))
          case inserted {
            [_] -> store.deliver_observation(db, scope, body)
            _ -> Ok(Nil)
          }
        }))
        case report, problem {
          True, None -> console_facts.audit(db, "discussion_watch_advanced", watch.value)
          True, Some(_) -> console_facts.audit(db, "discussion_watch_failed", watch.value)
          _, _ -> Nil
        }
        Ok(Nil)
      }
      _ -> Error("GitHub watch is stale or outside the bound supervisor scope")
    }
  })
}

@internal
pub fn reserve(
  db: store.Db,
  key: String,
  kind: String,
  payload: String,
) -> Result(Nil, String) {
  // The dispatcher must not launch a write before the event commits.
  journal.transaction(db, fn() {
    use inserted <- result.try(query(
      db,
      "INSERT INTO github_writes(key,kind,payload) SELECT ?,?,?
       WHERE NOT EXISTS(SELECT 1 FROM github_writes WHERE disposition='pending')
       ON CONFLICT(key) DO UPDATE SET disposition='pending' WHERE disposition='not_sent'
       RETURNING 1",
      [sqlight.text(key), sqlight.text(kind), sqlight.text(payload)],
      row_int(),
    ))
    case inserted {
      [_] -> Ok(Nil)
      _ -> Error("GitHub write already pending or key already used")
    }
  })
}

@internal
pub fn pending(db: store.Db) -> Option(Write) {
  rows(
    db,
    "SELECT key,kind,payload FROM github_writes WHERE disposition='pending'",
    [],
    write_decoder(),
  )
  |> one
}

@internal
pub fn confirm(db: store.Db, key: String, url: String) -> Result(Nil, String) {
  use updated <- result.try(query(
    db,
    "UPDATE github_writes SET url=?,disposition='confirmed'
     WHERE key=? AND disposition='pending' RETURNING 1",
    [sqlight.text(url), sqlight.text(key)],
    row_int(),
  ))
  case updated {
    [_] -> Ok(Nil)
    _ -> Error("GitHub write key is not pending")
  }
}

@internal
pub fn not_sent(db: store.Db, key: String) -> Result(Nil, String) {
  use updated <- result.try(query(
    db,
    "UPDATE github_writes SET disposition='not_sent'
     WHERE key=? AND disposition='pending' RETURNING 1",
    [sqlight.text(key)],
    row_int(),
  ))
  case updated {
    [_] -> Ok(Nil)
    _ -> Error("GitHub write key is not pending")
  }
}

@internal
pub fn receipt(db: store.Db, key: String) -> Option(String) {
  rows(
    db,
    "SELECT url FROM github_writes WHERE key=? AND url IS NOT NULL",
    [sqlight.text(key)],
    row_text(),
  )
  |> one
}

@internal
pub type WatchHealth {
  WatchHealth(checked_at: Int, success_at: Option(Int), problem: Option(String))
}

@internal
pub fn health(db: store.Db) -> List(#(Int, WatchHealth)) {
  rows(db, "SELECT watch_id,checked_at,success_at,problem FROM github_watch_health", [], {
    use id <- decode.field(0, decode.int)
    use checked_at <- decode.field(1, decode.int)
    use success_at <- decode.field(2, decode.optional(decode.int))
    use problem <- decode.field(3, decode.optional(decode.string))
    decode.success(#(id, WatchHealth(checked_at, success_at, problem)))
  })
}
