import gleam/dict
import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode
import gleam/erlang/process
import gleam/int
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/otp/actor
import gleam/otp/factory_supervisor as factory
import gleam/otp/static_supervisor as supervisor
import gleam/otp/supervision
import gleam/result
import gleam/string
import proof_runtime/build_scratch
import proof_runtime/console_facts
import proof_runtime/first_read
import proof_runtime/generation
import proof_runtime/github
import proof_runtime/github_journal
import proof_runtime/github_ops
import proof_runtime/handoff
import proof_runtime/journal
import proof_runtime/mail_journal
import proof_runtime/os
import proof_runtime/proof_action_wire
import proof_runtime/proof_inputs
import proof_runtime/protocol
import proof_runtime/provider
import proof_runtime/sandbox
import proof_runtime/store
import proof_runtime/tool_output_store as output_store
import sqlight

pub type Config {
  Config(
    state: String,
    pin: String,
    sandbox: sandbox.Config,
    provider: Option(provider.Config),
    github: Option(github.Config),
    first_read: first_read.Profile,
  )
}

type Job {
  Job(
    claim: store.Claim,
    pid: process.Pid,
    cancelled_at: Option(Int),
    tool_diagnostic: Option(store.ToolDiagnostic),
    capture: Option(output_store.Reservation),
    artifact_bytes: Option(Int),
  )
}

type Background {
  Background(pid: process.Pid, received: Bool)
}

type Message {
  Request(protocol.Request, process.Subject(String))
  Completion(Int, process.Pid, EffectResult, store.Metrics, Option(store.ToolDiagnostic), Option(Int))
  Down(process.Down)
  Tick
  Alarm(String, Int)
  UsageDone(Result(List(provider.Usage), String))
  ReloadFromAgent(store.Claim, String)
  PageDone(github_journal.Watch, github.Request, Result(github.Reply, String))
  BackgroundRejected(String)
  PruneWake
  PruneFinished(build_scratch.Scan, build_scratch.Batch)
}

@internal
pub type Event {
  Operator(protocol.Request)
  Wake(String)
  EffectFinished(store.Claim, EffectResult, store.Metrics)
  UsageRefreshed(Result(List(provider.Usage), String))
  DiscussionPage(github_journal.Watch, github.Request, Result(github.Reply, String))
  BackgroundFailed(String)
}

@internal
pub type Effect {
  Model(account: Option(Int), prompt: provider.Prompt)
  Command(class: sandbox.Class, argv: List(String))
  ReadToolOutput(result_id: String, start_line: Int, line_count: Int, tail: Bool, raw_width: Bool, byte_offset: Int)
  Freeze(file: String)
  Verify
  Discussion(github_ops.Operation)
}

@internal
pub type EffectResult {
  ModelResult(Option(Int), Result(provider.Turn, provider.Failure))
  ToolResult(Result(sandbox.Outcome, String))
  FreezeResult(Result(#(String, String), String))
  VerifyResult(Result(#(String, String, sandbox.Outcome), String))
  DiscussionResult(github_ops.Outcome)
}

type Host {
  Host(
    config: Config,
    generation: Option(generation.Identity),
    db: store.Db,
    inbox: process.Subject(Message),
    workers: Pool,
    active: dict.Dict(Int, Job),
    background: dict.Dict(String, Background),
    alarms: dict.Dict(String, #(Int, process.Timer)),
    serial: Int,
    boot_sha: String,
    active_sha: String,
    started_at: Int,
    scoped_sandboxes: dict.Dict(String, sandbox.Config),
    paused: Option(Pause),
    scratch_root: Option(String),
    output_root: Option(String),
    pruning: Pruning,
    maintenance: process.Subject(Message),
  )
}

type PruneWorker {
  PruneWorker(pid: process.Pid, monitor: process.Monitor)
}

type Pruning {
  Pruning(
    scan: build_scratch.Scan,
    worker: Option(PruneWorker),
    batch: Int,
    last: build_scratch.Batch,
  )
}

type Pause {
  Pause(event: Option(Event), backlog: List(Message))
}

type Admission {
  Admission(grant: String, fingerprint: String)
}

type Route {
  Route(
    name: Option(String),
    identity: Option(String),
    fingerprint: Option(String),
    body: Option(String),
  )
}

// Only the small read projection and a reverse list of deferred effects cross
// into the disposable policy process. It never gets PIDs or timer handles.
@internal
pub opaque type Turn {
  Turn(
    config: Config,
    db: store.Db,
    admission_generation: Option(generation.Identity),
    boot_sha: String,
    active_sha: String,
    started_at: Int,
    lanes: dict.Dict(String, Int),
    background: List(String),
    effects: List(Intent),
    response: Option(String),
  )
}

type Intent {
  Launch(store.Claim, Effect)
  Reload(store.Claim, String)
  Schedule(String, Int)
  CancelAlarm(String)
  CancelScope(String)
  StartUsage
  StartDiscussion(github_journal.Watch, github.Request)
  Pump
}

const policy_deadline_ms = 1500
type Work = fn() -> Nil
type Pool = factory.Supervisor(Work, process.Subject(Nil))

// Policy owns and versions the second field. The host never decodes it.
type State = #(Host, Dynamic)

pub opaque type Runtime {
  Runtime(owner: process.Pid, inbox: process.Subject(Message))
}

pub fn start(
  config: Config,
  reload_supervisor: Option(String),
  scratch_root: Option(String),
) -> Result(Runtime, String) {
  use _ <- result.try(generation.check_standalone(config.state))
  start_with_generation(config, reload_supervisor, None, scratch_root)
}

pub fn start_managed(
  config: Config,
  reload_supervisor: Option(String),
  identity: generation.Identity,
  scratch_root: Option(String),
) -> Result(Runtime, String) {
  use _ <- result.try(case config.github {
    Some(_) -> Error("GitHub integration is not supported in managed mode")
    None -> Ok(Nil)
  })
  use _ <- result.try(generation.check_managed(config.state, identity))
  use router_identity <- result.try(handoff.registry_identity(identity.router))
  use _ <- result.try(case router_identity == identity.router_identity {
    True -> Ok(Nil)
    False -> Error("managed generation handoff registry identity mismatch")
  })
  start_with_generation(config, reload_supervisor, Some(identity), scratch_root)
}

fn start_with_generation(
  config: Config,
  reload_supervisor: Option(String),
  identity: Option(generation.Identity),
  scratch_root: Option(String),
) -> Result(Runtime, String) {
  let reload_scope = case reload_supervisor {
    Some(name) -> {
      use _ <- result.try(case identifier(name) {
        True -> Ok(Nil)
        False -> Error("invalid reload supervisor name")
      })
      Ok(Some("persistent:" <> name))
    }
    None -> Ok(None)
  }
  use reload_scope <- result.try(reload_scope)
  let name = process.new_name("proof_coordinator")
  let workers_name = process.new_name("proof_attempts")
  let children =
    factory.worker_child(fn(work: Work) {
      actor.new(work)
      |> actor.on_message(fn(run, _) {
        run()
        actor.stop()
      })
      |> actor.start
    })
    |> factory.restart_strategy(supervision.Temporary)
    |> factory.named(workers_name)
    |> factory.supervised
  let dispatcher =
    supervision.worker(fn() {
      start_dispatcher(
        config,
        name,
        factory.get_by_name(workers_name),
        reload_scope,
        identity,
        scratch_root,
      )
    })
  case
    supervisor.new(supervisor.OneForAll)
    |> supervisor.add(children)
    |> supervisor.add(dispatcher)
    |> supervisor.start
  {
    Ok(started) -> Ok(Runtime(started.pid, process.named_subject(name)))
    Error(_) ->
      Error("runtime supervisor could not start; inspect supervisor logs")
  }
}

fn start_dispatcher(config: Config, name, workers, reload_scope, identity, scratch_root) {
  actor.new_with_initialiser(5000, fn(inbox) {
    use db <- result.try(store.open(config.state <> "/runtime.sqlite3"))
    let input = proof_inputs.Inputs(config.pin, config.sandbox)
    use _ <- result.try(store.initialize_proof_inputs(db, input.pin, proof_inputs.encode(input)))
    use _ <- result.try(mail_journal.init(db))
    use _ <- result.try(build_scratch.init(db))
    use output_root <- result.try(output_store.init(db, scratch_root))
    use _ <- result.try(case identity {
      Some(_) -> init_admission_receipts(db)
      None -> Ok(Nil)
    })
    use _ <- result.try(case config.github {
      Some(gh) ->
        github_journal.bind(
          db,
          github_ops.scope(gh),
          string.lowercase(gh.owner <> "/" <> gh.repo),
          string.lowercase(gh.actor),
        )
      None -> Ok(Nil)
    })
    let boot_sha = boot_loop_digest()
    let maintenance = process.new_subject()
    let host =
      Host(
        config, identity, db, inbox, workers, dict.new(), dict.new(), dict.new(), 0,
        boot_sha, active_loop_digest(boot_sha), os.millis(),
        dict.new(),
        None,
        scratch_root,
        output_root,
        Pruning(build_scratch.first, None, 0, build_scratch.empty),
        maintenance,
      )
    console_facts.audit(db, "runtime_started", host.active_sha)
    let selector =
      process.new_selector()
      |> process.select(inbox)
      |> process.select(maintenance)
      |> process.select_monitors(Down)
    process.send(inbox, Alarm("boot", 0))
    let _ = process.send_after(maintenance, build_scratch.interval_ms, PruneWake)
    Ok(
      actor.initialised(#(host, dynamic.nil()))
      |> actor.selecting(selector)
      |> actor.returning(inbox),
    )
  })
  |> actor.named(name)
  |> actor.on_message(fn(state, message) {
    on_message(state, message, reload_scope)
  })
  |> actor.start
}

pub fn request(runtime: Runtime, request: protocol.Request) -> String {
  process.call(runtime.inbox, 5000, Request(request, _))
}

fn on_message(state: State, message: Message, reload_scope: Option(String)) -> actor.Next(State, Message) {
  actor.continue(handle_message(state, message, reload_scope))
}

fn handle_message(state: State, message: Message, reload_scope: Option(String)) -> State {
  let #(host, policy) = state
  case message {
    Request(request, reply) if request.command == "reload" -> {
      let outcome = case decode.run(request.payload, decode.field("path", decode.string, decode.success)) {
        Ok(path) -> load_loop(path)
        Error(_) -> Error("reload needs an absolute BEAM path on the daemon host")
      }
      let response = case outcome {
        Ok(sha256) -> protocol.ok(json.object([#("sha256", json.string(sha256))]))
        Error(reason) -> protocol.error(reason)
      }
      let host = installed(host, outcome)
      process.send(reply, response)
      case outcome, host.paused {
        Ok(_), Some(Pause(event, backlog)) -> {
          let host = Host(..host, paused: None)
          let restored = case event {
            Some(event) -> run_policy(host, policy, event)
            None -> #(host, policy)
          }
          list.fold(list.reverse(backlog), restored, fn(state, message) {
            handle_message(state, message, reload_scope)
          })
        }
        _, _ -> #(host, policy)
      }
    }
    Request(request, reply) if request.command == "loop_status" -> {
      process.send(reply, protocol.ok(describe_loop(
        host.boot_sha, host.active_sha, host.started_at, host.paused != None,
      )))
      state
    }
    Request(request, reply) if request.command == "generation_status" -> {
      let response = case host.generation {
        Some(identity) -> protocol.ok(json.object([
          #("generation", json.string(identity.name)),
          #("identity", json.string(identity.identity)),
          #("router", json.string(identity.router)),
          #("router_identity", json.string(identity.router_identity)),
        ]))
        None -> protocol.error("runtime is not a managed generation")
      }
      process.send(reply, response)
      state
    }
    Request(request, reply) if request.command == "intake_ready" -> {
      let outcome = {
        use _ <- result.try(routed_request(host.generation, request))
        let fields = {
          use pin <- decode.field("proof_pin", decode.string)
          use live <- decode.field("live_handoff", decode.bool)
          decode.success(#(pin, live))
        }
        use #(pin, live) <- result.try(decode.run(request.payload, fields)
          |> result.replace_error("expected an exact native intake proof pin"))
        Ok(host.paused == None && store.has_proof_pin(host.db, pin)
          && { !live || { host.scratch_root != None && host.config.provider != None } })
      }
      process.send(reply, case outcome {
        Ok(ready) -> protocol.ok(json.bool(ready))
        Error(reason) -> protocol.error(reason)
      })
      state
    }
    Request(request, reply) if request.command == "checked_candidate"
      || request.command == "grant_status" || request.command == "intake_progress" -> {
      let outcome = {
        use _ <- result.try(routed_request(host.generation, request))
        case request.command {
          "checked_candidate" -> checked_candidate(host, request.payload)
          "intake_progress" -> intake_progress(host, request.payload)
          _ -> grant_status(host.db, request.payload)
        }
      }
      process.send(reply, case outcome {
        Ok(receipt) -> protocol.ok(receipt)
        Error(reason) -> protocol.error(reason)
      })
      state
    }
    Request(request, reply) if request.command == "intake_halt" -> {
      let outcome = {
        use _ <- result.try(routed_request(host.generation, request))
        halt_intake(host, request.payload)
      }
      case outcome {
        Ok(host) -> {
          process.send(reply, protocol.ok(json.string("resolved")))
          #(host, policy)
        }
        Error(reason) -> {
          process.send(reply, protocol.error(reason))
          state
        }
      }
    }
    Request(request, reply) if request.command == "register_proof_inputs" -> {
      let outcome = register_proof_inputs(host.db, request.payload)
      process.send(reply, case outcome {
        Ok(pin) -> protocol.ok(json.string(pin))
        Error(reason) -> protocol.error(reason)
      })
      state
    }
    Request(request, reply) if request.command == "prune_builds" -> {
      let host = start_prune(host)
      process.send(reply, prune_status(host.pruning))
      #(host, policy)
    }
    Request(request, reply) if request.command == "prune_builds_status" -> {
      process.send(reply, prune_status(host.pruning))
      state
    }
    PruneWake -> {
      let _ = process.send_after(host.maintenance, build_scratch.interval_ms, PruneWake)
      #(start_prune(host), policy)
    }
    PruneFinished(scan, batch) ->
      #(finish_prune(host, scan, batch), policy)
    Down(process.ProcessDown(pid:, ..)) ->
      case host.pruning.worker {
        Some(PruneWorker(owner, _)) if owner == pid ->
          #(prune_failed(host, "build output worker exited"), policy)
        _ -> handle_policy_message(state, message, reload_scope)
      }
    message -> handle_policy_message(state, message, reload_scope)
  }
}

fn prune_status(pruning: Pruning) -> String {
  protocol.ok(json.object([
    #("batch", json.int(pruning.batch)),
    #("running", json.bool(pruning.worker != None)),
    #("removed", json.int(pruning.last.removed)),
    #("failed", json.int(pruning.last.failed)),
    #("cycle_pending", json.bool(pruning.scan.through_id > 0)),
    #("error", case pruning.last.error {
      Some(reason) -> json.string(reason)
      None -> json.null()
    }),
  ]))
}

fn start_prune(host: Host) -> Host {
  let pruning = host.pruning
  case pruning.worker {
    Some(_) -> host
    None -> {
      let host = Host(..host, pruning: Pruning(..pruning, batch: pruning.batch + 1))
      case build_scratch.page(host.db, pruning.scan) {
        Error(reason) -> prune_failed(host, reason)
        Ok(#(next, entries)) -> {
          // The durable fence excludes new work. Existing claims, including
          // cancelled ones awaiting Down, remain live until the host sees exit.
          let active_scopes = dict.fold(host.active, dict.new(), fn(scopes, _, job) {
            dict.insert(scopes, job.claim.agent.scope, Nil)
          })
          let now = os.millis()
          let agents = list.filter_map(entries, fn(entry) {
            case build_scratch.aged(entry, now) && !dict.has_key(active_scopes, entry.scope) {
              True -> Ok(entry.agent)
              False -> Error(Nil)
            }
          })
          case agents {
            [] -> finish_prune(host, next, build_scratch.empty)
            _ -> launch_prune(host, next, agents)
          }
        }
      }
    }
  }
}

fn launch_prune(host: Host, next: build_scratch.Scan, agents: List(Int)) -> Host {
  let root = option.unwrap(host.scratch_root, host.config.state)
  let inbox = host.maintenance
  let work = fn() {
    process.send(inbox, PruneFinished(next, build_scratch.sweep(root, agents)))
  }
  case factory.start_child(host.workers, work) {
    Ok(started) -> {
      let monitor = process.monitor(started.pid)
      process.send(started.data, Nil)
      Host(..host, pruning: Pruning(..host.pruning, worker: Some(PruneWorker(started.pid, monitor))))
    }
    Error(_) -> prune_failed(host, "cannot supervise build output worker")
  }
}

fn prune_failed(host: Host, reason: String) -> Host {
  finish_prune(host, host.pruning.scan, build_scratch.Batch([], 0, 1, Some(reason)))
}

fn finish_prune(host: Host, next: build_scratch.Scan, batch: build_scratch.Batch) -> Host {
  let pruning = host.pruning
  case pruning.worker {
    Some(PruneWorker(_, monitor)) -> process.demonitor_process(monitor)
    None -> Nil
  }
  let #(next, batch) = case build_scratch.forget(host.db, batch.completed) {
    Ok(Nil) -> #(next, batch)
    Error(reason) -> #(
      pruning.scan,
      build_scratch.Batch(..batch, failed: batch.failed + 1, error: Some(reason)),
    )
  }
  case batch.error {
    Some(reason) if batch.error != pruning.last.error ->
      console_facts.audit(host.db, "build_prune_failed", reason)
    _ -> Nil
  }
  Host(..host, pruning: Pruning(next, None, pruning.batch, batch))
}

fn handle_policy_message(state: State, message: Message, reload_scope: Option(String)) -> State {
  let #(host, policy) = state
  case host.paused, message {
    Some(_), Request(request, reply) ->
      handle_operator(host, policy, request, reply)
    Some(Pause(event, backlog)), _ ->
      #(Host(..host, paused: Some(Pause(event, [message, ..backlog]))), policy)
    None, _ -> handle_running(host, policy, message, reload_scope)
  }
}

fn handle_running(host: Host, policy: Dynamic, message: Message, reload_scope: Option(String)) -> State {
  case message {
    ReloadFromAgent(claim, digest) ->
      #(activate_claim(host, reload_scope, claim, digest), policy)
    Request(request, reply) -> handle_operator(host, policy, request, reply)
    Completion(id, sender, observed, metrics, diagnostic, artifact_bytes) ->
      case dict.get(host.active, id) {
        Ok(Job(claim:, pid:, cancelled_at: None, ..) as job) if sender == pid -> {
          // Settle the external receipt once, before handing the resulting
          // fact to policy. A policy retry never repeats this operation.
          let result = case observed, claim.agent.lane {
            DiscussionResult(outcome), "discussion" ->
              DiscussionResult(github_ops.settle(host.db, outcome))
            other, _ -> other
          }
          // A prior attempt can have completed without retaining raw bytes.
          // Do not free uncertain reservations just from worker death.
          case job.capture, artifact_bytes, result {
            Some(capture), None, ToolResult(Ok(_)) -> {
              let _ = output_store.discard(host.db, capture)
              Nil
            }
            _, _, _ -> Nil
          }
          let host = Host(..host, active: dict.insert(host.active, id,
            Job(..job, tool_diagnostic: diagnostic, artifact_bytes: artifact_bytes)))
          run_policy(host, policy, EffectFinished(claim, result, metrics))
        }
        _ -> #(host, policy)
      }
    Down(process.ProcessDown(pid:, ..)) -> {
      let #(host, event) = worker_down(host, pid)
      case event {
        Some(event) -> run_policy(host, policy, event)
        None -> #(host, policy)
      }
    }
    Down(_) -> #(host, policy)
    Tick -> run_policy(host, policy, Wake("dispatch"))
    Alarm("boot", 0) -> run_policy(host, policy, Wake("boot"))
    Alarm(name, serial) ->
      case dict.get(host.alarms, name) {
        Ok(#(current, _)) if current == serial ->
          run_policy(Host(..host, alarms: dict.delete(host.alarms, name)), policy, Wake(name))
        _ -> #(host, policy)
      }
    UsageDone(result) -> run_policy(acknowledge(host, "usage"), policy, UsageRefreshed(result))
    PageDone(watch, request, outcome) ->
      run_policy(acknowledge(host, "discussion"), policy, DiscussionPage(watch, request, outcome))
    BackgroundRejected(name) -> run_policy(host, policy, BackgroundFailed(name))
    PruneWake | PruneFinished(_, _) -> panic as "build maintenance escaped host dispatch"
  }
}

fn handle_operator(
  host: Host,
  policy: Dynamic,
  request: protocol.Request,
  reply: process.Subject(String),
) -> State {
  let prepared = {
    use #(request, admission) <- result.try(routed_request(host.generation, request))
    use _ <- result.try(check_live_handoff(request, host.scratch_root))
    use saved <- result.try(case admission {
      Some(admission) -> admission_reply(host.db, admission)
      None -> Ok(None)
    })
    Ok(#(request, admission, saved))
  }
  case prepared, host.paused {
    Error(reason), _ -> {
      process.send(reply, protocol.error(reason))
      #(host, policy)
    }
    Ok(#(_, _, Some(response))), _ -> {
      process.send(reply, response)
      #(host, policy)
    }
    Ok(_), Some(_) -> {
      process.send(reply, protocol.error("policy is paused; inspect loop_status or load a reviewed loop"))
      #(host, policy)
    }
    Ok(#(request, admission, None)), None ->
      run_request(host, policy, Operator(request), Some(reply), admission)
  }
}

fn check_live_handoff(request: protocol.Request, scratch_root: Option(String)) {
  case request.command {
    "start" -> {
      let live = decode.optional_field("live_handoff", False, decode.bool, decode.success)
      case decode.run(request.payload, live) {
        Ok(True) if scratch_root == None ->
          Error("live handoff requires an owner-verified external scratch quota")
        Ok(_) -> Ok(Nil)
        Error(_) -> Error("live_handoff must be boolean")
      }
    }
    _ -> Ok(Nil)
  }
}

fn route_decoder() {
  let optional_string = decode.map(decode.string, Some)
  use name <- decode.optional_field("generation", None, optional_string)
  use identity <- decode.optional_field("identity", None, optional_string)
  use fingerprint <- decode.optional_field("admission_sha256", None, optional_string)
  use body <- decode.optional_field("admission_body", None, optional_string)
  decode.success(Route(name, identity, fingerprint, body))
}

fn routed_request(
  generation: Option(generation.Identity),
  request: protocol.Request,
) -> Result(#(protocol.Request, Option(Admission)), String) {
  case request.command {
    "start" | "trace" | "resolve" | "checked_candidate" | "grant_status"
    | "intake_progress" | "intake_halt" | "intake_ready" -> {
      use route <- result.try(
        decode.run(request.payload, route_decoder())
        |> result.replace_error("invalid generation routing fields"),
      )
      case generation, route {
        None, Route(None, None, None, None) -> Ok(#(request, None))
        None, _ -> Error("routed command requires a managed generation")
        // Read-only owner diagnostics may also be addressed directly.
        Some(_), Route(None, None, None, None)
          if request.command == "trace" || request.command == "checked_candidate" || request.command == "grant_status" ->
          Ok(#(request, None))
        Some(expected), Route(Some(name), Some(identity), fingerprint, body)
          if name == expected.name && identity == expected.identity ->
          case request.command, fingerprint, body {
            "start", Some(fingerprint), Some(body) ->
              routed_admission(expected, fingerprint, body)
            "intake_progress", Some(_), None | "intake_halt", Some(_), None ->
              Ok(#(request, None))
            "trace", None, None | "resolve", None, None
            | "checked_candidate", None, None | "grant_status", None, None
            | "intake_ready", None, None -> Ok(#(request, None))
            _, _, _ -> Error("invalid generation admission envelope")
          }
        Some(_), _ -> Error("command does not name this managed generation")
      }
    }
    _ -> Ok(#(request, None))
  }
}

fn routed_admission(
  identity: generation.Identity,
  fingerprint: String,
  body: String,
) -> Result(#(protocol.Request, Option(Admission)), String) {
  use _ <- result.try(case generation.valid_fingerprint(fingerprint) && os.sha256(body) == fingerprint {
    True -> Ok(Nil)
    False -> Error("managed admission body does not match its fingerprint")
  })
  use request <- result.try(protocol.parse_request(body))
  use grant <- result.try(case
    request.command,
    decode.run(request.payload, decode.field("grant", decode.string, decode.success))
  {
    "start", Ok(grant) ->
      case identifier(grant) {
        True -> Ok(grant)
        False -> Error("managed admission requires a valid grant ID")
      }
    _, _ -> Error("managed admission body must be a start request with a grant ID")
  })
  use _ <- result.try(handoff.authorized(
    identity.router, identity.router_identity, identity.name, identity.identity,
    grant, fingerprint,
  ))
  Ok(#(request, Some(Admission(grant, fingerprint))))
}

fn init_admission_receipts(db: store.Db) -> Result(Nil, String) {
  journal.exec(
    "CREATE TABLE IF NOT EXISTS admission_receipts(
       grant_id TEXT PRIMARY KEY NOT NULL REFERENCES scopes(id),
       fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
       response TEXT NOT NULL CHECK(length(CAST(response AS BLOB)) BETWEEN 1 AND 256)
     )",
    db,
  )
  |> result.replace_error("cannot initialize managed admission receipts")
}

fn admission_reply(db: store.Db, admission: Admission) -> Result(Option(String), String) {
  let decoder = {
    use fingerprint <- decode.field(0, decode.string)
    use response <- decode.field(1, decode.string)
    decode.success(#(fingerprint, response))
  }
  use rows <- result.try(journal.query(
    "SELECT fingerprint,response FROM admission_receipts WHERE grant_id=?",
    db,
    [sqlight.text(admission.grant)],
    decoder,
  ) |> result.replace_error("cannot read managed admission receipt"))
  case rows {
    [] -> Ok(None)
    [#(fingerprint, response)] if fingerprint == admission.fingerprint -> Ok(Some(response))
    _ -> Error("grant already admitted with a different fingerprint")
  }
}

fn success_id() {
  use ok <- decode.field("ok", decode.bool)
  case ok {
    True -> decode.field("data", decode.int, fn(id) { decode.success(Some(id)) })
    False -> decode.success(None)
  }
}

fn record_admission(
  db: store.Db,
  admission: Admission,
  response: Option(String),
) -> Result(Nil, String) {
  // Prove the response describes the exact admitted grant, not another agent
  // or an ID constructed by policy. Even a rejection must not leave a grant.
  let row_id = decode.field(0, decode.int, decode.success)
  use leads <- result.try(journal.query(
    "SELECT coalesce(a.id,0) FROM scopes AS s LEFT JOIN agents AS a
     ON a.scope=s.id AND a.role='lead' AND a.parent=0
     WHERE s.id=? AND s.kind='grant'",
    db,
    [sqlight.text(admission.grant)],
    row_id,
  ) |> result.replace_error("cannot verify managed grant admission"))
  use response <- result.try(case response {
    Some(response) -> Ok(response)
    None -> Error("policy did not reply to managed admission")
  })
  case json.parse(response, success_id()), leads {
    Ok(None), [] -> Ok(Nil)
    Ok(Some(id)), [lead] if id == lead && id > 0 -> {
      use _ <- result.try(case string.byte_size(response) <= 256 {
        True -> Ok(Nil)
        False -> Error("managed admission success reply is too large")
      })
      journal.query(
        "INSERT INTO admission_receipts(grant_id,fingerprint,response) VALUES(?,?,?)",
        db,
        [
          sqlight.text(admission.grant),
          sqlight.text(admission.fingerprint),
          sqlight.text(response),
        ],
        decode.dynamic,
      )
      |> result.map(fn(_) { Nil })
      |> result.replace_error("cannot record managed admission receipt")
    }
    _, _ -> Error("policy reply does not match managed grant admission")
  }
}

fn run_policy(host: Host, policy: Dynamic, event: Event) -> State {
  run_request(host, policy, event, None, None)
}

fn run_request(
  host: Host,
  policy: Dynamic,
  event: Event,
  reply: Option(process.Subject(String)),
  admission: Option(Admission),
) -> State {
  case attempt_policy(host, policy, event, reply, admission) {
    Ok(state) -> state
    Error(reason) -> {
      record_policy_failure(host, reason)
      case rollback_loop() {
        Ok(digest) -> {
          console_facts.audit(host.db, "loop_rolled_back", digest)
          let restored = Host(..host, active_sha: digest)
          case attempt_policy(restored, policy, event, reply, admission) {
            Ok(state) -> state
            Error(reason) -> {
              record_policy_failure(restored, reason)
              forget_policy_success()
              pause_policy(restored, policy, event, reply)
            }
          }
        }
        Error(_) -> pause_policy(host, policy, event, reply)
      }
    }
  }
}

fn record_policy_failure(host: Host, reason: String) -> Nil {
  console_facts.audit(host.db, "loop_policy_failed", host.active_sha <> ":" <> reason)
}

fn pause_policy(host: Host, policy: Dynamic, event: Event, reply: Option(process.Subject(String))) -> State {
  console_facts.audit(host.db, "loop_policy_paused", host.active_sha)
  let pending = case reply {
    Some(reply) -> {
      process.send(reply, protocol.error("policy failed; operation was not committed"))
      None
    }
    None -> Some(event)
  }
  #(Host(..host, paused: Some(Pause(pending, []))), policy)
}

fn attempt_policy(
  host: Host,
  policy: Dynamic,
  event: Event,
  reply: Option(process.Subject(String)),
  admission: Option(Admission),
) -> Result(State, String) {
  let lanes = dict.fold(host.active, dict.new(), fn(lanes, _, job) {
    let lane = job.claim.agent.lane
    dict.insert(lanes, lane, result.unwrap(dict.get(lanes, lane), 0) + 1)
  })
  let turn = Turn(
    host.config, host.db, case admission { Some(_) -> host.generation None -> None },
    host.boot_sha, host.active_sha, host.started_at,
    lanes, dict.keys(host.background), [], None,
  )
  // The guarded process requests SQL from this owner. All accepted SQL has
  // finished before guard_step returns, even if we had to kill the policy.
  let assert Ok(Nil) = journal.begin_event(host.db)
  let staged_tool = stage_tool_completion(host, event)
  let outcome = guard_step(fn() {
    let #(turn, policy) = step_v16(turn, event, policy)
    #(list.reverse(turn.effects), policy, turn.response)
  }, policy_deadline_ms)
  let committed = {
    use #(effects, policy, response) <- result.try(outcome)
    case staged_tool {
      Some(attempt) -> store.discard_tool_diagnostic(host.db, attempt)
      None -> Nil
    }
    use _ <- result.try(commit_tool_output(host, event))
    // SQL from the guarded policy has stopped; record success in that same
    // savepoint before exposing either the reply or any deferred effects.
    use _ <- result.try(case admission {
      Some(admission) -> {
        use _ <- result.try(record_admission(host.db, admission, response))
        journal.commit_event(host.db)
      }
      None -> {
        let assert Ok(Nil) = journal.commit_event(host.db)
        Ok(Nil)
      }
    })
    Ok(#(effects, policy, response))
  }
  case committed {
    Ok(#(effects, policy, response)) -> {
      note_policy_success()
      let host = list.fold(effects, host, apply_intent)
      case reply, response {
        Some(reply), Some(response) -> process.send(reply, response)
        Some(reply), None -> process.send(reply, protocol.error("policy did not reply"))
        None, _ -> Nil
      }
      Ok(#(host, policy))
    }
    Error(reason) -> {
      let assert Ok(Nil) = journal.abort_event(host.db)
      Error(reason)
    }
  }
}

// Stage on every guarded try (including rollback/reload retries). A failed
// policy event rolls back both the completion and its observation.
fn stage_tool_completion(host: Host, event: Event) -> Option(Int) {
  case event {
    EffectFinished(claim, ToolResult(_), _) ->
      case dict.get(host.active, claim.id) {
        Ok(Job(cancelled_at: None, tool_diagnostic: Some(code), ..)) -> {
          store.stage_tool_diagnostic(host.db, claim, code)
          Some(claim.id)
        }
        _ -> None
      }
    _ -> None
  }
}

@external(erlang, "proof_reload_ffi", "guard_step")
fn guard_step(
  run: fn() -> #(List(Intent), Dynamic, Option(String)),
  deadline: Int,
) -> Result(#(List(Intent), Dynamic, Option(String)), String)

@external(erlang, "proof_reload_ffi", "rollback_loop")
fn rollback_loop() -> Result(String, String)

@external(erlang, "proof_reload_ffi", "note_policy_success")
fn note_policy_success() -> Nil

@external(erlang, "proof_reload_ffi", "forget_policy_success")
fn forget_policy_success() -> Nil

fn register_proof_inputs(db: store.Db, payload: Dynamic) -> Result(String, String) {
  use input <- result.try(decode.run(payload, proof_inputs.decoder())
    |> result.replace_error("expected pin, source, lean, lean_path, tools, and checker"))
  use _ <- result.try(proof_inputs.validate(input))
  use _ <- result.try(case proof_inputs.accepted_pin(input.pin) {
    True -> Ok(Nil)
    False -> Error("expected a full lowercase accepted Git SHA")
  })
  use _ <- result.try(store.register_proof_input(db, input.pin, proof_inputs.encode(input)))
  console_facts.audit(db, "proof_inputs_registered", input.pin)
  Ok(input.pin)
}

fn grant_status(db: store.Db, payload: Dynamic) -> Result(json.Json, String) {
  use scope <- result.try(decode.run(payload, decode.field("scope", decode.string, decode.success))
    |> result.replace_error("expected an exact grant scope"))
  grant_phase(db, scope) |> result.map(json.string)
}

fn grant_phase(db: store.Db, scope: String) -> Result(String, String) {
  use rows <- result.try(journal.query(
    "SELECT phase FROM scopes WHERE id=? AND kind='grant'", db, [sqlight.text(scope)],
    decode.field(0, decode.string, decode.success),
  ) |> result.replace_error("cannot read grant ownership state"))
  case rows {
    [] -> Ok("absent")
    [phase] if phase == "open" || phase == "resolved" -> Ok(phase)
    _ -> Error("unexpected managed grant state")
  }
}

fn intake_binding(host: Host, payload: Dynamic) {
  let query = {
    use scope <- decode.field("scope", decode.string)
    use fingerprint <- decode.field("admission_sha256", decode.string)
    decode.success(#(scope, fingerprint))
  }
  use #(scope, fingerprint) <- result.try(decode.run(payload, query)
    |> result.replace_error("expected an exact intake scope and admission fingerprint"))
  use identity <- result.try(case host.generation {
    Some(identity) -> Ok(identity)
    None -> Error("intake progress requires a managed generation")
  })
  use _ <- result.try(case string.starts_with(scope, "lease-")
    && generation.valid_fingerprint(string.drop_start(scope, 6))
    && generation.valid_fingerprint(fingerprint) {
    True -> Ok(Nil)
    False -> Error("invalid native intake scope or admission fingerprint")
  })
  use fenced <- result.try(handoff.intake_authorized(
    identity.router, identity.router_identity, identity.name, identity.identity,
    scope, fingerprint,
  ))
  use phase <- result.try(grant_phase(host.db, scope))
  use response <- result.try(admission_reply(host.db, Admission(scope, fingerprint)))
  Ok(#(scope, phase, fenced, response))
}

fn halt_intake(host: Host, payload: Dynamic) -> Result(Host, String) {
  use reason <- result.try(decode.run(payload, decode.field("reason", decode.string, decode.success))
    |> result.replace_error("expected a short resolution reason"))
  use _ <- result.try(case present(reason, 300) {
    True -> Ok(Nil)
    False -> Error("expected a short resolution reason")
  })
  use #(scope, phase, fenced, response) <- result.try(intake_binding(host, payload))
  case phase, fenced, response {
    "absent", True, None | "resolved", True, Some(_) -> Ok(host)
    "open", True, Some(_) -> {
      // The host owns the dispatcher, so an already authorized start must
      // settle before we reach here. A later start sees the committed fence.
      use _ <- result.try(store.resolve(host.db, scope, reason))
      Ok(cancel_scope(host, scope))
    }
    _, _, _ -> Error("halt requires the exact fenced managed admission")
  }
}

fn intake_progress(host: Host, payload: Dynamic) -> Result(json.Json, String) {
  use #(scope, phase, fenced, response) <- result.try(intake_binding(host, payload))
  case phase, fenced, response {
    "absent", True, None -> Ok(intake_state("resolved", []))
    "resolved", _, Some(_) -> Ok(intake_state("resolved", []))
    "open", True, _ -> Error("native admission is fenced; managed resolution is pending")
    "open", False, Some(response) -> {
      use lead <- result.try(case json.parse(response, success_id()) {
        Ok(Some(lead)) if lead > 0 -> Ok(lead)
        _ -> Error("managed admission receipt does not name its lead")
      })
      case store.lead_finish(host.db, scope, lead) {
        Some(reason) -> Ok(intake_state("finished", [#("reason", json.string(reason))]))
        None -> case store.latest_checked_digest(host.db, scope) {
          None -> Ok(intake_state("working", []))
          Some(digest) -> {
            use candidate <- result.try(store.checked_candidate(host.db, scope, digest))
            let path = host.config.state <> "/candidates/" <> candidate.path
            use _ <- result.try(handoff.require_canonical(path))
            use _ <- result.try(check_frozen_bytes(path, candidate.digest))
            Ok(intake_state("checked", [
              #("sha256", json.string(candidate.digest)), #("proof_pin", json.string(candidate.pin)),
              #("path", json.string(path)),
            ]))
          }
        }
      }
    }
    _, _, _ -> Error("native work does not have an exact committed admission")
  }
}

fn intake_state(state: String, fields: List(#(String, json.Json))) -> json.Json {
  json.object([#("state", json.string(state)), ..fields])
}

fn checked_candidate(host: Host, payload: Dynamic) -> Result(json.Json, String) {
  let query = {
    use scope <- decode.field("scope", decode.string)
    use digest <- decode.field("sha256", decode.string)
    decode.success(#(scope, digest))
  }
  use #(scope, digest) <- result.try(decode.run(payload, query)
    |> result.replace_error("expected an exact scope and candidate SHA-256"))
  use candidate <- result.try(store.checked_candidate(host.db, scope, digest))
  use _ <- result.try(check_frozen_bytes(
    host.config.state <> "/candidates/" <> candidate.path, candidate.digest,
  ))
  Ok(json.object([
    #("scope", json.string(candidate.scope)),
    #("frozen_path", json.string(candidate.path)),
    #("sha256", json.string(candidate.digest)),
    #("proof_pin", json.string(candidate.pin)),
    #("module", json.string(candidate.module_name)),
    #("statement", json.string(candidate.statement)),
    #("file", json.string(candidate.file)),
    #("freeze_attempt", json.int(candidate.freeze_attempt)),
    #("verify_attempt", json.int(candidate.verify_attempt)),
    #("verdict", json.string("kernel_checked")),
  ]))
}

fn check_frozen_bytes(path: String, digest: String) -> Result(Nil, String) {
  use bytes <- result.try(os.read(path))
  case string.byte_size(bytes) > 0 && string.byte_size(bytes) <= 524_288
    && os.sha256(bytes) == digest {
    True -> Ok(Nil)
    False -> Error("frozen candidate bytes do not match the committed verdict")
  }
}

fn installed(host: Host, outcome: Result(String, String)) -> Host {
  case outcome {
    Ok(sha) -> {
      console_facts.audit(host.db, "loop_loaded", sha)
      process.send(host.inbox, Tick)
      Host(..host, active_sha: sha)
    }
    Error(_) -> host
  }
}

fn activate_claim(state: Host, reload_scope, claim: store.Claim, digest) -> Host {
  case store.reload_pending(state.db, claim) {
    False -> state
    True -> {
      let a = claim.agent
      let outcome = case reload_scope == Some(a.scope) {
        True -> {
          store.note(
            state.db,
            a.scope,
            a.id,
            "loop_reload_requested",
            "approved artifact",
          )
          load_approved(state.config.state, digest)
        }
        False -> Error("agent is not the configured reload supervisor")
      }
      let _ =
        store.complete(
          state.db,
          claim,
          store.LoopActivation(outcome),
          store.Metrics(0, -1, -1, -1, -1, -1, -1, None),
        )
      installed(state, outcome)
    }
  }
}

@external(erlang, "proof_reload_ffi", "load_approved")
fn load_approved(state: String, digest: String) -> Result(String, String)

// Deliberately a qualified BEAM call, not a stored fun from the loaded module.
// The Gleam FFI also lets the loop import its host's stable types without a cycle.
@external(erlang, "proof_runtime@loop", "step_v16")
fn step_v16(turn: Turn, event: Event, memory: Dynamic) -> #(Turn, Dynamic)

@external(erlang, "proof_reload_ffi", "loop_abi")
fn loop_abi() -> Int

@external(erlang, "proof_reload_ffi", "load_loop")
fn load_loop(path: String) -> Result(String, String)

/// Commit the durable fence before signalling any attempt in this scope.
@internal
pub fn resolve(
  turn: Turn,
  scope: String,
  reason: String,
) -> #(Turn, Result(Nil, String)) {
  let outcome = case present(reason, 300) {
    False -> Error("expected a short resolution reason")
    True -> store.resolve(turn.db, scope, reason)
  }
  case outcome {
    Ok(Nil) -> #(cancel_after_commit(turn, scope), outcome)
    Error(_) -> #(turn, outcome)
  }
}

/// The store validates the requester, settles a finishing attempt, delivers
/// its result and fences the tree in the same transaction.
@internal
pub fn close_research(
  turn: Turn,
  requester: Option(store.Claim),
  lead: Int,
  report: String,
) -> #(Turn, Result(Nil, String)) {
  case present(report, 8000) && lead > 0 && lead <= 9_223_372_036_854_775_807 {
    False -> #(turn, Error("expected a positive research lead ID and a report or reason"))
    True ->
      case store.close_research(turn.db, requester, lead, report) {
        Ok(scope) -> #(cancel_after_commit(turn, scope), Ok(Nil))
        Error(reason) -> #(turn, Error(reason))
      }
  }
}

fn cancel_after_commit(turn: Turn, scope: String) -> Turn {
  // The model lane is planned before control. Drop launches already staged
  // for the now-closed scope; the committed fence handles future claims.
  let effects = list.filter(turn.effects, fn(intent) {
    case intent {
      Launch(claim, _) -> claim.agent.scope != scope
      _ -> True
    }
  })
  defer(Turn(..turn, effects: effects), CancelScope(scope))
}

fn cancel_scope(host: Host, scope: String) -> Host {
  let at = os.monotonic_ms()
  let active = dict.map_values(host.active, fn(_, job) {
    case job.claim.agent.scope == scope {
      True -> {
        process.kill(job.pid)
        Job(..job, cancelled_at: Some(at))
      }
      False -> job
    }
  })
  Host(..host, active: active, scoped_sandboxes: dict.delete(host.scoped_sandboxes, scope))
}

type BoundEffect {
  RunModel(Option(Int), provider.Prompt, Option(proof_action_wire.Role))
  RunReadOnly(environment: sandbox.Config, argv: List(String))
  RunCommand(environment: sandbox.Config, agent: Int, class: sandbox.Class, argv: List(String))
  RunBuild(environment: sandbox.Config, agent: Int, file: String)
  RunToolOutput(path: String, start_line: Int, line_count: Int, tail: Bool, raw_width: Bool, byte_offset: Int)
  RunFreeze(agent: Int, file: String)
  RunVerify(environment: sandbox.Config, grant: store.Grant, directory: String, digest: String)
  RunDiscussion(github_ops.Work)
  RefusedTool(String)
  Refused(EffectResult)
}

type CapturePlan {
  LegacyTool
  CaptureTool(Option(output_store.Reservation))
}

fn commit_tool_output(host: Host, event: Event) -> Result(Nil, String) {
  case event {
    EffectFinished(claim, ToolResult(Ok(_)), _) -> case dict.get(host.active, claim.id) {
      Ok(Job(capture: Some(reservation), artifact_bytes: Some(bytes), ..)) ->
        output_store.commit(host.db, reservation, bytes)
      _ -> Ok(Nil)
    }
    _ -> Ok(Nil)
  }
}

// Bind durable permissions and checker inputs on the dispatcher. Neither the
// journal connection nor a closure from the replaceable loop enters a worker.
fn work(state: Host, attempt: Int, diagnostic_lane: Bool, bound: BoundEffect, capture: CapturePlan) -> Work {
  let config = state.config
  let scratch_root = state.scratch_root
  let inbox = state.inbox
  fn() {
    let started = os.monotonic_ms()
    let #(outcome, diagnostic, artifact_bytes) = execute(config, scratch_root, attempt, bound, capture)
    let elapsed = os.monotonic_ms() - started
    let metrics = case outcome {
      ModelResult(_, Ok(turn)) ->
        store.Metrics(
          elapsed,
          -1,
          turn.input_tokens,
          turn.output_tokens,
          turn.cached_input_tokens,
          turn.cache_write_tokens,
          turn.first_token_ms,
          turn.service_tier,
        )
      ToolResult(Ok(result)) | VerifyResult(Ok(#(_, _, result))) ->
        store.Metrics(elapsed, result.peak_kib, -1, -1, -1, -1, -1, None)
      _ -> store.Metrics(elapsed, -1, -1, -1, -1, -1, -1, None)
    }
    let diagnostic = case diagnostic_lane {
      True -> diagnostic
      False -> None
    }
    process.send(inbox, Completion(attempt, process.self(), outcome, metrics, diagnostic, artifact_bytes))
  }
}


@internal
pub fn present(text: String, limit: Int) -> Bool {
  text != ""
  && string.byte_size(text) <= limit
  && !string.contains(text, "\u{0000}")
}

@internal
pub fn chars_ok(text: String, extras: String) -> Bool {
  string.to_graphemes(text)
  |> list.all(fn(c) {
    string.contains(
      "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" <> extras,
      c,
    )
  })
}

@internal
pub fn identifier(text: String) -> Bool {
  generation.identifier(text)
}

@internal
pub fn lean_file(text: String) -> Bool {
  identifier(text) && string.ends_with(text, ".lean")
}

fn sandbox_for(state: Host, a: store.Agent) -> #(Host, Result(sandbox.Config, String)) {
  case string.starts_with(a.scope, "persistent:") {
    True -> #(state, Ok(state.config.sandbox))
    False ->
      case dict.get(state.scoped_sandboxes, a.scope) {
        Ok(environment) -> #(state, Ok(environment))
        Error(_) -> {
          let loaded = {
            use #(pin, descriptor) <- result.try(store.proof_input(state.db, a.scope))
            proof_inputs.environment(pin, descriptor)
          }
          case loaded {
            Ok(environment) -> #(
              Host(..state, scoped_sandboxes: dict.insert(state.scoped_sandboxes, a.scope, environment)),
              loaded,
            )
            Error(_) -> #(state, loaded)
          }
        }
      }
  }
}

fn bind(state: Host, a: store.Agent, effect: Effect) -> #(Host, BoundEffect) {
  let db = state.db
  case effect {
    Model(account, prompt) ->
      #(state, RunModel(account, prompt, provider.action_role(state.config.provider, a)))
    Discussion(operation) ->
      #(state, RunDiscussion(github_ops.bind(db, state.config.github, a, operation)))
    ReadToolOutput(id, first, count, tail, raw_width, offset) -> {
      let allowed = case proof_action_wire.role(a), state.output_root {
        Some(_), Some(root) if a.lane == "cheap" && count > 0 && count <= 200
          && { { tail && first == 0 } || { !tail && first > 0 } }
          && offset >= 0 && offset <= 9_223_372_036_854_775_807
          && { { raw_width && !tail && count == 1 } || { !raw_width && offset == 0 } } ->
          output_store.lookup(db, root, a, id)
        _, _ -> Error("Invalid or unavailable proof tool output page.")
      }
      #(state, case allowed {
        Ok(path) -> RunToolOutput(path, first, count, tail, raw_width, offset)
        Error(reason) -> RefusedTool(reason)
      })
    }
    Command(sandbox.Verify, _) ->
      #(state, Refused(ToolResult(Error("the checker requires a bound verify attempt"))))
    Command(class, argv) -> {
      let permitted = case valid_argv(argv), class {
        False, _ -> Error("invalid or oversized argv")
        True, sandbox.ReadOnly -> Ok(Nil)
        True, _ if a.role == "persistent" && a.parent == 0 -> Ok(Nil)
        True, _ ->
          case store.workspace_open(db, a.scope) {
            True -> Ok(Nil)
            False -> Error("workspace scope is not open")
          }
      }
      case permitted {
        Error(reason) -> #(state, RefusedTool(reason))
        Ok(Nil) -> {
          let #(state, environment) = sandbox_for(state, a)
          #(state, case environment, class {
            Error(reason), _ -> Refused(ToolResult(Error(reason)))
            Ok(environment), sandbox.ReadOnly -> RunReadOnly(environment, argv)
            Ok(environment), sandbox.Build -> bind_build(db, a, environment, argv)
            Ok(environment), _ -> RunCommand(environment, a.id, class, argv)
          })
        }
      }
    }
    Freeze(file) -> {
      let frozen = case a.parent, a.lane {
        0, "freeze" ->
          case store.grant(db, a.scope) {
            Ok(spec) if spec.file == file ->
              case lean_file(file) {
                True -> RunFreeze(a.id, file)
                False -> Refused(FreezeResult(Error("invalid candidate filename")))
              }
            _ ->
              Refused(FreezeResult(Error(
                "submit requires the exact candidate filename for an open grant",
              )))
          }
        _, _ ->
          Refused(FreezeResult(Error("freeze requires the grant root's freeze lane")))
      }
      #(state, frozen)
    }
    Verify ->
      case bind_candidate(db, a) {
        Ok(#(grant, directory, digest)) -> {
          let #(state, environment) = sandbox_for(state, a)
          #(state, case environment {
            Ok(environment) -> RunVerify(environment, grant, directory, digest)
            Error(reason) -> Refused(VerifyResult(Error(reason)))
          })
        }
        Error(reason) -> #(state, Refused(VerifyResult(Error(reason))))
      }
  }
}

fn bind_build(db: store.Db, a: store.Agent, environment: sandbox.Config, argv: List(String)) -> BoundEffect {
  // Preserve the existing policy wire shape, but never execute its argv in
  // the build namespace. The host constructs the pinned invocation and mounts.
  let refusal = "build requires the pinned compiler and a top-level .lean file"
  case argv {
    ["lean", "-j", "2", "-o", output, input] -> {
      let file = string.drop_start(input, 2)
      case string.starts_with(input, "./") && lean_file(file) && output == input <> ".olean" {
        True -> {
          let registered = case a.role {
            "persistent" -> Ok(Nil)
            _ -> build_scratch.register(db, a.id)
          }
          case registered {
            Ok(Nil) -> RunBuild(environment, a.id, file)
            Error(reason) -> Refused(ToolResult(Error(reason)))
          }
        }
        False -> RefusedTool(refusal)
      }
    }
    _ -> RefusedTool(refusal)
  }
}

fn valid_argv(argv: List(String)) -> Bool {
  case argv {
    [command, ..] if command != "" -> args_fit(argv, 64, 65_536)
    _ -> False
  }
}

fn args_fit(argv: List(String), remaining: Int, bytes: Int) -> Bool {
  case argv {
    [] -> True
    _ if remaining == 0 -> False
    [arg, ..rest] -> {
      let bytes = bytes - string.byte_size(arg)
      bytes >= 0
      && !string.contains(arg, "\u{0000}")
      && args_fit(rest, remaining - 1, bytes)
    }
  }
}

fn execute(
  config: Config,
  scratch_root: Option(String),
  attempt: Int,
  effect: BoundEffect,
  capture: CapturePlan,
) -> #(EffectResult, Option(store.ToolDiagnostic), Option(Int)) {
  case effect {
    RunModel(account, prompt, action_role) ->
      #(ModelResult(account, case config.provider {
        Some(client) -> provider.complete(client, account, prompt, action_role)
        None -> Error(provider.Unknown("model provider is not configured"))
      }), None, None)
    RunReadOnly(environment, argv) ->
      run_tool(capture, environment, None, sandbox.ReadOnly, argv, None)
    RunCommand(environment, agent, class, argv) ->
      tool_execution({
        use dir <- result.try(scratch(config, scratch_root, agent))
        Ok(run_tool(capture, environment, Some(dir), class, argv, None))
      })
    RunBuild(environment, agent, file) ->
      tool_execution({
        use dir <- result.try(scratch(config, scratch_root, agent))
        use output <- result.try(
          build_scratch.prepare(option.unwrap(scratch_root, config.state), agent)
          |> result.map_error(fn(reason) { "cannot prepare build output: " <> reason }),
        )
        Ok(run_tool(capture, environment, Some(dir), sandbox.Build, [file], Some(output)))
      })
    RunToolOutput(path, first, count, tail, raw_width, offset) -> {
      let started = os.monotonic_ms()
      let reply = sandbox.read_captured(path, first, count, tail, raw_width, offset)
        |> result.map(fn(page) { sandbox.Outcome(0, page, os.monotonic_ms() - started, -1) })
      #(ToolResult(reply), None, None)
    }
    RunFreeze(agent, file) ->
      #(FreezeResult(freeze(config, scratch_root, agent, attempt, file)), None, None)
    RunVerify(environment, grant, directory, digest) ->
      #(VerifyResult(Ok(verify(config.state, environment, grant, directory, digest))), None, None)
    RunDiscussion(work) -> #(DiscussionResult(github_ops.run(work)), None, None)
    RefusedTool(reason) -> #(ToolResult(Error(reason)), Some(store.RuntimeRefused), None)
    Refused(effect) -> #(effect, None, None)
  }
}

fn tool_execution(observed) {
  case observed {
    Ok(completion) -> completion
    Error(reason) -> #(ToolResult(Error(reason)), None, None)
  }
}

fn run_tool(capture, environment, scratch_dir, class, argv, build_output) {
  case capture {
    LegacyTool -> {
      let dir = option.unwrap(scratch_dir, "")
      let #(outcome, limit) = case class, argv, build_output {
        sandbox.Build, [file], Some(output) -> sandbox.build(environment, dir, output, file)
        _, _, _ -> sandbox.run_observed(environment, dir, class, argv)
      }
      #(ToolResult(Ok(outcome)), option.map(limit, store.ExecutorLimited), None)
    }
    CaptureTool(reservation) -> {
      let path = option.map(reservation, output_store.path)
      case sandbox.run_captured(environment, scratch_dir, class, argv, build_output, path) {
        Error(reason) -> #(ToolResult(Error(reason)), None, None)
        Ok(sandbox.CapturedOutcome(outcome, limit, seen, lines, retained, omitted)) -> {
          let #(reference, charged) = case reservation {
            Some(reserved) -> case output_store.charge(reserved) {
              Ok(bytes) -> #("Tool output ID " <> output_store.id(reserved), Some(bytes))
              Error(_) -> #("No indexed tool output was retained", None)
            }
            None -> #("Indexed tool output storage limit reached; no raw result retained", None)
          }
          let description = reference <> "; observed " <> int.to_string(seen) <> " bytes, "
            <> int.to_string(lines) <> " lines; retained "
            <> int.to_string(case charged { Some(_) -> retained None -> 0 }) <> " bytes"
            <> case omitted || charged == None { True -> "; raw output incomplete.\n" False -> ".\n" }
          #(ToolResult(Ok(sandbox.Outcome(..outcome, output: description <> outcome.output))),
            option.map(limit, store.ExecutorLimited), charged)
        }
      }
    }
  }
}

fn capture_plan(host: Host, claim: store.Claim, bound: BoundEffect) -> CapturePlan {
  case bound, proof_action_wire.role(claim.agent) {
    RunReadOnly(..), Some(_) | RunCommand(..), Some(_) | RunBuild(..), Some(_) -> {
      let reservation = case host.output_root {
        Some(root) -> output_store.reserve(host.db, root, claim) |> result.unwrap(None)
        None -> None
      }
      CaptureTool(reservation)
    }
    _, _ -> LegacyTool
  }
}

fn diagnostic_lane(effect: Effect, lane: String) -> Bool {
  case effect, lane {
    Command(sandbox.ReadOnly, _), "cheap"
    | Command(sandbox.Cheap, _), "cheap"
    | Command(sandbox.Diagnostic, _), "diagnostic"
    | Command(sandbox.Solver, _), "solver"
    | Command(sandbox.Build, _), "build" -> True
    _, _ -> False
  }
}

fn scratch(config: Config, scratch_root: Option(String), agent: Int) {
  let base = case scratch_root {
    Some(root) -> root <> "/agents"
    None -> config.state <> "/scratch"
  }
  use _ <- result.try(os.mkdir_private(base))
  let path = base <> "/" <> int.to_string(agent)
  use _ <- result.try(os.mkdir_private(path))
  Ok(path)
}

fn freeze(
  config: Config,
  scratch_root: Option(String),
  agent: Int,
  attempt: Int,
  file: String,
) -> Result(#(String, String), String) {
  let directory = int.to_string(attempt)
  let root = config.state <> "/candidates/" <> directory
  use dir <- result.try(scratch(config, scratch_root, agent))
  use _ <- result.try(os.mkdir_private(root))
  use #(_, digest) <- result.try(os.freeze(dir, file, root))
  Ok(#(directory <> "/" <> file, digest))
}

fn bind_candidate(
  db: store.Db,
  a: store.Agent,
) -> Result(#(store.Grant, String, String), String) {
  case a.parent, a.lane {
    0, "verify" -> {
      use grant <- result.try(store.grant(db, a.scope))
      use #(path, digest) <- result.try(store.queued_candidate(db, a.scope))
      case string.split_once(path, "/") {
        Ok(#(directory, filename)) if filename == grant.file ->
          case attempt_directory(directory) && lean_file(filename) {
            True -> Ok(#(grant, directory, digest))
            False -> Error("invalid frozen candidate path")
          }
        _ -> Error("frozen candidate filename does not match the grant")
      }
    }
    _, _ -> Error("verify requires the grant root's verify lane")
  }
}

fn verify(
  state: String,
  environment: sandbox.Config,
  grant: store.Grant,
  directory: String,
  digest: String,
) -> #(String, String, sandbox.Outcome) {
  let outcome =
    sandbox.run(
      environment,
      state <> "/candidates/" <> directory,
      sandbox.Verify,
      [grant.file, grant.module_name, grant.statement],
    )
  let verdict = case outcome.status {
    0 -> "kernel_checked"
    1 | 2 -> "rejected"
    _ -> "infrastructure_fault"
  }
  #(digest, verdict, outcome)
}

fn attempt_directory(directory: String) -> Bool {
  // Freeze writes canonical positive SQLite attempt IDs as directory names.
  string.byte_size(directory) <= 19
  && case int.parse(directory) {
    Ok(id) -> id > 0 && int.to_string(id) == directory
    Error(_) -> False
  }
}

@external(erlang, "proof_reload_ffi", "boot_loop_digest")
fn boot_loop_digest() -> String

@external(erlang, "proof_reload_ffi", "active_loop_digest")
fn active_loop_digest(boot_digest: String) -> String

@internal
pub fn loop_info(turn: Turn) -> json.Json {
  describe_loop(turn.boot_sha, turn.active_sha, turn.started_at, False)
}

fn describe_loop(boot: String, active: String, at: Int, paused: Bool) -> json.Json {
  json.object([
    #("abi", json.int(loop_abi())),
    #("started_at", json.int(at)),
    #("boot_sha256", json.string(boot)),
    #("active_sha256", json.string(active)),
    #("paused", json.bool(paused)),
  ])
}

@internal
pub fn database(turn: Turn) -> store.Db { turn.db }

@internal
pub fn config(turn: Turn) -> Config { turn.config }

@internal
pub fn admission_generation(turn: Turn) -> Option(generation.Identity) {
  turn.admission_generation
}

@internal
pub fn tick(turn: Turn) -> Turn { defer(turn, Pump) }

@internal
pub fn reload(turn: Turn, claim: store.Claim, digest: String) -> Turn {
  defer(turn, Reload(claim, digest))
}

@internal
pub fn schedule(turn: Turn, name: String, delay: Int) -> Turn {
  defer(turn, Schedule(name, delay))
}

fn schedule_alarm(host: Host, name: String, delay: Int) -> Host {
  let host = remove_alarm(host, name)
  let serial = host.serial + 1
  let timer = process.send_after(host.inbox, delay, Alarm(name, serial))
  Host(..host, serial: serial, alarms: dict.insert(host.alarms, name, #(serial, timer)))
}

@internal
pub fn cancel_alarm(turn: Turn, name: String) -> Turn {
  defer(turn, CancelAlarm(name))
}

fn remove_alarm(host: Host, name: String) -> Host {
  case dict.get(host.alarms, name) {
    Ok(#(_, timer)) -> {
      let _ = process.cancel_timer(timer)
      Host(..host, alarms: dict.delete(host.alarms, name))
    }
    Error(_) -> host
  }
}

@internal
pub fn lane_used(turn: Turn, lane: String) -> Int {
  result.unwrap(dict.get(turn.lanes, lane), 0)
}

@internal
pub fn background_running(turn: Turn, name: String) -> Bool {
  list.contains(turn.background, name)
}

@internal
pub fn reply(turn: Turn, response: String) -> Turn {
  Turn(..turn, response: Some(response))
}

fn defer(turn: Turn, intent: Intent) -> Turn {
  Turn(..turn, effects: [intent, ..turn.effects])
}

fn apply_intent(host: Host, intent: Intent) -> Host {
  case intent {
    Launch(claim, effect) -> start_job(host, claim, effect)
    Schedule(name, delay) -> schedule_alarm(host, name, delay)
    CancelAlarm(name) -> remove_alarm(host, name)
    CancelScope(scope) -> cancel_scope(host, scope)
    StartUsage -> launch_usage(host)
    StartDiscussion(watch, request) -> launch_discussion_page(host, watch, request)
    Reload(claim, digest) -> {
      process.send(host.inbox, ReloadFromAgent(claim, digest))
      host
    }
    Pump -> {
      process.send(host.inbox, Tick)
      host
    }
  }
}

fn acknowledge(host: Host, key: String) -> Host {
  case dict.get(host.background, key) {
    Ok(job) ->
      Host(..host, background: dict.insert(host.background, key, Background(..job, received: True)))
    Error(_) -> host
  }
}

fn worker_down(host: Host, pid: process.Pid) -> #(Host, Option(Event)) {
  let active = dict.fold(host.active, None, fn(found, id, job) {
    case job.pid == pid {
      True -> Some(#(id, job))
      False -> found
    }
  })
  case active {
    Some(#(id, job)) -> {
      let a = job.claim.agent
      case job.cancelled_at {
        Some(at) ->
          store.note(host.db, a.scope, a.id, "attempt_worker_exited",
            int.to_string(os.monotonic_ms() - at) <> " ms after cancel")
        None -> {
          let _ = store.complete_observed(
            host.db, job.claim,
            case a.lane {
              "discussion" -> store.Reply("Discussion attempt interrupted; inspect pending write before sending again.")
              _ -> store.Uncertain("effect owner exited before a result committed")
            },
            store.Metrics(-1, -1, -1, -1, -1, -1, -1, None),
            case a.lane {
              "model" -> Some(store.ModelWorkerExited)
              _ -> None
            },
          )
          Nil
        }
      }
      #(Host(..host, active: dict.delete(host.active, id)), Some(Wake("dispatch")))
    }
    None -> {
      let ended = dict.fold(host.background, None, fn(found, name, worker) {
        case worker.pid == pid {
          True -> Some(#(name, worker.received))
          False -> found
        }
      })
      case ended {
        Some(#(name, received)) -> #(
          Host(..host, background: dict.delete(host.background, name)),
          case received {
            True -> Some(Wake("dispatch"))
            False -> Some(BackgroundFailed(name))
          },
        )
        None -> #(host, None)
      }
    }
  }
}

@internal
pub fn launch(turn: Turn, claim: store.Claim, effect: Effect) -> Turn {
  let lane = claim.agent.lane
  let lanes = dict.insert(turn.lanes, lane, lane_used(turn, lane) + 1)
  defer(Turn(..turn, lanes: lanes), Launch(claim, effect))
}

fn start_job(host: Host, claim: store.Claim, effect: Effect) -> Host {
  let #(host, bound) = bind(host, claim.agent, effect)
  let capture = capture_plan(host, claim, bound)
  let reservation = case capture {
    CaptureTool(reservation) -> reservation
    LegacyTool -> None
  }
  let work = work(host, claim.id, diagnostic_lane(effect, claim.agent.lane), bound, capture)
  case factory.start_child(host.workers, work) {
    Ok(started) -> {
      let _ = process.monitor(started.pid)
      process.send(started.data, Nil)
      Host(..host, active: dict.insert(host.active, claim.id,
        Job(claim, started.pid, None, None, reservation, None)))
    }
    Error(_) -> {
      case reservation {
        Some(reserved) -> {
          let _ = output_store.discard(host.db, reserved)
          Nil
        }
        None -> Nil
      }
      let _ = store.complete_observed(
        host.db, claim,
        case claim.agent.lane {
          "discussion" -> store.Reply("Discussion worker unavailable; inspect pending write before sending again.")
          _ -> store.Uncertain("failed to establish supervised attempt ownership")
        },
        store.Metrics(-1, -1, -1, -1, -1, -1, -1, None),
        case claim.agent.lane {
          "model" -> Some(store.ModelWorkerUnavailable)
          _ -> None
        },
      )
      process.send(host.inbox, Tick)
      host
    }
  }
}

fn launch_background(host: Host, key: String, work: Work) -> Host {
  case dict.has_key(host.background, key) {
    True -> host
    False ->
      case factory.start_child(host.workers, work) {
        Ok(started) -> {
          let _ = process.monitor(started.pid)
          process.send(started.data, Nil)
          Host(..host, background: dict.insert(host.background, key, Background(started.pid, False)))
        }
        Error(_) -> {
          process.send(host.inbox, BackgroundRejected(key))
          host
        }
      }
  }
}

@internal
pub fn start_discussion_page(turn: Turn, watch, request) -> Turn {
  case turn.config.github, request, background_running(turn, "discussion") {
    _, github.Create(..), _ | _, github.Comment(..), _ -> turn
    Some(_), _, False ->
      defer(Turn(..turn, background: ["discussion", ..turn.background]), StartDiscussion(watch, request))
    _, _, _ -> turn
  }
}

fn launch_discussion_page(host: Host, watch, request) -> Host {
  case host.config.github {
    Some(config) -> {
      let inbox = host.inbox
      launch_background(host, "discussion", fn() {
        process.send(inbox, PageDone(watch, request, github.request(config, request)))
      })
    }
    None -> host
  }
}

@internal
pub fn start_usage(turn: Turn) -> #(Turn, Bool) {
  case turn.config.provider, background_running(turn, "usage") {
    Some(provider.Codex(..)), False ->
      #(defer(Turn(..turn, background: ["usage", ..turn.background]), StartUsage), True)
    _, _ -> #(turn, False)
  }
}

fn launch_usage(host: Host) -> Host {
  case host.config.provider {
    Some(config) -> {
      let inbox = host.inbox
      launch_background(host, "usage", fn() {
        process.send(inbox, UsageDone(provider.refresh(config)))
      })
    }
    None -> host
  }
}
