//// Decode the Codex Responses SSE wire, not the worker's action schema.
//// The HTTP caller owns deadlines and signals when the framed body ends.

import gleam/bit_array
import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string
import proof_runtime/os

const max_wire = 8_388_608
const max_frame = 262_144
const max_action = 65_536

pub type Turn {
  Turn(
    body: String,
    input_tokens: Int,
    output_tokens: Int,
    cached_input_tokens: Int,
    cache_write_tokens: Int,
    first_token_ms: Int,
    tier_readback: Option(String),
  )
}

pub opaque type Stream {
  Stream(
    model: String,
    tier: String,
    bytes: Int,
    first_line: Bool,
    skip_lf: Bool,
    line_breaks: Dynamic,
    line_size: Int,
    line: List(BitArray),
    data_size: Int,
    data: List(BitArray),
    response: Response,
    started: Int,
    first_token_ms: Int,
  )
}

type Response {
  Collecting(action: Option(String))
  CompletedTurn(turn: Turn, done_seen: Bool)
}

type Event {
  Ignore
  Item(OutputItem)
  TextDelta
  Fail(String)
  Completed(
    status: String,
    tier: Option(String),
    usage: Usage,
    output: List(OutputItem),
  )
}

type OutputItem {
  NonFinal
  FinalText(String)
  OutputError(String)
}

type Usage {
  Usage(input: Int, output: Int, cached: Int, written: Int)
}

pub fn new(model: String, tier: String) -> Stream {
  let breaks = line_breaks([<<10>>, <<13>>])
  Stream(model, tier, 0, True, False, breaks, 0, [], 0, [], Collecting(None), os.monotonic_ms(), -1)
}

// Split bytes, not strings: an HTTP chunk can end inside a UTF-8 sequence.
@external(erlang, "binary", "compile_pattern")
fn line_breaks(delimiters: List(BitArray)) -> Dynamic

@external(erlang, "binary", "split")
fn split_line(bytes: BitArray, breaks: Dynamic) -> List(BitArray)

// Reuse the runtime's exact JSON reader: no duplicate keys, trailing
// non-whitespace, or decoder exceptions escaping to a provider diagnostic.
@external(erlang, "proof_provider_ffi", "strict_json")
fn strict_json(bytes: BitArray) -> Result(Dynamic, Nil)

pub fn feed(state: Stream, chunk: BitArray) -> Result(Stream, String) {
  case chunk {
    <<_:bytes>> -> {
      let size = state.bytes + bit_array.byte_size(chunk)
      case size <= max_wire {
        True -> lines(Stream(..state, bytes: size), chunk)
        False -> Error("stream_limit")
      }
    }
    _ -> Error("stream_framing")
  }
}

/// A completed event only makes the turn eligible; the body must also end
/// without a partial SSE line or an undispatched data event.
pub fn eof(state: Stream) -> Result(Turn, String) {
  case state.response, state.line_size, state.data_size {
    Collecting(_), _, _ -> Error("eof_before_terminal")
    CompletedTurn(turn, _), 0, 0 -> Ok(turn)
    CompletedTurn(_, _), _, _ -> Error("stream_framing")
  }
}

fn lines(state: Stream, bytes: BitArray) -> Result(Stream, String) {
  case state.skip_lf, bytes {
    _, <<>> -> Ok(state)
    True, <<10, rest:bytes>> -> lines(Stream(..state, skip_lf: False), rest)
    True, _ -> split_lines(Stream(..state, skip_lf: False), bytes)
    False, _ -> split_lines(state, bytes)
  }
}

fn split_lines(state: Stream, bytes: BitArray) -> Result(Stream, String) {
  case split_line(bytes, state.line_breaks) {
    [fragment] -> {
      let size = state.line_size + bit_array.byte_size(fragment)
      case size > max_frame {
        True -> Error("stream_limit")
        False ->
          Ok(Stream(..state, line_size: size, line: [fragment, ..state.line]))
      }
    }
    [ending, rest] -> {
      let size = bit_array.byte_size(ending)
      case state.line_size + size > max_frame {
        True -> Error("stream_limit")
        False -> {
          let line = case state.line {
            [] -> ending
            prior -> bit_array.concat(list.reverse([ending, ..prior]))
          }
          let line = case state.first_line, line {
            True, <<239, 187, 191, rest:bytes>> -> rest
            _, _ -> line
          }
          let assert <<_:size(size)-bytes, delimiter, _:bytes>> = bytes
          let #(rest, skip_lf) = case delimiter, rest {
            13, <<10, tail:bytes>> -> #(tail, False)
            13, <<>> -> #(<<>>, True)
            _, _ -> #(rest, False)
          }
          let next =
            Stream(..state, first_line: False, skip_lf:, line_size: 0, line: [])
          use next <- result.try(step_line(next, line))
          lines(next, rest)
        }
      }
    }
    _ -> Error("stream_framing")
  }
}

fn step_line(state: Stream, line: BitArray) -> Result(Stream, String) {
  case line {
    <<>> ->
      case state.data {
        [] -> Ok(state)
        [data] -> dispatch(Stream(..state, data: [], data_size: 0), data)
        parts ->
          dispatch(
            Stream(..state, data: [], data_size: 0),
            parts |> list.reverse |> bit_array.concat,
          )
      }
    <<"data:":utf8, payload:bytes>> -> {
      let value = case payload {
        <<32, tail:bytes>> -> tail
        _ -> payload
      }
      add_data(state, value)
    }
    <<"data":utf8>> -> add_data(state, <<>>)
    // Heartbeats, event names, IDs, and extensions carry no response content.
    _ ->
      case state.response {
        Collecting(_) -> Ok(state)
        CompletedTurn(_, _) ->
          case bit_array.is_utf8(line) {
            True -> Ok(state)
            False -> Error("stream_framing")
          }
      }
  }
}

fn add_data(state: Stream, value: BitArray) -> Result(Stream, String) {
  let size = state.data_size + bit_array.byte_size(value) + 1
  case size > max_frame {
    True -> Error("stream_limit")
    False -> {
      let data = case state.data {
        [] -> [value]
        prior -> [value, <<10>>, ..prior]
      }
      Ok(Stream(..state, data: data, data_size: size))
    }
  }
}

fn dispatch(state: Stream, data: BitArray) -> Result(Stream, String) {
  case state.response, data {
    Collecting(_), <<"[DONE]":utf8>> -> Error("eof_before_terminal")
    CompletedTurn(turn, False), <<"[DONE]":utf8>> ->
      Ok(Stream(..state, response: CompletedTurn(turn, True)))
    CompletedTurn(_, True), <<"[DONE]":utf8>> -> Error("post_terminal_event")
    _, _ -> {
      use value <- result.try(
        strict_json(data) |> result.replace_error("stream_framing"),
      )
      case state.response {
        Collecting(action) -> {
          use event <- result.try(
            decode.run(value, event_decoder(state.model))
            |> result.replace_error("stream_framing"),
          )
          step_event(state, event, action)
        }
        CompletedTurn(_, _) -> {
          // Don't interpret provider errors or tier claims after completion.
          // Only distinguish an extra event from malformed SSE data.
          use _ <- result.try(
            decode.run(value, decode.field("type", decode.string, decode.success))
            |> result.replace_error("stream_framing"),
          )
          Error("post_terminal_event")
        }
      }
    }
  }
}

fn step_event(
  state: Stream,
  event: Event,
  action: Option(String),
) -> Result(Stream, String) {
  case event {
    Ignore -> Ok(state)
    TextDelta if state.first_token_ms < 0 ->
      Ok(Stream(..state, first_token_ms: os.monotonic_ms() - state.started))
    TextDelta -> Ok(state)
    Fail(reason) -> Error(reason)
    Item(NonFinal) -> Ok(state)
    Item(OutputError(reason)) -> Error(reason)
    Item(FinalText(text)) ->
      case action, string.byte_size(text) > max_action {
        _, True -> Error("stream_limit")
        Some(_), False -> Error("ambiguous_final_action")
        None, False -> Ok(Stream(..state, response: Collecting(Some(text))))
      }
    Completed(status, tier, usage, output) ->
      case status, tier_matches(state.tier, tier), action {
        status, _, _ if status != "completed" -> Error("incomplete")
        _, False, _ -> Error("wrong_tier")
        _, True, None -> Error("no_final_action")
        _, True, Some(body) ->
          case string.trim(body) == "" {
            True -> Error("no_final_action")
            False -> {
              use _ <- result.try(check_snapshot(output, body, False))
              let turn = Turn(
                body:,
                input_tokens: usage.input,
                output_tokens: usage.output,
                cached_input_tokens: usage.cached,
                cache_write_tokens: usage.written,
                first_token_ms: state.first_token_ms,
                tier_readback: tier,
              )
              Ok(Stream(..state, response: CompletedTurn(turn, False)))
            }
          }
      }
  }
}

// The optional terminal snapshot can corroborate the streamed action, but
// cannot provide one. Reasoning and commentary don't count as final text.
fn check_snapshot(
  output: List(OutputItem),
  body: String,
  seen: Bool,
) -> Result(Nil, String) {
  case output {
    [] -> Ok(Nil)
    [NonFinal, ..rest] -> check_snapshot(rest, body, seen)
    [OutputError(reason), ..] -> Error(reason)
    [FinalText(_), ..] if seen -> Error("ambiguous_final_action")
    [FinalText(text), ..rest] if text == body ->
      check_snapshot(rest, body, True)
    [FinalText(_), ..] -> Error("unexpected_output")
  }
}

fn tier_matches(requested: String, readback: Option(String)) -> Bool {
  // Codex OAuth can echo a non-informative tier or omit it on premium
  // requests. Retain that readback; it does not prove the served tier.
  case readback {
    None | Some("default") | Some("auto") -> True
    Some(actual) -> actual == requested
  }
}

fn event_decoder(expected_model: String) -> decode.Decoder(Event) {
  use kind <- decode.field("type", decode.string)
  use model <- decode.then(model_field())
  use response_model <- decode.optional_field("response", None, nested_model())
  use item_model <- decode.optional_field("item", None, nested_model())
  case model_matches(expected_model, model)
    && model_matches(expected_model, response_model)
    && model_matches(expected_model, item_model) {
    False -> decode.success(Fail("wrong_model"))
    True ->
      case kind {
        "response.completed" | "response.done" ->
          decode.field("response", terminal(), decode.success)
        "response.failed" | "error" -> provider_error()
        "response.incomplete" | "response.cancelled" ->
          decode.success(Fail("incomplete"))
        "response.refusal.delta" | "response.refusal.done" ->
          decode.success(Fail("refusal"))
        "response.output_item.done" ->
          decode.map(
            decode.field("item", output_item(False), decode.success),
            Item,
          )
        "response.output_text.delta" -> {
          use delta <- decode.field("delta", decode.string)
          decode.success(case delta == "" {
            True -> Ignore
            False -> TextDelta
          })
        }
        "response.content_part.added" | "response.content_part.done" -> {
          use kind <- decode.subfield(["part", "type"], decode.string)
          decode.success(case kind {
            "refusal" -> Fail("refusal")
            _ -> Ignore
          })
        }
        _ -> decode.success(Ignore)
      }
  }
}

fn model_field() -> decode.Decoder(Option(String)) {
  decode.optional_field(
    "model",
    None,
    decode.map(decode.string, Some),
    decode.success,
  )
}

fn nested_model() -> decode.Decoder(Option(String)) {
  decode.optional(model_field()) |> decode.map(option.flatten)
}

fn model_matches(expected: String, readback: Option(String)) -> Bool {
  case readback {
    None -> True
    Some(actual) -> actual == expected
  }
}

@external(erlang, "codex_http_ffi", "action_schema_failure")
fn action_schema_failure(value: Dynamic) -> Result(String, Nil)

fn provider_error() -> decode.Decoder(Event) {
  use value <- decode.then(decode.dynamic)
  use outer <- decode.then(quota_error())
  use nested <- decode.optional_field("error", False, quota_error())
  let response_error =
    decode.optional_field("error", False, quota_error(), decode.success)
  use response <- decode.optional_field(
    "response",
    False,
    decode.one_of(response_error, [decode.success(False)]),
  )
  decode.success(Fail(case outer || nested || response {
    True -> "rate_limit"
    False -> result.unwrap(action_schema_failure(value), "provider_error")
  }))
}

fn quota_error() -> decode.Decoder(Bool) {
  let quota =
    decode.one_of(decode.map(decode.string, quota_code), [decode.success(False)])
  let fields = {
    use code <- decode.optional_field("code", False, quota)
    use kind <- decode.optional_field("type", False, quota)
    decode.success(code || kind)
  }
  decode.one_of(fields, [decode.success(False)])
}

fn quota_code(value: String) -> Bool {
  case value {
    "usage_limit_reached" | "usage_not_included" | "rate_limit_exceeded"
    | "rate_limit_reached" | "insufficient_quota" | "quota_exceeded"
    | "slow_down" -> True
    _ -> False
  }
}

fn terminal() -> decode.Decoder(Event) {
  use status <- decode.field("status", decode.string)
  use tier <- decode.optional_field(
    "service_tier",
    None,
    decode.optional(decode.string),
  )
  let unknown_usage = Usage(-1, -1, -1, -1)
  use counts <- decode.optional_field(
    "usage",
    unknown_usage,
    decode.one_of(usage(), [decode.success(unknown_usage)]),
  )
  // Only recognizable snapshot items are evidence on the OAuth route.
  // An opaque entry must not erase evidence from other entries.
  use output <- decode.optional_field(
    "output",
    [],
    decode.one_of(
      decode.list(decode.one_of(output_item(True), [decode.success(NonFinal)])),
      [decode.success([])],
    ),
  )
  decode.success(Completed(status, tier, counts, output))
}

fn usage() -> decode.Decoder(Usage) {
  let unknown_details = #(-1, -1)
  let details = {
    use cached <- decode.optional_field("cached_tokens", -1, token_count())
    use written <- decode.optional_field("cache_write_tokens", -1, token_count())
    decode.success(#(cached, written))
  }
  use input <- decode.optional_field("input_tokens", -1, token_count())
  use output <- decode.optional_field("output_tokens", -1, token_count())
  use known <- decode.optional_field(
    "input_tokens_details",
    unknown_details,
    decode.one_of(details, [decode.success(unknown_details)]),
  )
  decode.success(Usage(input, output, known.0, known.1))
}

fn token_count() -> decode.Decoder(Int) {
  let count = decode.map(decode.int, fn(n) {
    case n >= 0 && n <= 9_007_199_254_740_991 {
      True -> n
      False -> -1
    }
  })
  decode.one_of(count, [decode.success(-1)])
}

fn output_item(snapshot: Bool) -> decode.Decoder(OutputItem) {
  use kind <- decode.field("type", decode.string)
  case kind, snapshot {
    "reasoning", _ -> decode.success(NonFinal)
    "message", _ -> {
      use role <- decode.field("role", decode.string)
      use phase <- decode.optional_field(
        "phase",
        None,
        decode.optional(decode.string),
      )
      use status <- decode.optional_field("status", "completed", decode.string)
      case snapshot, role, phase, status {
        True, "assistant", None, "completed"
        | True, "assistant", Some("final_answer"), "completed"
        | False, _, _, _ -> output_message(role, phase, status)
        True, _, _, _ -> decode.success(NonFinal)
      }
    }
    _, True -> decode.success(NonFinal)
    _, False -> decode.success(OutputError("unexpected_output"))
  }
}

fn output_message(
  role: String,
  phase: Option(String),
  status: String,
) -> decode.Decoder(OutputItem) {
  use parts <- decode.field("content", decode.list(final_part()))
  let refused = list.any(parts, fn(part) { part.0 == "refusal" })
  decode.success(case refused, role, phase, status, parts {
    True, _, _, _, _ -> OutputError("refusal")
    _, _, _, status, _ if status != "completed" -> OutputError("incomplete")
    False, "assistant", Some("commentary"), _, _ -> NonFinal
    False, "assistant", None, _, [#("output_text", Some(text))]
    | False, "assistant", Some("final_answer"), _, [#("output_text", Some(text))] ->
      FinalText(text)
    _, _, _, _, _ -> OutputError("unexpected_output")
  })
}

fn final_part() -> decode.Decoder(#(String, Option(String))) {
  use kind <- decode.field("type", decode.string)
  case kind {
    "output_text" -> {
      use text <- decode.field("text", decode.string)
      decode.success(#(kind, Some(text)))
    }
    _ -> decode.success(#(kind, None))
  }
}
