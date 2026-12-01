import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode
import gleam/int
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string
import gleam/string_tree.{type StringTree}
import proof_runtime/codex_auth
import proof_runtime/codex_request
import proof_runtime/model
import proof_runtime/proof_action_wire
import proof_runtime/store

pub type Config {
  Config(endpoint: String, model: String, key_file: String)
  Codex(broker_token_file: String, tier: String, accounts: List(Int), default: model.Profile)
}

pub type Prompt {
  Prompt(instruction: String, session: String, context: List(store.PromptItem), profile: model.Profile)
}

pub fn profile(config: Option(Config)) -> model.Profile {
  case config {
    Some(Codex(_, _, _, default)) -> default
    _ -> model.sol_high
  }
}

@internal
pub fn action_role(
  config: Option(Config),
  agent: store.Agent,
) -> Option(proof_action_wire.Role) {
  case config {
    Some(Codex(..)) -> proof_action_wire.role(agent)
    _ -> None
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
    service_tier: Option(store.ServiceTier),
  )
}

pub type Usage {
  Usage(account: Int, remaining: Float, reset_expiry: Int, reset_eligible: Bool)
}

pub type Failure {
  Limited(retry_at: Int)
  Unknown(String)
}

/// Map only codes produced by the selected adapter. The error string crosses
/// the existing host ABI; it is never copied into a diagnostic event.
@internal
pub fn failure_diagnostic(
  config: Option(Config),
  failure: Failure,
) -> store.ModelDiagnostic {
  case failure, config {
    Limited(_), _ -> store.ProviderQuota
    Unknown("model request has no confirmed provider account"), _
    | Unknown("model provider is not configured"), _ -> store.ProviderPreflight
    Unknown(reason), Some(Codex(..)) -> codex_diagnostic(reason)
    Unknown(reason), Some(Config(..)) -> https_diagnostic(reason)
    Unknown(_), None -> store.UnclassifiedProviderFailure
  }
}

fn codex_diagnostic(reason: String) -> store.ModelDiagnostic {
  case reason {
    reason if reason == codex_auth.credential_preflight_error ->
      store.BrokerCredentialPreflight
    reason if reason == codex_auth.credential_refresh_error ->
      store.BrokerCredentialRefresh
    "model request account is not configured"
    | "Codex: unqualified model, tier, session, or instruction"
    | "Codex: request exceeds 128 KiB"
    | "invalid_request_headers" -> store.ProviderPreflight
    "http_status:" <> status -> http_diagnostic(status)
    "invalid_http_response" | "http_line_too_large" | "eof_before_headers"
    | "unsupported_content_encoding" | "unsupported_content_type"
    | "unsupported_transfer_encoding" -> store.ProviderHttpProtocol
    "transport_error" | "connect_failed" | "tls_handshake_failed"
    | "tls_unavailable" | "tls_ca_unavailable" -> store.ProviderTransport
    "idle_timeout" -> store.ProviderIdleTimeout
    "total_timeout" -> store.ProviderTotalTimeout
    "eof_before_terminal" | "incomplete" -> store.StreamIncomplete
    "wrong_model" | "wrong_tier" -> store.StreamIdentityMismatch
    "post_terminal_event" -> store.PostTerminalOutput
    "action_schema_rejected" -> store.ActionSchemaRejected
    "action_schema_unsupported" -> store.ActionSchemaUnsupported
    "stream_framing" | "stream_limit" | "response_too_large"
    | "ambiguous_final_action" | "no_final_action" | "unexpected_output"
    | "refusal" | "provider_error" -> store.StreamVerification
    _ -> store.UnclassifiedProviderFailure
  }
}

fn https_diagnostic(reason: String) -> store.ModelDiagnostic {
  case reason {
    "Provider endpoint must be an absolute HTTPS URL with no userinfo or fragment"
    | "Provider key file does not contain a valid bearer token"
    | "Provider key file exceeds the size limit"
    | "Provider key file could not be read"
    | "Provider key file was not found"
    | "Provider key file is not readable"
    | "Provider key file could not be opened" -> store.ProviderPreflight
    "Provider returned HTTP " <> status -> http_diagnostic(status)
    "Provider HTTPS request timed out" -> store.ProviderTimeout
    "Provider HTTPS request failed" | "Provider HTTPS connection failed"
    | "Provider TLS handshake failed"
    | "Provider could not load trusted TLS CA certificates"
    | "Provider requires OTP inets 9.6.2.3 or newer"
    | "Provider could not start OTP HTTPS services"
    | "Provider could not start its OTP HTTP client" -> store.ProviderTransport
    "Provider response is not valid JSON"
    | "Provider response has an invalid chat-completion envelope"
    | "Provider response headers exceed the size limit"
    | "Provider response body exceeds the size limit" ->
      store.ProviderResponseVerification
    _ -> store.UnclassifiedProviderFailure
  }
}

fn http_diagnostic(raw_status: String) -> store.ModelDiagnostic {
  case string.byte_size(raw_status) {
    3 -> case int.parse(raw_status) {
      Ok(429) -> store.ProviderQuota
      Ok(status) if status >= 100 && status <= 599 -> store.ProviderHttpStatus
      _ -> store.UnclassifiedProviderFailure
    }
    _ -> store.UnclassifiedProviderFailure
  }
}

pub fn refresh(config: Config) -> Result(List(Usage), String) {
  case config {
    Codex(token, _, accounts, _) ->
      codex_auth.usage(token, accounts)
      |> result.map(list.map(_, fn(window) {
        Usage(window.id, window.remaining, window.reset_expiry, window.reset_eligible)
      }))
    Config(..) -> Error("usage refresh requires a Codex OAuth provider")
  }
}

pub fn complete(
  config: Config,
  account: Option(Int),
  prompt: Prompt,
  action_role: Option(proof_action_wire.Role),
) -> Result(Turn, Failure) {
  case config, account {
    Config(endpoint, model, key_file), None ->
      complete_https(endpoint, model, key_file, prompt)
      |> result.map_error(Unknown)
    Codex(token, tier, accounts, _), Some(id) -> {
      case list.contains(accounts, id) {
        False -> Error(Unknown("model request account is not configured"))
        True ->
          case codex_request.complete(token, id, tier, prompt.profile, prompt.session,
            prompt.instruction, prompt.context, action_role) {
            Ok(turn) -> Ok(Turn(turn.body, turn.input_tokens, turn.output_tokens,
              turn.cached_input_tokens, turn.cache_write_tokens, turn.first_token_ms,
              Some(store.ServiceTier(tier, turn.tier_readback))))
            Error("rate_limit") -> Error(Limited(0))
            Error("rate_limit:" <> retry) -> Error(Limited(result.unwrap(int.parse(retry), 0)))
            Error(reason) -> Error(Unknown(reason))
          }
      }
    }
    _, _ -> Error(Unknown("model request has no confirmed provider account"))
  }
}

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
    service_tier: None,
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
