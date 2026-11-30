//// Owner-driven handoff of one ordinary prove lease; no desk intake.

import gleam/bit_array
import gleam/dict
import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode.{type Decoder}
import gleam/erlang/atom
import gleam/int
import gleam/json
import gleam/list
import gleam/option.{None, Some}
import gleam/result
import gleam/string
import gleam/uri
import proof_runtime/handoff
import proof_runtime/ordinary_desk as desk
import proof_runtime/ordinary_lease as lease
import proof_runtime/ordinary_slot as slot
import proof_runtime/os
import proof_runtime/proof_inputs
import proof_runtime/protocol
import sqlight

const marker = "/ordinary-canary.json"
const database = "/ordinary.sqlite3"
const owner_marker = "/.ordinary-slot-owner"
const retired_marker = "/.ordinary-slot-retired"

fn owner_binding(root: String, identity: String) -> String {
  json.to_string(json.object([#("state", json.string(root)), #("registry", json.string(identity))]))
}

const max_transfer_bytes = 2_097_152

type Config {
  Config(router: String, identity: String, origin: desk.Origin, handle: String)
}

type Transfer {
  Transfer(id: String, receipt_sha256: String)
}

@internal
pub fn run(root: String, args: List(String)) -> Result(String, String) {
  case args {
    ["init", router, origin, handle] -> init(root, router, origin, handle)
    ["retire", router] -> retire(root, router)
    _ -> {
      use config <- result.try(load_config(root))
      use actual <- result.try(bound_registry(config))
      use _ <- result.try(require_unretired(config.router))
      use owner <- result.try(read_private(config.router <> owner_marker, 4096))
      use _ <- result.try(case owner == owner_binding(root, actual) {
        True -> Ok(Nil)
        False -> Error("routing registry already binds a different ordinary slot journal")
      })
      use exists <- result.try(path_exists(root <> database))
      case exists {
        False -> Error("ordinary journal is missing; restore the original state")
        True -> use_db(root, fn(db) {
          use _ <- result.try(slot.validate_schema(db))
          command(config, db, args)
        })
      }
    }
  }
}

fn bound_registry(config: Config) {
  use identity <- result.try(handoff.registry_identity(config.router))
  case identity == config.identity {
    True -> Ok(identity)
    False -> Error("canary is bound to another routing registry")
  }
}

fn require_binding_lock(router) {
  case os.env("PNP_ORDINARY_BINDING_LOCK") {
    Ok(locked) if locked == router -> Ok(Nil)
    _ -> Error("ordinary binding updates require the native launcher locks")
  }
}

fn require_unretired(router) {
  use retired <- result.try(path_exists(router <> retired_marker))
  case retired {
    True -> Error("the ordinary binding on this registry is retired")
    False -> Ok(Nil)
  }
}

fn retire(root, router) {
  use _ <- result.try(require_binding_lock(router))
  use config <- result.try(load_config(root))
  use _ <- result.try(case config.router == router && root != router {
    True -> Ok(Nil)
    False -> Error("retirement requires the exact bound handoff root")
  })
  use identity <- result.try(bound_registry(config))
  let binding = owner_binding(root, identity)
  let active = router <> owner_marker
  let archive = router <> retired_marker
  use archived <- result.try(path_exists(archive))
  use is_active <- result.try(path_exists(active))
  use owner <- result.try(case is_active {
    True -> read_private(active, 4096) |> result.map(Some)
    False -> Ok(None)
  })
  use _ <- result.try(case archived, owner {
    True, _ -> {
      use saved <- result.try(read_private(archive, 4096))
      case saved == binding {
        True -> Ok(Nil)
        False -> Error("retirement archive does not match this exact ordinary binding")
      }
    }
    False, Some(current) if current == binding -> Ok(Nil)
    False, _ -> Error("retirement requires this exact active ordinary binding")
  })
  use _ <- result.try(check_retirable(root))
  use _ <- result.try(case archived {
    True -> Ok(Nil)
    False -> publish_marker(archive, router <> "/.ordinary-retire-" <> new_identity(), binding)
  })
  // Before the archive is published, the original binding is still usable.
  // Once published it fences ordinary commands; make it durable before
  // releasing the active name that desk-owner init claims exclusively.
  use _ <- result.try(sync_directory(router))
  use _ <- result.try(case owner {
    Some(current) if current == binding -> case delete_file(active) == atom.to_dynamic(atom.create("ok")) {
      True -> sync_directory(router)
      False -> Error("cannot release the archived ordinary binding; retry retirement")
    }
    // A completed retirement may already have a successor. Never unlink it.
    _ -> Ok(Nil)
  })
  Ok(protocol.ok(json.null()))
}

fn check_retirable(root) {
  let path = "file:" <> uri.percent_encode(root <> database) <> "?mode=ro"
  use db <- with_journal(path)
  use _ <- result.try(slot.validate_schema(db))
  let row = {
    use lease <- decode.field(0, sqlight.decode_bool())
    use intent <- decode.field(1, sqlight.decode_bool())
    decode.success(#(lease, intent))
  }
  use rows <- result.try(sqlight.query(
    "SELECT EXISTS(SELECT 1 FROM ordinary_leases WHERE ended=0 OR close_confirmed=0),
            EXISTS(SELECT 1 FROM ordinary_intents WHERE result IS NULL)",
    db, [], row,
  ) |> result.replace_error("cannot verify the ordinary retirement fences"))
  case rows {
    [#(False, False)] -> Ok(Nil)
    _ -> Error("retirement requires no held lease, unresolved operation, or scope needing close")
  }
}

@external(erlang, "file", "delete")
fn delete_file(path: String) -> Dynamic

fn init(root, router, origin, handle) {
  use _ <- result.try(require_binding_lock(router))
  use _ <- result.try(configured_origin(origin))
  use _ <- result.try(case root != router && valid_handle(handle) {
    True -> Ok(Nil)
    False -> Error("ordinary init requires a separate registry and a valid desk handle")
  })
  use _ <- result.try(list.try_each([marker, database, "/runtime.sqlite3", "/handoff-owner"], fn(name) {
    use exists <- result.try(path_exists(root <> name))
    case exists {
      False -> Ok(Nil)
      True -> Error("canary init requires a fresh private root")
    }
  }))
  use identity <- result.try(handoff.registry_identity(router))
  use _ <- result.try(require_unretired(router))
  // A second private state directory must not get independent desk mutation
  // authority even if managed proof admission itself would replay its lead.
  use marker_exists <- result.try(path_exists(router <> owner_marker))
  use _ <- result.try(case marker_exists {
    True -> Error("routing registry already binds an ordinary slot journal")
    False -> publish_marker(
      router <> owner_marker,
      router <> "/.ordinary-owner-" <> new_identity(),
      owner_binding(root, identity),
    )
  })
  use _ <- result.try(sync_directory(router))
  let config = json.to_string(json.object([
    #("router", json.string(router)), #("identity", json.string(identity)),
    #("origin", json.string(origin)), #("handle", json.string(handle)),
  ]))
  use _ <- result.try(publish_marker(root <> marker, root <> "/.ordinary-" <> new_identity(), config))
  use _ <- result.try(use_db(root, slot.init))
  use _ <- result.try(sync_directory(root))
  Ok(protocol.ok(json.null()))
}

fn load_config(root) {
  let decoder = {
    use router <- decode.field("router", decode.string)
    use identity <- decode.field("identity", decode.string)
    use origin <- decode.field("origin", decode.string)
    use handle <- decode.field("handle", decode.string)
    case configured_origin(origin), valid_handle(handle) {
      Ok(origin), True -> decode.success(Config(router, identity, origin, handle))
      _, _ -> decode.failure(Config(router, identity, desk.Production, handle), "ordinary configuration")
    }
  }
  use raw <- result.try(read_private(root <> marker, 4096))
  json.parse(raw, decoder) |> result.replace_error("cannot read ordinary configuration")
}

fn configured_origin(origin: String) -> Result(desk.Origin, String) {
  case origin, loopback(origin) {
    "production", _ -> Ok(desk.Production)
    _, True -> Ok(desk.Loopback(origin))
    _, _ -> Error("ordinary origin must be production or an HTTPS IPv4 loopback port")
  }
}

fn loopback(origin: String) -> Bool {
  case string.split_once(origin, "https://127.0.0.1:") {
    Ok(#("", text)) -> case int.parse(text) {
      Ok(port) -> port > 0 && port <= 65535 && int.to_string(port) == text
      Error(_) -> False
    }
    _ -> False
  }
}

fn use_db(root, run) {
  use db <- with_journal(root <> database)
  use _ <- result.try(sqlight.exec("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;", db)
    |> result.replace_error("cannot initialize journal durability"))
  run(db)
}

fn with_journal(path, run) {
  use db <- result.try(sqlight.open(path)
    |> result.replace_error("cannot open ordinary journal"))
  let outcome = run(db)
  case outcome, sqlight.close(db) {
    Error(reason), _ -> Error(reason)
    Ok(value), Ok(_) -> Ok(value)
    Ok(_), Error(_) -> Error("cannot close ordinary journal")
  }
}

fn command(config: Config, db, args) {
  use _ <- result.try(case config.origin, args {
    desk.Production, ["import", _, _]
    | desk.Production, ["renew"]
    | desk.Production, ["release", _]
    | desk.Production, ["reconcile"]
    | desk.Production, ["observe", _] -> case os.env("PNP_ORDINARY_DESK_SERIALIZED") {
      Ok("1") -> Ok(Nil)
      _ -> Error("production desk calls require the shared Proof Ops desk lock")
    }
    _, _ -> Ok(Nil)
  })
  case args {
    ["import", file, pin] -> import_transfer(config, db, file, pin)
    ["observe", file] -> observe(config, db, file)
    ["adopt", file, pin] -> case config.origin {
      desk.Production -> Error("production requires an owner-published transfer")
      desk.Loopback(_) -> {
        use _ <- result.try(require_pin(pin))
        use raw <- result.try(os.read(file))
        attach(config, db, raw, None, pin)
      }
    }
    ["resume"] -> admit(config, db)
    ["renew"] -> finish_operation(config, db, lease.renew(db, config.origin, os.millis()))
    ["release", reason] -> finish_operation(config, db, lease.release(db, config.origin, reason, os.millis()))
    ["reconcile"] -> {
      use debt <- result.try(slot.needs_close(db))
      case debt {
        Some(_) -> finish_operation(config, db, Ok(lease.Ended))
        None -> finish_operation(config, db, lease.reconcile(db, config.origin, os.millis()))
      }
    }
    ["halt", scope, reason] -> halt(config, db, scope, reason)
    ["checked", digest] -> {
      use held <- result.try(live_slot(db))
      route(config, held.scope, "checked_candidate", [#("sha256", json.string(digest))])
    }
    ["status"] -> status(db)
    _ -> Error("ordinary commands: init ROUTER ORIGIN HANDLE | retire ROUTER | observe FILE | import HANDOFF_FILE PIN | adopt FIXTURE_RECEIPT PIN | resume | renew | release REASON | reconcile | halt SCOPE expiry|upstream-stop | checked SHA256 | status")
  }
}

// A pre-arm read-only probe does not import or reserve an Omp-owned lease.
fn observe(config: Config, db, path) {
  use current <- result.try(slot.held(db))
  use _ <- result.try(case current {
    None -> Ok(Nil)
    Some(_) -> Error("read-only qualification requires an empty ordinary slot")
  })
  let input = {
    use lease <- decode.field("lease", decode.string)
    use gap <- decode.field("gap", decode.string)
    decode.success(#(lease, gap))
  }
  use raw <- result.try(read_private(path, 4096))
  use #(lease, gap) <- result.try(json.parse(raw, input)
    |> result.replace_error("expected an exact read-only lease and gap"))
  use value <- result.try(desk.observe(config.origin, lease, gap, config.handle))
  Ok(protocol.ok(json.object([
    #("gap", json.string(value.gap)),
    #("live", json.bool(value.live)),
    #("expires_at", json.nullable(value.expires_at, json.int)),
    #("terms", json.object([
      #("issued_at", json.int(value.terms.issued_at)),
      #("kind", json.string(value.terms.kind)),
      #("level", json.string(value.terms.level)),
      #("points", json.int(value.terms.points)),
      #("reductions_open", json.bool(value.terms.reductions_open)),
    ])),
  ])))
}

fn require_pin(pin: String) -> Result(Nil, String) {
  case proof_inputs.accepted_pin(pin) {
    True -> Ok(Nil)
    False -> Error("expected an exact registered proof pin")
  }
}

fn import_transfer(config: Config, db, file: String, pin: String) {
  use _ <- result.try(require_pin(pin))
  use raw <- result.try(read_private(file, max_transfer_bytes))
  use #(transfer, receipt) <- result.try(decode_transfer(config, raw))
  attach(config, db, receipt, Some(transfer), pin)
}

fn decode_transfer(config: Config, raw: String) -> Result(#(Transfer, String), String) {
  let invalid = "invalid ordinary transfer envelope"
  let decoder = {
    use fields <- decode.then(decode.dict(decode.string, decode.dynamic))
    use version <- decode.field("version", decode.int)
    use id <- decode.field("transfer_id", decode.string)
    use registry <- decode.field("registry_id", decode.string)
    use handle <- decode.field("handle", decode.string)
    use receipt <- decode.field("receipt", decode.string)
    use sha256 <- decode.field("receipt_sha256", decode.string)
    decode.success(#(dict.size(fields), version, id, registry, handle, receipt, sha256))
  }
  use value <- result.try(strict_json(trim_json_space(raw)) |> result.replace_error(invalid))
  use #(size, version, id, registry, handle, receipt, sha256) <-
    result.try(decode.run(value, decoder) |> result.replace_error(invalid))
  case size == 6 && version == 1 && string.byte_size(id) == 32
    && lower_hex(bit_array.from_string(id)) && registry == config.identity
    && handle == config.handle && sha256 == os.sha256(receipt) {
    True -> Ok(#(Transfer(id, sha256), receipt))
    False -> Error(invalid)
  }
}

fn lower_hex(value: BitArray) -> Bool {
  case value {
    <<>> -> True
    <<digit, rest:bytes>> if digit >= 48 && digit <= 57 || digit >= 97 && digit <= 102 ->
      lower_hex(rest)
    _ -> False
  }
}

fn attach(config: Config, db, receipt, transfer, pin) {
  // JSON whitespace is valid, but the persisted digest covers all original bytes.
  use grant <- result.try(desk.decode_grant(trim_json_space(receipt)))
  let #(receipt_sha256, transfer_id) = case transfer {
    Some(Transfer(id, digest)) -> #(digest, Some(id))
    None -> #(os.sha256(receipt), None)
  }
  let scope = "lease-" <> os.sha256(grant.lease)
  let request = admission(grant, scope, pin, config.origin, transfer)
  use _ <- result.try(lease.attach(
    db, config.origin, config.handle, scope, grant, receipt_sha256,
    transfer_id, config.identity, request,
  ))
  admit(config, db)
}

fn admission(grant: desk.Grant, scope, pin, origin, transfer) {
  let file = list.last(string.split(grant.path, "/")) |> result.unwrap("")
  let brief = "Prove the exact assigned statement. Allowed project imports: "
    <> string.join(grant.imports, ", ") <> ". Assignment: " <> grant.id
  // The same lease keeps one scope even in a different journal. Bind the
  // owner's transfer and receipt to its exact registry admission hash.
  let binding = case transfer {
    None -> []
    Some(Transfer(id, sha256)) -> {
      let live = case origin {
        desk.Production -> [#("live_handoff", json.bool(True))]
        desk.Loopback(_) -> []
      }
      [#("transfer_id", json.string(id)), #("receipt_sha256", json.string(sha256)), ..live]
    }
  }
  json.to_string(json.object([
    #("command", json.string("start")), #("grant", json.string(scope)),
    #("module", json.string(grant.module)), #("statement", json.string(grant.statement)),
    #("file", json.string(file)), #("prompt", json.string(brief)),
    #("proof_pin", json.string(pin)), ..binding,
  ]))
}

fn admit(config, db) {
  use held <- result.try(live_slot(db))
  use #(identity, raw) <- result.try(slot.binding(db, held.lease))
  use _ <- result.try(expected_registry(config, identity))
  use response <- result.try(handoff.admit_bound(config.router, identity, raw))
  use lead <- result.try(reply_data(response, decode.int))
  case lead > 0 {
    False -> Error("managed admission did not identify its lead")
    True -> {
      use _ <- result.try(slot.mark_admitted(db, held.lease))
      Ok(protocol.ok(json.object([
        #("scope", json.string(held.scope)), #("lead", json.int(lead)),
        #("transfer_id", json.nullable(held.transfer_id, json.string)),
      ])))
    }
  }
}

fn live_slot(db) -> Result(slot.Slot, String) {
  use value <- result.try(slot.held(db))
  let now = os.millis()
  case value {
    Some(held) if held.expires_at > now -> {
      use pending <- result.try(slot.pending(db, held.lease))
      case list.any(pending, fn(intent) {
        case intent.operation {
          slot.Release(_) -> True
          _ -> False
        }
      }) {
        True -> Error("lease release is unconfirmed; reconcile before continuing")
        False -> Ok(held)
      }
    }
    _ -> Error("no confirmed unexpired lease in the canary")
  }
}

fn finish_operation(config, db, outcome) {
  use outcome <- result.try(outcome)
  case outcome {
    lease.Renewed(expiry) -> Ok(protocol.ok(json.object([
      #("outcome", json.string("renewed")), #("expires_at", json.int(expiry)),
    ])))
    lease.Released | lease.Ended -> {
      use _ <- result.try(close_work(config, db))
      let label = case outcome {
        lease.Released -> "released"
        _ -> "lease_ended"
      }
      Ok(protocol.ok(json.object([#("outcome", json.string(label))])))
    }
  }
}

// Local cancellation is not a desk release, even when the last known expiry
// has passed. Keep the lease and any uncertain external effect for readback.
fn halt(config, db, scope, reason) {
  use current <- result.try(slot.held(db))
  let now = os.millis()
  case current, reason {
    Some(held), "expiry" if held.scope == scope && held.expires_at <= now ->
      halt_scope(config, db, held, "ordinary lease expired locally")
    Some(held), "upstream-stop" if held.scope == scope ->
      halt_scope(config, db, held, "operator confirmed upstream STOP")
    _, _ -> Error("halt requires the exact held scope and confirmed STOP or elapsed expiry")
  }
}

fn halt_scope(config, db, held: slot.Slot, reason) {
  use _ <- result.try(fence_scope(config, db, held.lease, held.scope, reason))
  Ok(protocol.ok(json.object([
    #("scope", json.string(held.scope)),
    #("outcome", json.string("work_halted")),
  ])))
}

fn close_work(config: Config, db) {
  use debt <- result.try(slot.needs_close(db))
  case debt {
    None -> Ok(Nil)
    Some(#(lease, scope, identity)) -> {
      use _ <- result.try(expected_registry(config, identity))
      use _ <- result.try(fence_scope(config, db, lease, scope, "ordinary lease ended"))
      slot.close_confirmed(db, lease)
    }
  }
}

fn fence_scope(config, db, lease, scope, reason) {
  use #(identity, raw) <- result.try(slot.binding(db, lease))
  use _ <- result.try(expected_registry(config, identity))
  use routed <- result.try(handoff.fence_admission(config.router, identity, scope, raw))
  case routed {
    False -> Ok(Nil)
    True -> resolve_bound(config, scope, reason)
  }
}

fn resolve_bound(config, scope, reason) {
  use phase <- result.try(grant_status(config, scope))
  case phase {
    "absent" | "resolved" -> Ok(Nil)
    "open" -> {
      // A lost local resolve reply is reconciled by a later grant_status,
      // not assumed to mean that the scope remains open.
      use _ <- result.try(route(config, scope, "resolve", [#("reason", json.string(reason))]))
      use confirmed <- result.try(grant_status(config, scope))
      case confirmed {
        "resolved" -> Ok(Nil)
        _ -> Error("the lease ended but its grant is not yet resolved")
      }
    }
    _ -> Error("unknown managed grant state")
  }
}

fn grant_status(config, scope) {
  use response <- result.try(route(config, scope, "grant_status", []))
  reply_data(response, decode.string)
}

fn route(config: Config, scope, command, extra) {
  let target = case command { "resolve" -> "grant" _ -> "scope" }
  let raw = json.to_string(json.object([
    #("command", json.string(command)), #(target, json.string(scope)), ..extra,
  ]))
  use response <- result.try(handoff.route(config.router, scope, raw))
  use _ <- result.try(reply_data(response, decode.dynamic))
  Ok(response)
}

fn expected_registry(config: Config, expected: String) {
  case config.identity == expected {
    True -> Ok(Nil)
    False -> Error("scope ownership belongs to another routing registry")
  }
}

fn reply_data(raw: String, data: Decoder(a)) -> Result(a, String) {
  let decoder = {
    use ok <- decode.field("ok", decode.bool)
    case ok {
      True -> decode.field("data", data, fn(value) { decode.success(Ok(value)) })
      False -> decode.field("error", decode.string, fn(reason) { decode.success(Error(reason)) })
    }
  }
  json.parse(raw, decoder) |> result.replace_error("invalid managed operation reply") |> result.flatten
}

fn status(db) {
  use held <- result.try(slot.held(db))
  use debt <- result.try(slot.needs_close(db))
  use active <- result.try(case held {
    None -> Ok(json.null())
    Some(slot) -> {
      use pending <- result.try(slot.pending(db, slot.lease))
      Ok(json.object([
        #("transfer_id", json.nullable(slot.transfer_id, json.string)),
        #("scope", json.string(slot.scope)), #("gap", json.string(slot.gap)),
        #("expires_at", json.int(slot.expires_at)), #("admitted", json.bool(slot.admitted)),
        #("pending", json.array(pending, fn(intent: slot.Intent) {
          json.string(case intent.operation {
            slot.Renew -> "renew"
            slot.Release(_) -> "release"
            slot.Publish(_, _) -> "publish"
          })
        })),
      ]))
    }
  })
  Ok(protocol.ok(json.object([
    #("current", active), #("needs_close", case debt {
      Some(#(_, scope, _)) -> json.string(scope)
      None -> json.null()
    }),
  ])))
}

@external(erlang, "proof_provider_ffi", "desk_handle")
fn valid_handle(handle: String) -> Bool

@external(erlang, "proof_provider_ffi", "strict_json")
fn strict_json(body: String) -> Result(Dynamic, Nil)

@external(erlang, "proof_os_ffi", "read_private")
fn read_private(path: String, byte_limit: Int) -> Result(String, String)

@external(erlang, "proof_os_ffi", "trim_json_space")
fn trim_json_space(text: String) -> String

@external(erlang, "proof_generation_ffi", "path_exists")
fn path_exists(path: String) -> Result(Bool, String)

@external(erlang, "proof_generation_ffi", "sync_directory")
fn sync_directory(path: String) -> Result(Nil, String)

@external(erlang, "proof_generation_ffi", "new_identity")
fn new_identity() -> String

@external(erlang, "proof_generation_ffi", "publish_marker")
fn publish_marker(path: String, temp: String, contents: String) -> Result(Nil, String)
