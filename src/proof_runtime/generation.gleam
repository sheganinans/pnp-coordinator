import gleam/bit_array
import gleam/dynamic/decode
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string
import proof_runtime/os

pub type Identity {
  Identity(name: String, identity: String, router: String, router_identity: String)
}

const marker = "/managed-generation"
const marker_version = "managed-v1"

/// Open under the state's owner lock. Only a fresh journal may choose a name;
/// an existing marker is never rewritten, including after a failed startup.
pub fn open(
  state: String,
  name: String,
  router: String,
  router_identity: String,
) -> Result(Identity, String) {
  use _ <- result.try(case identifier(name) {
    True -> Ok(Nil)
    False -> Error("invalid generation name")
  })
  use _ <- result.try(case valid_hex(router_identity, 32) {
    True -> Ok(Nil)
    False -> Error("invalid handoff registry identity")
  })
  use _ <- result.try(os.mkdir_private(state))
  use _ <- result.try(check_router(state, router))
  use current <- result.try(read_marker(state))
  use identity <- result.try(case current {
    Some(identity)
      if identity.name == name && identity.router == router
      && identity.router_identity == router_identity -> Ok(identity)
    Some(_) -> Error("state root already belongs to another managed generation or handoff registry")
    None -> initialize(state, name, router, router_identity)
  })
  // Also covers restart after a publication that did not reach directory sync.
  use _ <- result.try(sync_directory(state))
  Ok(identity)
}

pub fn check_standalone(state: String) -> Result(Nil, String) {
  use exists <- result.try(path_exists(state <> marker))
  case exists {
    True -> Error("managed generation state cannot serve in standalone mode")
    False -> Ok(Nil)
  }
}

@internal
pub fn check_managed(state: String, expected: Identity) -> Result(Nil, String) {
  use _ <- result.try(check_router(state, expected.router))
  use current <- result.try(read_marker(state))
  case current {
    Some(identity) if identity == expected -> Ok(Nil)
    _ -> Error("state root does not match the managed generation identity")
  }
}

fn marker_decoder() {
  use version <- decode.field("version", decode.string)
  use name <- decode.field("generation", decode.string)
  use identity <- decode.field("identity", decode.string)
  use router <- decode.field("router", decode.string)
  use router_identity <- decode.field("router_identity", decode.string)
  let marker = Identity(name, identity, router, router_identity)
  case version == marker_version && identifier(name)
    && valid_hex(identity, 32) && valid_hex(router_identity, 32) {
    True -> decode.success(marker)
    False -> decode.failure(marker, "managed generation marker")
  }
}

fn read_marker(state: String) -> Result(Option(Identity), String) {
  let path = state <> marker
  use exists <- result.try(path_exists(path))
  case exists {
    False -> Ok(None)
    True -> {
      use contents <- result.try(os.read(path))
      json.parse(contents, marker_decoder())
      |> result.map(Some)
      |> result.replace_error("invalid managed generation marker")
    }
  }
}

fn initialize(
  state: String,
  name: String,
  router: String,
  router_identity: String,
) -> Result(Identity, String) {
  use _ <- result.try(list.try_each(
    ["", "-wal", "-shm", "-journal"],
    fn(suffix) {
      use exists <- result.try(path_exists(state <> "/runtime.sqlite3" <> suffix))
      case exists {
        True -> Error("existing runtime journal is not a managed generation")
        False -> Ok(Nil)
      }
    },
  ))
  let identity = new_identity()
  let contents = json.to_string(json.object([
    #("version", json.string(marker_version)),
    #("generation", json.string(name)),
    #("identity", json.string(identity)),
    #("router", json.string(router)),
    #("router_identity", json.string(router_identity)),
  ]))
  use _ <- result.try(publish_marker(
    state <> marker,
    state <> "/.managed-generation-" <> identity <> ".tmp",
    contents,
  ))
  Ok(Identity(name, identity, router, router_identity))
}

/// Shared by generation names and the stable loop host's identifier predicate.
pub fn identifier(text: String) -> Bool {
  let size = string.byte_size(text)
  size > 0 && size <= 100 && text != "." && text != ".."
  && identifier_bytes(bit_array.from_string(text))
}

fn identifier_bytes(bytes: BitArray) -> Bool {
  case bytes {
    <<>> -> True
    <<c, rest:bytes>>
      if c >= 65 && c <= 90 || c >= 97 && c <= 122 || c >= 48 && c <= 57
      || c == 45 || c == 95 || c == 46 -> identifier_bytes(rest)
    _ -> False
  }
}

@internal
pub fn valid_fingerprint(text: String) -> Bool {
  valid_hex(text, 64)
}

fn valid_hex(text: String, size: Int) -> Bool {
  string.byte_size(text) == size && lowercase_hex(bit_array.from_string(text))
}

fn lowercase_hex(bytes: BitArray) -> Bool {
  case bytes {
    <<>> -> True
    <<c, rest:bytes>> if c >= 48 && c <= 57 || c >= 97 && c <= 102 ->
      lowercase_hex(rest)
    _ -> False
  }
}

@external(erlang, "proof_generation_ffi", "check_router")
fn check_router(state: String, router: String) -> Result(Nil, String)

@external(erlang, "proof_generation_ffi", "path_exists")
fn path_exists(path: String) -> Result(Bool, String)

@external(erlang, "proof_generation_ffi", "new_identity")
fn new_identity() -> String

@external(erlang, "proof_generation_ffi", "publish_marker")
fn publish_marker(path: String, temp: String, contents: String) -> Result(Nil, String)

@external(erlang, "proof_generation_ffi", "sync_directory")
fn sync_directory(state: String) -> Result(Nil, String)
