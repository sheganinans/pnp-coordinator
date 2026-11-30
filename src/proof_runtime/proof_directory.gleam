//// Bounded read-only discovery of active agents in open proof grants.

import gleam/dynamic/decode
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import proof_runtime/journal
import proof_runtime/store
import sqlight

type Entry {
  Entry(id: Int, scope: String, role: String, phase: String, parent: Int)
}

// Grant admission caps scope IDs at 100 ASCII bytes. Five metadata rows and
// the next cursor fit in one model inbox excerpt, including JSON escaping.
const page_size = 5

const max_rowid = 9_223_372_036_854_775_807

fn entry_decoder() {
  use id <- decode.field(0, decode.int)
  use scope <- decode.field(1, decode.string)
  use role <- decode.field(2, decode.string)
  use phase <- decode.field(3, decode.string)
  use parent <- decode.field(4, decode.int)
  decode.success(Entry(id, scope, role, phase, parent))
}

fn entry_json(entry: Entry) -> json.Json {
  json.object([
    #("id", json.int(entry.id)),
    #("scope", json.string(entry.scope)),
    #("role", json.string(entry.role)),
    #("phase", json.string(entry.phase)),
    #("parent", json.int(entry.parent)),
  ])
}

@internal
pub fn page(
  db: store.Db,
  scope: Option(String),
  after: Int,
) -> Result(String, String) {
  case after >= 0 && after <= max_rowid {
    False -> Error("invalid proof directory cursor")
    True -> {
      let scope = case scope {
        None -> sqlight.null()
        Some(scope) -> sqlight.text(scope)
      }
      use rows <- result.try(
        journal.query(
          "SELECT a.id,a.scope,a.role,a.phase,a.parent
           FROM agents AS a JOIN scopes AS s ON s.id=a.scope
           WHERE s.kind='grant' AND s.phase='open'
             AND a.phase IN('waiting','ready','running')
             AND a.id>?1 AND (?2 IS NULL OR a.scope=?2)
           ORDER BY a.id LIMIT ?3",
          db,
          [sqlight.int(after), scope, sqlight.int(page_size + 1)],
          entry_decoder(),
        )
        |> result.replace_error("proof directory unavailable"),
      )
      let #(entries, remaining) = list.split(rows, page_size)
      let cursor = case list.last(entries) {
        Ok(entry) -> entry.id
        Error(_) -> after
      }
      Ok(json.to_string(json.object([
        #("agents", json.array(entries, entry_json)),
        #("cursor", json.int(cursor)),
        #("more", json.bool(remaining != [])),
      ])))
    }
  }
}
