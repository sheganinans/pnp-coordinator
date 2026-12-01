import gleam/int
import gleam/list
import gleam/option.{None, Some}
import gleam/string
import gleeunit
import proof_runtime/codex_auth
import proof_runtime/console_facts
import proof_runtime/journal
import proof_runtime/loop
import proof_runtime/model
import proof_runtime/provider
import proof_runtime/runtime
import proof_runtime/sandbox
import proof_runtime/store
import sqlight

pub fn main() -> Nil {
  gleeunit.main()
}

const bootstrap_pin = "bootstrap-pin"

const bootstrap_descriptor = "bootstrap descriptor"

fn grant_journal() -> store.Db {
  let assert Ok(db) = store.open(":memory:")
  let assert Ok(Nil) =
    store.initialize_proof_inputs(db, bootstrap_pin, bootstrap_descriptor)
  db
}

pub fn model_attempt_distinguishes_the_requested_tier_from_a_default_echo_test() {
  let db = grant_journal()
  let spec = store.Grant("PEqualNP.Test", "True", "Test.lean")
  let assert Ok(_) = store.start(db, "tier", spec, "lead", bootstrap_pin)
  let assert Ok(claim) = store.next(db, "model")
  let metrics = store.Metrics(
    ..no_metrics(),
    service_tier: Some(store.ServiceTier("ultrafast", Some("default"))),
  )
  let observed =
    runtime.ModelResult(
      None,
      Ok(provider.Turn("{\"action\":\"await\"}", -1, -1, -1, -1, -1, metrics.service_tier)),
    )
  let assert Ok(Nil) = loop.complete_effect(db, claim, None, observed, metrics)
  let assert Ok(attempt) = console_facts.attempt(db, claim.id)
  let assert True = string.contains(attempt, "\"requested\":\"ultrafast\",\"readback\":\"default\"")
  let assert True = string.contains(attempt, "\"provider_diagnostic\":null")
  let assert True = string.contains(store.trace(db, "tier", 0), "\"requested_tier\":\"ultrafast\",\"tier_readback\":\"default\"")
}

pub fn provider_diagnostics_are_committed_and_allowlisted_test() {
  let codex = Some(provider.Codex("fixture token path", "priority", [31], model.sol_high))
  let https = Some(provider.Config("fixture endpoint", "fixture model", "fixture key path"))
  let fake_secret = "must-not-appear-in-the-event"
  list.each(
    [
      #(codex, provider.Unknown(codex_auth.credential_preflight_error), "broker_credential_preflight", "uncertain"),
      #(codex, provider.Unknown(codex_auth.credential_refresh_error), "broker_credential_refresh", "uncertain"),
      #(codex, provider.Unknown("http_status:503"), "http_status", "uncertain"),
      #(codex, provider.Unknown("tls_handshake_failed"), "transport", "uncertain"),
      #(codex, provider.Limited(123), "quota", "failed"),
      #(codex, provider.Unknown("idle_timeout"), "idle_timeout", "uncertain"),
      #(codex, provider.Unknown("total_timeout"), "total_timeout", "uncertain"),
      #(codex, provider.Unknown("eof_before_terminal"), "stream_incomplete", "uncertain"),
      #(codex, provider.Unknown("wrong_tier"), "stream_identity_mismatch", "uncertain"),
      #(codex, provider.Unknown("stream_framing"), "stream_verification", "uncertain"),
      #(codex, provider.Unknown("post_terminal_event"), "post_terminal_output", "uncertain"),
      #(https, provider.Unknown("Provider returned HTTP 429"), "quota", "uncertain"),
      #(https, provider.Unknown("idle_timeout"), "unclassified_provider_failure", "uncertain"),
      #(https, provider.Unknown("Provider returned HTTP 503 " <> fake_secret), "unclassified_provider_failure", "uncertain"),
    ],
    fn(row) {
      let #(config, failure, code, phase) = row
      let #(db, claim) = diagnostic_claim()
      let cursor = console_facts.cursor(db)
      let result = runtime.ModelResult(claim.account, Error(failure))
      let assert Ok(Nil) = loop.complete_effect(db, claim, config, result, no_metrics())
      assert_diagnostic(db, claim, cursor, code, phase)
      let assert False = list.any(console_facts.events(db, cursor, 100), fn(event) {
        string.contains(event.detail, fake_secret)
      })
      let committed = console_facts.cursor(db)
      let assert Error("attempt was not running") =
        loop.complete_effect(db, claim, config, result, no_metrics())
      let assert [] = console_facts.events(db, committed, 100)
    },
  )
}

pub fn model_action_diagnostics_distinguish_parse_and_local_rejections_test() {
  let cases = [
    #("{\"action\":\"await\",\"action\":\"private model output\"}", "malformed_action"),
    #("{\"action\":\"search\",\"arg\":1}", "action_structure_rejected"),
    #("{\"action\":\"checkpoint\"}", "action_role_rejected"),
    #("{\"action\":\"read\",\"arg\":\"../private model output\"}", "action_policy_rejected"),
    #("{\"action\":\"private model output\"}", "action_rejected"),
  ]
  list.each(cases, fn(row) {
    let #(body, code) = row
    let #(db, claim) = diagnostic_claim()
    let cursor = console_facts.cursor(db)
    let observed = runtime.ModelResult(None, Ok(provider.Turn(body, 2, 3, -1, -1, -1, None)))
    let assert Ok(Nil) = loop.complete_effect(db, claim, None, observed, no_metrics())
    assert_diagnostic(db, claim, cursor, code, "tool reply")
    let assert Ok(agent) = store.agent(db, claim.agent.id)
    let assert "ready" = agent.phase
    let assert False = list.any(console_facts.events(db, cursor, 100), fn(event) {
      string.contains(event.detail, "private model output")
    })
  })
}

pub fn late_model_result_after_scope_resolution_cannot_emit_a_diagnostic_test() {
  let #(db, claim) = diagnostic_claim()
  let assert Ok(Nil) = store.resolve(db, claim.agent.scope, "closed before completion")
  let cursor = console_facts.cursor(db)
  let observed = runtime.ModelResult(None, Error(provider.Unknown("transport_error")))
  let assert Error("attempt was not running") =
    loop.complete_effect(db, claim, None, observed, no_metrics())
  let assert [] = console_facts.events(db, cursor, 100)
}

pub fn native_tool_diagnostics_commit_only_the_bounded_code_test() {
  list.each(
    [
      #("cheap", sandbox.ReadOnly, 2, 124, Some("deadline")),
      #("diagnostic", sandbox.Diagnostic, 3, 125, Some("output_limit")),
      #("solver", sandbox.Solver, 2, 124, Some("deadline")),
      #("build", sandbox.Build, 3, 125, Some("output_limit")),
      #("cheap", sandbox.Cheap, 0, 124, None),
      #("cheap", sandbox.Cheap, 0, 125, None),
      #("diagnostic", sandbox.Diagnostic, 1, 126, None),
      #("solver", sandbox.Solver, 4, 130, None),
    ],
    fn(example) {
      let #(lane, class, reason, status, expected) = example
      let outcome = sandbox.Outcome(status, synthetic_tool_output, 1, 2)
      let observed = runtime.ToolResult(Ok(outcome))
      let diagnostic = case sandbox.executor_limit(class, reason) {
        Some(limit) -> Some(store.ExecutorLimited(limit))
        None -> None
      }
      check_tool_diagnostic(lane, observed, diagnostic, expected)
    },
  )
  check_tool_diagnostic(
    "build",
    runtime.ToolResult(Error(synthetic_tool_output)),
    Some(store.RuntimeRefused),
    Some("runtime_refused"),
  )
}

pub fn native_tool_diagnostics_exclude_verify_uncertain_and_cancelled_attempts_test() {
  let assert None = sandbox.executor_limit(sandbox.Verify, 2)
  let assert None = sandbox.executor_limit(sandbox.Verify, 3)
  check_tool_diagnostic(
    "verify",
    runtime.VerifyResult(Ok(#("fixture-digest", "failed", sandbox.Outcome(2, synthetic_tool_output, 1, 2)))),
    Some(store.RuntimeRefused),
    None,
  )

  let db = grant_journal()
  let claim = tool_claim(db, "uncertain", "cheap")
  let cursor = console_facts.cursor(db)
  let assert Ok(Nil) = journal.begin_event(db)
  store.stage_tool_diagnostic(db, claim, store.RuntimeRefused)
  let assert Ok(Nil) = store.complete(db, claim, store.Uncertain("fixture interruption"), no_metrics())
  store.discard_tool_diagnostic(db, claim.id)
  let assert Ok(Nil) = journal.commit_event(db)
  let assert [] = tool_diagnostic_events(db, cursor)

  let late = tool_claim(db, "cancelled", "build")
  let assert Ok(Nil) = store.resolve(db, late.agent.scope, "fixture cancellation")
  let cursor = console_facts.cursor(db)
  let assert Ok(Nil) = journal.begin_event(db)
  store.stage_tool_diagnostic(db, late, store.RuntimeRefused)
  let assert Error("attempt was not running") =
    loop.complete_effect(db, late, None, runtime.ToolResult(Error(synthetic_tool_output)), no_metrics())
  store.discard_tool_diagnostic(db, late.id)
  let assert Ok(Nil) = journal.commit_event(db)
  let assert [] = console_facts.events(db, cursor, 100)
}

pub fn native_tool_diagnostics_follow_exact_attempt_and_policy_commit_test() {
  let db = grant_journal()
  let first = tool_claim(db, "original-tool", "cheap")
  let other = tool_claim(db, "other-tool", "cheap")
  let cursor = console_facts.cursor(db)
  let result = runtime.ToolResult(Error(synthetic_tool_output))

  let assert Ok(Nil) = journal.begin_event(db)
  store.stage_tool_diagnostic(db, store.Claim(..first, agent: other.agent), store.RuntimeRefused)
  let assert Ok(Nil) = loop.complete_effect(db, first, None, result, no_metrics())
  let assert [] = tool_diagnostic_events(db, cursor)
  let assert Ok(Nil) = journal.abort_event(db)

  let assert Ok(Nil) = journal.begin_event(db)
  store.stage_tool_diagnostic(db, first, store.RuntimeRefused)
  let assert Ok(Nil) = loop.complete_effect(db, other, None, result, no_metrics())
  let assert [] = tool_diagnostic_events(db, cursor)
  let assert Ok(Nil) = loop.complete_effect(db, first, None, result, no_metrics())
  let assert [_] = tool_diagnostic_events(db, cursor)
  let assert Ok(Nil) = journal.abort_event(db)
  let assert [] = console_facts.events(db, cursor, 100)

  let assert Ok(Nil) = journal.begin_event(db)
  store.stage_tool_diagnostic(db, first, store.RuntimeRefused)
  // A successful policy step may return without completing the attempt.
  store.discard_tool_diagnostic(db, first.id)
  let assert Ok(Nil) = journal.commit_event(db)
  let assert Ok(Nil) = loop.complete_effect(db, first, None, result, no_metrics())
  let assert [] = tool_diagnostic_events(db, cursor)
}

const synthetic_tool_output = "sandbox: deadline exceeded / output limit / fixture private text"

fn tool_claim(db: store.Db, scope: String, lane: String) -> store.Claim {
  let assert Ok(agent) = store.start(
    db, scope, store.Grant("PEqualNP.Test", "True", "Test.lean"), "fixture", bootstrap_pin,
  )
  let assert Ok(Nil) = store.act(db, agent, lane, "fixture")
  let assert Ok(claim) = store.next(db, lane)
  claim
}

fn tool_diagnostic_events(db, cursor) {
  console_facts.events(db, cursor, 100)
  |> list.filter(fn(event) { event.kind == "native_tool_diagnostic_v1" })
}

fn check_tool_diagnostic(lane, observed, diagnostic, expected) {
  let db = grant_journal()
  let claim = tool_claim(db, "tool-diagnostic", lane)
  let cursor = console_facts.cursor(db)
  let assert Ok(Nil) = journal.begin_event(db)
  case diagnostic {
    Some(code) -> store.stage_tool_diagnostic(db, claim, code)
    None -> Nil
  }
  let assert Ok(Nil) = loop.complete_effect(db, claim, None, observed, no_metrics())
  store.discard_tool_diagnostic(db, claim.id)
  let assert Ok(Nil) = journal.commit_event(db)
  case expected {
    Some(code) -> {
      let assert [event] = tool_diagnostic_events(db, cursor)
      let assert [finished] = console_facts.events(db, cursor, 100)
        |> list.filter(fn(row) { row.kind == "finished" })
      let assert True = event.detail == code
      let assert True = event.attempt == claim.id
      let assert True = event.agent == claim.agent.id
      let assert True = event.scope == claim.agent.scope
      let assert True = event.at == finished.at
      let assert Ok(attempt) = console_facts.attempt(db, claim.id)
      let assert True =
        string.contains(attempt, "\"ended\":" <> int.to_string(event.at) <> ",")
      let assert True = event.seq == finished.seq + 1
      let cursor = console_facts.cursor(db)
      let assert Error("attempt was not running") =
        loop.complete_effect(db, claim, None, observed, no_metrics())
      let assert [] = console_facts.events(db, cursor, 100)
      Nil
    }
    None -> {
      let assert [] = tool_diagnostic_events(db, cursor)
      Nil
    }
  }
}

fn diagnostic_claim() -> #(store.Db, store.Claim) {
  let db = grant_journal()
  let spec = store.Grant("PEqualNP.Test", "True", "Test.lean")
  let assert Ok(_) = store.start(db, "diagnostic", spec, "private prompt", bootstrap_pin)
  let assert Ok(claim) = store.next(db, "model")
  #(db, claim)
}

fn assert_diagnostic(db, claim: store.Claim, cursor, code, outcome) {
  let assert [finished, diagnostic] =
    console_facts.events(db, cursor, 100)
    |> list.filter(fn(event) { event.attempt == claim.id })
  let assert "finished" = finished.kind
  let assert True = finished.detail == outcome
  let assert "native_provider_diagnostic_v1" = diagnostic.kind
  let assert True = diagnostic.detail == code
  let assert True = diagnostic.seq == finished.seq + 1
  let assert True = diagnostic.agent == claim.agent.id
  let assert True = diagnostic.scope == claim.agent.scope
  let assert Ok(attempt) = console_facts.attempt(db, claim.id)
  let assert True = string.contains(
    attempt,
    "\"provider_diagnostic\":{\"version\":1,\"code\":\"" <> code <> "\"}",
  )
}

pub fn grants_can_exceed_five_without_allowing_duplicate_generations_test() {
  let db = grant_journal()
  let spec = store.Grant("PEqualNP.Test", "True", "Test.lean")
  int.range(1, 8, Nil, fn(_, n) {
    let id = "grant-" <> int.to_string(n)
    let assert Ok(_) = store.start(db, id, spec, "lead", bootstrap_pin)
    Nil
  })
  let assert Error("grant generation already exists") =
    store.start(db, "grant-6", spec, "duplicate lead", bootstrap_pin)
}

pub fn startup_refuses_unbound_proof_scopes_test() {
  list.each(["grant", "research"], fn(kind) {
    let assert Ok(db) = store.open(":memory:")
    let assert Ok(Nil) =
      sqlight.exec(
        "INSERT INTO scopes(id,kind) VALUES('unbound','" <> kind <> "')",
        db,
      )
    let assert Error("grant or research scope has no proof input") =
      store.initialize_proof_inputs(db, bootstrap_pin, bootstrap_descriptor)
    let assert Error(_) = store.proof_input(db, "unbound")
    Nil
  })
}

pub fn grant_proof_inputs_are_immutable_and_fenced_test() {
  let db = grant_journal()
  let bootstrap = Ok(#(bootstrap_pin, bootstrap_descriptor))

  let spec = store.Grant("PEqualNP.Test", "True", "Test.lean")
  let assert Ok(_) = store.start(db, "first", spec, "lead", bootstrap_pin)
  let second_pin = "second-pin"
  let second_descriptor = "{\"source\":\"fixture\"}"
  let assert Ok(Nil) =
    store.register_proof_input(db, second_pin, second_descriptor)
  let assert Ok(Nil) =
    store.register_proof_input(db, second_pin, second_descriptor)
  let assert Error(_) =
    store.register_proof_input(db, second_pin, second_descriptor <> "\n")
  let assert Ok(_) = store.start(db, "second", spec, "lead", second_pin)
  let assert Error("grant generation already exists") =
    store.start(db, "first", spec, "duplicate lead", second_pin)
  let assert Ok(Nil) =
    store.initialize_proof_inputs(db, bootstrap_pin, bootstrap_descriptor)
  let assert True = store.proof_input(db, "first") == bootstrap
  let assert True =
    store.proof_input(db, "second") == Ok(#(second_pin, second_descriptor))

  let status = store.status(db)
  let assert True =
    string.contains(
      status,
      "\"id\":\"second\",\"kind\":\"grant\",\"phase\":\"open\",\"proof_pin\":\"second-pin\"",
    )
  let assert False = string.contains(status, bootstrap_descriptor)
  let assert Error("proof pin is not registered") =
    store.start(db, "retry", spec, "lead", "unknown-pin")
  let assert Error(_) = store.grant(db, "retry")
  let assert "[]" = store.trace(db, "retry", 0)
  let assert Ok(_) = store.start(db, "retry", spec, "lead", second_pin)

  let assert Ok(_) = store.persistent(db, "review", "reviewer")
  let assert Error(_) = store.proof_input(db, "persistent:review")
  let assert Ok(Nil) = store.resolve(db, "first", "finished")
  let assert Error(_) = store.proof_input(db, "first")
}

pub fn resolution_fences_late_and_queued_work_test() {
  let db = grant_journal()
  let assert Ok(lead) =
    store.start(
      db,
      "grant-a",
      store.Grant("PEqualNP.Test", "True", "Test.lean"),
      "lead",
      bootstrap_pin,
    )
  let assert Ok(parent) = store.next(db, "model")
  let metrics = no_metrics()
  let assert Ok(Nil) =
    store.complete(db, parent, store.Delegate("child", None), metrics)
  let assert Ok(ready) = store.next(db, "model")
  let child = case ready.agent.id == lead {
    False -> ready
    True -> {
      let assert Ok(Nil) = store.complete(db, ready, store.Park, metrics)
      let assert Ok(child) = store.next(db, "model")
      child
    }
  }
  let assert True = child.agent.parent == lead
  let assert Ok(persistent) = store.persistent(db, "review", "reviewer")
  let assert Ok(Nil) = store.send(db, persistent, "independent message")
  let assert Ok(Nil) = store.resolve(db, "grant-a", "finished")
  let assert Error(_) =
    store.complete(db, child, store.Delegate("grandchild", None), metrics)
  let assert Ok(next) = store.next(db, "model")
  let assert True = next.agent.id == persistent
  let assert Error(_) = store.next(db, "model")
}

pub fn pending_messages_not_in_turn_context_stay_pending_test() {
  let assert Ok(db) = store.open(":memory:")
  let assert Ok(agent) = store.persistent(db, "review", "reviewer")
  int.range(1, 21, Nil, fn(_, n) {
    let assert Ok(Nil) =
      store.send(db, agent, "<message-" <> int.to_string(n) <> ">")
    Nil
  })
  let assert Ok(first) = store.next(db, "model")
  let assert True = contains(first.context, "<message-1>")
  let assert False = contains(first.context, "<message-17>")
  let metrics = no_metrics()
  let assert Ok(Nil) = store.complete(db, first, store.Park, metrics)
  let assert Ok(next) = store.next(db, "model")
  let assert True = contains(next.context, "<message-17>")
  let assert True = contains(next.context, "<message-20>")
  let assert True =
    list.take(next.context, list.length(first.context)) == first.context
  let assert Ok(Nil) = store.complete(db, next, store.Park, metrics)
  let assert Error(_) = store.next(db, "model")
}

pub fn a_blocked_pinned_agent_is_not_moved_to_the_new_default_test() {
  let assert Ok(db) = store.open(":memory:")
  let assert Ok(existing) = store.persistent(db, "existing", "review")
  let assert Ok(fresh) = store.persistent(db, "fresh", "review")
  let assert Ok(Nil) = store.send(db, existing, "before switch")
  let assert Ok(first) = store.next_model(db, Some(11), [11, 22])
  let assert Some(11) = first.account
  let assert Ok(Nil) = store.complete(db, first, store.Park, no_metrics())
  let assert Ok(Nil) = store.send(db, existing, "retain this while blocked")
  let assert Ok(Nil) = store.send(db, fresh, "new account")
  let assert Ok(second) = store.next_model(db, Some(22), [22])
  let assert True = second.agent.id == fresh
  let assert Some(22) = second.account
  let assert Error(_) = store.next_model(db, Some(22), [22])
  let assert Ok(resumed) = store.next_model(db, Some(22), [11, 22])
  let assert True = resumed.agent.id == existing
  let assert Some(11) = resumed.account
  let assert True = contains(resumed.context, "retain this while blocked")
}

pub fn compaction_keeps_new_mail_and_confirmed_actions_without_rewriting_inbox_test() {
  let assert Ok(db) = store.open(":memory:")
  let assert Ok(agent) = store.persistent(db, "compacting", "review")
  int.range(1, 17, Nil, fn(_, n) {
    let assert Ok(Nil) = store.send(db, agent, "old" <> int.to_string(n))
    Nil
  })
  let assert Ok(first) = store.next(db, "model")
  let response = "{\"action\":\"await\"}"
  let assert Ok(Nil) =
    store.complete(db, first, store.Ready("control", response), no_metrics())
  let assert Ok(control) = store.next(db, "control")
  let assert Ok(Nil) = store.complete(db, control, store.Park, no_metrics())
  int.range(1, 17, Nil, fn(_, n) {
    let assert Ok(Nil) = store.send(db, agent, "new" <> int.to_string(n))
    Nil
  })
  let assert Ok(second) = store.next(db, "model")
  let assert False =
    list.any(second.context, fn(item) { string.ends_with(item.body, "old1") })
  let assert True =
    list.any(second.context, fn(item) {
      item.assistant && item.body == response
    })
  let assert True = contains(second.context, "new16")
  let assert True =
    string.contains(store.mail(db, agent, 0), "\"body\":\"old1\"")
  let assert True =
    string.contains(
      store.trace(db, "persistent:compacting", 0),
      "context_compacted",
    )
}

pub fn persistent_peers_send_to_open_grants_but_proof_workers_stay_scoped_test() {
  let db = grant_journal()
  let spec = store.Grant("PEqualNP.Test", "True", "Test.lean")
  let assert Ok(proof_a) =
    store.start(db, "grant-a", spec, "first proof", bootstrap_pin)
  let assert Ok(proof_b) =
    store.start(db, "grant-b", spec, "second proof", bootstrap_pin)
  let assert Ok(inbox_a) = store.persistent(db, "advice", "adviser")
  let assert Ok(inbox_b) = store.persistent(db, "relay", "relay")

  send_as(db, proof_a, inbox_a, "proof-to-persistent")
  assert_message(db, inbox_a, proof_a, "proof-to-persistent")

  send_as(db, inbox_a, proof_a, "persistent-to-proof")
  assert_message(db, proof_a, inbox_a, "persistent-to-proof")

  send_as(db, proof_a, proof_b, "proof-to-unrelated-grant")
  let assert "[]" = store.mail(db, proof_b, 0)

  send_as(db, inbox_a, inbox_b, "persistent-to-persistent")
  assert_message(db, inbox_b, inbox_a, "persistent-to-persistent")

  let assert Ok(Nil) = store.resolve(db, "grant-a", "test complete")
  send_as(db, inbox_a, proof_a, "persistent-to-closed-grant")
  let assert False =
    string.contains(store.mail(db, proof_a, 0), "persistent-to-closed-grant")
}

fn send_as(db: store.Db, sender: Int, target: Int, text: String) {
  // Queue only this sender in control so claim order does not depend on time.
  let assert Ok(Nil) = store.act(db, sender, "control", "opaque mail fixture")
  let assert Ok(claim) = store.next(db, "control")
  let assert True = claim.agent.id == sender
  let metrics = no_metrics()
  let assert Ok(Nil) =
    store.complete(db, claim, store.Deliver(target, text), metrics)
  Nil
}

fn assert_message(db: store.Db, recipient: Int, sender: Int, text: String) {
  let assert Ok(agent) = store.agent(db, recipient)
  let assert "ready" = agent.phase
  let mail = store.mail(db, recipient, 0)
  let assert True =
    string.contains(mail, "\"sender\":" <> int.to_string(sender) <> ",")
  let assert True = string.contains(mail, text)
  Nil
}

fn no_metrics() -> store.Metrics {
  store.Metrics(0, -1, -1, -1, -1, -1, -1, None)
}

fn contains(history: List(store.PromptItem), needle: String) -> Bool {
  list.any(history, fn(item) { string.contains(item.body, needle) })
}
