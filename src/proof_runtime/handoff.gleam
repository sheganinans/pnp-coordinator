//// Local routing authority. This database never opens a generation's journal.

import gleam/bit_array
import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode.{type Decoder}
import gleam/int
import gleam/erlang/atom
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string
import gleam/string_tree
import gleam/uri
import proof_runtime/generation
import proof_runtime/os
import proof_runtime/proof_inputs
import proof_runtime/protocol
import sqlight.{type Connection, type Value}

const database_name = "/handoff.sqlite3"

const owner_name = "/handoff-owner"

const application_id = 0x504e5048

const max_request_bytes = 1_048_576

const max_socket_frame = 4_194_304

const snapshot_limit = 1000

const schema = "
CREATE TABLE handoff_registry (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  identity TEXT NOT NULL
) STRICT;
CREATE TABLE handoff_generations (
  generation TEXT NOT NULL PRIMARY KEY,
  state TEXT NOT NULL UNIQUE,
  identity TEXT NOT NULL UNIQUE
) STRICT;
CREATE TABLE handoff_current (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  generation TEXT NOT NULL REFERENCES handoff_generations(generation)
) STRICT;
CREATE TABLE handoff_grants (
  grant TEXT NOT NULL PRIMARY KEY,
  generation TEXT NOT NULL REFERENCES handoff_generations(generation),
  admission_sha256 TEXT NOT NULL
) STRICT;
PRAGMA application_id = 0x504e5048;
PRAGMA user_version = 1;
"

type Access {
  ReadOnly
  ReadWrite
  ReadAdvisory
}

type Endpoint {
  Endpoint(generation: String, state: String, identity: String)
}

/// Establish a new routing authority. A failed initialization after marker
/// publication is fenced just like a missing or mismatched existing database.
pub fn init(root: String) -> Result(String, String) {
  use _ <- result.try(require_private_root(root))
  use _ <- result.try(list.try_each(
    [owner_name, database_name, database_name <> "-wal", database_name <> "-shm",
      database_name <> "-journal", "/runtime.sqlite3", "/managed-generation"],
    fn(name) {
      use exists <- result.try(path_exists(root <> name))
      case exists {
        False -> Ok(Nil)
        True -> Error("handoff init requires a pristine registry root")
      }
    },
  ))
  let identity = new_identity()
  use _ <- result.try(publish_marker(
    root <> owner_name,
    root <> "/.handoff-owner-" <> identity <> ".tmp",
    identity,
  ) |> result.replace_error("cannot exclusively publish handoff owner marker"))
  use _ <- result.try(sync_directory(root))
  use _ <- result.try(with_database(root <> database_name, "rwc", 5000, fn(db) {
    use _ <- result.try(require_wal(db, "PRAGMA journal_mode=WAL"))
    use _ <- result.try(configure_writer(db))
    transaction(db, fn() {
      use _ <- result.try(exec(db, schema, "cannot initialize handoff registry"))
      execute(db, "INSERT INTO handoff_registry VALUES (1,?)", [sqlight.text(identity)])
    })
  }))
  use _ <- result.try(sync_directory(root))
  Ok(protocol.ok(json.object([#("router_identity", json.string(identity))])))
}

/// Verify this exact registry before a managed boot marker binds to it.
pub fn registry_identity(root: String) -> Result(String, String) {
  with_registry(root, ReadOnly, fn(_, identity) { Ok(identity) })
}

/// The managed host checks the reservation, not merely caller-supplied guards.
pub fn authorized(
  root: String,
  router_identity: String,
  generation: String,
  identity: String,
  grant: String,
  fingerprint: String,
) -> Result(Nil, String) {
  use stored <- result.try(reservation(root, router_identity, generation, identity, grant))
  case stored == fingerprint {
    True -> Ok(Nil)
    False -> Error("grant does not match its handoff reservation")
  }
}

/// Return whether this exact admission is already fenced. The managed host
/// rechecks the registry before it exposes an immutable candidate path.
@internal
pub fn intake_authorized(
  root: String,
  router_identity: String,
  generation: String,
  identity: String,
  grant: String,
  fingerprint: String,
) -> Result(Bool, String) {
  use stored <- result.try(reservation(root, router_identity, generation, identity, grant))
  let fenced = "fenced:" <> fingerprint
  case stored {
    _ if stored == fingerprint -> Ok(False)
    _ if stored == fenced -> Ok(True)
    _ -> Error("grant does not match its native intake reservation")
  }
}

fn reservation(root, router_identity, generation, identity, grant) {
  with_registry(root, ReadOnly, fn(db, owner_identity) {
    use _ <- result.try(case owner_identity == router_identity {
      True -> Ok(Nil)
      False -> Error("managed generation belongs to a different handoff registry")
    })
    use owner <- result.try(ownership(db, grant))
    case owner {
      Some(#(endpoint, stored)) if endpoint.generation == generation
        && endpoint.identity == identity -> Ok(stored)
      _ -> Error("grant does not match its handoff reservation")
    }
  })
}

/// Permanently revoke the exact admission; retain its original digest and
/// generation. The prefix cannot equal a SHA-256, so even an older host that
/// only compares hashes will refuse a queued admission after this commits.
@internal
pub fn fence_admission(root: String, identity: String, grant: String, raw: String) -> Result(Bool, String) {
  fence_reservation(root, identity, grant, os.sha256(raw))
  |> result.map(fn(endpoint) {
    case endpoint {
      Some(_) -> True
      None -> False
    }
  })
}

fn fence_reservation(root: String, identity: String, grant: String, original: String) -> Result(Option(Endpoint), String) {
  use _ <- result.try(require_identifier(grant, "grant"))
  let fenced = "fenced:" <> original
  let unrouted = "unrouted:" <> original
  with_registry(root, ReadWrite, fn(db, actual) {
    use _ <- result.try(case identity == actual {
      True -> Ok(Nil)
      False -> Error("attempted to fence admission in another registry")
    })
    transaction(db, fn() {
      use owner <- result.try(ownership(db, grant))
      case owner {
        Some(#(endpoint, stored)) if stored == original -> {
          use _ <- result.try(execute(db,
            "UPDATE handoff_grants SET admission_sha256=? WHERE grant=?",
            [sqlight.text(fenced), sqlight.text(grant)],
          ))
          Ok(Some(endpoint))
        }
        Some(#(endpoint, stored)) if stored == fenced -> Ok(Some(endpoint))
        Some(#(_, stored)) if stored == unrouted -> Ok(None)
        Some(_) -> Error("cannot fence another grant reservation")
        None -> {
          // Bind a terminal reservation before any racing admit can insert.
          use _ <- result.try(reserve(db, grant, unrouted))
          Ok(None)
        }
      }
    })
  })
}

pub fn enroll(
  root: String,
  generation: String,
  state: String,
) -> Result(String, String) {
  use _ <- result.try(require_identifier(generation, "generation"))
  use _ <- result.try(case root != state && string.byte_size(socket_path(state)) <= 107 {
    True -> Ok(Nil)
    False -> Error("expected a separate generation state with a valid socket path")
  })
  use db, router_identity <- with_registry(root, ReadWrite)
  use endpoint <- result.try(probe(generation, state, root, router_identity))
  use _ <- result.try(transaction(db, fn() {
    let args = [
      sqlight.text(generation),
      sqlight.text(state),
      sqlight.text(endpoint.identity),
    ]
    use matches <- result.try(query(
      db,
      "SELECT generation,state,identity FROM handoff_generations
       WHERE generation=? OR state=? OR identity=?",
      args,
      endpoint_decoder(),
    ))
    case matches {
      [] -> execute(db, "INSERT INTO handoff_generations VALUES (?,?,?)", args)
      [existing] if existing == endpoint -> Ok(Nil)
      _ -> Error("generation, state, or identity already enrolled with a different binding")
    }
  }))
  Ok(protocol.ok(endpoint_json(endpoint)))
}

pub fn cutover(root: String, generation: String) -> Result(String, String) {
  use _ <- result.try(require_identifier(generation, "generation"))
  use db, router_identity <- with_registry(root, ReadWrite)
  use endpoint <- result.try(enrolled(db, generation))
  // Probe outside the write transaction, just as at enrollment.
  use live <- result.try(probe(generation, endpoint.state, root, router_identity))
  use _ <- result.try(case live == endpoint {
    True -> Ok(Nil)
    False -> Error("enrolled identity does not match generation " <> generation)
  })
  // The endpoint binding cannot change. Only the admission pointer is mutable.
  use _ <- result.try(transaction(db, fn() {
    execute(
      db,
      "INSERT INTO handoff_current VALUES (1,?)
       ON CONFLICT(singleton) DO UPDATE SET generation=excluded.generation",
      [sqlight.text(generation)],
    )
  }))
  Ok(protocol.ok(json.object([#("active", json.string(generation))])))
}

pub fn admit(root: String, raw_json: String) -> Result(String, String) {
  admit_to(root, None, raw_json)
}

@internal
pub fn admit_bound(root: String, identity: String, raw_json: String) -> Result(String, String) {
  admit_to(root, Some(identity), raw_json)
}

fn admit_to(root: String, identity: Option(String), raw_json: String) -> Result(String, String) {
  use request <- result.try(parse_request(raw_json))
  use grant <- result.try(case request.command {
    "start" -> string_field(request.payload, "grant")
    _ -> Error("handoff admission requires a start command")
  })
  use _ <- result.try(require_identifier(grant, "grant"))
  let body = json.string(raw_json)
  // Leave space for the bounded generation name, identity, hash and keys.
  use _ <- result.try(case string_tree.byte_size(json.to_string_tree(body))
    <= max_socket_frame - 512 {
    True -> Ok(Nil)
    False -> Error("managed admission body exceeds socket frame limit")
  })
  let fingerprint = os.sha256(raw_json)
  use endpoint <- result.try(with_registry(root, ReadWrite, fn(db, actual) {
    transaction(db, fn() {
      use _ <- result.try(case identity {
        Some(expected) if expected != actual -> Error("admission belongs to another routing registry")
        _ -> Ok(Nil)
      })
      reserve(db, grant, fingerprint)
    })
  }))
  // The commit and close have completed. No socket call can undo ownership.
  let deliver = case identity {
    Some(_) -> send_intake_control
    None -> send
  }
  deliver(
    endpoint,
    [
      #("command", json.string("start")),
      #("admission_sha256", json.string(fingerprint)),
      #("admission_body", body),
    ],
    "ambiguous admission reply from generation " <> endpoint.generation
      <> "; retry the identical request",
  )
}

pub fn route(root: String, grant: String, raw_json: String) -> Result(String, String) {
  use _ <- result.try(require_identifier(grant, "grant"))
  use request <- result.try(parse_request(raw_json))
  use fields <- result.try(scoped_fields(grant, request))
  use endpoint <- result.try(with_registry(root, ReadOnly, fn(db, _) {
    use owner <- result.try(ownership(db, grant))
    case owner {
      Some(#(endpoint, _)) -> Ok(endpoint)
      None -> Error("unknown grant route: " <> grant)
    }
  }))
  // Do not forward unrelated payload keys to a version's scope handlers.
  send(
    endpoint,
    fields,
    "ambiguous routed reply from generation " <> endpoint.generation,
  )
}

/// Commit the routing fence before asking its original generation to settle
/// the exact scope. Repeating this command obtains definitive local readback.
@internal
pub fn intake_halt(root: String, identity: String, grant: String, raw: String, reason: String) -> Result(String, String) {
  use _ <- result.try(case reason != "" && string.byte_size(reason) <= 300
    && !string.contains(reason, "\u{0000}") {
    True -> Ok(Nil)
    False -> Error("expected a short resolution reason")
  })
  let fingerprint = os.sha256(raw)
  use endpoint <- result.try(fence_reservation(root, identity, grant, fingerprint))
  case endpoint {
    None -> Ok(protocol.ok(json.string("resolved")))
    Some(endpoint) -> send_intake(endpoint, grant, fingerprint, "intake_halt", [
      #("reason", json.string(reason)),
    ])
  }
}

/// Native owner projection only. Unlike generic routing, callers cannot
/// supply the command, its target, or the expected admission fingerprint.
@internal
pub fn intake_progress(root: String, grant: String) -> Result(String, String) {
  use _ <- result.try(require_identifier(grant, "grant"))
  use #(endpoint, stored) <- result.try(with_registry(root, ReadOnly, fn(db, _) {
    use owner <- result.try(ownership(db, grant))
    case owner {
      Some(route) -> Ok(route)
      None -> Error("unknown grant route: " <> grant)
    }
  }))
  case string.split_once(stored, ":") {
    Ok(#("unrouted", fingerprint)) -> case generation.valid_fingerprint(fingerprint) {
      True -> Ok(protocol.ok(json.object([#("state", json.string("resolved"))])))
      False -> Error("invalid unrouted admission fingerprint")
    }
    prefixed -> {
      let fingerprint = case prefixed {
        Ok(#("fenced", fingerprint)) -> fingerprint
        _ -> stored
      }
      send_intake(endpoint, grant, fingerprint, "intake_progress", [])
    }
  }
}

/// Ask only the bound original Worker for a local stopped disposition. The
/// owner may repeat the same operation after an ambiguous reply or a fence.
/// This neither fences the registry nor authorizes any desk operation.
@internal
pub fn intake_stop_disposition(
  root: String,
  registry_identity: String,
  generation_name: String,
  generation_identity: String,
  scope: String,
  admission_fingerprint: String,
  fields: List(#(String, json.Json)),
) -> Result(String, String) {
  use _ <- result.try(require_identifier(scope, "grant"))
  use _ <- result.try(case generation.valid_fingerprint(admission_fingerprint) {
    True -> Ok(Nil)
    False -> Error("invalid stopped-disposition admission fingerprint")
  })
  use _ <- result.try(case list.length(fields) == 7 && list.all(fields, fn(field) {
    case field.0 {
      "proof_pin" | "owner_config_sha256" | "take_attempt" | "take_sha256"
      | "lease" | "gap" | "reason" -> True
      _ -> False
    }
  }) {
    True -> Ok(Nil)
    False -> Error("invalid stopped-disposition operation fields")
  })
  let fenced = "fenced:" <> admission_fingerprint
  use endpoint <- result.try(with_registry(root, ReadOnly, fn(db, actual) {
    case actual == registry_identity {
      False -> Error("stopped disposition belongs to another routing registry")
      True -> {
        use route <- result.try(ownership(db, scope))
        case route {
          Some(#(endpoint, stored)) if endpoint.generation == generation_name
            && endpoint.identity == generation_identity
            && { stored == admission_fingerprint || stored == fenced } -> Ok(endpoint)
          _ -> Error("stopped disposition does not match the original routed admission")
        }
      }
    }
  }))
  send_intake(endpoint, scope, admission_fingerprint, "intake_stop_disposition", fields)
}

/// The exact v1 order is shared by the Worker and the owner verifying its
/// receipt. Do not include transient registry fence state in the hash.
@internal
pub fn stop_disposition_operation(
  router_identity: String,
  generation_name: String,
  generation_identity: String,
  scope: String,
  admission_fingerprint: String,
  pin: String,
  owner_digest: String,
  take_attempt: Int,
  take_digest: String,
  lease: String,
  gap: String,
  reason: String,
) -> String {
  json.array([
    json.string("intake_stop_disposition_v1"), json.string(router_identity),
    json.string(generation_name), json.string(generation_identity), json.string(scope),
    json.string(admission_fingerprint), json.string(pin), json.string(owner_digest),
    json.int(take_attempt), json.string(take_digest), json.string(lease),
    json.string(gap), json.string(reason),
  ], fn(field) { field }) |> json.to_string |> os.sha256
}

fn send_intake(endpoint, grant, fingerprint, command, fields) {
  send_intake_control(
    endpoint,
    [
      #("command", json.string(command)),
      #("scope", json.string(grant)),
      #("admission_sha256", json.string(fingerprint)),
      ..fields
    ],
    "ambiguous native work reply from generation " <> endpoint.generation,
  )
}

@internal
pub fn intake_ready(root: String, identity: String, pin: String, live: Bool) -> Result(Nil, String) {
  use endpoint <- result.try(with_registry(root, ReadOnly, fn(db, actual) {
    case actual == identity {
      True -> active_endpoint(db)
      False -> Error("intake readiness belongs to another routing registry")
    }
  }))
  use raw <- result.try(send_intake_control(endpoint, [
    #("command", json.string("intake_ready")),
    #("proof_pin", json.string(pin)),
    #("live_handoff", json.bool(live)),
  ], "active intake generation did not confirm readiness"))
  use response <- result.try(json.parse(raw, envelope(decode.bool))
    |> result.replace_error("invalid intake readiness reply"))
  case response {
    Ok(True) -> Ok(Nil)
    _ -> Error("active intake generation is not ready for this exact proof pin")
  }
}

pub fn status(root: String) -> Result(String, String) {
  use db, router_identity <- with_registry(root, ReadOnly)
  use rows <- result.try(query(
    db,
    "SELECT generation,state,identity,(SELECT generation FROM handoff_current)
     FROM handoff_generations ORDER BY generation LIMIT ?",
    [sqlight.int(snapshot_limit + 1)],
    {
      use endpoint <- decode.then(endpoint_decoder())
      use active <- decode.field(3, decode.optional(decode.string))
      decode.success(#(endpoint, active))
    },
  ))
  use _ <- result.try(case list.length(rows) > snapshot_limit {
    True -> Error("handoff generation snapshot limit exceeded")
    False -> Ok(Nil)
  })
  let active = case rows {
    [#(_, active), ..] -> active
    [] -> None
  }
  let endpoints = json.array(rows, fn(row) { endpoint_json(row.0) })
  Ok(protocol.ok(json.object([
    #("active", json.nullable(active, json.string)),
    #("router_identity", json.string(router_identity)),
    #("generations", endpoints),
  ])))
}

/// Return only advisory paths. The registry never opens their journals, and
/// contention or a missing generation suppresses context, not the assignment.
@internal
pub fn retained_proof_journals(owner: generation.Identity) -> List(String) {
  let endpoints = with_registry(owner.router, ReadAdvisory, fn(db, identity) {
    use _ <- result.try(case identity == owner.router_identity {
      True -> Ok(Nil)
      False -> Error("handoff registry identity changed")
    })
    query(
      db,
      "SELECT generation,state,identity FROM handoff_generations
       WHERE identity<>? ORDER BY generation LIMIT 9",
      [sqlight.text(owner.identity)],
      endpoint_decoder(),
    )
  })
  case result.unwrap(endpoints, []) {
    [_, _, _, _, _, _, _, _, _, ..] -> []
    rows ->
      list.filter_map(rows, fn(endpoint) {
        let path = endpoint.state <> "/runtime.sqlite3"
        use _ <- result.try(require_private_root(endpoint.state))
        use _ <- result.try(generation.check_managed(endpoint.state, generation.Identity(
          endpoint.generation, endpoint.identity, owner.router, owner.router_identity,
        )))
        use _ <- result.try(require_canonical(path))
        case regular_file(path) {
          True -> Ok(path)
          False -> Error("retained journal is not a regular file")
        }
      })
  }
}

@external(erlang, "filelib", "is_regular")
fn regular_file(path: String) -> Bool

fn require_identifier(id: String, kind: String) -> Result(Nil, String) {
  case generation.identifier(id) {
    True -> Ok(Nil)
    False -> Error("invalid " <> kind <> " identifier")
  }
}

fn require_private_root(root: String) -> Result(Nil, String) {
  use _ <- result.try(require_canonical(root))
  // This call checks the existing directory's exact mode and effective owner.
  os.mkdir_private(root)
}

/// Check every existing path component; never create or follow a symlink.
@internal
pub fn require_canonical(path: String) -> Result(Nil, String) {
  case string.byte_size(path) <= 4095 && proof_inputs.valid_path(path) {
    True -> check_components("", string.split(string.drop_start(path, 1), "/"))
    False -> Error("expected an absolute canonical directory path")
  }
}

@external(erlang, "file", "read_link")
fn read_link(path: String) -> Result(Dynamic, atom.Atom)

fn check_components(prefix: String, parts: List(String)) -> Result(Nil, String) {
  case parts {
    [] -> Ok(Nil)
    [part, ..rest] -> {
      let next = prefix <> "/" <> part
      case read_link(next) {
        Error(reason) -> case atom.to_string(reason) {
          "einval" -> check_components(next, rest)
          _ -> Error("cannot inspect canonical directory path")
        }
        Ok(_) -> Error("expected a canonical directory path without symlinks")
      }
    }
  }
}

fn socket_path(state: String) -> String {
  state <> "/operator.sock"
}

fn probe(
  generation: String,
  state: String,
  root: String,
  router_identity: String,
) -> Result(Endpoint, String) {
  use _ <- result.try(require_canonical(state))
  // request checks effective ownership and exact modes of state and socket.
  use reply <- result.try(
    os.request(socket_path(state), "{\"command\":\"generation_status\"}")
    |> result.map_error(fn(reason) { "cannot probe generation " <> generation <> ": " <> reason }),
  )
  let decoder = {
    use name <- decode.field("generation", decode.string)
    use identity <- decode.field("identity", decode.string)
    use owner <- decode.field("router", decode.string)
    use owner_identity <- decode.field("router_identity", decode.string)
    decode.success(#(name, identity, owner, owner_identity))
  }
  use response <- result.try(json.parse(reply, envelope(decoder))
    |> result.replace_error("ambiguous generation status reply"))
  case response {
    Ok(#(name, identity, owner, owner_identity)) -> {
      case name == generation && valid_identity(identity)
        && owner == root && owner_identity == router_identity {
        True -> Ok(Endpoint(name, state, identity))
        False -> Error("generation status does not match the requested generation or handoff registry")
      }
    }
    Error(reason) -> Error("generation status refused: " <> reason)
  }
}

fn valid_identity(identity: String) -> Bool {
  string.byte_size(identity) == 32 && lower_hex(bit_array.from_string(identity))
}

fn lower_hex(bytes: BitArray) -> Bool {
  case bytes {
    <<>> -> True
    <<byte, rest:bytes>> if byte >= 48 && byte <= 57 || byte >= 97 && byte <= 102 ->
      lower_hex(rest)
    _ -> False
  }
}

fn envelope(data: Decoder(a)) -> Decoder(Result(a, String)) {
  use ok <- decode.field("ok", decode.bool)
  case ok {
    True -> decode.field("data", data, fn(value) { decode.success(Ok(value)) })
    False -> decode.field("error", decode.string, fn(reason) { decode.success(Error(reason)) })
  }
}

fn parse_request(raw: String) -> Result(protocol.Request, String) {
  case string.byte_size(raw) <= max_request_bytes {
    True -> protocol.parse_request(raw)
    False -> Error("handoff request exceeds byte limit")
  }
}

fn string_field(payload: Dynamic, name: String) -> Result(String, String) {
  decode.run(payload, decode.field(name, decode.string, decode.success))
  |> result.replace_error("expected a string " <> name)
}

fn scoped_fields(
  grant: String,
  request: protocol.Request,
) -> Result(List(#(String, json.Json)), String) {
  let payload = request.payload
  case request.command {
    "trace" -> {
      use scope <- result.try(string_field(payload, "scope"))
      use _ <- result.try(require_scope(scope, grant))
      let cursor = decode.optional_field("after", 0, decode.int, decode.success)
      use after <- result.try(decode.run(payload, cursor)
        |> result.replace_error("expected an integer trace cursor"))
      use _ <- result.try(case after >= 0 && after <= 9_223_372_036_854_775_807 {
        True -> Ok(Nil)
        False -> Error("trace cursor is outside the nonnegative SQLite integer range")
      })
      Ok([
        #("command", json.string("trace")),
        #("scope", json.string(grant)),
        #("after", json.int(after)),
      ])
    }
    "resolve" -> {
      use scope <- result.try(string_field(payload, "grant"))
      use _ <- result.try(require_scope(scope, grant))
      use reason <- result.try(string_field(payload, "reason"))
      Ok([
        #("command", json.string("resolve")),
        #("grant", json.string(grant)),
        #("reason", json.string(reason)),
      ])
    }
    "grant_status" -> {
      use scope <- result.try(string_field(payload, "scope"))
      use _ <- result.try(require_scope(scope, grant))
      Ok([#("command", json.string("grant_status")), #("scope", json.string(grant))])
    }
    "checked_candidate" -> {
      use scope <- result.try(string_field(payload, "scope"))
      use _ <- result.try(require_scope(scope, grant))
      use digest <- result.try(string_field(payload, "sha256"))
      Ok([
        #("command", json.string("checked_candidate")),
        #("scope", json.string(grant)),
        #("sha256", json.string(digest)),
      ])
    }
    _ -> Error("unsupported grant-scoped command")
  }
}

fn require_scope(scope: String, grant: String) -> Result(Nil, String) {
  case scope == grant {
    True -> Ok(Nil)
    False -> Error("request scope does not match the grant route")
  }
}

fn send(
  endpoint: Endpoint,
  fields: List(#(String, json.Json)),
  ambiguous: String,
) -> Result(String, String) {
  send_with(endpoint, fields, ambiguous, os.request)
}

fn send_intake_control(endpoint, fields, ambiguous) {
  send_with(endpoint, fields, ambiguous, os.intake_request)
}

fn send_with(endpoint: Endpoint, fields, ambiguous, request) {
  let body = json.object([
    #("generation", json.string(endpoint.generation)),
    #("identity", json.string(endpoint.identity)),
    ..fields
  ]) |> json.to_string_tree
  use _ <- result.try(case string_tree.byte_size(body) <= max_socket_frame {
    True -> Ok(Nil)
    False -> Error("managed request exceeds socket frame limit")
  })
  use reply <- result.try(request(socket_path(endpoint.state), string_tree.to_string(body))
    |> result.map_error(fn(reason) { ambiguous <> " (" <> reason <> ")" }))
  // A valid downstream refusal is a definitive envelope, not a transport error.
  use _ <- result.try(json.parse(reply, envelope(decode.dynamic))
    |> result.replace_error(ambiguous))
  Ok(reply)
}

fn with_registry(
  root: String,
  access: Access,
  run: fn(Connection, String) -> Result(a, String),
) -> Result(a, String) {
  use _ <- result.try(require_private_root(root))
  // os.read rejects a symlink or non-regular marker.
  use identity <- result.try(os.read(root <> owner_name)
    |> result.replace_error("missing or unreadable handoff owner marker"))
  use _ <- result.try(case valid_identity(identity) {
    True -> Ok(Nil)
    False -> Error("invalid handoff owner marker")
  })
  let path = root <> database_name
  use _ <- result.try(case read_link(path) {
    Ok(_) -> Error("handoff registry must not be a symlink")
    Error(reason) -> case atom.to_string(reason) {
      "einval" -> Ok(Nil)
      "enoent" -> Error("handoff database is missing; restore the original registry")
      _ -> Error("cannot inspect handoff registry path")
    }
  })
  let #(mode, timeout) = case access {
    ReadOnly -> #("ro", 5000)
    ReadAdvisory -> #("ro", 0)
    ReadWrite -> #("rw", 5000)
  }
  with_database(path, mode, timeout, fn(db) {
    use _ <- result.try(require_wal(db, "PRAGMA journal_mode"))
    use _ <- result.try(validate_registry(db, identity))
    use _ <- result.try(case access {
      ReadOnly | ReadAdvisory -> Ok(Nil)
      ReadWrite -> configure_writer(db)
    })
    run(db, identity)
  })
}

fn with_database(
  path: String,
  mode: String,
  timeout: Int,
  run: fn(Connection) -> Result(a, String),
) -> Result(a, String) {
  // Escape the entire filesystem path: '?' and '%' in roots cannot inject
  // URI options. Only explicit init uses mode=rwc.
  let filename = "file:" <> uri.percent_encode(path) <> "?mode=" <> mode
  use db <- result.try(sqlight.open(filename) |> result.replace_error("cannot open handoff registry"))
  let outcome = {
    use _ <- result.try(exec(
      db, "PRAGMA busy_timeout=" <> int.to_string(timeout), "cannot set handoff busy timeout",
    ))
    run(db)
  }
  case outcome, sqlight.close(db) {
    Error(reason), _ -> Error(reason)
    Ok(_), Error(_) -> Error("cannot close handoff registry")
    Ok(value), Ok(_) -> Ok(value)
  }
}

fn require_wal(db: Connection, sql: String) -> Result(Nil, String) {
  use rows <- result.try(query(db, sql, [], decode.field(0, decode.string, decode.success)))
  case rows {
    ["wal"] -> Ok(Nil)
    _ -> Error("handoff registry requires SQLite WAL")
  }
}

fn configure_writer(db: Connection) -> Result(Nil, String) {
  exec(
    db,
    "PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON",
    "cannot configure handoff registry durability",
  )
}

fn validate_registry(db: Connection, identity: String) -> Result(Nil, String) {
  use rows <- result.try(query(
    db,
    "SELECT (SELECT application_id FROM pragma_application_id),
            (SELECT user_version FROM pragma_user_version),identity
     FROM handoff_registry WHERE singleton=1",
    [],
    {
      use app <- decode.field(0, decode.int)
      use version <- decode.field(1, decode.int)
      use stored <- decode.field(2, decode.string)
      decode.success(#(app, version, stored))
    },
  ) |> result.replace_error("cannot validate handoff registry; restore the original database"))
  case rows {
    [#(app, 1, stored)] if app == application_id && stored == identity -> Ok(Nil)
    _ -> Error("handoff database format or identity does not match its owner marker")
  }
}

@external(erlang, "proof_generation_ffi", "path_exists")
fn path_exists(path: String) -> Result(Bool, String)

@external(erlang, "proof_generation_ffi", "new_identity")
fn new_identity() -> String

@external(erlang, "proof_generation_ffi", "publish_marker")
fn publish_marker(path: String, temporary: String, contents: String) -> Result(Nil, String)

@external(erlang, "proof_generation_ffi", "sync_directory")
fn sync_directory(path: String) -> Result(Nil, String)

fn transaction(db: Connection, run: fn() -> Result(a, String)) -> Result(a, String) {
  use _ <- result.try(exec(db, "BEGIN IMMEDIATE", "cannot lock handoff registry"))
  let outcome = {
    use value <- result.try(run())
    use _ <- result.try(exec(db, "COMMIT", "cannot commit handoff registry"))
    Ok(value)
  }
  case outcome {
    Ok(_) -> outcome
    Error(_) -> {
      // This connection will be closed, even if SQLite already aborted.
      let _ = sqlight.exec("ROLLBACK", db)
      outcome
    }
  }
}

fn query(db: Connection, sql: String, args: List(Value), decoder: Decoder(a)) -> Result(List(a), String) {
  sqlight.query(sql, db, args, decoder)
  |> result.replace_error("cannot query handoff registry")
}

fn exec(db: Connection, sql: String, error: String) -> Result(Nil, String) {
  sqlight.exec(sql, db) |> result.replace_error(error)
}

fn execute(db: Connection, sql: String, args: List(Value)) -> Result(Nil, String) {
  query(db, sql, args, decode.dynamic) |> result.map(fn(_) { Nil })
}

fn endpoint_decoder() -> Decoder(Endpoint) {
  use generation <- decode.field(0, decode.string)
  use state <- decode.field(1, decode.string)
  use identity <- decode.field(2, decode.string)
  decode.success(Endpoint(generation, state, identity))
}

fn endpoint_json(endpoint: Endpoint) -> json.Json {
  json.object([
    #("generation", json.string(endpoint.generation)),
    #("state", json.string(endpoint.state)),
    #("identity", json.string(endpoint.identity)),
  ])
}

fn enrolled(db: Connection, generation: String) -> Result(Endpoint, String) {
  use rows <- result.try(query(
    db,
    "SELECT generation,state,identity FROM handoff_generations WHERE generation=?",
    [sqlight.text(generation)],
    endpoint_decoder(),
  ))
  case rows {
    [endpoint] -> Ok(endpoint)
    [] -> Error("unknown generation: " <> generation)
    _ -> Error("invalid handoff generation binding")
  }
}

fn ownership(db: Connection, grant: String) -> Result(Option(#(Endpoint, String)), String) {
  use rows <- result.try(query(
    db,
    "SELECT g.generation,g.state,g.identity,r.admission_sha256
     FROM handoff_grants AS r LEFT JOIN handoff_generations AS g USING (generation)
     WHERE r.grant=?",
    [sqlight.text(grant)],
    {
      use endpoint <- decode.then(endpoint_decoder())
      use fingerprint <- decode.field(3, decode.string)
      decode.success(#(endpoint, fingerprint))
    },
  ))
  case rows {
    [route] -> Ok(Some(route))
    [] -> Ok(None)
    _ -> Error("invalid handoff grant binding")
  }
}

fn reserve(db: Connection, grant: String, fingerprint: String) -> Result(Endpoint, String) {
  use owner <- result.try(ownership(db, grant))
  case owner {
    Some(#(endpoint, existing)) if existing == fingerprint -> Ok(endpoint)
    Some(_) -> Error("grant already reserved for different request bytes")
    None -> {
      use endpoint <- result.try(active_endpoint(db))
      use _ <- result.try(execute(
        db,
        "INSERT INTO handoff_grants VALUES (?,?,?)",
        [sqlight.text(grant), sqlight.text(endpoint.generation), sqlight.text(fingerprint)],
      ))
      Ok(endpoint)
    }
  }
}

fn active_endpoint(db: Connection) -> Result(Endpoint, String) {
  use rows <- result.try(query(
    db,
    "SELECT g.generation,g.state,g.identity FROM handoff_current AS c
     LEFT JOIN handoff_generations AS g USING (generation) WHERE c.singleton=1",
    [],
    endpoint_decoder(),
  ))
  case rows {
    [endpoint] -> Ok(endpoint)
    [] -> Error("no active admission generation")
    _ -> Error("invalid handoff admission pointer")
  }
}
