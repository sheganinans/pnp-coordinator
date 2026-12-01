//// Decode the Codex Responses SSE wire, not the worker's action schema.
//// The HTTP caller owns deadlines and stops reading as soon as we settle.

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
    action: Option(String),
    started: Int,
    first_token_ms: Int,
  )
}

pub type Progress {
  Reading(Stream)
  Settled(Turn)
}

type Event {
  Ignore
  Final(String)
  TextDelta
  Fail(String)
  Completed(status: String, tier: Option(String), usage: Usage)
}

type Usage {
  Usage(input: Int, output: Int, cached: Int, written: Int)
}

pub fn new(model: String, tier: String) -> Stream {
  let breaks = line_breaks([<<10>>, <<13>>])
  Stream(model, tier, 0, True, False, breaks, 0, [], 0, [], None, os.monotonic_ms(), -1)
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

pub fn feed(state: Stream, chunk: BitArray) -> Result(Progress, String) {
  case chunk {
    <<_:bytes>> -> {
      let remaining = max_wire - state.bytes
      let size = bit_array.byte_size(chunk)
      case size <= remaining {
        True -> lines(Stream(..state, bytes: state.bytes + size), chunk)
        False -> {
          // Bytes after the explicit terminal don't matter, even when they
          // arrive in its HTTP chunk. Never process more than the wire budget.
          let assert <<prefix:size(remaining)-bytes, _:bytes>> = chunk
          use progress <- result.try(lines(Stream(..state, bytes: max_wire), prefix))
          case progress {
            Settled(_) -> Ok(progress)
            Reading(_) -> Error("stream_limit")
          }
        }
      }
    }
    _ -> Error("stream_framing")
  }
}

pub fn eof(_state: Stream) -> Result(Turn, String) {
  Error("eof_before_terminal")
}

fn lines(state: Stream, bytes: BitArray) -> Result(Progress, String) {
  case state.skip_lf, bytes {
    _, <<>> -> Ok(Reading(state))
    True, <<10, rest:bytes>> -> lines(Stream(..state, skip_lf: False), rest)
    True, _ -> split_lines(Stream(..state, skip_lf: False), bytes)
    False, _ -> split_lines(state, bytes)
  }
}

fn split_lines(state: Stream, bytes: BitArray) -> Result(Progress, String) {
  case split_line(bytes, state.line_breaks) {
    [fragment] -> {
      let size = state.line_size + bit_array.byte_size(fragment)
      case size > max_frame {
        True -> Error("stream_limit")
        False ->
          Ok(Reading(Stream(..state, line_size: size, line: [fragment, ..state.line])))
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
          use progress <- result.try(step_line(next, line))
          case progress {
            Settled(_) -> Ok(progress)
            Reading(next) -> lines(next, rest)
          }
        }
      }
    }
    _ -> Error("stream_framing")
  }
}

fn step_line(state: Stream, line: BitArray) -> Result(Progress, String) {
  case line {
    <<>> ->
      case state.data {
        [] -> Ok(Reading(state))
        [data] -> dispatch(state, data)
        parts -> dispatch(state, parts |> list.reverse |> bit_array.concat)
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
    _ -> Ok(Reading(state))
  }
}

fn add_data(state: Stream, value: BitArray) -> Result(Progress, String) {
  let size = state.data_size + bit_array.byte_size(value) + 1
  case size > max_frame {
    True -> Error("stream_limit")
    False -> {
      let data = case state.data {
        [] -> [value]
        prior -> [value, <<10>>, ..prior]
      }
      Ok(Reading(Stream(..state, data: data, data_size: size)))
    }
  }
}

fn dispatch(state: Stream, data: BitArray) -> Result(Progress, String) {
  case data {
    <<"[DONE]":utf8>> -> Error("eof_before_terminal")
    _ -> {
      use value <- result.try(
        strict_json(data) |> result.replace_error("stream_framing"),
      )
      use event <- result.try(
        decode.run(value, event_decoder(state.model))
        |> result.replace_error("stream_framing"),
      )
      step_event(Stream(..state, data: [], data_size: 0), event)
    }
  }
}

fn step_event(state: Stream, event: Event) -> Result(Progress, String) {
  case event {
    Ignore -> Ok(Reading(state))
    TextDelta if state.first_token_ms < 0 ->
      Ok(Reading(Stream(..state, first_token_ms: os.monotonic_ms() - state.started)))
    TextDelta -> Ok(Reading(state))
    Fail(reason) -> Error(reason)
    Final(text) ->
      case state.action, string.byte_size(text) > max_action {
        _, True -> Error("stream_limit")
        Some(_), False -> Error("ambiguous_final_action")
        None, False -> Ok(Reading(Stream(..state, action: Some(text))))
      }
    Completed(status, tier, usage) ->
      case status, tier_matches(state.tier, tier), state.action {
        status, _, _ if status != "completed" -> Error("incomplete")
        _, False, _ -> Error("wrong_tier")
        _, True, None -> Error("no_final_action")
        _, True, Some(body) ->
          case string.trim(body) == "" {
            True -> Error("no_final_action")
            False ->
              Ok(Settled(Turn(
                body:,
                input_tokens: usage.input,
                output_tokens: usage.output,
                cached_input_tokens: usage.cached,
                cache_write_tokens: usage.written,
                first_token_ms: state.first_token_ms,
                tier_readback: tier,
              )))
          }
      }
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
          decode.field("item", final_item(), decode.success)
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

fn provider_error() -> decode.Decoder(Event) {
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
    False -> "provider_error"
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
  decode.success(Completed(status, tier, counts))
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

fn final_item() -> decode.Decoder(Event) {
  use kind <- decode.field("type", decode.string)
  case kind {
    "reasoning" -> decode.success(Ignore)
    "message" -> {
      use role <- decode.field("role", decode.string)
      use phase <- decode.optional_field(
        "phase",
        None,
        decode.optional(decode.string),
      )
      use status <- decode.optional_field("status", "completed", decode.string)
      use parts <- decode.field("content", decode.list(final_part()))
      let refused = list.any(parts, fn(part) { part.0 == "refusal" })
      decode.success(case refused, role, phase, status, parts {
        True, _, _, _, _ -> Fail("refusal")
        _, _, _, status, _ if status != "completed" -> Fail("incomplete")
        False, "assistant", Some("commentary"), _, _ -> Ignore
        False, "assistant", None, _, [#("output_text", Some(text))]
        | False, "assistant", Some("final_answer"), _, [#("output_text", Some(text))] ->
          Final(text)
        _, _, _, _, _ -> Fail("unexpected_output")
      })
    }
    _ -> decode.success(Fail("unexpected_output"))
  }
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
