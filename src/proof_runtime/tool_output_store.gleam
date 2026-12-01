//// Host-owned result custody. No paths come from the policy or model.
import gleam/dynamic/decode
import gleam/option.{type Option, None, Some}
import gleam/result
import proof_runtime/generation
import proof_runtime/journal
import proof_runtime/os
import proof_runtime/store
import sqlight

pub opaque type Reservation {
  Reservation(id: String, path: String, attempt: Int)
}

// Include conservative room for the native index, file header and filesystem
// allocation. The native payload limit remains 16 MiB; the aggregate counts
// actual charged file space plus reservations still in flight.
const reserve_bytes = 16_842_752
const scope_bytes = 134_217_728
const generation_bytes = 536_870_912

pub fn init(db: store.Db, scratch_root: Option(String)) -> Result(Option(String), String) {
  case scratch_root {
    None -> Ok(None)
    Some(scratch) -> {
      let root = scratch <> "/.tool-output-v1"
      use _ <- result.try(os.mkdir_private(root))
      use _ <- result.try(journal.exec(
        "CREATE TABLE IF NOT EXISTS tool_output_results(
           id TEXT PRIMARY KEY, attempt INTEGER NOT NULL UNIQUE REFERENCES attempts(id),
           scope TEXT NOT NULL REFERENCES scopes(id), agent INTEGER NOT NULL REFERENCES agents(id),
           pin TEXT NOT NULL REFERENCES proof_inputs(pin), bytes INTEGER NOT NULL CHECK(bytes>0),
           ready INTEGER NOT NULL DEFAULT 0 CHECK(ready IN (0,1))
         ); CREATE INDEX IF NOT EXISTS tool_output_scope ON tool_output_results(scope,bytes)", db,
      ) |> result.replace_error("cannot initialize indexed tool-output custody"))
      // Keep uncertain reservations charged on restart. A stopped Worker
      // alone is not proof that its native capture subprocess has exited.
      Ok(Some(root))
    }
  }
}

pub fn reserve(db: store.Db, root: String, claim: store.Claim) -> Result(Option(Reservation), String) {
  let id = fresh_id() <> fresh_id()
  let a = claim.agent
  use rows <- result.try(journal.query(
    "INSERT INTO tool_output_results(id,attempt,scope,agent,pin,bytes)
     SELECT ?1,t.id,s.id,a.id,p.pin,?5 FROM attempts t JOIN agents a ON a.id=t.agent
     JOIN scopes s ON s.id=a.scope JOIN scope_inputs p ON p.scope=s.id
     WHERE t.id=?2 AND a.id=?3 AND s.id=?4 AND t.phase='running' AND t.ended IS NULL
     AND t.lane IN ('cheap','diagnostic','solver','build')
     AND a.role IN ('lead','specialist') AND s.kind='grant' AND s.phase='open'
     AND coalesce((SELECT sum(bytes) FROM tool_output_results WHERE scope=s.id),0)<=?6
     AND coalesce((SELECT sum(bytes) FROM tool_output_results),0)<=?7
     RETURNING id",
    db, [sqlight.text(id), sqlight.int(claim.id), sqlight.int(a.id), sqlight.text(a.scope),
         sqlight.int(reserve_bytes), sqlight.int(scope_bytes - reserve_bytes),
         sqlight.int(generation_bytes - reserve_bytes)],
    decode.field(0, decode.string, decode.success),
  ) |> result.replace_error("cannot reserve private tool-output storage"))
  case rows {
    [same] if same == id -> Ok(Some(Reservation(id, artifact_path(root, id), claim.id)))
    [] -> Ok(None)
    _ -> Error("invalid tool-output reservation")
  }
}

pub fn id(reservation: Reservation) -> String { reservation.id }

pub fn path(reservation: Reservation) -> String { reservation.path }

pub fn charge(reservation: Reservation) -> Result(Int, String) {
  use bytes <- result.try(sealed_charge(reservation.path))
  // Stage an already closed, synced object. Only a matching completed
  // attempt may make the inline reference visible with the policy event.
  case bytes > 0 && bytes <= reserve_bytes {
    True -> Ok(bytes)
    False -> Error("tool output artifact exceeds its reservation")
  }
}

pub fn commit(db: store.Db, reservation: Reservation, bytes: Int) -> Result(Nil, String) {
  case journal.query(
    "UPDATE tool_output_results SET bytes=?3,ready=1 WHERE id=?1 AND attempt=?2 AND ready=0
     AND ?3>0 AND ?3<=bytes AND EXISTS(SELECT 1 FROM attempts t
       WHERE t.id=?2 AND t.agent=tool_output_results.agent AND t.phase='finished' AND t.ended IS NOT NULL)
     RETURNING 1",
    db, [sqlight.text(reservation.id), sqlight.int(reservation.attempt), sqlight.int(bytes)],
    decode.field(0, decode.int, decode.success),
  ) {
    Ok([1]) -> Ok(Nil)
    _ -> Error("tool output has no matching committed terminal attempt")
  }
}

pub fn lookup(db: store.Db, root: String, a: store.Agent, id: String) -> Result(String, String) {
  let denied = "No completed tool output with that ID in this agent's open proof scope."
  case generation.valid_fingerprint(id) {
    False -> Error(denied)
    True -> case journal.query(
      "SELECT 1 FROM tool_output_results r JOIN attempts t ON t.id=r.attempt AND t.agent=r.agent
       JOIN scopes s ON s.id=r.scope JOIN scope_inputs p ON p.scope=s.id AND p.pin=r.pin
       WHERE r.id=? AND r.agent=? AND r.scope=? AND r.ready=1
       AND s.kind='grant' AND s.phase='open' AND t.phase='finished' AND t.ended IS NOT NULL",
      db, [sqlight.text(id), sqlight.int(a.id), sqlight.text(a.scope)],
      decode.field(0, decode.int, decode.success),
    ) {
      Ok([1]) -> Ok(artifact_path(root, id))
      _ -> Error(denied)
    }
  }
}

pub fn discard(db: store.Db, reservation: Reservation) -> Result(Nil, String) {
  case journal.query(
    "SELECT 1 FROM tool_output_results WHERE id=? AND attempt=? AND ready=0", db,
    [sqlight.text(reservation.id), sqlight.int(reservation.attempt)],
    decode.field(0, decode.int, decode.success),
  ) {
    Ok([1]) -> {
      use _ <- result.try(discard_file(reservation.path))
      journal.query(
        "DELETE FROM tool_output_results WHERE id=? AND attempt=? AND ready=0 RETURNING 1", db,
        [sqlight.text(reservation.id), sqlight.int(reservation.attempt)],
        decode.field(0, decode.int, decode.success),
      ) |> result.replace_error("cannot discard unexposed tool-output reservation")
      |> result.map(fn(_) { Nil })
    }
    Ok([]) -> Ok(Nil)
    _ -> Error("cannot identify unexposed tool-output reservation")
  }
}

fn artifact_path(root: String, id: String) -> String { root <> "/" <> id <> ".capture" }

@external(erlang, "proof_generation_ffi", "new_identity")
fn fresh_id() -> String

@external(erlang, "proof_tool_output_ffi", "sealed_charge")
fn sealed_charge(path: String) -> Result(Int, String)

@external(erlang, "proof_tool_output_ffi", "discard")
fn discard_file(path: String) -> Result(Nil, String)
