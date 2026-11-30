import gleam/dynamic/decode
import gleam/json
import gleam/list
import gleam/result
import gleam/string
import proof_runtime/sandbox

pub type Inputs {
  Inputs(pin: String, environment: sandbox.Config)
}

pub fn decoder() -> decode.Decoder(Inputs) {
  use pin <- decode.field("pin", decode.string)
  use source <- decode.field("source", decode.string)
  use lean <- decode.field("lean", decode.string)
  use lean_paths <- decode.field("lean_path", decode.list(decode.string))
  use tools <- decode.field("tools", decode.list(decode.string))
  use checker <- decode.field("checker", decode.string)
  decode.success(Inputs(pin, sandbox.Config(source, lean, lean_paths, tools, checker)))
}

pub fn valid_path(path: String) -> Bool {
  path != ""
  && !string.contains(path, "\n")
  && !string.contains(path, "\u{0}")
  && string.starts_with(path, "/")
  && list.all(string.split(string.drop_start(path, 1), "/"), fn(part) {
    part != "" && part != "." && part != ".."
  })
}

pub fn validate(input: Inputs) -> Result(Nil, String) {
  let cfg = input.environment
  let paths = [cfg.source, cfg.lean, cfg.checker, ..list.append(cfg.lean_paths, cfg.tools)]
  case input.pin != "" && !string.contains(input.pin, "\n")
    && !string.contains(input.pin, "\u{0}") && list.all(paths, valid_path) {
    True -> Ok(Nil)
    False -> Error("expected a nonempty proof pin and normalized absolute input paths")
  }
}

pub fn accepted_pin(pin: String) -> Bool {
  string.byte_size(pin) == 40
  && list.all(string.to_graphemes(pin), fn(c) {
    string.contains("0123456789abcdef", c)
  })
}

/// The on-disk replay sidecar uses these exact bytes as well as the journal.
pub fn encode(input: Inputs) -> String {
  let cfg = input.environment
  json.preprocessed_array([
    json.string(input.pin),
    json.string(cfg.source),
    json.string(cfg.lean),
    json.string(cfg.checker),
    json.array(cfg.lean_paths, json.string),
    json.array(cfg.tools, json.string),
  ])
  |> json.to_string
}

pub fn environment(pin: String, descriptor: String) -> Result(sandbox.Config, String) {
  let decoder = {
    use key <- decode.field(0, decode.string)
    use source <- decode.field(1, decode.string)
    use lean <- decode.field(2, decode.string)
    use checker <- decode.field(3, decode.string)
    use lean_paths <- decode.field(4, decode.list(decode.string))
    use tools <- decode.field(5, decode.list(decode.string))
    decode.success(Inputs(key, sandbox.Config(source, lean, lean_paths, tools, checker)))
  }
  use input <- result.try(json.parse(descriptor, decoder)
    |> result.replace_error("registered proof inputs are unreadable"))
  case input.pin == pin {
    True -> Ok(input.environment)
    False -> Error("registered proof input does not match the grant pin")
  }
}
