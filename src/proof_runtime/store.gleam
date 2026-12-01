import gleam/dynamic/decode
import gleam/int
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string
import gleam/uri
import proof_runtime/generation
import proof_runtime/journal
import proof_runtime/model
import proof_runtime/os
import proof_runtime/proof_memory
import proof_runtime/sandbox
import sqlight

pub type Db =
  sqlight.Connection

pub type Agent {
  Agent(
    id: Int,
    scope: String,
    parent: Int,
    role: String,
    prompt: String,
    phase: String,
    lane: String,
    action: String,
    turns: Int,
    since: Int,
  )
}

pub type Grant {
  Grant(module_name: String, statement: String, file: String)
}

/// A journal snapshot of a locally kernel-checked candidate, not publication
/// authority or a receipt from the upstream checker.
pub type Candidate {
  Candidate(
    scope: String,
    path: String,
    digest: String,
    pin: String,
    statement: String,
    module_name: String,
    file: String,
    freeze_attempt: Int,
    verify_attempt: Int,
  )
}

pub type PromptItem {
  PromptItem(assistant: Bool, body: String)
}

pub type Claim {
  Claim(
    id: Int,
    agent: Agent,
    context: List(PromptItem),
    at: Int,
    account: Option(Int),
  )
}

const schema = "
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=1500;
CREATE TABLE IF NOT EXISTS scopes(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, phase TEXT NOT NULL DEFAULT 'open',
  module TEXT NOT NULL DEFAULT '', statement TEXT NOT NULL DEFAULT '', file TEXT NOT NULL DEFAULT '');
INSERT INTO scopes(id,kind,phase)
  SELECT '@runtime','runtime','closed' WHERE NOT EXISTS(
    SELECT 1 FROM scopes WHERE id='@runtime' AND kind='runtime' AND phase='closed');
CREATE TABLE IF NOT EXISTS proof_inputs(
  pin TEXT PRIMARY KEY, descriptor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS scope_inputs(
  scope TEXT NOT NULL PRIMARY KEY REFERENCES scopes(id),
  pin TEXT NOT NULL REFERENCES proof_inputs(pin));
CREATE TABLE IF NOT EXISTS agents(
  id INTEGER PRIMARY KEY, scope TEXT NOT NULL REFERENCES scopes(id), parent INTEGER NOT NULL,
  role TEXT NOT NULL, prompt TEXT NOT NULL, phase TEXT NOT NULL, lane TEXT NOT NULL DEFAULT 'model',
  action TEXT NOT NULL DEFAULT '', turns INTEGER NOT NULL DEFAULT 0, since INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS runnable ON agents(phase,lane,since,id);
CREATE TABLE IF NOT EXISTS inbox(
  id INTEGER PRIMARY KEY, recipient INTEGER NOT NULL REFERENCES agents(id), sender INTEGER NOT NULL,
  body TEXT NOT NULL, seen INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS mailbox ON inbox(recipient,id);
CREATE INDEX IF NOT EXISTS inbox_pending ON inbox(recipient,id) WHERE seen=0;
CREATE TABLE IF NOT EXISTS prompt_items(
  seq INTEGER PRIMARY KEY, agent INTEGER NOT NULL REFERENCES agents(id),
  inbox_id INTEGER UNIQUE REFERENCES inbox(id), body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS prompt_history ON prompt_items(agent,seq);
CREATE TABLE IF NOT EXISTS attempts(
  id INTEGER PRIMARY KEY, agent INTEGER NOT NULL REFERENCES agents(id), lane TEXT NOT NULL,
  phase TEXT NOT NULL, started INTEGER NOT NULL, ended INTEGER);
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY, scope TEXT NOT NULL REFERENCES scopes(id), agent INTEGER NOT NULL,
  at INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
  queue_ms INTEGER, run_ms INTEGER, peak_kib INTEGER, input_tokens INTEGER, output_tokens INTEGER);
CREATE INDEX IF NOT EXISTS timeline ON events(scope,seq);
CREATE INDEX IF NOT EXISTS attempt_events ON events(attempt,kind) WHERE attempt>0;
CREATE TEMP TABLE IF NOT EXISTS runtime_tool_observations(
  attempt INTEGER PRIMARY KEY, agent INTEGER NOT NULL, scope TEXT NOT NULL,
  lane TEXT NOT NULL CHECK(lane IN ('cheap','diagnostic','solver','build')),
  code TEXT NOT NULL CHECK(code IN ('deadline','output_limit','runtime_refused')));
CREATE TABLE IF NOT EXISTS model_metrics(
  attempt INTEGER PRIMARY KEY REFERENCES attempts(id),
  cached_input_tokens INTEGER, cache_write_tokens INTEGER, first_token_ms INTEGER);
CREATE TABLE IF NOT EXISTS model_service_tiers(
  attempt INTEGER PRIMARY KEY REFERENCES attempts(id),
  requested TEXT NOT NULL, readback TEXT);
CREATE TABLE IF NOT EXISTS candidates(
  scope TEXT NOT NULL REFERENCES scopes(id), digest TEXT NOT NULL, filename TEXT NOT NULL,
  attempt INTEGER NOT NULL REFERENCES attempts(id), state TEXT NOT NULL,
  PRIMARY KEY(scope,digest));
CREATE INDEX IF NOT EXISTS candidate_attempts ON candidates(attempt,scope,digest);
CREATE TABLE IF NOT EXISTS provider_route(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  account INTEGER NOT NULL CHECK(account>0));
CREATE TABLE IF NOT EXISTS provider_holds(
  account INTEGER PRIMARY KEY CHECK(account>0), held_until INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS model_bindings(
  agent INTEGER PRIMARY KEY REFERENCES agents(id),
  account INTEGER NOT NULL CHECK(account>0));
CREATE TABLE IF NOT EXISTS agent_model_profiles(
  agent INTEGER PRIMARY KEY REFERENCES agents(id),
  model TEXT NOT NULL, reasoning TEXT NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS ordinary_proof_memory(
  scope TEXT NOT NULL PRIMARY KEY REFERENCES scopes(id),
  lead INTEGER NOT NULL UNIQUE REFERENCES agents(id),
  native_prompt TEXT NOT NULL,
  live INTEGER NOT NULL CHECK(live IN (0,1)),
  checkpoint TEXT CHECK(length(CAST(checkpoint AS BLOB))<=3200),
  reoffer TEXT CHECK(length(CAST(reoffer AS BLOB))<=4096),
  settled_at INTEGER,
  settled_seq INTEGER,
  lead_finished INTEGER NOT NULL DEFAULT 0,
  local_check TEXT NOT NULL DEFAULT 'no_recorded_result'
) STRICT;
CREATE INDEX IF NOT EXISTS ordinary_proof_settled
  ON ordinary_proof_memory(native_prompt,live,settled_at DESC,settled_seq DESC)
  WHERE settled_at IS NOT NULL;
"

pub fn open(path: String) -> Result(Db, String) {
  use db <- result.try(
    sqlight.open(path)
    |> result.map_error(fn(_) { "cannot open SQLite journal" }),
  )
  use _ <- result.try(
    journal.exec(schema, db)
    |> result.map_error(fn(_) { "cannot initialize SQLite journal" }),
  )
  recover(db)
  Ok(db)
}

fn query(db, sql, values, decoder) {
  // Unexpected database failure stops the owner. A restart fences incomplete attempts.
  let assert Ok(rows) = journal.query(sql, db, values, decoder)
  rows
}

fn execute(db, sql, values) {
  query(db, sql, values, decode.dynamic)
  Nil
}

fn row_int() {
  use value <- decode.field(0, decode.int)
  decode.success(value)
}

fn row_text() {
  use value <- decode.field(0, decode.string)
  decode.success(value)
}

@internal
pub fn provider_route(db: Db) -> Option(Int) {
  case query(db, "SELECT account FROM provider_route", [], row_int()) {
    [id] -> Some(id)
    _ -> None
  }
}

@internal
pub fn save_provider_route(db: Db, account: Int) -> Nil {
  execute(
    db,
    "INSERT INTO provider_route(singleton,account) VALUES(1,?)
     ON CONFLICT(singleton) DO UPDATE SET account=excluded.account
     WHERE account<>excluded.account",
    [sqlight.int(account)],
  )
}

@internal
pub fn provider_hold(db: Db, account: Int) -> Int {
  case
    query(
      db,
      "SELECT held_until FROM provider_holds WHERE account=?",
      [sqlight.int(account)],
      row_int(),
    )
  {
    [until] -> until
    _ -> 0
  }
}

@internal
pub fn hold_provider(db: Db, account: Int, until: Int) -> Nil {
  execute(
    db,
    "INSERT INTO provider_holds(account,held_until) VALUES(?,?)
     ON CONFLICT(account) DO UPDATE SET held_until=max(held_until,excluded.held_until)",
    [sqlight.int(account), sqlight.int(until)],
  )
}

fn agent_decoder() {
  use id <- decode.field(0, decode.int)
  use scope <- decode.field(1, decode.string)
  use parent <- decode.field(2, decode.int)
  use role <- decode.field(3, decode.string)
  use prompt <- decode.field(4, decode.string)
  use phase <- decode.field(5, decode.string)
  use lane <- decode.field(6, decode.string)
  use action <- decode.field(7, decode.string)
  use turns <- decode.field(8, decode.int)
  use since <- decode.field(9, decode.int)
  decode.success(Agent(
    id,
    scope,
    parent,
    role,
    prompt,
    phase,
    lane,
    action,
    turns,
    since,
  ))
}

const columns = "id,scope,parent,role,prompt,phase,lane,action,turns,since"

fn valid_id(id: Int) -> Bool {
  id > 0 && id <= 9_223_372_036_854_775_807
}

pub fn agent(db: Db, id: Int) -> Result(Agent, String) {
  case
    query(
      db,
      "SELECT " <> columns <> " FROM agents WHERE id=?",
      [sqlight.int(id)],
      agent_decoder(),
    )
  {
    [record] -> Ok(record)
    _ -> Error("agent not found")
  }
}

pub fn grant(db: Db, scope: String) -> Result(Grant, String) {
  let decoder = {
    use mod <- decode.field(0, decode.string)
    use statement <- decode.field(1, decode.string)
    use file <- decode.field(2, decode.string)
    decode.success(Grant(mod, statement, file))
  }
  case
    query(
      db,
      "SELECT module,statement,file FROM scopes WHERE id=? AND kind='grant' AND phase='open'",
      [sqlight.text(scope)],
      decoder,
    )
  {
    [value] -> Ok(value)
    _ -> Error("grant is not open")
  }
}

pub fn workspace_open(db: Db, scope: String) -> Bool {
  query(
    db,
    "SELECT 1 FROM scopes WHERE id=? AND kind IN('grant','research') AND phase='open'",
    [sqlight.text(scope)],
    row_int(),
  )
  == [1]
}

/// Register the verified bootstrap input only if all pinned scopes already have bindings.
pub fn initialize_proof_inputs(
  db: Db,
  pin: String,
  descriptor: String,
) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    case
      query(
        db,
        "SELECT 1 FROM scopes
         LEFT JOIN scope_inputs ON scope_inputs.scope=scopes.id
         LEFT JOIN proof_inputs ON proof_inputs.pin=scope_inputs.pin
         WHERE scopes.kind IN('grant','research') AND proof_inputs.pin IS NULL
         LIMIT 1",
        [],
        row_int(),
      )
    {
      [] -> insert_proof_input(db, pin, descriptor)
      _ -> Error("grant or research scope has no proof input")
    }
  })
}

pub fn register_proof_input(
  db: Db,
  pin: String,
  descriptor: String,
) -> Result(Nil, String) {
  journal.transaction(db, fn() { insert_proof_input(db, pin, descriptor) })
}

fn insert_proof_input(db, pin, descriptor) {
  let key = sqlight.text(pin)
  case
    query(
      db,
      "INSERT INTO proof_inputs(pin,descriptor) VALUES(?,?)
       ON CONFLICT(pin) DO NOTHING RETURNING 1",
      [key, sqlight.text(descriptor)],
      row_int(),
    )
  {
    [1] -> Ok(Nil)
    _ -> {
      case query(db, "SELECT descriptor FROM proof_inputs WHERE pin=?", [key], row_text()) {
        [existing] if existing == descriptor -> Ok(Nil)
        _ -> Error("proof pin already has a different descriptor")
      }
    }
  }
}

@internal
pub fn has_proof_pin(db: Db, pin: String) -> Bool {
  query(db, "SELECT 1 FROM proof_inputs WHERE pin=?", [sqlight.text(pin)], row_int()) == [1]
}

pub fn proof_input(db: Db, scope: String) -> Result(#(String, String), String) {
  let decoder = {
    use pin <- decode.field(0, decode.string)
    use descriptor <- decode.field(1, decode.string)
    decode.success(#(pin, descriptor))
  }
  case
    query(
      db,
      "SELECT proof_inputs.pin,descriptor FROM scopes
       JOIN scope_inputs ON scope_inputs.scope=scopes.id
       JOIN proof_inputs ON proof_inputs.pin=scope_inputs.pin
       WHERE scopes.id=? AND kind IN('grant','research') AND phase='open'",
      [sqlight.text(scope)],
      decoder,
    )
  {
    [value] -> Ok(value)
    _ -> Error("no proof input for open grant or research scope")
  }
}

pub fn queued_candidate(
  db: Db,
  scope: String,
) -> Result(#(String, String), String) {
  // Count queued records before validating the binding, so a malformed row
  // cannot hide an ambiguous queue.
  let decoder = {
    use filename <- decode.field(0, decode.string)
    use digest <- decode.field(1, decode.string)
    use attempt <- decode.field(2, decode.int)
    use owned <- decode.field(3, decode.int)
    decode.success(#(filename, digest, attempt, owned))
  }
  case
    query(
      db,
      "SELECT c.filename,c.digest,c.attempt,EXISTS(
        SELECT 1 FROM attempts JOIN agents ON agents.id=attempts.agent
        WHERE attempts.id=c.attempt AND agents.scope=c.scope
      ) FROM candidates AS c JOIN scopes AS s ON s.id=c.scope
       WHERE c.scope=? AND c.state='queued' AND s.kind='grant' AND s.phase='open' LIMIT 2",
      [sqlight.text(scope)],
      decoder,
    )
  {
    [#(filename, digest, attempt, 1)] if attempt > 0 -> {
      let expected = int.to_string(attempt)
      case string.split_once(filename, "/") {
        Ok(#(directory, _)) if directory == expected -> Ok(#(filename, digest))
        _ -> Error("queued candidate does not match its freeze attempt")
      }
    }
    [_] -> Error("queued candidate does not belong to a valid attempt in scope")
    [] -> Error("no queued candidate for scope")
    _ -> Error("multiple queued candidates for scope")
  }
}

/// Project the exact completed local kernel check for an open grant. This
/// reads only the journal; `path` is relative to the owner's candidates root.
pub fn checked_candidate(
  db: Db,
  scope: String,
  digest: String,
) -> Result(Candidate, String) {
  use _ <- result.try(case generation.valid_fingerprint(digest) {
    True -> Ok(Nil)
    False -> Error("invalid candidate digest")
  })
  let decoder = {
    use scope <- decode.field(0, decode.string)
    use path <- decode.field(1, decode.string)
    use digest <- decode.field(2, decode.string)
    use pin <- decode.field(3, decode.string)
    use statement <- decode.field(4, decode.string)
    use module_name <- decode.field(5, decode.string)
    use file <- decode.field(6, decode.string)
    use freeze_attempt <- decode.field(7, decode.int)
    use verify_attempt <- decode.field(8, decode.int)
    decode.success(Candidate(
      scope, path, digest, pin, statement, module_name, file, freeze_attempt,
      verify_attempt,
    ))
  }
  // The freeze transition records its digest immediately before completion.
  // The verdict transition records its digest, delivery, and completion in
  // one transaction, in that order. Require the exact sequence, not a loose
  // join of any digest event with any finished verify attempt in this scope.
  case
    query(
      db,
      "SELECT c.scope,c.filename,c.digest,p.pin,s.statement,s.module,s.file,f.id,v.id
       FROM candidates AS c
       JOIN scopes AS s ON s.id=c.scope AND s.kind='grant' AND s.phase='open'
       JOIN scope_inputs AS b ON b.scope=c.scope
       JOIN proof_inputs AS p ON p.pin=b.pin
       JOIN attempts AS f ON f.id=c.attempt AND f.id>0 AND f.lane='freeze'
         AND f.phase='finished' AND f.ended IS NOT NULL
       JOIN agents AS a ON a.id=f.agent AND a.scope=c.scope AND a.role='lead' AND a.parent=0
       JOIN events AS frozen_done ON frozen_done.attempt=f.id
         AND frozen_done.kind='finished' AND frozen_done.detail='candidate frozen'
         AND frozen_done.scope=c.scope AND frozen_done.agent=a.id
       JOIN events AS frozen ON frozen.seq=frozen_done.seq-1 AND frozen.kind='candidate_frozen'
         AND frozen.scope=c.scope AND frozen.agent=a.id AND frozen.detail=c.digest
         AND frozen.attempt IN (0,f.id)
       JOIN events AS verdict ON verdict.scope=c.scope AND verdict.agent=a.id
         AND verdict.kind='candidate_kernel_checked' AND verdict.detail=c.digest
         AND verdict.seq>frozen_done.seq
       JOIN events AS delivery ON delivery.seq=verdict.seq+1 AND delivery.kind='message'
         AND delivery.scope=c.scope AND delivery.agent=a.id AND delivery.detail='from 0'
       JOIN events AS verified ON verified.seq=delivery.seq+1 AND verified.kind='finished'
         AND verified.scope=c.scope AND verified.agent=a.id AND verified.detail='kernel_checked'
       JOIN attempts AS v ON v.id=verified.attempt AND v.id>f.id AND v.agent=a.id
         AND v.lane='verify' AND v.phase='finished' AND v.ended IS NOT NULL
       WHERE c.scope=? AND c.digest=? AND c.state='kernel_checked'
         AND c.filename=CAST(f.id AS TEXT) || '/' || s.file
         AND verdict.attempt IN (0,v.id)
       LIMIT 2",
      [sqlight.text(scope), sqlight.text(digest)],
      decoder,
    )
  {
    [candidate] ->
      case
        generation.identifier(candidate.file)
        && string.ends_with(candidate.file, ".lean")
      {
        True -> Ok(candidate)
        False -> Error("checked candidate does not match a valid grant filename")
      }
    _ -> Error("no uniquely bound kernel-checked candidate for open grant")
  }
}

/// Select deterministically, then have the normal exact receipt reader
/// validate all freeze and verifier evidence before exposing the candidate.
@internal
pub fn latest_checked_digest(db: Db, scope: String) -> Option(String) {
  case query(
    db,
    "SELECT digest FROM candidates WHERE scope=? AND state='kernel_checked'
     ORDER BY attempt DESC,digest LIMIT 1",
    [sqlight.text(scope)],
    row_text(),
  ) {
    [digest] -> Some(digest)
    _ -> None
  }
}

/// Read the owner-only terminal receipt made by `Done`. Ignore messages,
/// checker events and specialists' reports as sources of release decisions.
@internal
pub fn lead_finish(db: Db, scope: String, lead: Int) -> Option(String) {
  let bodies = query(
    db,
    "SELECT (SELECT i.body FROM inbox AS i WHERE i.recipient=a.id
       AND i.sender=a.id ORDER BY i.id DESC LIMIT 1)
     FROM agents AS a
     JOIN scopes AS s ON s.id=a.scope AND s.kind='grant' AND s.phase='open'
     JOIN events AS e ON e.scope=a.scope AND e.agent=a.id
       AND e.kind='agent_done' AND e.detail='lead'
     JOIN events AS f ON f.seq=e.seq+1 AND f.scope=a.scope AND f.agent=a.id
       AND f.kind='finished' AND f.detail='done'
     JOIN attempts AS t ON t.id=f.attempt AND t.agent=a.id
       AND t.lane='control' AND t.phase='finished' AND t.ended IS NOT NULL
     WHERE a.scope=? AND a.id=? AND a.parent=0 AND a.role='lead' AND a.phase='done'
     ORDER BY e.seq DESC LIMIT 1",
    [sqlight.text(scope), sqlight.int(lead)],
    decode.field(0, decode.optional(decode.string), decode.success),
  )
  case bodies {
    [Some("Resolution requested: " <> reason)] -> case valid_ordinary_finish(reason) {
      True -> Some(reason)
      False -> None
    }
    _ -> None
  }
}

@internal
pub const ordinary_finish_reasons = [
  "hypothesis_too_weak", "missing_lemma", "statement_seems_false",
  "does_not_elaborate", "out_of_time", "other",
]

pub fn valid_ordinary_finish(reason: String) -> Bool {
  list.contains(ordinary_finish_reasons, reason)
}

@internal
pub fn ordinary_lead(agent: Agent) -> Bool {
  agent.role == "lead" && agent.parent == 0 && ordinary_scope(agent.scope)
}

@internal
pub fn ordinary_scope(scope: String) -> Bool {
  string.starts_with(scope, "lease-")
    && generation.valid_fingerprint(string.drop_start(scope, 6))
}

fn event(db, scope, id, kind, detail) {
  execute(
    db,
    "INSERT INTO events(scope,agent,at,kind,detail) VALUES(?,?,?,?,?)",
    [
      sqlight.text(scope),
      sqlight.int(id),
      sqlight.int(os.millis()),
      sqlight.text(kind),
      sqlight.text(detail),
    ],
  )
}

fn attempt_event(db, a: Agent, attempt, at, kind, detail) {
  execute(
    db,
    "INSERT INTO events(scope,agent,at,kind,detail,attempt) VALUES(?,?,?,?,?,?)",
    [
      sqlight.text(a.scope),
      sqlight.int(a.id),
      sqlight.int(at),
      sqlight.text(kind),
      sqlight.text(detail),
      sqlight.int(attempt),
    ],
  )
}

fn insert_agent(db, scope, parent, role, prompt, phase) {
  let assert [id] =
    query(
      db,
      "INSERT INTO agents(scope,parent,role,prompt,phase,since) VALUES(?,?,?,?,?,?) RETURNING id",
      [
        sqlight.text(scope),
        sqlight.int(parent),
        sqlight.text(role),
        sqlight.text(prompt),
        sqlight.text(phase),
        sqlight.int(os.millis()),
      ],
      row_int(),
    )
  event(db, scope, id, "agent_created", role)
  id
}

pub fn start(
  db: Db,
  id: String,
  spec: Grant,
  prompt: String,
  pin: String,
) -> Result(Int, String) {
  start_grant(db, id, spec, prompt, pin, None)
}

/// Only the authorized native start passes an exact, undecorated binding.
/// Missing or ambiguous retained evidence never rejects the grant.
@internal
pub fn start_ordinary(
  db: Db,
  id: String,
  spec: Grant,
  prompt: String,
  pin: String,
  binding: proof_memory.Binding,
  retained_journals: List(String),
) -> Result(Int, String) {
  let memory = case ordinary_scope(id)
    && string.byte_size(binding.native_prompt) > 0
    && string.byte_size(binding.native_prompt) <= 20_000 {
    True -> Some(#(binding, retained_journals))
    False -> None
  }
  start_grant(db, id, spec, prompt, pin, memory)
}

fn start_grant(db, id, spec: Grant, prompt, pin, memory) {
  journal.transaction(db, fn() {
    case
      query(
        db,
        "INSERT INTO scopes(id,kind,module,statement,file) VALUES(?,'grant',?,?,?) ON CONFLICT DO NOTHING RETURNING id",
        [
          sqlight.text(id),
          sqlight.text(spec.module_name),
          sqlight.text(spec.statement),
          sqlight.text(spec.file),
        ],
        row_text(),
      )
    {
      [_] -> {
        use _ <- result.try(bind_scope_pin(db, id, pin))
        let lead = insert_agent(db, id, 0, "lead", prompt, "ready")
        case memory {
          Some(#(binding, retained)) ->
            initialize_ordinary_memory(db, id, lead, spec, pin, binding, retained)
          None -> Nil
        }
        Ok(lead)
      }
      _ -> Error("grant generation already exists")
    }
  })
}

fn initialize_ordinary_memory(db, id, lead, spec: Grant, pin, binding: proof_memory.Binding, retained) {
  let matching = [
    sqlight.text(binding.native_prompt),
    sqlight.bool(binding.live),
    sqlight.text(spec.module_name),
    sqlight.text(spec.statement),
    sqlight.text(spec.file),
    sqlight.text(id),
    sqlight.text(pin),
  ]
  let prior = {
    use local <- result.try(latest_settled(db, matching))
    // Deduplicate defensively; paths come from the validated managed registry,
    // never from the desk or a model. Keep lookup independent of handoff writes.
    use others <- result.try(list.try_map(
      list.unique(list.take(retained, 8)),
      fn(path) { retained_settled(path, matching) },
    ))
    Ok(latest_unambiguous([local, ..others]))
  } |> result.unwrap(None)
  let rendered = case prior {
    Some(summary) -> sqlight.text(proof_memory.reoffer_section(summary))
    None -> sqlight.null()
  }
  let _ = journal.query(
    "INSERT INTO ordinary_proof_memory(scope,lead,native_prompt,live,reoffer)
     VALUES(?,?,?,?,?)",
    db,
    [sqlight.text(id), sqlight.int(lead), sqlight.text(binding.native_prompt),
      sqlight.bool(binding.live), rendered],
    decode.dynamic,
  )
  Nil
}

fn latest_settled(db, matching) {
  use rows <- result.try(journal.query(
    "SELECT m.settled_at,m.lead_finished,m.local_check,i.pin=?7,
       CASE WHEN length(CAST(m.checkpoint AS BLOB))<=?8 THEN m.checkpoint END
     FROM ordinary_proof_memory AS m
     JOIN scopes AS s ON s.id=m.scope
     JOIN scope_inputs AS i ON i.scope=m.scope
     WHERE m.native_prompt=?1 COLLATE BINARY AND m.live=?2
       AND s.module=?3 COLLATE BINARY AND s.statement=?4 COLLATE BINARY
       AND s.file=?5 COLLATE BINARY AND m.scope<>?6
       AND m.settled_at IS NOT NULL AND s.kind='grant' AND s.phase='resolved'
     ORDER BY m.settled_at DESC,m.settled_seq DESC LIMIT 1",
    db,
    list.append(matching, [sqlight.int(proof_memory.checkpoint_storage_limit)]),
    {
      use at <- decode.field(0, decode.int)
      use finished <- decode.field(1, sqlight.decode_bool())
      use verifier <- decode.field(2, decode.string)
      use same_pin <- decode.field(3, sqlight.decode_bool())
      use body <- decode.field(4, decode.optional(decode.string))
      let checkpoint = option.then(body, fn(body) {
        proof_memory.decode_checkpoint(body) |> result.map(Some) |> result.unwrap(None)
      })
      let verdict = case verifier {
        "kernel_checked" | "rejected" | "infrastructure_fault" | "uncertain" ->
          verifier
        _ -> "no_recorded_result"
      }
      decode.success(proof_memory.Reoffer(at, finished, verdict, same_pin, checkpoint))
    },
  ))
  case rows {
    [summary] -> Ok(Some(summary))
    _ -> Ok(None)
  }
}

fn retained_settled(path: String, matching) {
  let filename = "file:" <> uri.percent_encode(path) <> "?mode=ro"
  use db <- result.try(sqlight.open(filename))
  let lookup = {
    use _ <- result.try(journal.exec("PRAGMA busy_timeout=0; PRAGMA query_only=ON;", db))
    use tables <- result.try(journal.query(
      "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='ordinary_proof_memory'",
      db,
      [],
      row_int(),
    ))
    case tables {
      [1] -> latest_settled(db, matching)
      // An older runtime which never recorded memory cannot contribute a row.
      _ -> Ok(None)
    }
  }
  case sqlight.close(db) {
    Ok(_) -> lookup
    Error(error) -> Error(error)
  }
}

fn latest_unambiguous(summaries: List(Option(proof_memory.Reoffer))) {
  let #(_, winner) = list.fold(summaries, #(-1, None), fn(best, next) {
    case next {
      Some(summary) if summary.settled_at > best.0 -> #(summary.settled_at, next)
      Some(summary) if summary.settled_at == best.0 -> #(best.0, None)
      _ -> best
    }
  })
  // Journal sequence numbers do not order closures across generations.
  winner
}

fn bind_scope_pin(db, scope, pin) {
  case
    query(
      db,
      "INSERT INTO scope_inputs(scope,pin)
       SELECT ?,pin FROM proof_inputs WHERE pin=? RETURNING 1",
      [sqlight.text(scope), sqlight.text(pin)],
      row_int(),
    )
  {
    [1] -> Ok(Nil)
    _ -> Error("proof pin is not registered")
  }
}

/// Called inside the owning journal transaction; the scope, pin, lead and
/// model profile must commit with the caller's admission or timer receipt.
@internal
pub fn start_research(db, scope, owner, prompt, pin, profile) {
  case
    query(
      db,
      "INSERT INTO scopes(id,kind) VALUES(?,'research') ON CONFLICT DO NOTHING RETURNING 1",
      [sqlight.text(scope)],
      row_int(),
    )
  {
    [1] -> {
      use _ <- result.try(bind_scope_pin(db, scope, pin))
      let lead = insert_agent(db, scope, owner, "research_lead", prompt, "ready")
      use _ <- result.try(assign_profile(db, lead, owner, profile))
      Ok(lead)
    }
    _ -> Error("research generation already exists")
  }
}

/// Task profiles pin at launch. An operator may change a persistent peer's
/// setting for later turns; proof agents always use their generation default.
@internal
pub fn model_profile(db: Db, agent: Int) -> Result(Option(model.Profile), String) {
  let decode_profile = {
    use id <- decode.field(0, decode.string)
    use effort <- decode.field(1, decode.string)
    decode.success(model.Profile(id, effort))
  }
  use rows <- result.try(journal.query(
    "SELECT model,reasoning FROM agent_model_profiles WHERE agent=?",
    db, [sqlight.int(agent)], decode_profile,
  ) |> result.replace_error("cannot read the agent's model profile"))
  case rows {
    [] -> Ok(None)
    [profile] -> case model.valid(profile) {
      True -> Ok(Some(profile))
      False -> Error("invalid stored agent model profile")
    }
    _ -> Error("ambiguous stored agent model profile")
  }
}

@internal
pub fn set_persistent_profile(
  db: Db,
  agent: Int,
  profile: Option(model.Profile),
) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    use _ <- result.try(case query(
      db,
      "SELECT a.id FROM agents AS a JOIN scopes AS s ON s.id=a.scope
       WHERE a.id=? AND a.role='persistent' AND a.parent=0 AND s.kind='persistent'
         AND s.phase='open'",
      [sqlight.int(agent)], row_int(),
    ) {
      [_] -> Ok(Nil)
      _ -> Error("persistent peer not found")
    })
    let #(sql, args) = case profile {
      Some(value) -> #(
        "INSERT INTO agent_model_profiles(agent,model,reasoning) VALUES(?,?,?)
         ON CONFLICT(agent) DO UPDATE SET model=excluded.model, reasoning=excluded.reasoning",
        [sqlight.int(agent), sqlight.text(value.id), sqlight.text(value.reasoning)],
      )
      None -> #(
        "DELETE FROM agent_model_profiles WHERE agent=?",
        [sqlight.int(agent)],
      )
    }
    journal.query(sql, db, args, row_int())
    |> result.replace_error("could not set persistent peer profile")
    |> result.map(fn(_) { Nil })
  })
}

fn assign_profile(db, child, parent, profile: Option(model.Profile)) {
  case profile {
    None -> journal.query(
      "INSERT INTO agent_model_profiles(agent,model,reasoning)
       SELECT ?,model,reasoning FROM agent_model_profiles WHERE agent=? RETURNING agent",
      db, [sqlight.int(child), sqlight.int(parent)], row_int(),
    )
    Some(profile) -> journal.query(
      "INSERT INTO agent_model_profiles VALUES(?,?,?) RETURNING agent",
      db, [sqlight.int(child), sqlight.text(profile.id), sqlight.text(profile.reasoning)], row_int(),
    )
  }
  |> result.map(fn(_) { Nil })
  |> result.replace_error("cannot bind the agent's model profile")
}

pub fn persistent(db: Db, name: String, prompt: String) -> Result(Int, String) {
  let scope = "persistent:" <> name
  journal.transaction(db, fn() {
    case
      query(
        db,
        "INSERT INTO scopes(id,kind) VALUES(?,'persistent') ON CONFLICT DO NOTHING RETURNING id",
        [sqlight.text(scope)],
        row_text(),
      )
    {
      [_] -> Ok(insert_agent(db, scope, 0, "persistent", prompt, "waiting"))
      _ -> Error("persistent agent already exists")
    }
  })
}

const pending_mail = "FROM inbox WHERE recipient=?1 AND seen=0 ORDER BY id LIMIT 16"

// Charge each excerpt against its JSON string encoding, including the sender
// prefix. Leave room for the truncation marker and, at most, 32 role envelopes.
// Even the unchecked 320-codepoint fallback fits (6 encoded bytes/codepoint).
const append_prompt_items = ",
  excerpts AS (
    SELECT inbox_id,prefix,length(CAST(body AS BLOB)) AS bytes,substr(body,1,1200) AS head
    FROM incoming
  )
  INSERT INTO prompt_items(agent,inbox_id,body)
  SELECT ?1,inbox_id,
    CASE
      WHEN length(CAST(json_quote(prefix || head) AS BLOB))<=1984 THEN
        prefix || head || CASE WHEN bytes>length(CAST(head AS BLOB)) THEN ' [truncated]' ELSE '' END
      WHEN length(CAST(json_quote(prefix || substr(head,1,640)) AS BLOB))<=1984 THEN
        prefix || substr(head,1,640) || ' [truncated]'
      ELSE prefix || substr(head,1,320) || ' [truncated]'
    END
  FROM excerpts ORDER BY inbox_id"

fn prompt_item_decoder() {
  use assistant <- decode.field(0, decode.int)
  use body <- decode.field(1, decode.string)
  decode.success(PromptItem(assistant == 1, body))
}

/// Read the suffix separately from trimmed history. The reoffer is frozen
/// at start; a checkpoint only changes when this grant's lead records one.
@internal
pub fn proof_context(db: Db, lead: Agent) -> List(PromptItem) {
  case ordinary_lead(lead) {
    False -> []
    True -> {
      let rows = journal.query(
        "SELECT m.reoffer,m.checkpoint FROM ordinary_proof_memory AS m
         JOIN scopes AS s ON s.id=m.scope
         WHERE m.scope=? AND m.lead=? AND m.settled_at IS NULL
           AND s.kind='grant' AND s.phase='open'",
        db,
        [sqlight.text(lead.scope), sqlight.int(lead.id)],
        {
          use reoffer <- decode.field(0, decode.optional(decode.string))
          use checkpoint <- decode.field(1, decode.optional(decode.string))
          decode.success(#(reoffer, checkpoint))
        },
      )
      case rows {
        Ok([#(reoffer, checkpoint)]) -> {
          let latest = case checkpoint {
            Some(body) -> [PromptItem(False, proof_memory.checkpoint_section(body))]
            None -> []
          }
          case reoffer {
            Some(body) -> [PromptItem(False, body), ..latest]
            None -> latest
          }
        }
        _ -> []
      }
    }
  }
}

fn admit_inbox(db, a: Agent, attempt, now) {
  let recipient = sqlight.int(a.id)
  let count_sql = "SELECT (SELECT count(*) FROM prompt_items WHERE agent=?1) +
    (SELECT count(*) FROM (SELECT id " <> pending_mail <> "))"
  let assert [projected] = query(db, count_sql, [recipient], row_int())
  // Compact at a turn boundary, before admitting mail, so no newly seen
  // message can be trimmed before appearing in the model's context. Reserve
  // one slot for this turn's confirmed action.
  case projected + 1 > 32 {
    True -> {
      execute(
        db,
        "DELETE FROM prompt_items WHERE seq IN(
          SELECT seq FROM prompt_items WHERE agent=? ORDER BY seq DESC LIMIT -1 OFFSET 12
        )",
        [recipient],
      )
      attempt_event(db, a, attempt, now, "context_compacted", "")
    }
    False -> Nil
  }
  let append_mail_sql = "WITH incoming(inbox_id,prefix,body) AS (
    SELECT id,'From ' || sender || ': ',body " <> pending_mail <> ")" <> append_prompt_items
  execute(db, append_mail_sql, [recipient])
  execute(
    db,
    "UPDATE inbox SET seen=1 WHERE id IN(SELECT id " <> pending_mail <> ")",
    [recipient],
  )
  query(
    db,
    "SELECT inbox_id IS NULL,body FROM prompt_items WHERE agent=? ORDER BY seq",
    [recipient],
    prompt_item_decoder(),
  )
}

fn append_action(db, a: Agent, action: String) -> Nil {
  execute(
    db,
    "WITH incoming(inbox_id,prefix,body) AS (SELECT NULL,'',?2)"
      <> append_prompt_items,
    [sqlight.int(a.id), sqlight.text(action)],
  )
}

pub fn act(
  db: Db,
  id: Int,
  lane: String,
  action: String,
) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    case
      query(
        db,
        "UPDATE agents SET lane=?,action=?,phase='ready',since=? WHERE id=? AND lane='model' AND phase IN('ready','waiting') RETURNING id",
        [
          sqlight.text(lane),
          sqlight.text(action),
          sqlight.int(os.millis()),
          sqlight.int(id),
        ],
        row_int(),
      )
    {
      [_] -> {
        // An explicit manual turn acknowledges the operator's current inbox.
        execute(db, "UPDATE inbox SET seen=1 WHERE recipient=?", [
          sqlight.int(id),
        ])
        Ok(Nil)
      }
      _ -> Error("agent is not ready for an operator turn")
    }
  })
}

pub fn next(db: Db, lane: String) -> Result(Claim, String) {
  let sql =
    "SELECT " <> columns <> " FROM agents WHERE phase='ready' AND lane=?1
    AND (?1<>'model' OR NOT EXISTS(SELECT 1 FROM model_bindings WHERE agent=agents.id))
    ORDER BY since,id LIMIT 1"
  journal.transaction(db, fn() {
    case query(db, sql, [sqlight.text(lane)], agent_decoder()) {
      [a] -> Ok(claim_agent(db, a, None, os.millis()))
      _ -> Error("empty")
    }
  })
}

pub fn next_model(
  db: Db,
  default: Option(Int),
  eligible: List(Int),
) -> Result(Claim, String) {
  case eligible {
    [] -> Error("empty")
    _ -> {
      let allowed = json.array(eligible, json.int) |> json.to_string
      let default = case default {
        Some(id) -> sqlight.int(id)
        None -> sqlight.null()
      }
      let decoder = {
        use a <- decode.then(agent_decoder())
        use account <- decode.field(10, decode.int)
        decode.success(#(a, account))
      }
      let sql = "SELECT " <> columns <> ",coalesce(binding.account,?1)
             FROM agents LEFT JOIN model_bindings AS binding ON binding.agent=agents.id
             WHERE phase='ready' AND lane='model'
             AND coalesce(binding.account,?1) IN (
               SELECT allowed.value FROM json_each(?2) AS allowed
               LEFT JOIN provider_holds AS held ON held.account=allowed.value
               WHERE allowed.value>0 AND coalesce(held.held_until,0)<=?3
             )
             ORDER BY since,id LIMIT 1"
      journal.transaction(db, fn() {
        let now = os.millis()
        let inputs = [default, sqlight.text(allowed), sqlight.int(now)]
        case query(db, sql, inputs, decoder) {
          [#(a, account)] -> Ok(claim_agent(db, a, Some(account), now))
          _ -> Error("empty")
        }
      })
    }
  }
}

fn claim_agent(db, a: Agent, account: Option(Int), now: Int) -> Claim {
  execute(
    db,
    "UPDATE agents SET phase='running',turns=turns+(lane='model') WHERE id=?",
    [sqlight.int(a.id)],
  )
  let assert [id] =
    query(
      db,
      "INSERT INTO attempts(agent,lane,phase,started) VALUES(?,?,'running',?) RETURNING id",
      [sqlight.int(a.id), sqlight.text(a.lane), sqlight.int(now)],
      row_int(),
    )
  execute(
    db,
    "INSERT INTO events(scope,agent,at,kind,detail,attempt,queue_ms) VALUES(?,?,?,'started',?,?,max(0,?))",
    [
      sqlight.text(a.scope),
      sqlight.int(a.id),
      sqlight.int(now),
      sqlight.text(a.lane),
      sqlight.int(id),
      sqlight.int(now - a.since),
    ],
  )
  case account {
    Some(account) -> {
      execute(
        db,
        "INSERT INTO model_bindings(agent,account) VALUES(?,?) ON CONFLICT(agent) DO NOTHING",
        [sqlight.int(a.id), sqlight.int(account)],
      )
      attempt_event(
        db,
        a,
        id,
        now,
        "model_account",
        "attempt " <> int.to_string(id) <> " account " <> int.to_string(account),
      )
    }
    None -> Nil
  }
  let context = case a.lane {
    "model" -> admit_inbox(db, a, id, now)
    _ -> []
  }
  Claim(id, a, context, now, account)
}

pub type Transition {
  Ready(lane: String, action: String)
  QueueCheckpoint(action: String)
  Checkpoint(value: proof_memory.Checkpoint)
  Reply(body: String)
  LoopActivation(Result(String, String))
  Park
  PersistentReport(body: String)
  Done(body: String)
  Failed(reason: String)
  Uncertain(reason: String)
  Delegate(prompt: String, profile: Option(model.Profile))
  StartResearch(prompt: String, pin: String, profile: Option(model.Profile))
  Deliver(target: Int, text: String)
  Frozen(file: String, digest: String)
  Verdict(digest: String, verdict: String, body: String)
}

/// Durable model-attempt observations contain only an allowlisted code.
pub type ModelDiagnostic {
  BrokerCredentialPreflight
  BrokerCredentialRefresh
  ProviderPreflight
  ProviderHttpStatus
  ProviderHttpProtocol
  ProviderTransport
  ProviderTimeout
  ProviderQuota
  ProviderIdleTimeout
  ProviderTotalTimeout
  ProviderResponseVerification
  StreamVerification
  StreamIncomplete
  StreamIdentityMismatch
  PostTerminalOutput
  ActionSchemaRejected
  ActionSchemaUnsupported
  UnclassifiedProviderFailure
  MalformedAction
  ActionStructureRejected
  ActionRoleRejected
  ActionPolicyRejected
  ActionRejected
  ModelWorkerUnavailable
  ModelWorkerExited
}

pub const model_diagnostic_kind = "native_provider_diagnostic_v1"

fn model_diagnostic_code(diagnostic: ModelDiagnostic) -> String {
  case diagnostic {
    BrokerCredentialPreflight -> "broker_credential_preflight"
    BrokerCredentialRefresh -> "broker_credential_refresh"
    ProviderPreflight -> "provider_preflight"
    ProviderHttpStatus -> "http_status"
    ProviderHttpProtocol -> "http_protocol"
    ProviderTransport -> "transport"
    ProviderTimeout -> "timeout"
    ProviderQuota -> "quota"
    ProviderIdleTimeout -> "idle_timeout"
    ProviderTotalTimeout -> "total_timeout"
    ProviderResponseVerification -> "response_verification"
    StreamVerification -> "stream_verification"
    StreamIncomplete -> "stream_incomplete"
    StreamIdentityMismatch -> "stream_identity_mismatch"
    PostTerminalOutput -> "post_terminal_output"
    ActionSchemaRejected -> "action_schema_rejected"
    ActionSchemaUnsupported -> "action_schema_unsupported"
    UnclassifiedProviderFailure -> "unclassified_provider_failure"
    MalformedAction -> "malformed_action"
    ActionStructureRejected -> "action_structure_rejected"
    ActionRoleRejected -> "action_role_rejected"
    ActionPolicyRejected -> "action_policy_rejected"
    ActionRejected -> "action_rejected"
    ModelWorkerUnavailable -> "model_worker_unavailable"
    ModelWorkerExited -> "model_worker_exited"
  }
}

pub type ToolDiagnostic {
  ExecutorLimited(sandbox.ExecutorLimit)
  RuntimeRefused
}

pub const tool_diagnostic_kind = "native_tool_diagnostic_v1"

fn tool_diagnostic_code(diagnostic: ToolDiagnostic) -> String {
  case diagnostic {
    ExecutorLimited(sandbox.Deadline) -> "deadline"
    ExecutorLimited(sandbox.OutputLimit) -> "output_limit"
    RuntimeRefused -> "runtime_refused"
  }
}

/// The host stages this only inside its policy-event savepoint. The
/// connection-local observation is never a durable fact by itself.
@internal
pub fn stage_tool_diagnostic(db: Db, claim: Claim, diagnostic: ToolDiagnostic) -> Nil {
  let a = claim.agent
  execute(
    db,
    "INSERT INTO temp.runtime_tool_observations(attempt,agent,scope,lane,code)
     SELECT t.id,a.id,a.scope,t.lane,? FROM attempts t
     JOIN agents a ON a.id=t.agent JOIN scopes s ON s.id=a.scope
     WHERE t.id=? AND a.id=? AND a.scope=? AND t.lane=?
       AND t.lane IN ('cheap','diagnostic','solver','build')
       AND t.phase='running' AND a.phase='running' AND a.lane=t.lane
       AND s.phase='open'",
    [
      sqlight.text(tool_diagnostic_code(diagnostic)),
      sqlight.int(claim.id),
      sqlight.int(a.id),
      sqlight.text(a.scope),
      sqlight.text(a.lane),
    ],
  )
}

/// A policy that does not complete the exact tool reply must not leave an
/// observation behind for a later dispatch or worker-down completion.
@internal
pub fn discard_tool_diagnostic(db: Db, attempt: Int) -> Nil {
  execute(db, "DELETE FROM temp.runtime_tool_observations WHERE attempt=?", [
    sqlight.int(attempt),
  ])
}

fn take_tool_diagnostic(db: Db, claim: Claim, transition: Transition) -> Option(String) {
  let a = claim.agent
  case a.lane, transition {
    "cheap", Reply(_) | "diagnostic", Reply(_) | "solver", Reply(_) | "build", Reply(_) ->
      case query(
        db,
        "DELETE FROM temp.runtime_tool_observations
         WHERE attempt=? AND agent=? AND scope=? AND lane=? RETURNING code",
        [
          sqlight.int(claim.id),
          sqlight.int(a.id),
          sqlight.text(a.scope),
          sqlight.text(a.lane),
        ],
        row_text(),
      ) {
        [code] -> Some(code)
        _ -> None
      }
    _, _ -> None
  }
}

/// A request and the server's raw terminal echo, not billing attribution.
pub type ServiceTier {
  ServiceTier(requested: String, readback: Option(String))
}

pub type Metrics {
  Metrics(
    run_ms: Int,
    peak_kib: Int,
    input_tokens: Int,
    output_tokens: Int,
    cached_input_tokens: Int,
    cache_write_tokens: Int,
    first_token_ms: Int,
    service_tier: Option(ServiceTier),
  )
}

fn metric(n: Int) -> sqlight.Value {
  case n < 0 {
    True -> sqlight.null()
    False -> sqlight.int(n)
  }
}

@internal
pub fn reload_pending(db: Db, claim: Claim) -> Bool {
  control_pending(db, claim, True)
}

fn control_pending(db, claim: Claim, persistent_root: Bool) -> Bool {
  let a = claim.agent
  let root_only = case persistent_root {
    True -> 1
    False -> 0
  }
  valid_id(claim.id)
  && valid_id(a.id)
  && query(
    db,
    "SELECT 1 FROM attempts t JOIN agents a ON a.id=t.agent
     JOIN scopes s ON s.id=a.scope
     WHERE t.id=? AND a.id=? AND a.scope=?
       AND t.lane='control' AND t.phase='running' AND a.phase='running'
       AND a.lane='control' AND s.phase='open'
       AND (?=0 OR (a.parent=0 AND a.role='persistent' AND s.kind='persistent'))",
    [
      sqlight.int(claim.id),
      sqlight.int(a.id),
      sqlight.text(a.scope),
      sqlight.int(root_only),
    ],
    row_int(),
  )
  == [1]
}

fn finish_attempt(db, claim: Claim, now: Int) -> Result(Nil, String) {
  case
    query(
      db,
      "UPDATE attempts SET phase='finished',ended=?
       WHERE id=? AND agent=? AND phase='running'
       AND EXISTS(SELECT 1 FROM agents WHERE id=attempts.agent AND scope=?)
       RETURNING id",
      [
        sqlight.int(now),
        sqlight.int(claim.id),
        sqlight.int(claim.agent.id),
        sqlight.text(claim.agent.scope),
      ],
      row_int(),
    )
  {
    [_] -> Ok(Nil)
    _ -> Error("attempt was not running")
  }
}

fn authorize_transition(db, claim: Claim, transition: Transition) {
  case transition {
    StartResearch(_, _, profile) ->
      case control_pending(db, claim, True) {
        True -> validate_profile(profile)
        False -> Error("starting research requires an open persistent root's control attempt")
      }
    Delegate(_, Some(profile)) ->
      case query(
        db,
        "SELECT 1 FROM scopes WHERE id=? AND kind IN ('persistent','research') AND phase='open'",
        [sqlight.text(claim.agent.scope)], row_int(),
      ) {
        [1] -> validate_profile(Some(profile))
        _ -> Error("proof grants use the generation model")
      }
    Frozen(_, _) | Verdict(_, _, _) ->
      case query(
        db,
        "SELECT 1 FROM scopes WHERE id=? AND kind='grant' AND phase='open'",
        [sqlight.text(claim.agent.scope)],
        row_int(),
      ) {
        [1] -> Ok(Nil)
        _ -> Error("grant is not open")
      }
    _ -> Ok(Nil)
  }
}

fn validate_profile(profile) {
  case profile {
    Some(profile) -> case model.valid(profile) {
      True -> Ok(Nil)
      False -> Error("invalid agent model profile")
    }
    None -> Ok(Nil)
  }
}

pub fn complete(
  db: Db,
  claim: Claim,
  transition: Transition,
  metrics: Metrics,
) -> Result(Nil, String) {
  complete_observed(db, claim, transition, metrics, None)
}

@internal
pub fn complete_observed(
  db: Db,
  claim: Claim,
  transition: Transition,
  metrics: Metrics,
  diagnostic: Option(ModelDiagnostic),
) -> Result(Nil, String) {
  let a = claim.agent
  journal.transaction(db, fn() {
    use _ <- result.try(authorize_transition(db, claim, transition))
    let now = os.millis()
    use _ <- result.try(finish_attempt(db, claim, now))
    use detail <- result.try(apply_transition(db, a, claim.id, transition))
    let tool_diagnostic = take_tool_diagnostic(db, claim, transition)
    let finished_at = case tool_diagnostic {
      Some(_) -> now
      None -> os.millis()
    }
    execute(
      db,
      "INSERT INTO events(scope,agent,at,kind,detail,attempt,run_ms,peak_kib,input_tokens,output_tokens) VALUES(?,?,?,'finished',?,?,?,?,?,?)",
      [
        sqlight.text(a.scope),
        sqlight.int(a.id),
        sqlight.int(finished_at),
        sqlight.text(detail),
        sqlight.int(claim.id),
        metric(metrics.run_ms),
        metric(metrics.peak_kib),
        metric(metrics.input_tokens),
        metric(metrics.output_tokens),
      ],
    )
    case
      metrics.cached_input_tokens >= 0
      || metrics.cache_write_tokens >= 0
      || metrics.first_token_ms >= 0
    {
      True ->
        execute(
          db,
          "INSERT INTO model_metrics(attempt,cached_input_tokens,cache_write_tokens,first_token_ms) VALUES(?,?,?,?)",
          [
            sqlight.int(claim.id),
            metric(metrics.cached_input_tokens),
            metric(metrics.cache_write_tokens),
            metric(metrics.first_token_ms),
          ],
        )
      False -> Nil
    }
    case metrics.service_tier {
      Some(ServiceTier(requested, readback)) ->
        execute(
          db,
          "INSERT INTO model_service_tiers(attempt,requested,readback) VALUES(?,?,?)",
          [
            sqlight.int(claim.id),
            sqlight.text(requested),
            case readback {
              Some(value) -> sqlight.text(value)
              None -> sqlight.null()
            },
          ],
        )
      None -> Nil
    }
    case a.lane, diagnostic {
      "model", Some(code) ->
        attempt_event(db, a, claim.id, os.millis(), model_diagnostic_kind, model_diagnostic_code(code))
      _, _ -> Nil
    }
    case tool_diagnostic {
      Some(code) -> attempt_event(db, a, claim.id, finished_at, tool_diagnostic_kind, code)
      None -> Nil
    }
    Ok(Nil)
  })
}

fn set_agent(db, a: Agent, phase, lane, action) {
  execute(db, "UPDATE agents SET phase=?,lane=?,action=?,since=? WHERE id=?", [
    sqlight.text(phase),
    sqlight.text(lane),
    sqlight.text(action),
    sqlight.int(os.millis()),
    sqlight.int(a.id),
  ])
}

fn record_inbox(db, sender, recipient, scope, body) {
  execute(db, "INSERT INTO inbox(recipient,sender,body) VALUES(?,?,?)", [
    sqlight.int(recipient),
    sqlight.int(sender),
    sqlight.text(body),
  ])
  event(db, scope, recipient, "message", "from " <> int.to_string(sender))
}

fn wake_inbox(db, sender, recipient, scope, body, reset_turns) {
  record_inbox(db, sender, recipient, scope, body)
  case reset_turns {
    True ->
      execute(
        db,
        "UPDATE agents SET turns=0 WHERE id=? AND phase IN('waiting','ready','running')",
        [sqlight.int(recipient)],
      )
    False -> Nil
  }
  execute(
    db,
    "UPDATE agents SET phase='ready',since=? WHERE id=? AND phase='waiting'",
    [sqlight.int(os.millis()), sqlight.int(recipient)],
  )
}

fn inbox(db, sender, to: Agent, body) {
  wake_inbox(
    db,
    sender,
    to.id,
    to.scope,
    body,
    to.role == "persistent" && sender > 0,
  )
}

fn reflect(db, a, text) {
  inbox(db, 0, a, text)
  set_agent(db, a, "ready", "model", "")
}

fn report_to_parent(db, a: Agent, text) {
  case agent(db, a.parent) {
    Ok(to)
      if to.phase == "waiting" || to.phase == "ready" || to.phase == "running"
    -> inbox(db, a.id, to, text)
    _ -> Nil
  }
}

fn park_agent(db, a: Agent) -> String {
  let pending =
    query(
      db,
      "SELECT 1 FROM inbox WHERE recipient=? AND seen=0 LIMIT 1",
      [sqlight.int(a.id)],
      row_int(),
    )
  let phase = case pending {
    [] -> "waiting"
    _ -> "ready"
  }
  set_agent(db, a, phase, "model", "")
  phase
}

fn write_checkpoint(db, a: Agent, attempt, value) {
  case ordinary_lead(a) && a.lane == "control" {
    False -> False
    True -> {
      let written = journal.query(
        "UPDATE ordinary_proof_memory SET checkpoint=?1
         WHERE scope=?2 AND lead=?3 AND settled_at IS NULL
           AND EXISTS(
             SELECT 1 FROM agents AS a
             JOIN scopes AS s ON s.id=a.scope
             JOIN attempts AS t ON t.agent=a.id
             WHERE t.id=?4 AND t.lane='control' AND t.phase='finished'
               AND a.id=?3 AND a.scope=?2 AND a.parent=0 AND a.role='lead'
               AND a.phase='running' AND a.lane='control'
               AND s.kind='grant' AND s.phase='open')
         RETURNING 1",
        db,
        [
          sqlight.text(proof_memory.encode_checkpoint(value)),
          sqlight.text(a.scope),
          sqlight.int(a.id),
          sqlight.int(attempt),
        ],
        row_int(),
      )
      written == Ok([1])
    }
  }
}

fn apply_transition(db, a: Agent, attempt, transition) {
  case transition {
    Ready(lane, action) -> {
      case a.lane {
        "model" -> append_action(db, a, action)
        _ -> Nil
      }
      set_agent(db, a, "ready", lane, action)
      Ok("queued " <> lane)
    }
    QueueCheckpoint(action) -> {
      // The action is only pending in the ordinary control lane, never part
      // of the transcript. On completion only the validated latest row stays.
      set_agent(db, a, "ready", "control", action)
      Ok("queued checkpoint")
    }
    Checkpoint(value) -> {
      case write_checkpoint(db, a, attempt, value) {
        True -> {
          set_agent(db, a, "ready", "model", "")
          Ok("checkpoint stored")
        }
        False -> {
          reflect(db, a, "Checkpoint unavailable: requires the lead of an open, bound native ordinary grant")
          Ok("checkpoint not stored")
        }
      }
    }
    Reply(body) -> {
      reflect(db, a, body)
      Ok("tool reply")
    }
    LoopActivation(outcome) -> {
      let receipt = case outcome {
        Ok(digest) -> "loop loaded sha256=" <> digest
        Error(reason) -> "loop reload refused: " <> reason
      }
      reflect(db, a, receipt)
      Ok(receipt)
    }
    Park -> Ok(park_agent(db, a))
    PersistentReport(body) -> {
      execute(
        db,
        "INSERT INTO inbox(recipient,sender,body,seen) VALUES(?,?,?,1)",
        [sqlight.int(a.id), sqlight.int(a.id), sqlight.text(body)],
      )
      event(db, a.scope, a.id, "persistent_report", "report retained")
      apply_transition(db, a, attempt, Park)
    }
    Done(body) -> {
      set_agent(db, a, "done", "model", "")
      report_to_parent(db, a, body)
      execute(
        db,
        "INSERT INTO inbox(recipient,sender,body,seen) VALUES(?,?,?,1)",
        [sqlight.int(a.id), sqlight.int(a.id), sqlight.text(body)],
      )
      event(db, a.scope, a.id, "agent_done", a.role)
      Ok("done")
    }
    Failed(reason) -> {
      set_agent(db, a, "failed", "model", "")
      report_to_parent(db, a, "Agent failed: " <> reason)
      event(db, a.scope, a.id, "agent_failed", reason)
      Ok("failed")
    }
    Uncertain(reason) -> {
      case a.lane {
        "verify" ->
          execute(
            db,
            "UPDATE candidates SET state='uncertain' WHERE scope=? AND state='queued'",
            [sqlight.text(a.scope)],
          )
        _ -> Nil
      }
      set_agent(db, a, "uncertain", "model", "")
      report_to_parent(db, a, "Agent uncertain: " <> reason)
      event(db, a.scope, a.id, "agent_uncertain", reason)
      Ok("uncertain")
    }
    Delegate(prompt, profile) -> {
      let child = insert_agent(db, a.scope, a.id, "specialist", prompt, "ready")
      use _ <- result.try(assign_profile(db, child, a.id, profile))
      reflect(db, a, "Started specialist " <> int.to_string(child))
      Ok("delegated")
    }
    StartResearch(prompt, pin, profile) -> {
      let scope = "research:" <> int.to_string(attempt)
      use lead <- result.try(start_research(db, scope, a.id, prompt, pin, profile))
      let reply =
        json.object([#("scope", json.string(scope)), #("lead", json.int(lead))])
        |> json.to_string
      apply_transition(db, a, attempt, Reply(reply))
    }
    Deliver(target, text) -> {
      let destination = case valid_id(target) {
        False -> []
        True -> {
          let decoder = {
            use scope <- decode.field(0, decode.string)
            use mailbox <- decode.field(1, sqlight.decode_bool())
            decode.success(#(scope, mailbox))
          }
          query(
            db,
            "SELECT recipient.scope, destination.kind='persistent' AND recipient.role='persistent'
             FROM agents AS recipient JOIN scopes AS destination ON destination.id=recipient.scope
             WHERE recipient.id=? AND recipient.phase IN('waiting','ready','running')
               AND destination.phase='open'
               AND (
                 recipient.scope=?
                 OR (destination.kind='persistent' AND recipient.role='persistent' AND recipient.parent=0)
                 OR (EXISTS(
                   SELECT 1 FROM agents AS sender JOIN scopes AS origin ON origin.id=sender.scope
                   WHERE sender.id=? AND origin.phase='open' AND (
                     (sender.parent=0 AND sender.role='persistent' AND origin.kind='persistent')
                     OR (sender.role='research_lead' AND origin.kind='research'
                         AND origin.id GLOB 'research:timer:*')
                   )
                 ) AND destination.kind IN ('grant','research'))
               )",
            [sqlight.int(target), sqlight.text(a.scope), sqlight.int(a.id)],
            decoder,
          )
        }
      }
      case destination {
        [#(scope, mailbox)] -> {
          wake_inbox(db, a.id, target, scope, text, mailbox && a.id > 0)
          reflect(db, a, "Message delivered to " <> int.to_string(target))
        }
        _ -> reflect(db, a, "Recipient is not available for direct messages")
      }
      Ok("send")
    }
    Frozen(file, digest) -> {
      let inserted =
        query(
          db,
          "INSERT INTO candidates(scope,digest,filename,attempt,state) VALUES(?,?,?,?,'queued') ON CONFLICT DO NOTHING RETURNING digest",
          [
            sqlight.text(a.scope),
            sqlight.text(digest),
            sqlight.text(file),
            sqlight.int(attempt),
          ],
          row_text(),
        )
      case inserted {
        [_] -> {
          set_agent(db, a, "ready", "verify", "")
          event(db, a.scope, a.id, "candidate_frozen", digest)
          Ok("candidate frozen")
        }
        _ -> {
          reflect(
            db,
            a,
            "Those candidate bytes were already queued or verified",
          )
          Ok("duplicate candidate")
        }
      }
    }
    Verdict(digest, verdict, body) -> {
      execute(db, "UPDATE candidates SET state=? WHERE scope=? AND digest=?", [
        sqlight.text(verdict),
        sqlight.text(a.scope),
        sqlight.text(digest),
      ])
      event(db, a.scope, a.id, "candidate_" <> verdict, digest)
      reflect(db, a, body)
      Ok(verdict)
    }
  }
}

/// Deliver an untrusted observation inside the caller's journal transaction.
@internal
pub fn deliver_observation(
  db: Db,
  scope: String,
  body: String,
) -> Result(Nil, String) {
  let decoder = {
    use id <- decode.field(0, decode.int)
    use active <- decode.field(1, sqlight.decode_bool())
    decode.success(#(id, active))
  }
  case
    query(
      db,
      "SELECT id,phase IN('waiting','ready','running') FROM agents
       WHERE scope=? AND parent=0 AND role='persistent' AND EXISTS(
         SELECT 1 FROM scopes WHERE id=agents.scope AND kind='persistent' AND phase='open'
       ) LIMIT 2",
      [sqlight.text(scope)],
      decoder,
    )
  {
    [#(id, True)] -> {
      wake_inbox(db, 0, id, scope, body, True)
      Ok(Nil)
    }
    _ -> Error("GitHub observation supervisor is not available")
  }
}

pub fn send(db: Db, receiver: Int, text: String) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    case agent(db, receiver) {
      Ok(to)
        if to.phase == "waiting" || to.phase == "ready" || to.phase == "running"
      -> {
        wake_inbox(db, 0, to.id, to.scope, text, to.role == "persistent")
        Ok(Nil)
      }
      _ -> Error("agent is not available")
    }
  })
}

pub fn resolve(db: Db, scope: String, reason: String) -> Result(Nil, String) {
  journal.transaction(db, fn() {
    use _ <- result.try(fence_scope(db, scope, "grant"))
    execute(
      db,
      "UPDATE candidates SET state='cancelled' WHERE scope=? AND state='queued'",
      [sqlight.text(scope)],
    )
    event(db, scope, 0, "grant_resolved", reason)
    case ordinary_scope(scope) {
      True -> settle_ordinary_memory(db, scope)
      False -> Nil
    }
    Ok(Nil)
  })
}

fn settle_ordinary_memory(db, scope) {
  let _ = journal.query(
    "UPDATE ordinary_proof_memory AS m SET
       (settled_at,settled_seq) = (
         SELECT at,seq FROM events WHERE seq=last_insert_rowid()
           AND scope=m.scope AND agent=0 AND kind='grant_resolved'),
       reoffer=NULL,
       lead_finished=EXISTS(
         SELECT 1 FROM agents AS a
         JOIN events AS e ON e.scope=a.scope AND e.agent=a.id
         JOIN attempts AS t ON t.id=e.attempt AND t.agent=a.id
         WHERE a.id=m.lead AND a.phase='done'
           AND t.lane='control' AND t.phase='finished'
           AND e.kind='finished' AND e.detail='done'),
       local_check=coalesce((
         SELECT e.detail FROM events AS e
         JOIN attempts AS t ON t.id=e.attempt AND t.agent=e.agent
         WHERE e.scope=m.scope AND e.agent=m.lead AND e.kind='finished'
           AND t.lane='verify' AND t.phase='finished'
           AND e.detail IN ('kernel_checked','rejected','infrastructure_fault','uncertain')
         ORDER BY e.seq DESC LIMIT 1),'no_recorded_result')
     WHERE scope=? AND settled_at IS NULL",
    db,
    [sqlight.text(scope)],
    decode.dynamic,
  )
  Nil
}

/// Commit research resolution, the requester's completion, and the owner's
/// receipt together. The caller may cancel hosted workers after commit.
pub fn close_research(
  db: Db,
  requester: Option(Claim),
  lead: Int,
  report: String,
) -> Result(String, String) {
  case valid_id(lead) {
    False -> Error("invalid research lead ID")
    True ->
      journal.transaction(db, fn() {
        use #(scope, owner, owner_scope) <- result.try(research_owner(db, lead))
        use #(sender, outcome) <- result.try(finish_research_request(
          db, requester, lead, scope, owner, owner_scope,
        ))
        use _ <- result.try(fence_scope(db, scope, "research"))
        event(db, scope, sender, "research_resolved", outcome)
        let receipt =
          json.object([
            #("scope", json.string(scope)),
            #("lead", json.int(lead)),
            #("outcome", json.string(outcome)),
            #("report", json.string(report)),
          ])
          |> json.to_string
        wake_inbox(db, sender, owner, owner_scope, receipt, True)
        Ok(scope)
      })
  }
}

fn research_owner(db, lead) {
  let decoder = {
    use scope <- decode.field(0, decode.string)
    use owner <- decode.field(1, decode.int)
    use owner_scope <- decode.field(2, decode.string)
    decode.success(#(scope, owner, owner_scope))
  }
  case
    query(
      db,
      "SELECT root.scope,owner.id,owner.scope
       FROM agents AS root JOIN scopes AS tree ON tree.id=root.scope
       JOIN agents AS owner ON owner.id=root.parent
       JOIN scopes AS mailbox ON mailbox.id=owner.scope
       WHERE root.id=? AND root.role='research_lead'
         AND tree.kind='research' AND tree.phase='open'
         AND owner.parent=0 AND owner.role='persistent'
         AND mailbox.kind='persistent' AND mailbox.phase='open'",
      [sqlight.int(lead)],
      decoder,
    )
  {
    [ownership] -> Ok(ownership)
    _ -> Error("research lead is not open")
  }
}

fn finish_research_request(db, requester: Option(Claim), lead, scope, owner, owner_scope) {
  case requester {
    None -> Ok(#(0, "cancelled"))
    Some(claim) -> {
      let a = claim.agent
      let finishing = a.id == lead && a.scope == scope
      let cancelling = a.id == owner && a.scope == owner_scope
      case { finishing || cancelling } && control_pending(db, claim, False) {
        False -> Error("research resolution requires the lead or owning peer's running control attempt")
        True -> {
          let now = os.millis()
          use _ <- result.try(finish_attempt(db, claim, now))
          let #(outcome, detail) = case finishing {
            True -> {
              set_agent(db, a, "done", "model", "")
              event(db, scope, lead, "agent_done", "research_lead")
              #("finished", "done")
            }
            False -> #("cancelled", park_agent(db, a))
          }
          attempt_event(db, a, claim.id, now, "finished", detail)
          Ok(#(a.id, outcome))
        }
      }
    }
  }
}

fn fence_scope(db, scope, kind) {
  let key = sqlight.text(scope)
  case
    query(
      db,
      "UPDATE scopes SET phase='resolved' WHERE id=? AND kind=? AND phase='open' RETURNING 1",
      [key, sqlight.text(kind)],
      row_int(),
    )
  {
    [1] -> {
      execute(
        db,
        "UPDATE attempts SET phase='cancelled',ended=? WHERE phase='running' AND agent IN(SELECT id FROM agents WHERE scope=?)",
        [sqlight.int(os.millis()), key],
      )
      execute(
        db,
        "UPDATE agents SET phase='cancelled' WHERE scope=? AND phase IN('ready','running','waiting')",
        [key],
      )
      Ok(Nil)
    }
    _ -> Error(kind <> " not open")
  }
}

pub fn note(
  db: Db,
  scope: String,
  id: Int,
  kind: String,
  detail: String,
) -> Nil {
  event(db, scope, id, kind, detail)
}

fn recover_discussions(db, at) {
  let decoder = {
    use id <- decode.field(0, decode.int)
    use scope <- decode.field(1, decode.string)
    decode.success(#(id, scope))
  }
  let resumed =
    query(
      db,
      "UPDATE agents SET phase='ready',lane='model',action='',turns=0,since=?
       WHERE phase='running' AND lane='discussion' AND parent=0 AND role='persistent'
       AND EXISTS(SELECT 1 FROM scopes WHERE id=agents.scope AND kind='persistent' AND phase='open')
       AND EXISTS(SELECT 1 FROM attempts WHERE agent=agents.id AND lane='discussion' AND phase='running')
       RETURNING id,scope",
      [at],
      decoder,
    )
  list.each(resumed, fn(root) {
    let #(id, scope) = root
    record_inbox(
      db,
      0,
      id,
      scope,
      "Discussion attempt interrupted; inspect pending write before sending again.",
    )
  })
}

fn recover(db: Db) {
  let assert Ok(Nil) =
    journal.transaction(db, fn() {
      let at = sqlight.int(os.millis())
      execute(
        db,
        "INSERT INTO events(scope,agent,at,kind,detail,attempt) SELECT agents.scope,agents.id,?,'uncertain',attempts.lane,attempts.id FROM attempts JOIN agents ON agents.id=attempts.agent WHERE attempts.phase='running'",
        [at],
      )
      // Resume only the model, never the interrupted Discussion request.
      recover_discussions(db, at)
      // Preserve ambiguity rather than rerunning model commands or OS effects on restart.
      execute(
        db,
        "UPDATE agents SET phase='uncertain' WHERE phase='running'",
        [],
      )
      execute(
        db,
        "UPDATE attempts SET phase='uncertain',ended=? WHERE phase='running'",
        [at],
      )
      execute(
        db,
        "UPDATE candidates SET state='uncertain' WHERE state='queued' AND scope IN(SELECT scope FROM agents WHERE phase='uncertain' AND lane='verify')",
        [],
      )
      Ok(Nil)
    })
  Nil
}

pub fn status(db: Db) -> String {
  let assert [value] =
    query(
      db,
      "SELECT json_object(
    'scopes',(SELECT json_group_array(CASE WHEN kind IN('grant','research') THEN
      json_object('id',id,'kind',kind,'phase',phase,'proof_pin',pin)
      ELSE json_object('id',id,'kind',kind,'phase',phase) END)
      FROM scopes LEFT JOIN scope_inputs ON scope_inputs.scope=scopes.id WHERE phase='open'),
    'agents',(SELECT json_group_array(json_object(
      'id',id,'scope',scope,'parent',parent,'role',role,'phase',phase,'lane',lane,'turns',turns,
      'model_account',(SELECT account FROM model_bindings WHERE agent=agents.id),
      'pending',(SELECT count(*) FROM inbox WHERE recipient=agents.id AND seen=0)
    )) FROM (SELECT * FROM agents WHERE phase IN('ready','waiting','running','uncertain') ORDER BY id DESC LIMIT 200) AS agents),
    'queues',(SELECT json_group_array(json_object('lane',lane,'phase',phase,'count',n)) FROM (SELECT lane,phase,count(*) AS n FROM agents WHERE phase IN('ready','running') GROUP BY lane,phase)))",
      [],
      row_text(),
    )
  value
}

pub fn trace(db: Db, scope: String, after: Int) -> String {
  let assert [value] =
    query(
      db,
      "SELECT json_group_array(json_object(
        'seq',seq,'agent',agent,'at',at,'kind',kind,'detail',detail,'attempt',attempt,
        'queue_ms',queue_ms,'run_ms',run_ms,'peak_kib',peak_kib,
        'input_tokens',input_tokens,'output_tokens',output_tokens,
        'cached_input_tokens',cached_input_tokens,'cache_write_tokens',cache_write_tokens,'first_token_ms',first_token_ms,
        'requested_tier',requested,'tier_readback',readback
      )) FROM (
        SELECT e.*,m.cached_input_tokens,m.cache_write_tokens,m.first_token_ms,t.requested,t.readback
        FROM events AS e
        LEFT JOIN model_metrics AS m ON e.kind='finished' AND m.attempt=e.attempt
        LEFT JOIN model_service_tiers AS t ON e.kind='finished' AND t.attempt=e.attempt
        WHERE e.scope=? AND e.seq>? ORDER BY e.seq LIMIT 100
      )",
      [sqlight.text(scope), sqlight.int(after)],
      row_text(),
    )
  value
}

pub fn mail(db: Db, id: Int, after: Int) -> String {
  let assert [value] =
    query(
      db,
      "SELECT json_group_array(json_object('id',id,'sender',sender,'body',body,'seen',seen)) FROM (SELECT * FROM inbox WHERE recipient=? AND id>? ORDER BY id LIMIT 8)",
      [sqlight.int(id), sqlight.int(after)],
      row_text(),
    )
  value
}
