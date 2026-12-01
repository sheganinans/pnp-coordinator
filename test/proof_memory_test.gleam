import gleam/dynamic.{type Dynamic}
import gleam/int
import gleam/json
import gleam/list
import gleam/option.{None}
import gleam/string
import proof_runtime/os
import proof_runtime/proof_memory
import proof_runtime/store
import sqlight

@external(erlang, "proof_generation_ffi", "new_identity")
fn new_identity() -> String

@external(erlang, "file", "del_dir_r")
fn remove_fixture(path: String) -> Dynamic

const pin = "fixture-pin"

const native_prompt = "Allowed project imports: PEqualNP.Base. Assignment: fixture"

const spec = store.Grant("PEqualNP.Outside.Exact", "∀ (é : Nat), é = é", "Exact.lean")

const metrics = store.Metrics(0, -1, -1, -1, -1, -1, -1, None)

fn scope(seed: String) -> String {
  "lease-" <> os.sha256(seed)
}

fn fixture_path() -> #(String, String) {
  let root = "/tmp/gleam-proof-memory-fixture-" <> new_identity()
  let assert Ok(Nil) = os.mkdir_private(root)
  #(root, root <> "/runtime.sqlite3")
}

fn journal(path: String, pin: String) -> store.Db {
  let assert Ok(db) = store.open(path)
  let assert Ok(Nil) = store.initialize_proof_inputs(db, pin, "fixture descriptor")
  db
}

fn start(db, seed, grant, prompt, live, pin, retained) {
  let assert Ok(lead) = store.start_ordinary(
    db, scope(seed), grant, "decorated brief " <> seed, pin,
    proof_memory.Binding(prompt, live), retained,
  )
  lead
}

fn checkpoint_action(observation: String) -> String {
  json.to_string(json.object([
    #("action", json.string("checkpoint")),
    #("route", json.string("first changed premise")),
    #("observation", json.string(observation)),
    #("next_check", json.string("check the smaller boundary case")),
  ]))
}

fn checkpoint_value(raw: String) -> proof_memory.Checkpoint {
  let assert Ok(Ok(value)) = json.parse(raw, proof_memory.checkpoint_decoder())
  value
}

fn checkpoint(db, lead, observation) {
  let raw = checkpoint_action(observation)
  let assert Ok(model) = store.next(db, "model")
  let assert True = model.agent.id == lead
  let assert Ok(Nil) = store.complete(db, model, store.QueueCheckpoint(raw), metrics)
  let assert Ok(control) = store.next(db, "control")
  let assert True = control.agent.id == lead
  let assert Ok(Nil) = store.complete(db, control, store.Checkpoint(checkpoint_value(raw)), metrics)
  Nil
}

fn context(db, lead) {
  let assert Ok(agent) = store.agent(db, lead)
  store.proof_context(db, agent)
}

pub fn checkpoint_survives_restart_and_compaction_without_raw_actions_test() {
  let #(root, path) = fixture_path()
  let db = journal(path, pin)
  let lead = start(db, "compact", spec, native_prompt, True, pin, [])
  checkpoint(db, lead, "superseded checkpoint")
  int.range(1, 17, Nil, fn(_, n) {
    let assert Ok(Nil) = store.send(db, lead, "old-mail-" <> int.to_string(n))
    Nil
  })
  checkpoint(db, lead, "latest durable boundary")
  let assert [latest] = context(db, lead)
  let assert True = string.contains(latest.body, "latest durable boundary")
  let assert False = string.contains(latest.body, "superseded checkpoint")
  int.range(1, 17, Nil, fn(_, n) {
    let assert Ok(Nil) = store.send(db, lead, "new-mail-" <> int.to_string(n))
    Nil
  })
  let assert Ok(Nil) = sqlight.close(db)

  let db = journal(path, pin)
  let assert Ok(claim) = store.next(db, "model")
  let assert True = string.contains(store.trace(db, scope("compact"), 0), "context_compacted")
  let assert True = list.any(claim.context, fn(item) { string.ends_with(item.body, "new-mail-15") })
  let assert False = list.any(claim.context, fn(item) {
    string.ends_with(item.body, "old-mail-1") || string.contains(item.body, "durable boundary")
  })
  let assert True = store.proof_context(db, claim.agent) == [latest]
  let assert Ok(Nil) = sqlight.close(db)
  let _ = remove_fixture(root)
  Nil
}

pub fn reoffer_is_latest_settled_exact_native_binding_without_transcript_test() {
  let db = journal(":memory:", pin)
  let prior = start(db, "prior", spec, native_prompt, True, pin, [])
  let assert Ok(Nil) = store.send(db, prior, "private draft from old inbox")
  checkpoint(db, prior, "tested through bound 32")
  let overlapping = start(db, "overlapping", spec, native_prompt, True, pin, [])
  let assert [] = context(db, overlapping)

  let assert Ok(Nil) = store.act(db, prior, "freeze", "fixture submit")
  let assert Ok(freeze) = store.next(db, "freeze")
  let digest = os.sha256("candidate fixture bytes")
  let assert Ok(Nil) = store.complete(db, freeze, store.Frozen(spec.file, digest), metrics)
  let assert Ok(verify) = store.next(db, "verify")
  let assert Ok(Nil) = store.complete(db, verify, store.Verdict(digest, "rejected", "private verifier output"), metrics)
  let assert Ok(Nil) = store.act(db, prior, "control", "fixture finish")
  let assert Ok(finish) = store.next(db, "control")
  let assert Ok(Nil) = store.complete(db, finish, store.Done("Resolution requested: missing_lemma"), metrics)
  let assert Ok(Nil) = store.resolve(db, scope("prior"), "native scope closed")
  let assert [] = context(db, prior)

  let current = start(db, "current", spec, native_prompt, True, pin, [])
  let assert [advice] = context(db, current)
  list.each([
    "runtime_observed", "\"lead_finish_recorded\":true", "\"last_local_verifier_result\":\"rejected\"",
    "\"same_proof_pin\":true", "model_reported_unverified_checkpoint", "tested through bound 32",
  ], fn(piece) {
    let assert True = string.contains(advice.body, piece)
    Nil
  })
  list.each(["private draft", "private verifier output", digest], fn(piece) {
    let assert False = string.contains(advice.body, piece)
    Nil
  })

  let mismatches = [
    #("module", store.Grant(..spec, module_name: "PEqualNP.Outside.Other"), native_prompt, True),
    #("file", store.Grant(..spec, file: "Other.lean"), native_prompt, True),
    #("unicode", store.Grant(..spec, statement: "∀ (e\u{0301} : Nat), e\u{0301} = e\u{0301}"), native_prompt, True),
    #("imports", spec, "Allowed project imports: PEqualNP.Other. Assignment: fixture", True),
    #("mode", spec, native_prompt, False),
  ]
  list.each(mismatches, fn(row) {
    let assert [] = context(db, start(db, row.0, row.1, row.2, row.3, pin, []))
    Nil
  })

  // An exact newer settlement without a checkpoint does not resurrect an
  // older checkpoint, even when both resolutions share a wall-clock tick.
  let assert Ok(Nil) = store.resolve(db, scope("current"), "native scope closed")
  let newer = start(db, "newer", spec, native_prompt, True, pin, [])
  let assert [advice] = context(db, newer)
  let assert True = string.contains(advice.body, "\"model_reported_unverified_checkpoint\":null")
  let assert False = string.contains(advice.body, "tested through bound 32")
  let assert Ok(Nil) = sqlight.close(db)
}

pub fn retained_generation_is_read_only_and_prior_pin_is_labelled_test() {
  let #(root, path) = fixture_path()
  let retained = journal(path, pin)
  let prior = start(retained, "old generation", spec, native_prompt, False, pin, [])
  checkpoint(retained, prior, "retained exact evidence")
  let assert Ok(Nil) = store.resolve(retained, scope("old generation"), "native scope closed")
  let running_lead = start(retained, "busy grant", spec, native_prompt, False, pin, [])
  let assert Ok(running) = store.next(retained, "model")
  let assert True = running.agent.id == running_lead

  let new_pin = "new-pin"
  let db = journal(":memory:", new_pin)
  let lead = start(db, "new generation", spec, native_prompt, False, new_pin, [path])
  let assert [advice] = context(db, lead)
  let assert True = string.contains(advice.body, "retained exact evidence")
  let assert True = string.contains(advice.body, "\"same_proof_pin\":false")
  let assert Ok(Nil) = store.complete(retained, running, store.Park, metrics)
  let assert Ok(Nil) = sqlight.close(db)
  let assert Ok(Nil) = sqlight.close(retained)
  let _ = remove_fixture(root)
  Nil
}

pub fn unbound_or_resolved_checkpoint_cannot_write_test() {
  let db = journal(":memory:", pin)
  let value = checkpoint_value(checkpoint_action("scope fence"))
  let assert Ok(manual) = store.start(db, scope("unbound"), spec, "manual", pin)
  let assert Ok(Nil) = store.act(db, manual, "control", "fixture checkpoint")
  let assert Ok(control) = store.next(db, "control")
  let assert Ok(Nil) = store.complete(db, control, store.Checkpoint(value), metrics)
  let assert [] = context(db, manual)
  let lead = start(db, "closing", spec, native_prompt, True, pin, [])
  let assert Ok(Nil) = store.act(db, lead, "control", "fixture checkpoint")
  let assert Ok(control) = store.next(db, "control")
  let assert Ok(Nil) = store.resolve(db, scope("closing"), "native scope closed")
  let assert Error(_) = store.complete(db, control, store.Checkpoint(value), metrics)
  let assert [] = context(db, lead)
  let assert Ok(Nil) = sqlight.close(db)
}

pub fn checkpoint_requires_exact_bounded_single_line_fields_test() {
  let oversized = string.repeat("é", 385)
  list.each(["", "line one\nline two", "edge ", oversized], fn(value) {
    let assert Ok(Error(_)) = json.parse(checkpoint_action(value), proof_memory.checkpoint_decoder())
    Nil
  })
  let extra = "{\"extra\":\"not allowed\"," <> string.drop_start(checkpoint_action("valid"), 1)
  let assert Ok(Error(_)) = json.parse(extra, proof_memory.checkpoint_decoder())
}
