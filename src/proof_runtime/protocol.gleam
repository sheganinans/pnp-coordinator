import gleam/bit_array
import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode
import gleam/json
import gleam/string

pub type Request {
  Request(command: String, payload: Dynamic)
}

fn request_decoder() -> decode.Decoder(Request) {
  // A required string key can only be found in a JSON object. Keep that
  // same object as the payload so the loop can interpret its own arguments.
  use command <- decode.field("command", decode.string)
  use version <- decode.optional_field("version", 1, decode.int)
  use payload <- decode.then(decode.dynamic)
  let request = Request(command:, payload:)
  case version == 1 && valid_command(command) {
    True -> decode.success(request)
    False -> decode.failure(request, "version 1 and a valid command identifier")
  }
}

// [a-z][a-z_]{0,63}. Check bytes so Unicode lookalikes cannot name commands.
fn valid_command(command: String) -> Bool {
  string.byte_size(command) <= 64
  && case bit_array.from_string(command) {
    <<first, rest:bytes>> if first >= 97 && first <= 122 -> command_tail(rest)
    _ -> False
  }
}

fn command_tail(bytes: BitArray) -> Bool {
  case bytes {
    <<>> -> True
    <<c, rest:bytes>> if c >= 97 && c <= 122 || c == 95 -> command_tail(rest)
    _ -> False
  }
}

pub fn parse_request(raw: String) -> Result(Request, String) {
  case json.parse(raw, request_decoder()) {
    Ok(request) -> Ok(request)
    Error(_) -> Error("invalid operator command JSON")
  }
}

pub fn ok(value: json.Json) -> String {
  json.to_string(json.object([#("ok", json.bool(True)), #("data", value)]))
}

pub fn error(reason: String) -> String {
  json.to_string(
    json.object([#("ok", json.bool(False)), #("error", json.string(reason))]),
  )
}
