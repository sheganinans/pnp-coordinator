//// Stable host authority for disposable, fixed-file compiler output.

import gleam/dynamic/decode
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string
import proof_runtime/journal
import proof_runtime/store
import sqlight

pub const interval_ms = 300_000

const grace_ms = 3_600_000

const page_size = 64

pub type Scan {
  Scan(after_id: Int, through_id: Int)
}

pub const first = Scan(0, 0)

pub type Entry {
  Entry(agent: Int, scope: String, resolved_at: Int)
}

pub type Batch {
  Batch(completed: List(Int), removed: Int, failed: Int, error: Option(String))
}

pub const empty = Batch([], 0, 0, None)

pub fn init(db: store.Db) -> Result(Nil, String) {
  journal.exec(
    "CREATE TABLE IF NOT EXISTS runtime_build_dirs(
       agent INTEGER PRIMARY KEY REFERENCES agents(id) CHECK(agent>0)
     )",
    db,
  )
  |> result.replace_error("cannot initialize build output registry")
}

// Register on the owner before starting a worker. A crash before creation or
// after removal leaves a harmless pending registration, not an orphan path.
pub fn register(db: store.Db, agent: Int) -> Result(Nil, String) {
  journal.query(
    "INSERT INTO runtime_build_dirs(agent) VALUES(?) ON CONFLICT(agent) DO NOTHING",
    db,
    [sqlight.int(agent)],
    decode.success(Nil),
  )
  |> result.replace_error("cannot register build output")
  |> result.map(fn(_) { Nil })
}

fn through(db: store.Db, scan: Scan) -> Result(Int, String) {
  case scan.through_id {
    0 -> {
      let row = decode.field(0, decode.int, decode.success)
      case journal.query("SELECT coalesce(max(agent),0) FROM runtime_build_dirs", db, [], row) {
        Ok([id]) -> Ok(id)
        _ -> Error("cannot read build output registry")
      }
    }
    id -> Ok(id)
  }
}

pub fn page(db: store.Db, scan: Scan) -> Result(#(Scan, List(Entry)), String) {
  use through_id <- result.try(through(db, scan))
  let entry = {
    use agent <- decode.field(0, decode.int)
    use scope <- decode.field(1, decode.string)
    use at <- decode.field(2, decode.int)
    decode.success(Entry(agent, scope, at))
  }
  use entries <- result.try(
    journal.query(
      "WITH page AS MATERIALIZED (
         SELECT agent FROM runtime_build_dirs WHERE agent>? AND agent<=?
         ORDER BY agent LIMIT ?
       )
       SELECT a.id,a.scope,coalesce(CASE WHEN s.phase='resolved' THEN
         CASE s.kind
           WHEN 'grant' THEN (SELECT at FROM events WHERE scope=s.id
             AND kind='grant_resolved' ORDER BY seq DESC LIMIT 1)
           WHEN 'research' THEN (SELECT at FROM events WHERE scope=s.id
             AND kind='research_resolved' ORDER BY seq DESC LIMIT 1)
         END
       END,0)
       FROM page JOIN agents a ON a.id=page.agent JOIN scopes s ON s.id=a.scope
       ORDER BY a.id",
      db,
      [sqlight.int(scan.after_id), sqlight.int(through_id), sqlight.int(page_size)],
      entry,
    )
    |> result.replace_error("cannot read build output eligibility"),
  )
  let next = case list.last(entries) {
    Ok(last) if last.agent < through_id -> Scan(last.agent, through_id)
    _ -> first
  }
  Ok(#(next, entries))
}

pub fn aged(entry: Entry, now: Int) -> Bool {
  entry.resolved_at > 0 && entry.resolved_at <= now - grace_ms
}

pub fn forget(db: store.Db, agents: List(Int)) -> Result(Nil, String) {
  case agents {
    [] -> Ok(Nil)
    _ -> {
      let slots = list.map(agents, fn(_) { "?" }) |> string.join(",")
      journal.query(
        "DELETE FROM runtime_build_dirs WHERE agent IN (" <> slots <> ")",
        db,
        list.map(agents, sqlight.int),
        decode.success(Nil),
      )
      |> result.replace_error("cannot settle build output registry")
      |> result.map(fn(_) { Nil })
    }
  }
}

// Both filesystem functions are worker-only; journal decisions stay on the owner.
@external(erlang, "proof_build_scratch_ffi", "prepare")
pub fn prepare(root: String, agent: Int) -> Result(String, String)

@external(erlang, "proof_build_scratch_ffi", "remove")
fn remove(root: String, agent: Int) -> Result(Bool, String)

pub fn sweep(root: String, agents: List(Int)) -> Batch {
  list.fold(agents, empty, fn(batch, agent) {
    case remove(root, agent) {
      Ok(removed) -> Batch(
        ..batch,
        completed: [agent, ..batch.completed],
        removed: batch.removed + case removed {
          True -> 1
          False -> 0
        },
      )
      Error(reason) -> Batch(..batch, failed: batch.failed + 1, error: Some(reason))
    }
  })
}
