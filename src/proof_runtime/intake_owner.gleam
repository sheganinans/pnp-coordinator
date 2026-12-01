//// One owner commands the desk. Managed generation nodes only run proof scopes.
import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode
import gleam/erlang/process.{type Subject}
import gleam/io
import gleam/json
import gleam/int
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/set.{type Set}
import gleam/string
import proof_runtime/generation
import proof_runtime/handoff
import proof_runtime/intake_journal as journal
import proof_runtime/intake_publish as publisher
import proof_runtime/intake_repair as repair
import proof_runtime/intake_repair_check as repair_checker
import proof_runtime/intake_wire as wire
import proof_runtime/intake_work as work
import proof_runtime/ordinary_desk as desk
import proof_runtime/os
import proof_runtime/proof_inputs
import proof_runtime/protocol
import proof_runtime/store
import sqlight

const owner_file = "/intake-owner.json"
const journal_file = "/intake.sqlite3"
// The native canary uses this same exclusive registry marker; the two
// controllers cannot bind to one routing authority at the same time.
const registry_marker = "/.ordinary-slot-owner"
const local_tick_ms = 500
const work_poll_ms = 1_000
const reconcile_ms = 30_000

type Config {
  Config(
    router: String,
    identity: String,
    origin: desk.Origin,
    handle: String,
    model: String,
    pin: String,
    stop_source: String,
    floor: Int,
    publish: publisher.Config,
    fences: Fences,
  )
}

type Fences {
  Fences(another: Bool, leases: Set(String), publication_gaps: Set(String))
}

type StoppedHandback {
  StoppedHandback(
    version: String, owner: String, lease: String, gap: String,
    generation_name: String, generation_identity: String, pin: String,
    take_attempt: Int, take_digest: String, reason: String, no_viable_draft: Bool,
  )
}

type Wake {
  Wake(
    work_at: Int, work_cursor: Int, read_at: Int, read_cursor: Int,
    halt_cursor: Int,
    job: Option(PublicationJob), final: Option(FinalBeat),
  )
}

type PublicationJob {
  PublicationJob(lease: String, result: Subject(Result(Nil, String)), beats: Subject(FinalBeat))
}

type FinalBeat {
  FinalBeat(deadline: Int, reply: Subject(Result(Nil, String)))
}

type Work {
  Publish(publisher.Candidate)
  Reconcile(String)
  Finish(String, String)
  RepairWrite(repair.Intent, String, repair.Config)
  RepairRead(repair.Pending)
}

pub fn run(root: String, args: List(String)) -> Result(String, String) {
  case args {
    ["init", file] -> initialize(root, file)
    _ -> {
      use _ <- result.try(case args {
        ["settle-ended-take", _, _] | ["queue-stopped-handback", _, _] -> require_owner(root)
        _ -> Ok(Nil)
      })
      use raw <- result.try(read_private(root <> owner_file, 65_536))
      use config <- result.try(configure(raw))
      use _ <- result.try(check_binding(root, config, raw))
      use exists <- result.try(path_exists(root <> journal_file))
      use _ <- result.try(require(exists, "intake journal is missing; restore its exact original state"))
      with_db(root, fn(db) {
        use _ <- result.try(journal.validate(db))
        case args {
          ["status"] -> journal.status(db) |> result.map(protocol.ok)
          ["repair-status", pr] -> {
            use pr <- result.try(int.parse(pr) |> result.replace_error("expected exact PR number"))
            repair.status(db, pr) |> result.map(protocol.ok)
          }
          ["queue-repair", pr, run, head, blob, source, digest] -> {
            use _ <- result.try(require_clear_stop(db, config))
            use _ <- result.try(repair_config(config))
            let error = "expected exact PR and authoritative checker run numbers"
            use pr <- result.try(int.parse(pr) |> result.replace_error(error))
            use run <- result.try(int.parse(run) |> result.replace_error(error))
            use id <- result.try(repair.request(db, config.publish, pr, run, head, blob, source, digest))
            Ok(protocol.ok(json.object([#("repair_id", json.int(id))])))
          }
          ["arm"] -> {
            use _ <- result.try(require_clear_stop(db, config))
            use _ <- result.try(managed_ready(config))
            use _ <- result.try(case is_live(config.origin) {
              True -> publisher.preflight(config.publish, config.pin)
              False -> Ok(Nil)
            })
            use _ <- result.try(journal.set_armed(db, True))
            journal.status(db) |> result.map(protocol.ok)
          }
          ["pause"] -> {
            use _ <- result.try(journal.set_armed(db, False))
            journal.status(db) |> result.map(protocol.ok)
          }
          ["repace-empty", id] -> {
            use _ <- result.try(require_owner(root))
            use _ <- result.try(require_clear_stop(db, config))
            use id <- result.try(int.parse(id) |> result.replace_error("expected the exact intake attempt ID"))
            use _ <- result.try(journal.repace_empty(db, id))
            journal.status(db) |> result.map(protocol.ok)
          }
          ["settle-ended-take", file, digest] -> {
            use evidence <- result.try(read_private(file, 2_097_152))
            use _ <- result.try(require(os.sha256(evidence) == digest, "terminal evidence differs from its trusted digest"))
            let owner_digest = os.sha256(raw)
            use #(id, captured_digest, path, terminal) <- result.try(wire.ended_take_evidence(evidence, owner_digest))
            use _ <- result.try(journal.settle_ended_take(
              db, id, captured_digest, owner_digest, digest, terminal,
              fn(captured, terminal) {
                use lease <- result.try(wire.ended_hard_take(config.handle, path, captured, terminal))
                use _ <- result.try(require(!set.contains(config.fences.leases, lease), "take returned a fenced legacy lease"))
                Ok(lease)
              },
            ))
            journal.status(db) |> result.map(protocol.ok)
          }
          ["queue-stopped-handback", file, digest] ->
            queue_stopped_handback(db, config, os.sha256(raw), file, digest)
          ["clear-stop"] -> {
            use _ <- result.try(require_owner(root))
            use observed <- result.try(observe_stop(config))
            use _ <- result.try(require(!observed, "trusted upstream STOP is still present"))
            use pending <- result.try(publisher.outstanding(db))
            use _ <- result.try(require(pending == [], "STOP clear requires exact publication settlement"))
            use _ <- result.try(repair.init(db))
            use unresolved <- result.try(repair.pending(db))
            use _ <- result.try(require(unresolved == None, "STOP clear requires exact repair settlement"))
            use _ <- result.try(journal.clear_stop(db))
            journal.status(db) |> result.map(protocol.ok)
          }
          ["serve"] -> {
            use _ <- result.try(require_owner(root))
            use _ <- result.try(journal.init_take_levels(db))
            use _ <- result.try(repair.init(db))
            use _ <- result.try(repair.recover(db))
            let repairs = case os.env("PNP_REPAIR_CONFIG"), os.env("PNP_REPAIR_CONFIG_SHA256") {
              Error(_), Error(_) -> None
              _, _ -> case repair_config(config) {
                Ok(checked) -> Some(checked)
                Error(reason) -> {
                  note("repair configuration", Error(reason))
                  None
                }
              }
            }
            io.println("native desk owner ready")
            let now = os.monotonic_ms()
            serve(root, db, config, repairs, Wake(now, 0, now, 0, 0, None, None))
          }
          _ -> Error("desk-owner commands: init CONFIG | status | arm | pause | repace-empty ATTEMPT | settle-ended-take EVIDENCE SHA256 | queue-stopped-handback EVIDENCE SHA256 | serve | clear-stop | repair-status PR | queue-repair PR RUN HEAD BLOB DIR SHA256")
        }
      })
    }
  }
}

fn configure(raw: String) -> Result(Config, String) {
  let decode_config = {
    use router <- decode.field("router", decode.string)
    use origin <- decode.field("origin", decode.string)
    use handle <- decode.field("handle", decode.string)
    use model <- decode.field("model", decode.string)
    use pin <- decode.field("proof_pin", decode.string)
    use stop_source <- decode.field("stop_source", decode.string)
    use floor <- decode.field("initial_floor_ms", decode.int)
    use authority <- decode.field("authority", decode.string)
    use publish_path <- decode.field("publisher_config", decode.string)
    use publish_digest <- decode.field("publisher_sha256", decode.string)
    use fences <- decode.optional_field("legacy_fences", Fences(False, set.new(), set.new()), {
      use another <- decode.field("another", decode.bool)
      use leases <- decode.field("leases", decode.list(decode.string))
      use gaps <- decode.field("publication_gaps", decode.list(decode.string))
      case list.all(leases, wire.valid_lease) && list.all(gaps, wire.valid_gap) {
        True -> decode.success(Fences(another, set.from_list(leases), set.from_list(gaps)))
        False -> decode.failure(Fences(False, set.new(), set.new()), "valid legacy fence identity")
      }
    })
    decode.success(#(router, origin, handle, model, pin, stop_source, floor, authority, publish_path, publish_digest, fences))
  }
  use #(router, configured_origin, handle, model, pin, stop, floor, authority, publish_path, publish_digest, fences) <-
    result.try(json.parse(raw, decode_config) |> result.replace_error("invalid native desk owner configuration"))
  use origin <- result.try(wire.origin(configured_origin))
  use _ <- result.try(require(
    list.all([router, stop, publish_path], proof_inputs.valid_path)
    && proof_inputs.accepted_pin(pin) && wire.valid_handle(handle)
    && model != "" && string.byte_size(model) <= 80 && floor >= 0
    && case origin {
      desk.Production -> authority == "exclusive-reconciled" && floor > 0
      desk.Loopback(_) -> authority == "fixture"
    },
    "native desk owner requires a valid explicit origin, registered pin, and reconciled authority",
  ))
  use identity <- result.try(handoff.registry_identity(router))
  use publish_raw <- result.try(read_private(publish_path, 65_536))
  use _ <- result.try(require(os.sha256(publish_raw) == publish_digest, "publisher config differs from its bound digest"))
  use publish <- result.try(publisher.configure(publish_raw))
  use _ <- result.try(require(
    publisher.matches_owner(publish, handle, is_live(origin)),
    "publisher must match the same holder and live or fixture authority",
  ))
  Ok(Config(router, identity, origin, handle, model, pin, stop, floor, publish, fences))
}

fn owner_binding(root: String, config: Config, raw: String) -> String {
  json.to_string(json.object([
    #("kind", json.string("native-desk-owner-v1")), #("state", json.string(root)),
    #("registry", json.string(config.identity)), #("config_sha256", json.string(os.sha256(raw))),
  ]))
}

fn initialize(root: String, path: String) -> Result(String, String) {
  use _ <- result.try(require_owner(root))
  use raw <- result.try(read_private(path, 65_536))
  use config <- result.try(configure(raw))
  use _ <- result.try(require(root != config.router, "desk owner and registry roots must be distinct"))
  use _ <- result.try(list.try_each([root <> owner_file, root <> journal_file, root <> "/runtime.sqlite3", root <> "/ordinary.sqlite3"], fn(file) {
    use exists <- result.try(path_exists(file))
    require(!exists, "desk owner init requires a new isolated state root")
  }))
  let nonce = new_identity()
  use _ <- result.try(publish_marker(config.router <> registry_marker,
    config.router <> "/.native-intake-" <> nonce, owner_binding(root, config, raw)))
  use _ <- result.try(sync_directory(config.router))
  use _ <- result.try(publish_marker(root <> owner_file, root <> "/.native-intake-" <> nonce, raw))
  use _ <- result.try(sync_directory(root))
  with_db(root, fn(db) {
    use _ <- result.try(journal.init(db, config.floor))
    use _ <- result.try(publisher.init(db))
    use _ <- result.try(repair.init(db))
    use _ <- result.try(sync_directory(root))
    journal.status(db) |> result.map(protocol.ok)
  })
}

fn check_binding(root, config: Config, raw) {
  use binding <- result.try(read_private(config.router <> registry_marker, 4096))
  require(binding == owner_binding(root, config, raw), "desk owner no longer matches its exact registry binding")
}

fn with_db(root, run) {
  use db <- result.try(sqlight.open(root <> journal_file) |> result.replace_error("cannot open native intake journal"))
  let outcome = {
    use _ <- result.try(sqlight.exec("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;", db)
      |> result.replace_error("cannot configure native journal durability"))
    run(db)
  }
  case outcome, sqlight.close(db) {
    Error(reason), _ -> Error(reason)
    Ok(value), Ok(_) -> Ok(value)
    Ok(_), Error(_) -> Error("cannot close native intake journal")
  }
}

fn serve(root, db, config, repairs, wake: Wake) {
  use next <- result.try(tick(root, db, config, repairs, receive_worker(wake)))
  os.sleep(local_tick_ms)
  serve(root, db, config, repairs, next)
}

fn tick(root, db, config, repairs, wake: Wake) -> Result(Wake, String) {
  use stopped <- result.try(update_stop(db, config))
  use _ <- result.try(case stopped {
    True -> repair.abort_unsent(db)
    False -> Ok(Nil)
  })
  let now = os.millis()
  use attempts <- result.try(journal.pending(db))
  list.each(attempts, fn(attempt) {
    case attempt.reply {
      None -> Nil
      Some(reply) -> {
        let _ = apply_reply(db, config, attempt, reply)
        Nil
      }
    }
  })
  use current <- result.try(journal.leases(db))
  let closures = list.filter(current, fn(lease: journal.Lease) {
    // Terminal scopes still need a close receipt. Already halted live
    // scopes can wait for authoritative desk reconciliation with no RPC.
    lease.terminal || { !lease.halted && { stopped || lease.expires_at <= now
      || journal.release_queued(db, lease.id) == Ok(True) } }
  })
  let wake = case select(closures, wake.halt_cursor) {
    None -> wake
    Some(lease) -> {
      note("scope halt", close_scope(db, config, lease))
      Wake(..wake, halt_cursor: wake.halt_cursor + 1)
    }
  }
  use action <- result.try(journal.plan(db, now))
  case action {
    Some(journal.Beat(_) as value) | Some(journal.Release(_, _) as value) -> {
      note("desk", perform(db, config, value))
      Ok(wake)
    }
    _ -> {
      let monotonic = os.monotonic_ms()
      let wake = case monotonic >= wake.read_at {
        True -> {
          note("readback", observe_one(db, config, current, attempts, now, wake.read_cursor))
          let task = {
            use task <- result.try(reconcile_publication(db, stopped, wake.read_cursor))
            case task {
              Some(_) -> Ok(task)
              None -> repair.pending(db) |> result.map(option.map(_, RepairRead))
            }
          }
          let wake = Wake(..wake, read_at: monotonic + reconcile_ms, read_cursor: wake.read_cursor + 1)
          start_work(root, db, config, wake, task)
        }
        False -> wake
      }
      let wake = case !stopped && monotonic >= wake.work_at {
        True -> {
          let candidates = list.filter(current, fn(lease) {
            !lease.terminal && !lease.halted && lease.expires_at > os.millis()
          })
          let task = case select(candidates, wake.work_cursor) {
            Some(lease) -> advance_scope(db, config, lease)
            None -> Ok(None)
          }
          let wake = Wake(..wake, work_at: os.monotonic_ms() + work_poll_ms,
            work_cursor: wake.work_cursor + 1)
          let wake = start_work(root, db, config, wake, task)
          case repairs, wake.job {
            Some(repair_config), None -> {
              // Start optional checking only with no live scope, outside the publication job.
              case current {
                [] -> note("repair check", start_repair_check(root, db, config, repair_config))
                _ -> Nil
              }
              let task = repair.checked(db)
                |> result.map(option.map(_, fn(value) {
                  let #(intent, path) = value
                  RepairWrite(intent, path, repair_config)
                }))
              start_work(root, db, config, wake, task)
            }
            _, _ -> wake
          }
        }
        False -> wake
      }
      // Replan after worker decisions and readbacks. Never send a stale take
      // over a now-eligible release or renewal.
      use fresh <- result.try(journal.plan(db, os.millis()))
      case fresh {
        Some(journal.Beat(_) as beat) | Some(journal.Release(_, _) as beat) -> {
          note("desk", perform(db, config, beat))
          Ok(wake)
        }
        _ -> case wake.job, wake.final {
          Some(job), Some(request) -> serve_final(db, config, wake, job, request)
          _, _ -> {
            case fresh {
              Some(value) -> note("desk", perform(db, config, value))
              None -> Nil
            }
            Ok(wake)
          }
        }
      }
    }
  }
}

fn reconcile_publication(db, stopped, cursor) -> Result(Option(Work), String) {
  use pending <- result.try(publisher.outstanding(db))
  use candidates <- result.try(list.try_map(pending, fn(id) { exact_lease(db, id) }))
  let closed = list.filter(candidates, fn(lease) {
    stopped || lease.halted || lease.terminal || lease.expires_at <= os.millis()
  })
  Ok(case select(closed, cursor) {
    None -> None
    Some(lease) -> Some(Reconcile(lease.id))
  })
}

fn start_work(root, db, config: Config, wake: Wake, task: Result(Option(Work), String)) {
  case wake.job, task {
    _, Error(reason) -> {
      note("managed work", Error(reason))
      wake
    }
    Some(active), Ok(Some(Finish(id, reason))) if active.lease != id -> {
      // An unrelated publication can be blocked in an external preflight.
      // This exact local finish has no publication to reconcile and needs
      // no publisher slot. The sole owner still plans and sends release.
      let outcome = {
        use publication <- result.try(publisher.has_publication(db, id))
        case publication {
          True -> Ok(Nil)
          False -> {
            use _ <- result.try(require_clear_stop(db, config))
            use lease <- result.try(exact_lease(db, id))
            case lease.admitted && !lease.halted && !lease.terminal
              && lease.expires_at > os.millis() {
              True -> journal.queue_release(db, id, reason)
              False -> Error("finished proof no longer has an eligible live lease")
            }
          }
        }
      }
      note("finished scope", outcome)
      wake
    }
    None, Ok(Some(task)) -> {
      let lease = case task {
        Publish(candidate) -> candidate.lease
        Reconcile(id) | Finish(id, _) -> id
        RepairWrite(intent, _, _) -> intent.lease
        RepairRead(pending) -> pending.intent.lease
      }
      let done = process.new_subject()
      let beats = process.new_subject()
      let _ = process.spawn(fn() {
        let outcome = with_db(root, fn(db) { run_work(root, db, config, task, beats) })
        process.send(done, outcome)
      })
      Wake(..wake, job: Some(PublicationJob(lease, done, beats)))
    }
    _, _ -> wake
  }
}

fn receive_worker(wake: Wake) {
  case wake.job {
    None -> wake
    Some(job) -> case process.receive(job.result, 0) {
      Ok(outcome) -> {
        note("publication", outcome)
        let _ = process.receive(job.beats, 0)
        Wake(..wake, job: None, final: None)
      }
      Error(_) -> case wake.final {
        Some(_) -> wake
        None -> case process.receive(job.beats, 0) {
          Ok(request) -> Wake(..wake, final: Some(request))
          Error(_) -> wake
        }
      }
    }
  }
}

fn serve_final(db, config: Config, wake: Wake, job: PublicationJob, request: FinalBeat) {
  use ready <- result.try(journal.turn_ready(db, os.millis()))
  let gate = authorize_publication(db, config, job.lease)
  let answer = case gate, os.monotonic_ms() >= request.deadline, ready {
    Error(reason), _, _ -> Some(Error(reason))
    _, True, _ -> Some(Error("final beat did not reach the desk before its local deadline"))
    Ok(_), False, True -> Some(final_beat(db, config, job.lease))
    _, _, _ -> None
  }
  case answer {
    None -> Ok(wake)
    Some(answer) -> {
      process.send(request.reply, answer)
      Ok(Wake(..wake, final: None))
    }
  }
}

fn request_final(beats) {
  let reply = process.new_subject()
  process.send(beats, FinalBeat(os.monotonic_ms() + 20_000, reply))
  process.receive(reply, 30_000)
  |> result.replace_error("native desk did not confirm a final beat before publication")
  |> result.flatten
}

fn update_stop(db, config: Config) -> Result(Bool, String) {
  use latched <- result.try(journal.stopped(db))
  case latched {
    True -> Ok(True)
    False -> case observe_stop(config) {
      Ok(True) -> journal.latch_stop(db) |> result.map(fn(_) { True })
      Ok(False) -> Ok(False)
      Error(_) -> {
        io.println_error("native intake STOP input became untrustworthy; fencing work")
        journal.latch_stop(db) |> result.map(fn(_) { True })
      }
    }
  }
}

fn observe_stop(config: Config) {
  wire.trusted_stop(config.stop_source, is_live(config.origin))
}

fn managed_ready(config: Config) {
  handoff.intake_ready(config.router, config.identity, config.pin, is_live(config.origin))
}

fn require_clear_stop(db, config) {
  use stopped <- result.try(update_stop(db, config))
  require(!stopped, "trusted upstream STOP is latched")
}

fn perform(db, config: Config, action: journal.Action) -> Result(journal.Outcome, String) {
  use _ <- result.try(case action {
    journal.Release(_, _) -> Ok(Nil)
    _ -> require_clear_stop(db, config)
  })
  use _ <- result.try(case action {
    journal.Take(_) -> managed_ready(config)
    _ -> Ok(Nil)
  })
  // Continue only with genuinely fresh takes while isolated legacy takes
  // remain unknown. Record the actual `another` value before sending.
  let action = case action, config.fences.another {
    journal.Take(_), True -> journal.Take(True)
    _, _ -> action
  }
  use attempt <- result.try(journal.reserve(db, action, os.millis()))
  use _ <- result.try(case action {
    journal.Release(_, _) -> Ok(Nil)
    _ -> require_clear_stop(db, config)
  })
  use #(status, body, hint) <- result.try(wire.send(config.origin, config.handle, config.model, attempt))
  let reply = journal.Reply(status, body, os.millis(), hint)
  use _ <- result.try(journal.capture(db, attempt.id, reply))
  apply_reply(db, config, attempt, reply)
}

fn exact_lease(db, id) {
  use found <- result.try(journal.find_lease(db, id))
  case found {
    Some(lease) -> Ok(lease)
    None -> Error("exact lease is absent from native intake journal")
  }
}

fn apply_reply(db, config: Config, attempt: journal.Attempt, reply: journal.Reply) {
  let outcome = case attempt.action {
    journal.Take(_) -> wire.take_outcome(config.handle, attempt.level, reply)
    journal.Beat(id) | journal.Release(id, _) -> {
      use lease <- result.try(exact_lease(db, id))
      wire.outcome_with_gap(config.handle, attempt.action, reply, lease.gap)
    }
  }
  use outcome <- result.try(outcome)
  use _ <- result.try(case outcome {
    journal.Taken(id, _, _, _, _) ->
      require(!set.contains(config.fences.leases, id), "take returned a fenced legacy lease; retained for reconciliation")
    _ -> Ok(Nil)
  })
  journal.apply(db, attempt.id, outcome) |> result.map(fn(_) { outcome })
}

fn observe_one(db, config: Config, current: List(journal.Lease), attempts: List(journal.Attempt), now, cursor) {
  let candidates = list.filter(current, fn(lease: journal.Lease) {
    !lease.terminal && { lease.expires_at <= now || list.any(attempts, fn(attempt: journal.Attempt) {
      case attempt.action {
        journal.Beat(id) | journal.Release(id, _) -> id == lease.id
        journal.Take(_) -> False
      }
    }) }
  })
  case select(candidates, cursor) {
    None -> Ok(Nil)
    Some(lease) -> {
      use grant <- result.try(desk.decode_grant(lease.raw))
      use observed <- result.try(wire.observe(config.origin, config.handle, grant))
      case observed.live, observed.expires_at {
        False, _ -> journal.observed_end(db, lease.id)
        True, Some(expiry) if expiry > lease.expires_at ->
          journal.observed_renewal(db, lease.id, expiry, os.millis())
        _, _ -> Ok(Nil)
      }
    }
  }
}

fn select(items, cursor) {
  case items {
    [] -> None
    _ -> list.first(list.drop(items, cursor % list.length(items)))
      |> result.map(Some)
      |> result.unwrap(None)
  }
}

fn admission(config: Config, lease: journal.Lease) {
  use grant <- result.try(desk.decode_grant(lease.raw))
  Ok(work.admission(grant, config.pin, is_live(config.origin)))
}

fn is_live(origin) {
  case origin {
    desk.Production -> True
    desk.Loopback(_) -> False
  }
}


fn stopped_handback_evidence() -> decode.Decoder(StoppedHandback) {
  use version <- decode.field("version", decode.string)
  use owner <- decode.field("owner_config_sha256", decode.string)
  use lease <- decode.field("lease", decode.string)
  use gap <- decode.field("gap", decode.string)
  use name <- decode.field("generation", decode.string)
  use identity <- decode.field("generation_identity", decode.string)
  use pin <- decode.field("proof_pin", decode.string)
  use attempt <- decode.field("take_attempt", decode.int)
  use receipt <- decode.field("take_sha256", decode.string)
  use reason <- decode.field("reason", decode.string)
  use no_viable_draft <- decode.field("no_viable_draft", decode.bool)
  decode.success(StoppedHandback(version, owner, lease, gap, name, identity, pin,
    attempt, receipt, reason, no_viable_draft))
}

fn queue_stopped_handback(db, config: Config, owner, file, digest) {
  use evidence <- result.try(read_private(file, 4096))
  use _ <- result.try(require(os.sha256(evidence) == digest,
    "stopped handback evidence differs from its trusted digest"))
  use doc <- result.try(strict_json(evidence) |> result.replace_error("invalid stopped handback JSON"))
  use row <- result.try(decode.run(doc, stopped_handback_evidence())
    |> result.replace_error("invalid stopped handback evidence"))
  use _ <- result.try(require(
    row.version == "native_stopped_handback_v1" && row.owner == owner && row.pin == config.pin
    && row.no_viable_draft && generation.identifier(row.generation_name)
    && wire.valid_lease(row.lease) && wire.valid_gap(row.gap)
    && row.take_attempt > 0 && generation.valid_fingerprint(row.take_digest)
    && store.valid_ordinary_finish(row.reason),
    "stopped handback requires the exact owner, pin, generation, take and no-viable-draft decision",
  ))
  use lease <- result.try(exact_lease(db, row.lease))
  use captured <- result.try(journal.stopped_take(db, row.lease, row.take_attempt))
  use _ <- result.try(require(row.gap == lease.gap && os.sha256(captured) == row.take_digest,
    "stopped handback does not match the applied take receipt"))
  use #(scope, request) <- result.try(admission(config, lease))
  let fingerprint = os.sha256(request)
  let operation = handoff.stop_disposition_operation(config.identity, row.generation_name,
    row.generation_identity, scope, fingerprint, row.pin, owner, row.take_attempt,
    row.take_digest, row.lease, row.gap, row.reason)
  use saved <- result.try(journal.stopped_handback(db, lease.id))
  use _ <- result.try(case saved {
    Some(previous) -> require(previous == operation, "stopped handback already has a different exact disposition")
    None -> prepare_stopped_handback(db, config, lease, row, scope, fingerprint, operation)
  })
  Ok(protocol.ok(json.object([
    #("state", json.string("release-queued")),
    #("operation_sha256", json.string(operation)),
    #("terminal", json.bool(lease.terminal)),
  ])))
}

fn prepare_stopped_handback(db, config, lease: journal.Lease, row: StoppedHandback,
  scope, fingerprint, operation) {
  use _ <- result.try(require_clear_stop(db, config))
  use queued <- result.try(journal.release_queued(db, lease.id))
  use attempts <- result.try(journal.pending(db))
  use publication <- result.try(publisher.has_publication(db, lease.id))
  use pending_repair <- result.try(repair.pending(db))
  use _ <- result.try(require(
    !lease.terminal && lease.admitted && lease.expires_at > os.millis() && !queued
    && !publication && !set.contains(config.fences.leases, lease.id)
    && !set.contains(config.fences.publication_gaps, lease.gap)
    && !list.any(attempts, fn(attempt: journal.Attempt) {
      case attempt.action {
        journal.Take(_) -> False
        journal.Beat(id) | journal.Release(id, _) -> id == lease.id
      }
    }) && case pending_repair {
      Some(item) -> item.intent.gap != lease.gap
      None -> True
    },
    "stopped handback requires a still-live admitted lease without desk or publication debt",
  ))
  use reply <- result.try(handoff.intake_stop_disposition(config.router, config.identity,
    row.generation_name, row.generation_identity, scope, fingerprint, [
      #("proof_pin", json.string(row.pin)), #("owner_config_sha256", json.string(row.owner)),
      #("take_attempt", json.int(row.take_attempt)), #("take_sha256", json.string(row.take_digest)),
      #("lease", json.string(row.lease)), #("gap", json.string(row.gap)), #("reason", json.string(row.reason)),
    ]))
  let receipt = {
    use ok <- decode.field("ok", decode.bool)
    use state <- decode.subfield(["data", "state"], decode.string)
    use bound <- decode.subfield(["data", "scope"], decode.string)
    use digest <- decode.subfield(["data", "operation_sha256"], decode.string)
    decode.success(ok && state == "stopped" && bound == scope && digest == operation)
  }
  use _ <- result.try(require(json.parse(reply, receipt) == Ok(True),
    "original Worker did not confirm the exact stopped disposition"))
  use _ <- result.try(require_clear_stop(db, config))
  // The Worker has already fenced the scope; this retains the original
  // registry reservation and obtains ordinary halt readback before queuing.
  use _ <- result.try(close_scope(db, config, lease))
  use _ <- result.try(require_clear_stop(db, config))
  journal.queue_stopped_handback(db, lease.id, operation, row.reason)
}
@external(erlang, "proof_provider_ffi", "strict_json")
fn strict_json(body: String) -> Result(Dynamic, Nil)


fn close_scope(db, config: Config, lease: journal.Lease) {
  use _ <- result.try(case lease.halted {
    True -> Ok(Nil)
    False -> {
      use #(scope, request) <- result.try(admission(config, lease))
      use _ <- result.try(work.halt(config.router, config.identity, scope, request, "exact native lease is no longer eligible for work"))
      journal.mark_halted(db, lease.id)
    }
  })
  case lease.terminal {
    True -> journal.confirm_closed(db, lease.id)
    False -> Ok(Nil)
  }
}

fn advance_scope(db, config: Config, lease: journal.Lease) {
  use _ <- result.try(require_clear_stop(db, config))
  use lease <- result.try(exact_lease(db, lease.id))
  use queued <- result.try(journal.release_queued(db, lease.id))
  use _ <- result.try(require(
    !queued && !lease.terminal && !lease.halted && lease.expires_at > os.millis(),
    "managed scope no longer has a live lease",
  ))
  case set.contains(config.fences.publication_gaps, lease.gap) {
    True -> journal.queue_release(db, lease.id, "other") |> result.map(fn(_) { None })
    False -> {
      use pending <- result.try(repair.pending(db))
      case pending {
        Some(row) if row.intent.gap == lease.gap ->
          journal.queue_release(db, lease.id, "other") |> result.map(fn(_) { None })
        _ -> service_scope(db, config, lease)
      }
    }
  }
}

fn service_scope(db, config: Config, lease: journal.Lease) {
  use #(scope, request) <- result.try(admission(config, lease))
  case lease.admitted {
    False -> {
      use _ <- result.try(work.admit(config.router, config.identity, request))
      journal.mark_admitted(db, lease.id)
      |> result.map(fn(_) { None })
    }
    True -> {
      use progress <- result.try(work.progress(config.router, scope))
      case progress {
        work.Working | work.Resolved -> Ok(None)
        work.Finished(reason) -> Ok(Some(Finish(lease.id, reason)))
        work.Checked(digest, pin, path) -> {
          use _ <- result.try(require(pin == config.pin, "checked candidate pin differs from its authorized admission"))
          Ok(Some(Publish(publisher.Candidate(lease.id, lease.gap, pin, path, digest))))
        }
      }
    }
  }
}

fn run_work(root, db, config: Config, task: Work, beats) {
  case task {
    Reconcile(id) -> publisher.reconcile(db, config.publish, id) |> result.map(fn(_) { Nil })
    RepairRead(pending) -> reconcile_repair(db, config, pending)
    RepairWrite(intent, frozen, profile) -> {
      let outcome = publish_repair(root, db, config, profile, intent, frozen)
      finish_repair_preflight(db, intent.id, outcome)
    }
    Finish(id, reason) -> {
      use confirmed <- result.try(publisher.reconcile(db, config.publish, id))
      use pending <- result.try(publisher.pending(db, id))
      case confirmed, pending {
        Some(_), _ -> journal.queue_release(db, id, "submitted")
        None, True -> Ok(Nil)
        None, False -> journal.queue_release(db, id, reason)
      }
    }
    Publish(candidate) -> {
      use _ <- result.try(authorize_publication(db, config, candidate.lease))
      use lease <- result.try(exact_lease(db, candidate.lease))
      use grant <- result.try(desk.decode_grant(lease.raw))
      use _ <- result.try(publisher.poll(db, config.publish, candidate,
        fn() { request_final(beats) },
        fn() {
          use _ <- result.try(require_owner(root))
          authorize_publication(db, config, candidate.lease)
        },
        assignment(grant),
      ))
      journal.queue_release(db, candidate.lease, "submitted")
    }
  }
}

fn repair_config(config: Config) -> Result(repair.Config, String) {
  let error = "native repair requires the operator-bound verifier and evidence configuration"
  use path <- result.try(os.env("PNP_REPAIR_CONFIG") |> result.replace_error(error))
  use digest <- result.try(os.env("PNP_REPAIR_CONFIG_SHA256") |> result.replace_error(error))
  use profile <- result.try(repair.configure(path, digest))
  use _ <- result.try(require(profile.inputs.pin == config.pin, "repair verifier pin differs from the desk owner pin"))
  Ok(profile)
}

fn start_repair_check(root, db, config, profile) {
  use next <- result.try(repair.begin_check(db))
  case next {
    None -> Ok(Nil)
    Some(intent) -> {
      let _ = process.spawn(fn() {
        note("repair check", with_db(root, fn(db) {
          let outcome = check_repair(root, db, config, profile, intent)
          finish_repair_preflight(db, intent.id, outcome)
        }))
      })
      Ok(Nil)
    }
  }
}

fn repair_context(db, config: Config, intent: repair.Intent) {
  use prior <- result.try(repair.binding(db, config.publish, intent.pr))
  use _ <- result.try(require(repair.matches(intent, prior), "repair is no longer bound to the current published head"))
  use lease <- result.try(exact_lease(db, intent.lease))
  use grant <- result.try(desk.decode_grant(lease.raw))
  use _ <- result.try(require(lease.admitted && lease.gap == intent.gap
    && grant.lease == intent.lease && grant.id == intent.gap
    && prior.original.pin == config.pin, "repair lost its original native proof generation"))
  Ok(#(prior, grant))
}

fn authorize_repair(root, db, config, intent: repair.Intent) {
  use _ <- result.try(require_owner(root))
  use _ <- result.try(require_clear_stop(db, config))
  use _ <- result.try(require(!set.contains(config.fences.publication_gaps, intent.gap),
    "gap has an outstanding legacy publication fence"))
  use active <- result.try(journal.leases(db))
  use _ <- result.try(require(!list.any(active, fn(lease: journal.Lease) {
    lease.gap == intent.gap && lease.id != intent.lease && !lease.terminal
  }), "repair conflicts with another live grant for the same gap"))
  use attempts <- result.try(journal.pending(db))
  use _ <- result.try(require(!list.any(attempts, fn(attempt: journal.Attempt) {
    case attempt.action {
      journal.Beat(id) | journal.Release(id, _) -> id == intent.lease
      journal.Take(_) -> True
    }
  }), "repair must wait for exact reconciliation of an unresolved desk request"))
  repair_context(db, config, intent)
}

fn check_repair(root, db, config, profile: repair.Config, intent: repair.Intent) {
  use #(prior, grant) <- result.try(authorize_repair(root, db, config, intent))
  use _ <- result.try(repair.prove_rejection(profile, intent, prior, grant.path, grant.statement))
  use _ <- result.try(check_step(config, profile, intent.gap))
  use file <- result.try(list.last(string.split(grant.path, "/")) |> result.replace_error("repair grant has no Lean file"))
  use frozen_root <- result.try(repair.freeze_root(root, intent.id))
  use frozen <- result.try(repair_checker.verify(profile.inputs, grant, intent.source, file, intent.digest, frozen_root))
  use _ <- result.try(authorize_repair(root, db, config, intent))
  repair.mark_checked(db, intent.id, frozen)
}

fn check_step(config: Config, profile: repair.Config, gap: String) {
  case is_live(config.origin) {
    True -> repair.require_open(profile, gap)
    False -> Ok(Nil)
  }
}

fn publish_repair(root, db, config, profile: repair.Config, intent: repair.Intent, frozen: String) {
  use #(prior, grant) <- result.try(authorize_repair(root, db, config, intent))
  let replacement = publisher.Candidate(intent.lease, intent.gap, config.pin, frozen, intent.digest)
  let send = publisher.replace_repair(config.publish, prior, replacement, assignment(grant),
    fn(head, blob) {
      use _ <- result.try(repair.prove_rejection(profile, intent, prior, grant.path, grant.statement))
      use _ <- result.try(authorize_repair(root, db, config, intent))
      repair.reserve(db, intent.id, head, blob)
    },
    fn() {
      use _ <- result.try(authorize_repair(root, db, config, intent))
      use _ <- result.try(check_step(config, profile, intent.gap))
      authorize_repair(root, db, config, intent) |> result.map(fn(_) { Nil })
    })
  use pending <- result.try(repair.pending(db))
  case pending {
    Some(pending) if pending.intent.id == intent.id -> reconcile_repair(db, config, pending)
    _ -> send
  }
}

fn reconcile_repair(db, config: Config, pending: repair.Pending) {
  use #(prior, _) <- result.try(repair_context(db, config, pending.intent))
  use yes <- result.try(publisher.reconcile_repair(config.publish, prior, pending.head, pending.blob))
  use _ <- result.try(require(yes, "same-PR push awaits exact fork and PR readback; no replay"))
  use _ <- result.try(repair.confirm(db, pending))
  io.println("native intake repair confirmed PR " <> int.to_string(pending.intent.pr) <> " head " <> pending.head)
  Ok(Nil)
}

fn finish_repair_preflight(db, id, outcome) {
  case outcome {
    Ok(_) -> Ok(Nil)
    Error(reason) -> {
      use _ <- result.try(repair.fail_before_push(db, id, reason))
      Error(reason)
    }
  }
}

fn assignment(grant: desk.Grant) -> String {
  json.object([#("gaps", json.array([grant], fn(gap) {
    json.object([
      #("id", json.string(gap.id)), #("file", json.string(gap.path)),
      #("module", json.string(gap.module)), #("statement", json.string(gap.statement)),
      #("imports", json.array(gap.imports, json.string)), #("kind", json.string("check")),
    ])
  }))]) |> json.to_string
}

fn authorize_publication(db, config, id) {
  use _ <- result.try(require_clear_stop(db, config))
  use lease <- result.try(exact_lease(db, id))
  use _ <- result.try(require(
    !set.contains(config.fences.publication_gaps, lease.gap),
    "gap has an outstanding legacy publication fence",
  ))
  use queued <- result.try(journal.release_queued(db, id))
  use attempts <- result.try(journal.pending(db))
  require(!queued && !lease.terminal && !lease.halted && lease.admitted && lease.expires_at > os.millis()
    && !list.any(attempts, fn(attempt: journal.Attempt) {
      case attempt.action {
        journal.Beat(other) | journal.Release(other, _) -> other == id
        journal.Take(_) -> False
      }
    }), "publication requires a confirmed live generation with no unresolved desk mutation")
}

fn final_beat(db, config, id) {
  use _ <- result.try(authorize_publication(db, config, id))
  use outcome <- result.try(perform(db, config, journal.Beat(id)))
  let now = os.millis()
  case outcome {
    journal.Renewed(expiry) if expiry > now -> Ok(Nil)
    _ -> Error("final exact lease beat was not confirmed live")
  }
}

fn note(stage: String, result: Result(a, String)) -> Nil {
  case result {
    Ok(_) -> Nil
    Error(reason) -> io.println_error("native intake " <> stage <> " held: " <> reason)
  }
}

fn require(condition, reason) {
  case condition { True -> Ok(Nil) False -> Error(reason) }
}

fn require_owner(root) {
  require(wire.owner_locked(root), "native intake mutation owner lacks the exact inherited journal lock")
}

@external(erlang, "proof_os_ffi", "read_private")
fn read_private(path: String, byte_limit: Int) -> Result(String, String)

@external(erlang, "proof_generation_ffi", "path_exists")
fn path_exists(path: String) -> Result(Bool, String)

@external(erlang, "proof_generation_ffi", "sync_directory")
fn sync_directory(path: String) -> Result(Nil, String)

@external(erlang, "proof_generation_ffi", "new_identity")
fn new_identity() -> String

@external(erlang, "proof_generation_ffi", "publish_marker")
fn publish_marker(path: String, temporary: String, contents: String) -> Result(Nil, String)
