//// One stateless Responses POST on the qualified ChatGPT OAuth route.
import gleam/json
import gleam/list
import gleam/option.{None, Some}
import gleam/result
import gleam/string
import gleam/string_tree.{type StringTree}
import proof_runtime/codex_auth
import proof_runtime/codex_sse
import proof_runtime/model
import proof_runtime/os
import proof_runtime/store

pub fn complete(
  token_file: String,
  account: Int,
  tier: String,
  profile: model.Profile,
  session: String,
  instruction: String,
  history: List(store.PromptItem),
) -> Result(codex_sse.Turn, String) {
  use _ <- result.try(case model.valid(profile) && valid_tier(tier, profile)
    && string.byte_size(session) == 64 && string.trim(instruction) != "" {
    True -> Ok(Nil)
    False -> Error("Codex: unqualified model, tier, session, or instruction")
  })
  let payload = request_body(profile, tier, session, instruction, history)
  use _ <- result.try(case string_tree.byte_size(payload) < 131_072 {
    True -> Ok(Nil)
    False -> Error("Codex: request exceeds 128 KiB")
  })
  let scope = case string.ends_with(profile.id, "-spark") {
    True -> "spark"
    False -> "chat"
  }
  use credential <- result.try(codex_auth.credential(token_file, account, scope))
  let headers = [
    #("authorization", "Bearer " <> credential.access),
    #("chatgpt-account-id", credential.account),
    #("x-codex-routing-hint", "model=" <> profile.id <> ";tier=" <> tier),
    #("originator", "pnp-gleam"),
    #("user-agent", "pnp-gleam/0.1"),
    #("session-id", session),
    #("x-client-request-id", session),
  ]
  let headers = case credential.residency {
    Some(region) -> [#("x-openai-internal-codex-residency", region), ..headers]
    None -> headers
  }
  stream(headers, payload, codex_sse.new(profile.id, tier), codex_sse.feed, codex_sse.eof)
}

pub fn valid_tier(tier: String, profile: model.Profile) -> Bool {
  case tier {
    "priority" -> True
    "ultrafast" -> profile.id == "gpt-6.2-sol"
    _ -> False
  }
}

fn request_body(profile: model.Profile, tier, session, instruction, history) {
  let developer = json.object([
    #("type", json.string("message")), #("role", json.string("developer")),
    #("id", json.string("msg_" <> string.slice(os.sha256(session <> ":" <> instruction), 0, 24))),
    #("content", json.preprocessed_array([part("input_text", instruction)])),
    #("internal_chat_message_metadata_passthrough", json.object([
      #("content_item_kinds", json.array(["model.base_instructions"], json.string)),
    ])),
  ])
  json.object([
    #("model", json.string(profile.id)), #("service_tier", json.string(tier)),
    #("stream", json.bool(True)), #("store", json.bool(False)),
    #("reasoning", json.object([#("effort", json.string(profile.reasoning))])),
    #("include", json.preprocessed_array([])),
    #("prompt_cache_key", json.string(session)),
    #("input", json.preprocessed_array([developer, ..list.map(history, item)])),
  ])
  |> json.to_string_tree
}

fn item(item: store.PromptItem) -> json.Json {
  case item.assistant {
    True -> json.object([
      #("type", json.string("message")), #("role", json.string("assistant")),
      #("status", json.string("completed")),
      #("content", json.preprocessed_array([part("output_text", item.body)])),
    ])
    False -> json.object([
      #("role", json.string("user")),
      #("content", json.preprocessed_array([part("input_text", item.body)])),
    ])
  }
}

fn part(kind: String, body: String) -> json.Json {
  let fields = [#("type", json.string(kind)), #("text", json.string(body))]
  json.object(case kind == "output_text" {
    True -> [#("annotations", json.preprocessed_array([])), ..fields]
    False -> fields
  })
}

@external(erlang, "codex_http_ffi", "stream")
fn stream(
  headers: List(#(String, String)), body: StringTree, initial: codex_sse.Stream,
  step: fn(codex_sse.Stream, BitArray) -> Result(codex_sse.Progress, String),
  end: fn(codex_sse.Stream) -> Result(codex_sse.Turn, String),
) -> Result(codex_sse.Turn, String)
