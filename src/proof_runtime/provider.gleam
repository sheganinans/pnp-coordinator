import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode
import gleam/int
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string_tree.{type StringTree}
import proof_runtime/model
import proof_runtime/store

pub type Config {
  Config(endpoint: String, model: String, key_file: String)
  CodexBridge(executable: String, args: List(String), accounts: List(Int), default: model.Profile)
}

pub type Prompt {
  Prompt(instruction: String, session: String, context: List(store.PromptItem), profile: model.Profile)
}

pub fn profile(config: Option(Config)) -> model.Profile {
  case config {
    Some(CodexBridge(_, _, _, default)) -> default
    _ -> model.sol_high
  }
}

pub type Turn {
  Turn(
    body: String,
    input_tokens: Int,
    output_tokens: Int,
    cached_input_tokens: Int,
    cache_write_tokens: Int,
    first_token_ms: Int,
  )
}

pub type Usage {
  Usage(account: Int, remaining: Float, reset_expiry: Int, reset_eligible: Bool)
}

pub type Failure {
  Limited(retry_at: Int)
  Unknown(String)
}

pub fn refresh(config: Config) -> Result(List(Usage), String) {
  case config {
    CodexBridge(executable, args, accounts, _) -> {
      let payload =
        json.object([
          #("op", json.string("refresh")),
          #("accounts", json.array(accounts, json.int)),
        ])
        |> json.to_string
      use response <- result.try(bridge(executable, args, payload))
      json.parse(response, {
        use _ <- decode.then(bridge_ok())
        use windows <- decode.field("accounts", decode.list(usage_window()))
        decode.success(windows)
      })
      |> result.map_error(fn(_) { "Codex usage refresh failed" })
    }
    Config(..) -> Error("usage refresh requires the Codex bridge")
  }
}

fn bridge_ok() -> decode.Decoder(Nil) {
  use ok <- decode.field("ok", decode.bool)
  case ok {
    True -> decode.success(Nil)
    False -> decode.failure(Nil, expected: "successful bridge response")
  }
}

fn usage_window() -> decode.Decoder(Usage) {
  use account <- decode.field("id", decode.int)
  use remaining <- decode.field(
    "remaining",
    decode.one_of(decode.float, [decode.map(decode.int, int_to_float)]),
  )
  use expiry <- decode.field("reset_expiry", decode.int)
  use eligible <- decode.optional_field("reset_eligible", False, decode.bool)
  case account > 0 && remaining >=. 0.0 && remaining <=. 100.0 && expiry >= 0 {
    True -> decode.success(Usage(account, remaining, expiry, eligible))
    False ->
      decode.failure(Usage(0, 0.0, 0, False), expected: "valid usage window")
  }
}

@external(erlang, "erlang", "float")
fn int_to_float(value: Int) -> Float

pub fn complete(
  config: Config,
  account: Option(Int),
  prompt: Prompt,
) -> Result(Turn, Failure) {
  case config, account {
    Config(endpoint, model, key_file), None ->
      complete_https(endpoint, model, key_file, prompt)
      |> result.map_error(Unknown)
    CodexBridge(executable, args, _, _), Some(id) -> {
      let payload =
        json.object([
          #("op", json.string("complete")),
          #("account", json.int(id)),
          #("model", json.string(prompt.profile.id)),
          #("reasoning", json.string(prompt.profile.reasoning)),
          #("instruction", json.string(prompt.instruction)),
          #("session", json.string(prompt.session)),
          #("context", json.array(prompt.context, history_item)),
        ])
        |> json.to_string
      use response <- result.try(
        bridge(executable, args, payload) |> result.map_error(Unknown),
      )
      case json.parse(response, bridge_turn()) {
        Ok(reply) -> reply
        Error(_) -> Error(Unknown("Codex bridge returned an invalid result"))
      }
    }
    _, _ -> Error(Unknown("model request has no confirmed provider account"))
  }
}

fn bridge_turn() -> decode.Decoder(Result(Turn, Failure)) {
  use ok <- decode.field("ok", decode.bool)
  case ok {
    True -> {
      use body <- decode.field("body", decode.string)
      use input <- decode.field("input_tokens", decode.int)
      use output <- decode.field("output_tokens", decode.int)
      use cached <- counter("cached_input_tokens")
      use written <- counter("cache_write_tokens")
      use first <- counter("first_token_ms")
      decode.success(Ok(Turn(body, input, output, cached, written, first)))
    }
    False -> {
      use limited <- decode.optional_field("limited", False, decode.bool)
      use retry_at <- decode.optional_field("retry_at", 0, decode.int)
      use diagnosis <- decode.optional_field(
        "diagnostic",
        "Codex request did not return a confirmed result",
        diagnostic(),
      )
      decode.success(
        Error(case limited {
          True -> Limited(retry_at)
          False -> Unknown(diagnosis)
        }),
      )
    }
  }
}

fn counter(
  name: String,
  next: fn(Int) -> decode.Decoder(a),
) -> decode.Decoder(a) {
  decode.optional_field(name, -1, decode.int, fn(value) {
    next(int.max(-1, value))
  })
}

fn diagnostic() -> decode.Decoder(String) {
  use phase <- decode.field("phase", decode.string)
  use status <- decode.optional_field("status", 0, decode.int)
  use media <- decode.optional_field("media", "", decode.string)
  let stage = case phase {
    "http" -> "unexpected response"
    "stream" -> "unconfirmed event stream"
    "transport" -> "transport did not settle"
    _ -> "request did not return a confirmed result"
  }
  let status = case status >= 100 && status <= 599 {
    True -> " HTTP " <> int.to_string(status)
    False -> ""
  }
  let media = case media {
    "sse" | "json" | "html" | "plain" | "missing" | "other" -> " " <> media
    _ -> ""
  }
  decode.success("Codex: " <> stage <> status <> media)
}

@external(erlang, "proof_provider_ffi", "bridge")
fn bridge(
  executable: String,
  args: List(String),
  request: String,
) -> Result(String, String)

const max_completion_tokens = 16_384

fn complete_https(
  endpoint: String,
  model: String,
  key_file: String,
  prompt: Prompt,
) -> Result(Turn, String) {
  let payload =
    json.object([
      #("model", json.string(model)),
      #("service_tier", json.string("priority")),
      #(
        "messages",
        json.preprocessed_array([
          message("system", prompt.instruction),
          ..list.map(prompt.context, fn(item) {
            message(history_role(item), item.body)
          })
        ]),
      ),
      #("response_format", json.object([#("type", json.string("json_object"))])),
      #("max_completion_tokens", json.int(max_completion_tokens)),
    ])
    |> json.to_string_tree

  use response <- result.try(post(endpoint, key_file, payload))
  use envelope <- result.try(decode_json(response))
  decode.run(envelope, turn_decoder())
  |> result.map_error(fn(_) {
    "Provider response has an invalid chat-completion envelope"
  })
}

fn message(role: String, content: String) -> json.Json {
  json.object([#("role", json.string(role)), #("content", json.string(content))])
}

fn history_item(item: store.PromptItem) -> json.Json {
  json.object([
    #("role", json.string(history_role(item))),
    #("body", json.string(item.body)),
  ])
}

fn history_role(item: store.PromptItem) -> String {
  case item.assistant {
    True -> "assistant"
    False -> "user"
  }
}

fn turn_decoder() -> decode.Decoder(Turn) {
  use body <- decode.field(
    "choices",
    decode.at([0], decode.at(["message", "content"], decode.string)),
  )
  use usage <- decode.optional_field("usage", #(-1, -1, -1), usage_decoder())
  let #(input_tokens, output_tokens, cached_input_tokens) = usage
  decode.success(Turn(
    body:,
    input_tokens:,
    output_tokens:,
    cached_input_tokens:,
    cache_write_tokens: -1,
    first_token_ms: -1,
  ))
}

fn usage_decoder() -> decode.Decoder(#(Int, Int, Int)) {
  use usage <- decode.then(
    decode.optional({
      use input <- decode.optional_field("prompt_tokens", None, token_count())
      use output <- decode.optional_field(
        "completion_tokens",
        None,
        token_count(),
      )
      let details = {
        use cached <- decode.optional_field(
          "cached_tokens",
          None,
          token_count(),
        )
        decode.success(cached)
      }
      use cached <- decode.optional_field(
        "prompt_tokens_details",
        None,
        details,
      )
      decode.success(#(
        option.unwrap(input, -1),
        option.unwrap(output, -1),
        option.unwrap(cached, -1),
      ))
    }),
  )
  decode.success(option.unwrap(usage, #(-1, -1, -1)))
}

fn token_count() -> decode.Decoder(option.Option(Int)) {
  decode.optional({
    use value <- decode.then(decode.int)
    case value >= 0 {
      True -> decode.success(value)
      False -> decode.failure(0, expected: "nonnegative token count")
    }
  })
}

@external(erlang, "proof_provider_ffi", "post")
fn post(
  endpoint: String,
  key_file: String,
  payload: StringTree,
) -> Result(BitArray, String)

@external(erlang, "proof_provider_ffi", "decode_json")
fn decode_json(response: BitArray) -> Result(Dynamic, String)
