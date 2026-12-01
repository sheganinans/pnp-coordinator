import gleam/bit_array
import gleam/option.{None, Some}
import gleam/result
import gleam/string
import proof_runtime/codex_sse.{Turn}

const model = "gpt-6.2-sol"
const requested = "ultrafast"
const action = " {\"action\":\"search\",\"arg\":\"δ 🐐\"} "
const final_part = "{\"type\":\"output_text\",\"text\":\" {\\\"action\\\":\\\"search\\\",\\\"arg\\\":\\\"δ 🐐\\\"} \"}"
const commentary = "{\"type\":\"output_text\",\"text\":\"{\\\"action\\\":\\\"not_a_real_action\\\"}\"}"
const refusal = "{\"type\":\"refusal\",\"refusal\":\"not relayed\"}"
const terminal = "{\"type\":\"response.completed\",\"response\":{\"status\":\"completed\",\"model\":\"gpt-6.2-sol\",\"service_tier\":\"default\",\"usage\":{\"input_tokens\":101,\"output_tokens\":13,\"input_tokens_details\":{\"cached_tokens\":85,\"cache_write_tokens\":8}}}}"

fn frame(payload: String) -> String {
  "data: " <> payload <> "\r\n\r\n"
}

fn item(fields: String, parts: String) -> String {
  frame("{\"type\":\"response.output_item.done\",\"item\":" <> message(fields, parts) <> "}")
}

fn message(fields: String, parts: String) -> String {
  "{\"type\":\"message\",\"role\":\"assistant\"," <> fields <> "\"content\":[" <> parts <> "]}"
}

fn final() -> String {
  item("\"phase\":\"final_answer\",\"status\":\"completed\",", final_part)
}

fn done(fields: String) -> String {
  frame("{\"type\":\"response.done\",\"response\":{\"status\":\"completed\"" <> fields <> "}}")
}

fn parse(wire: String, tier: String) -> Result(codex_sse.Turn, String) {
  use state <- result.try(
    codex_sse.feed(codex_sse.new(model, tier), bit_array.from_string(wire)),
  )
  codex_sse.eof(state)
}

fn bytewise(state: codex_sse.Stream, chunk: BitArray) -> Result(codex_sse.Turn, String) {
  case chunk {
    <<byte, rest:bytes>> -> {
      use next <- result.try(codex_sse.feed(state, <<byte>>))
      bytewise(next, rest)
    }
    _ -> codex_sse.eof(state)
  }
}

pub fn only_finalized_text_settles_across_utf8_and_crlf_boundaries_test() {
  let wire =
    ": heartbeat\r\nevent: ignored\n\n"
    <> "data: {\r\ndata: \"type\":\"response.created\",\r\ndata: \"response\":{\"model\":\"gpt-6.2-sol\"}}\r\n\r\n"
    <> frame("{\"type\":\"response.output_item.done\",\"item\":{\"type\":\"reasoning\"}}")
    <> item("\"phase\":\"commentary\",", commentary)
    <> frame("{\"type\":\"response.output_text.delta\",\"delta\":\"not the final answer\"}")
    <> frame("{\"type\":\"response.output_text.done\",\"text\":\"not authoritative\"}")
    <> final()
    <> frame(terminal)
  let assert Ok(Turn(body, 101, 13, 85, 8, first_ms, Some("default"))) =
    parse(wire, requested)
  let assert Ok(Turn(split_body, 101, 13, 85, 8, split_ms, Some("default"))) =
    bytewise(codex_sse.new(model, requested), bit_array.from_string(wire))
  let assert True = body == action && split_body == action
  let assert True = first_ms >= 0 && split_ms >= 0
}

pub fn clean_body_end_accepts_heartbeats_and_one_optional_done_test() {
  let wire = final() <> frame(terminal)
  let assert Ok(state) =
    codex_sse.feed(codex_sse.new(model, requested), bit_array.from_string(wire))
  let assert Ok(Turn(body: actual, ..)) = codex_sse.eof(state)
  let trailer = ": heartbeat 🐐\r\nevent: ping\n\n" <> frame("[DONE]") <> ": last heartbeat\r"
  let assert Ok(Turn(body: split, ..)) =
    bytewise(state, bit_array.from_string(trailer))
  let assert True = actual == action && split == action
}

pub fn duplicate_or_conflicting_completion_after_terminal_is_rejected_test() {
  let wire = final() <> frame(terminal)
  let conflicting = done(",\"service_tier\":\"priority\"")
  let assert Error("post_terminal_event") = parse(wire <> frame(terminal), requested)
  let assert Error("post_terminal_event") = parse(wire <> conflicting, requested)
  let assert Ok(state) =
    codex_sse.feed(codex_sse.new(model, requested), bit_array.from_string(wire))
  let assert Error("post_terminal_event") =
    bytewise(state, bit_array.from_string(frame(terminal)))
  let assert Error("post_terminal_event") =
    bytewise(state, bit_array.from_string(conflicting))
}

pub fn postterminal_output_and_second_done_are_rejected_test() {
  let wire = final() <> frame(terminal)
  let marker = frame("[DONE]")
  let delta = frame("{\"type\":\"response.output_text.delta\",\"delta\":\"extra\"}")
  let assert Error("post_terminal_event") = parse(wire <> final(), requested)
  let assert Error("post_terminal_event") = parse(wire <> marker <> delta, requested)
  let assert Ok(state) =
    codex_sse.feed(codex_sse.new(model, requested), bit_array.from_string(wire))
  let assert Error("post_terminal_event") =
    bytewise(state, bit_array.from_string(final()))
  let assert Error("post_terminal_event") =
    bytewise(codex_sse.new(model, requested), bit_array.from_string(wire <> marker <> marker))
}

pub fn malformed_or_unfinished_trailing_frames_are_rejected_at_body_end_test() {
  let wire = final() <> frame(terminal)
  let assert Error("stream_framing") = parse(wire <> frame("{malformed"), requested)
  let assert Error("stream_framing") = parse(wire <> frame("{}"), requested)
  let assert Error("stream_framing") = parse(wire <> "data: [DONE]\r\n", requested)
  let assert Error("stream_framing") = parse(wire <> "data: {", requested)
  let assert Error("stream_framing") = parse(wire <> ": unfinished heartbeat", requested)
  let assert Error("stream_framing") =
    bytewise(codex_sse.new(model, requested), <<wire:utf8, 58, 255, 10>>)
}

pub fn terminal_snapshot_can_only_corroborate_the_streamed_final_test() {
  let matching = message("\"phase\":\"final_answer\",\"status\":\"completed\",", final_part)
  let aside = message("\"phase\":\"commentary\",", commentary)
  let conflict = message("\"phase\":\"final_answer\",", commentary)
  let known = ",\"output\":[" <> aside <> ",{\"type\":\"reasoning\"}," <> matching <> "]"
  let duplicate = ",\"output\":[" <> matching <> ",{}," <> matching <> "]"
  let multiple_parts = message("\"phase\":\"final_answer\",", final_part <> "," <> commentary)
  let assert Ok(Turn(body: actual, ..)) = parse(final() <> done(known), requested)
  let assert True = actual == action
  let assert Ok(Turn(..)) = parse(final() <> done(",\"output\":[]"), requested)
  let assert Error("no_final_action") = parse(done(known), requested)
  let assert Error("unexpected_output") =
    parse(final() <> done(",\"output\":[" <> conflict <> "]"), requested)
  let assert Error("unexpected_output") =
    parse(final() <> done(",\"output\":[" <> multiple_parts <> "]"), requested)
  let assert Error("ambiguous_final_action") =
    parse(final() <> done(duplicate), requested)
}

pub fn optional_bom_and_cr_line_ends_do_not_hide_wrong_model_test() {
  let wrong = "data:{\"type\":\"response.created\",\"response\":{\"model\":\"wrong\"}}\r\r"
  let otherwise_valid = final() <> frame(terminal)
  let wire = <<239, 187, 191, wrong:utf8, otherwise_valid:utf8>>
  let assert Error("wrong_model") = bytewise(codex_sse.new(model, requested), wire)
}

pub fn explicit_terminal_requires_status_and_the_frame_delimiter_test() {
  let wire = final()
  let assert Error("eof_before_terminal") = parse(wire, requested)
  let assert Error("eof_before_terminal") = parse(wire <> frame("[DONE]"), requested)
  let assert Error("eof_before_terminal") = parse(wire <> "data: " <> terminal <> "\r\n", requested)
  let assert Error("stream_framing") = parse(wire <> frame("{\"type\":\"response.completed\",\"response\":{}}"), requested)
  let assert Error("incomplete") = parse(wire <> frame("{\"type\":\"response.completed\",\"response\":{\"status\":\"Completed\"}}"), requested)
  let assert Error("incomplete") = parse(wire <> frame("{\"type\":\"response.incomplete\"}"), requested)
}

pub fn terminal_needs_one_fully_finalized_action_test() {
  let stop = frame(terminal)
  let delta = frame("{\"type\":\"response.output_text.done\",\"text\":\"{\\\"action\\\":\\\"search\\\"}\"}")
  let assert Error("no_final_action") = parse(delta <> stop, requested)
  let assert Error("no_final_action") = parse(item("\"phase\":\"commentary\",", commentary) <> stop, requested)
  let assert Error("no_final_action") = parse(item("", "{\"type\":\"output_text\",\"text\":\" \"}") <> stop, requested)
  let assert Error("ambiguous_final_action") = parse(final() <> final() <> stop, requested)
  let assert Error("incomplete") = parse(item("\"status\":\"incomplete\",", final_part) <> stop, requested)
  let assert Error("unexpected_output") = parse(item("", final_part <> "," <> commentary) <> stop, requested)
  let assert Error("unexpected_output") = parse(frame("{\"type\":\"response.output_item.done\",\"item\":{\"type\":\"function_call\"}}") <> stop, requested)
  let assert Ok(Turn(body: actual, ..)) = parse(item("", final_part) <> stop, requested)
  let assert True = actual == action
}

pub fn finalized_body_is_unchanged_for_the_worker_decoder_test() {
  let body = "{\"action\":\"search\"} trailing junk"
  let part = "{\"type\":\"output_text\",\"text\":\"{\\\"action\\\":\\\"search\\\"} trailing junk\"}"
  let assert Ok(Turn(body: actual, ..)) = parse(item("", part) <> frame(terminal), requested)
  let assert True = actual == body
}

pub fn rejects_wrong_models_at_any_model_bearing_event_test() {
  let wire = final() <> frame(terminal)
  let assert Error("wrong_model") = parse(frame("{\"type\":\"response.in_progress\",\"response\":{\"model\":\"other\"}}") <> wire, requested)
  let assert Error("wrong_model") = parse(frame("{\"type\":\"response.unknown_extension\",\"model\":\"other\"}") <> wire, requested)
  let assert Error("wrong_model") = parse(final() <> done(",\"model\":\"other\""), requested)
}

pub fn retains_unconfirmed_tier_echo_and_rejects_explicit_conflict_test() {
  let wire = final()
  let assert Ok(Turn(tier_readback: None, ..)) = parse(wire <> done(""), requested)
  let assert Ok(Turn(tier_readback: Some("auto"), ..)) = parse(wire <> done(",\"service_tier\":\"auto\""), requested)
  let assert Ok(Turn(tier_readback: Some("priority"), ..)) = parse(wire <> done(",\"service_tier\":\"priority\""), "priority")
  let assert Error("wrong_tier") = parse(wire <> done(",\"service_tier\":\"priority\""), requested)
  let assert Error("wrong_tier") = parse(wire <> done(",\"service_tier\":\"flex\""), "priority")
}

pub fn rejects_explicit_refusals_even_in_commentary_test() {
  let assert Error("refusal") = parse(frame("{\"type\":\"response.refusal.delta\"}"), requested)
  let assert Error("refusal") = parse(frame("{\"type\":\"response.refusal.done\"}"), requested)
  let assert Error("refusal") = parse(frame("{\"type\":\"response.content_part.done\",\"part\":" <> refusal <> "}"), requested)
  let assert Error("refusal") = parse(item("\"phase\":\"commentary\",", refusal) <> final() <> frame(terminal), requested)
}

pub fn maps_known_quota_events_without_relaying_provider_details_test() {
  let assert Error("rate_limit") = parse(frame("{\"type\":\"error\",\"code\":\"rate_limit_exceeded\"}"), requested)
  let assert Error("rate_limit") = parse(frame("{\"type\":\"error\",\"error\":{\"type\":\"slow_down\"}}"), requested)
  let assert Error("rate_limit") = parse(frame("{\"type\":\"response.failed\",\"response\":{\"error\":{\"code\":\"usage_limit_reached\"}}}"), requested)
  let assert Error("provider_error") = parse(frame("{\"type\":\"error\",\"message\":\"rate_limit_exceeded sensitive details\"}"), requested)
}

pub fn normalizes_missing_and_malformed_optional_counters_test() {
  let counts = ",\"usage\":{\"input_tokens\":-4,\"output_tokens\":0,\"input_tokens_details\":{\"cached_tokens\":null,\"cache_write_tokens\":1.5}}"
  let assert Ok(Turn(_, -1, 0, -1, -1, -1, None)) = parse(final() <> done(counts), requested)
  let assert Ok(Turn(_, -1, -1, -1, -1, -1, None)) = parse(final() <> done(",\"usage\":null"), requested)
}

pub fn rejects_bad_encoding_and_malformed_or_ambiguous_json_frames_test() {
  let assert Error("stream_framing") = parse(frame("{malformed"), requested)
  let assert Error("stream_framing") = parse(final() <> frame(terminal <> "garbage"), requested)
  let assert Error("stream_framing") = parse(final() <> done(",\"status\":\"completed\""), requested)
  let prefix = "data: {\"type\":\""
  let suffix = "\"}\n\n"
  let assert Error("stream_framing") = codex_sse.feed(codex_sse.new(model, requested), <<prefix:utf8, 255, suffix:utf8>>)
}

pub fn bounds_lines_frames_actions_and_total_wire_bytes_test() {
  let half = string.repeat("x", 140_000)
  let assert Error("stream_limit") = parse(":" <> half <> half, requested)
  let assert Error("stream_limit") = parse("data: " <> half <> "\ndata: " <> half <> "\n\n", requested)
  let huge_part = "{\"type\":\"output_text\",\"text\":\"" <> string.repeat("x", 65_537) <> "\"}"
  let assert Error("stream_limit") = parse(item("", huge_part) <> frame(terminal), requested)
  let heartbeat = bit_array.from_string(":" <> string.repeat("x", 262_143) <> "\n")
  let assert Error("stream_limit") = repeat_heartbeat(codex_sse.new(model, requested), heartbeat, 32)
  let assert Ok(state) =
    codex_sse.feed(codex_sse.new(model, requested), bit_array.from_string(final() <> frame(terminal)))
  let assert Error("stream_limit") = repeat_heartbeat(state, heartbeat, 32)
}

fn repeat_heartbeat(state: codex_sse.Stream, chunk: BitArray, times: Int) -> Result(codex_sse.Stream, String) {
  case times {
    0 -> Ok(state)
    _ -> {
      use next <- result.try(codex_sse.feed(state, chunk))
      repeat_heartbeat(next, chunk, times - 1)
    }
  }
}
