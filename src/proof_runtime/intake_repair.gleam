//// Manually queued repairs for exact native ordinary publications. Only a
//// successful durable reservation permits a fork write; restart is readback.
import gleam/dynamic/decode
import gleam/int
import gleam/json
import gleam/option.{type Option, None, Some}
import gleam/result
import proof_runtime/generation
import proof_runtime/intake_publish as publisher
import proof_runtime/journal
import proof_runtime/os
import proof_runtime/proof_inputs
import sqlight

pub type Config {
  Config(inputs: proof_inputs.Inputs, evidence_tool: String, evidence_digest: String)
}

pub type Intent {
  Intent(id: Int, pr: Int, checker_run: Int, head: String, blob: String,
    gap: String, lease: String, source: String, digest: String)
}

pub type Pending {
  Pending(intent: Intent, head: String, blob: String)
}

const unavailable = "native repair journal unavailable"
const schema = "
CREATE TABLE IF NOT EXISTS intake_repairs (
 id INTEGER PRIMARY KEY,
 pr INTEGER NOT NULL CHECK(pr>0),
 checker_run INTEGER NOT NULL CHECK(checker_run>0),
 lease TEXT NOT NULL REFERENCES intake_leases(lease),
 gap TEXT NOT NULL,
 old_head TEXT NOT NULL,
 old_blob TEXT NOT NULL,
 source TEXT NOT NULL,
 digest TEXT NOT NULL,
 phase TEXT NOT NULL CHECK(phase IN('queued','checking','checked','push','confirmed','failed')),
 frozen TEXT,
 new_head TEXT,
 new_blob TEXT,
 failure TEXT,
 UNIQUE(pr,checker_run,old_head,digest),
 CHECK(phase NOT IN('checked','push','confirmed') OR frozen IS NOT NULL),
 CHECK((phase IN('push','confirmed'))=(new_head IS NOT NULL AND new_blob IS NOT NULL)),
 CHECK((phase='failed')=(failure IS NOT NULL))
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS intake_one_repair
 ON intake_repairs((1)) WHERE phase IN('queued','checking','checked','push');
CREATE INDEX IF NOT EXISTS intake_repair_history ON intake_repairs(pr,id);
"

pub fn configure(path: String, digest: String) -> Result(Config, String) {
  let error = "invalid bound native repair config"
  use _ <- result.try(require(proof_inputs.valid_path(path) && generation.valid_fingerprint(digest), error))
  use raw <- result.try(read_private(path, 65_536) |> result.replace_error(error))
  use _ <- result.try(require(os.sha256(raw) == digest, error))
  let decoder = {
    use inputs <- decode.field("inputs", proof_inputs.decoder())
    use tool <- decode.field("evidence_tool", decode.string)
    use sha <- decode.field("evidence_sha256", decode.string)
    decode.success(Config(inputs, tool, sha))
  }
  use cfg <- result.try(json.parse(raw, decoder) |> result.replace_error(error))
  use _ <- result.try(proof_inputs.validate(cfg.inputs) |> result.replace_error(error))
  use _ <- result.try(require(proof_inputs.accepted_pin(cfg.inputs.pin)
    && proof_inputs.valid_path(cfg.evidence_tool) && generation.valid_fingerprint(cfg.evidence_digest), error))
  Ok(cfg)
}

pub fn init(db: sqlight.Connection) -> Result(Nil, String) {
  journal.exec(schema, db) |> result.replace_error(unavailable)
}

/// No external effect can occur from checking. An interrupted check does not
/// restart automatically; its frozen evidence remains in the exact directory.
pub fn recover(db: sqlight.Connection) -> Result(Nil, String) {
  journal.exec("UPDATE intake_repairs SET phase='failed',failure='local verification interrupted; no push attempted' WHERE phase='checking'", db)
  |> result.replace_error(unavailable)
}

pub fn abort_unsent(db: sqlight.Connection) -> Result(Nil, String) {
  journal.exec("UPDATE intake_repairs SET phase='failed',failure='trusted STOP; no push attempted'
    WHERE phase IN('queued','checking','checked')", db)
  |> result.replace_error(unavailable)
}

pub fn request(db: sqlight.Connection, publication: publisher.Config,
  pr: Int, run: Int, head: String, blob: String, source: String, digest: String,
) -> Result(Int, String) {
  let error = "expected exact PR, checker run, old head/blob, private source directory and changed SHA-256"
  use _ <- result.try(require(valid_id(pr) && valid_id(run) && proof_inputs.accepted_pin(head)
    && proof_inputs.accepted_pin(blob) && proof_inputs.valid_path(source)
    && generation.valid_fingerprint(digest), error))
  use prior <- result.try(binding(db, publication, pr))
  use _ <- result.try(require(prior.head == head && prior.blob == blob && prior.original.digest != digest, error))
  use rows <- result.try(query(db,
    "INSERT INTO intake_repairs(pr,checker_run,old_head,old_blob,gap,lease,source,digest,phase)
     VALUES(?,?,?,?,?,?,?,?,'queued') RETURNING id",
    [sqlight.int(pr), sqlight.int(run), sqlight.text(head), sqlight.text(blob), sqlight.text(prior.original.gap),
      sqlight.text(prior.original.lease), sqlight.text(source), sqlight.text(digest)], integer()))
  case rows {
    [id] -> Ok(id)
    _ -> Error(unavailable)
  }
}

pub fn binding(db: sqlight.Connection, publication: publisher.Config, pr: Int) -> Result(publisher.RepairBinding, String) {
  use initial <- result.try(publisher.repair_binding(db, publication, pr))
  let decode_row = {
    use frozen <- decode.field(0, decode.string)
    use digest <- decode.field(1, decode.string)
    use head <- decode.field(2, decode.string)
    use blob <- decode.field(3, decode.string)
    decode.success(#(frozen, digest, head, blob))
  }
  use rows <- result.try(query(db,
    "SELECT frozen,digest,new_head,new_blob FROM intake_repairs
     WHERE pr=? AND phase='confirmed' ORDER BY id DESC LIMIT 1", [sqlight.int(pr)], decode_row))
  case rows {
    [] -> Ok(initial)
    [#(frozen, digest, head, blob)] -> {
      let original = publisher.Candidate(..initial.original, path: frozen, digest: digest)
      Ok(publisher.RepairBinding(original, pr, head, blob))
    }
    _ -> Error(unavailable)
  }
}

const intent_columns = "id,pr,checker_run,old_head,old_blob,gap,lease,source,digest"

fn intent_decoder() {
  use id <- decode.field(0, decode.int)
  use pr <- decode.field(1, decode.int)
  use run <- decode.field(2, decode.int)
  use head <- decode.field(3, decode.string)
  use blob <- decode.field(4, decode.string)
  use gap <- decode.field(5, decode.string)
  use lease <- decode.field(6, decode.string)
  use source <- decode.field(7, decode.string)
  use digest <- decode.field(8, decode.string)
  decode.success(Intent(id, pr, run, head, blob, gap, lease, source, digest))
}

pub fn begin_check(db: sqlight.Connection) -> Result(Option(Intent), String) {
  query(db, "UPDATE intake_repairs SET phase='checking' WHERE phase='queued' RETURNING " <> intent_columns,
    [], intent_decoder()) |> result.try(only)
}

pub fn mark_checked(db: sqlight.Connection, id: Int, path: String) -> Result(Nil, String) {
  transition(db, "UPDATE intake_repairs SET phase='checked',frozen=? WHERE id=? AND phase='checking' RETURNING id",
    [sqlight.text(path), sqlight.int(id)])
}

pub fn checked(db: sqlight.Connection) -> Result(Option(#(Intent, String)), String) {
  let decoder = {
    use intent <- decode.then(intent_decoder())
    use path <- decode.field(9, decode.string)
    decode.success(#(intent, path))
  }
  query(db, "SELECT " <> intent_columns <> ",frozen FROM intake_repairs WHERE phase='checked'", [], decoder)
  |> result.try(only)
}

pub fn reserve(db: sqlight.Connection, id: Int, head: String, blob: String) -> Result(Nil, String) {
  transition(db, "UPDATE intake_repairs SET phase='push',new_head=?,new_blob=?
    WHERE id=? AND phase='checked' AND old_head!=? AND old_blob!=? RETURNING id",
    [sqlight.text(head), sqlight.text(blob), sqlight.int(id), sqlight.text(head), sqlight.text(blob)])
}

pub fn pending(db: sqlight.Connection) -> Result(Option(Pending), String) {
  let decoder = {
    use intent <- decode.then(intent_decoder())
    use head <- decode.field(9, decode.string)
    use blob <- decode.field(10, decode.string)
    decode.success(Pending(intent, head, blob))
  }
  query(db, "SELECT " <> intent_columns <> ",new_head,new_blob FROM intake_repairs WHERE phase='push'", [], decoder)
  |> result.try(only)
}

pub fn confirm(db: sqlight.Connection, p: Pending) -> Result(Nil, String) {
  transition(db, "UPDATE intake_repairs SET phase='confirmed' WHERE id=? AND phase='push'
    AND new_head=? AND new_blob=? RETURNING id", [sqlight.int(p.intent.id), sqlight.text(p.head), sqlight.text(p.blob)])
}

/// Failure before reservation is definitive; once push-pending, no caller can
/// clear that fence or obtain a second permit even if the old head still exists.
pub fn fail_before_push(db: sqlight.Connection, id: Int, reason: String) -> Result(Nil, String) {
  query(db,"UPDATE intake_repairs SET phase='failed',failure=? WHERE id=? AND phase IN('checking','checked') RETURNING id",
    [sqlight.text(reason),sqlight.int(id)],integer()) |> result.map(fn(_) { Nil })
}

pub fn status(db: sqlight.Connection, pr: Int) -> Result(json.Json, String) {
  use _ <- result.try(require(valid_id(pr), "expected exact PR number"))
  let decoder = {
    use id <- decode.field(0, decode.int)
    use run <- decode.field(1, decode.int)
    use phase <- decode.field(2, decode.string)
    use prior <- decode.field(3, decode.string)
    use head <- decode.field(4, decode.optional(decode.string))
    use blob <- decode.field(5, decode.optional(decode.string))
    use digest <- decode.field(6, decode.string)
    use failure <- decode.field(7, decode.optional(decode.string))
    decode.success(json.object([
      #("id", json.int(id)), #("run", json.int(run)), #("phase", json.string(phase)),
      #("prior_head", json.string(prior)), #("head", json.nullable(head, json.string)),
      #("blob", json.nullable(blob, json.string)), #("digest", json.string(digest)),
      #("failure", json.nullable(failure, json.string)),
    ]))
  }
  query(db, "SELECT id,checker_run,phase,old_head,new_head,new_blob,digest,failure FROM intake_repairs
    WHERE pr=? ORDER BY id DESC LIMIT 32", [sqlight.int(pr)], decoder)
  |> result.map(json.preprocessed_array)
}

pub fn matches(item: Intent, prior: publisher.RepairBinding) -> Bool {
  item.pr == prior.number && item.head == prior.head && item.blob == prior.blob
    && item.lease == prior.original.lease && item.gap == prior.original.gap
}

pub fn freeze_root(root: String, id: Int) -> Result(String, String) {
  use _ <- result.try(os.mkdir_private(root <> "/candidates"))
  Ok(root <> "/candidates/" <> int.to_string(id))
}

pub fn prove_rejection(config: Config, item: Intent, prior: publisher.RepairBinding, path: String, statement: String) -> Result(Nil, String) {
  let payload = json.object([
    #("run", json.int(item.checker_run)), #("pr", json.int(item.pr)),
    #("head", json.string(item.head)), #("blob", json.string(item.blob)),
    #("gap", json.string(item.gap)), #("path", json.string(path)),
    #("digest", json.string(prior.original.digest)), #("statement_sha256", json.string(os.sha256(statement))),
  ]) |> json.to_string
  evidence(config.evidence_tool, config.evidence_digest, payload)
}

pub fn require_open(config: Config, gap: String) -> Result(Nil, String) {
  step(config.evidence_tool, config.evidence_digest, gap)
}

fn integer() { decode.field(0, decode.int, decode.success) }

fn query(db, sql, args, decoder) {
  journal.query(sql, db, args, decoder) |> result.replace_error(unavailable)
}

fn only(rows) {
  case rows {
    [] -> Ok(None)
    [one] -> Ok(Some(one))
    _ -> Error(unavailable)
  }
}

fn transition(db, sql, args) {
  use rows <- result.try(query(db, sql, args, integer()))
  require(list_is_single(rows), "repair transition does not match the exact prior phase")
}

fn list_is_single(rows) { case rows { [_] -> True _ -> False } }
fn valid_id(id) { id > 0 && id < 1_000_000_000_000_000_000 }
fn require(condition, reason) { case condition { True -> Ok(Nil) False -> Error(reason) } }

@external(erlang, "proof_os_ffi", "read_private")
fn read_private(path: String, limit: Int) -> Result(String, String)

@external(erlang, "proof_repair_ffi", "evidence")
fn evidence(executable: String, digest: String, request: String) -> Result(Nil, String)

@external(erlang, "proof_repair_ffi", "step")
fn step(executable: String, digest: String, gap: String) -> Result(Nil, String)
