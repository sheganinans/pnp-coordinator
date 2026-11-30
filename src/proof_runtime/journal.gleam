import gleam/dynamic/decode.{type Decoder, type Dynamic}
import gleam/list
import gleam/result
import sqlight

/// SQL runs on the dispatcher, including finalizing each query's statement.
/// Killing a policy process does not stop a SQLite dirty NIF it has started.
@external(erlang, "proof_reload_ffi", "on_owner")
fn on_owner(run: fn() -> a) -> a

@internal
pub fn exec(
  sql: String,
  on connection: sqlight.Connection,
) -> Result(Nil, sqlight.Error) {
  on_owner(fn() { sqlight.exec(sql, connection) })
}

@internal
pub fn query(
  sql: String,
  on connection: sqlight.Connection,
  with arguments: List(sqlight.Value),
  expecting decoder: Decoder(t),
) -> Result(List(t), sqlight.Error) {
  use rows <- result.try(on_owner(fn() {
    query_rows(sql, connection, arguments)
  }))
  list.try_map(rows, fn(row) { decode.run(row, decoder) })
  |> result.replace_error(sqlight.SqlightError(
    code: sqlight.GenericError,
    message: "cannot decode SQLite journal rows",
    offset: -1,
  ))
}

// The pinned SQLight Erlang backend finishes the query and finalizes its
// statement before returning. Decode on the caller, not on the dispatcher.
@external(erlang, "sqlight_ffi", "query")
fn query_rows(
  sql: String,
  connection: sqlight.Connection,
  arguments: List(sqlight.Value),
) -> Result(List(Dynamic), sqlight.Error)

/// Run a journal operation atomically, under the policy event when one is open.
@internal
pub fn transaction(
  db: sqlight.Connection,
  run: fn() -> Result(a, String),
) -> Result(a, String) {
  use _ <- result.try(exec_savepoint(
    db,
    "SAVEPOINT journal_transaction",
    "cannot begin SQLite journal transaction",
  ))
  let outcome = {
    use value <- result.try(run())
    use _ <- result.try(exec_savepoint(
      db,
      "RELEASE SAVEPOINT journal_transaction",
      "cannot commit SQLite journal transaction",
    ))
    Ok(value)
  }
  case outcome {
    Ok(_) -> outcome
    Error(_) ->
      case
        exec(
          "ROLLBACK TO SAVEPOINT journal_transaction; RELEASE SAVEPOINT journal_transaction",
          db,
        )
      {
        Ok(Nil) -> outcome
        // Returning an ordinary operation error could let the owner continue
        // with a partially applied operation or an open savepoint.
        Error(_) -> panic as "cannot recover SQLite journal transaction"
      }
  }
}

/// The dispatcher and the guarded policy must never use the DB concurrently.
@internal
pub fn begin_event(db: sqlight.Connection) -> Result(Nil, String) {
  exec_savepoint(db, "SAVEPOINT policy_event", "cannot begin SQLite policy event")
}

@internal
pub fn commit_event(db: sqlight.Connection) -> Result(Nil, String) {
  exec_savepoint(
    db,
    "RELEASE SAVEPOINT policy_event",
    "cannot commit SQLite policy event",
  )
}

/// Abort only after the policy has stopped using this connection. Rolling back
/// to the outer savepoint also discards any inner savepoints it left open.
@internal
pub fn abort_event(db: sqlight.Connection) -> Result(Nil, String) {
  exec_savepoint(
    db,
    "ROLLBACK TO SAVEPOINT policy_event; RELEASE SAVEPOINT policy_event",
    "cannot abort SQLite policy event",
  )
}

fn exec_savepoint(
  db: sqlight.Connection,
  sql: String,
  error: String,
) -> Result(Nil, String) {
  exec(sql, db) |> result.replace_error(error)
}
