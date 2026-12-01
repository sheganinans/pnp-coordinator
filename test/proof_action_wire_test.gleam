import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode
import gleam/json
import gleam/list
import gleam/option.{None, Some}
import gleam/string
import proof_runtime/proof_action_wire.{
  InvalidStructure, ProofLead, ProofSpecialist, UnknownAction, WrongRole,
}
import proof_runtime/store

const lease = "lease-0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

fn agent(role, parent, scope) {
  store.Agent(2, scope, parent, role, "", "", "", "", 0, 0)
}

pub fn only_ordinary_proof_roles_use_the_envelope_test() {
  let assert Some(ProofLead) = proof_action_wire.role(agent("lead", 0, lease))
  let assert Some(ProofSpecialist) =
    proof_action_wire.role(agent("specialist", 1, lease))
  let assert None = proof_action_wire.role(agent("lead", 1, lease))
  let assert None = proof_action_wire.role(agent("specialist", 0, lease))
  let assert None = proof_action_wire.role(agent("specialist", -1, lease))
  let assert None = proof_action_wire.role(agent("lead", 0, "lease-malformed"))
  let assert None = proof_action_wire.role(agent("lead", 0, "grant:manual"))
  let assert None = proof_action_wire.role(agent("specialist", 1, "research:run"))
  let assert None = proof_action_wire.role(agent("persistent", 0, lease))
}

fn parse(raw: String) -> Dynamic {
  let assert Ok(value) = json.parse(raw, decode.dynamic)
  value
}

fn closed_object(properties, required) {
  "{\"type\":\"object\",\"properties\":{" <> properties <> "},\"required\":["
  <> required <> "],\"additionalProperties\":false}"
}

fn variant(name, properties, required) {
  closed_object(
    "\"action\":{\"type\":\"string\",\"enum\":[\"" <> name <> "\"]}" <> properties,
    "\"action\"" <> required,
  )
}

fn arg_variant(name) {
  variant(name, ",\"arg\":{\"type\":\"string\"}", ",\"arg\"")
}

fn expected_format(name, extra_variants) {
  let common = [
    arg_variant("search"),
    arg_variant("read"),
    variant(
      "tool_output",
      ",\"result_id\":{\"type\":\"string\"},\"start_line\":{\"type\":\"integer\"},\"line_count\":{\"type\":\"integer\"},\"tail\":{\"type\":\"boolean\"},\"raw_width\":{\"type\":\"boolean\"},\"byte_offset\":{\"type\":\"integer\"}",
      ",\"result_id\",\"start_line\",\"line_count\",\"tail\",\"raw_width\",\"byte_offset\"",
    ),
    variant("await", "", ""),
    variant("write", ",\"arg\":{\"type\":\"string\"},\"text\":{\"type\":\"string\"}", ",\"arg\",\"text\""),
    arg_variant("shell"),
    arg_variant("lean"),
    arg_variant("build"),
    variant("solve", ",\"argv\":{\"type\":\"array\",\"items\":{\"type\":\"string\"}}", ",\"argv\""),
    arg_variant("spawn"),
    variant(
      "send",
      ",\"target\":{\"anyOf\":[{\"type\":\"integer\"},{\"type\":\"string\"}]},\"text\":{\"type\":\"string\"}",
      ",\"target\",\"text\"",
    ),
  ]
  let variants = string.join(list.append(common, extra_variants), ",")
  parse(
    "{\"format\":{\"type\":\"json_schema\",\"strict\":true,\"name\":\"" <> name
    <> "\",\"schema\":" <> closed_object(
      "\"command\":{\"anyOf\":[" <> variants <> "]}",
      "\"command\"",
    ) <> "}}",
  )
}

pub fn schema_has_exact_role_discriminators_required_fields_and_types_test() {
  let lead = proof_action_wire.format(ProofLead) |> json.to_string |> parse
  let specialist =
    proof_action_wire.format(ProofSpecialist) |> json.to_string |> parse
  assert lead == expected_format("pnp_proof_lead_v1", [
    arg_variant("submit"),
    variant(
      "finish",
      ",\"arg\":{\"type\":\"string\",\"enum\":[\"hypothesis_too_weak\",\"missing_lemma\",\"statement_seems_false\",\"does_not_elaborate\",\"out_of_time\",\"other\"]}",
      ",\"arg\"",
    ),
    variant(
      "checkpoint",
      ",\"route\":{\"type\":\"string\"},\"observation\":{\"type\":\"string\"},\"next_check\":{\"type\":\"string\"}",
      ",\"route\",\"observation\",\"next_check\"",
    ),
  ])
  assert specialist == expected_format("pnp_proof_specialist_v1", [arg_variant("report")])
}

pub fn unwrap_requires_the_exact_root_and_action_member_sets_test() {
  list.each([
    "null",
    "[{\"command\":{\"action\":\"await\"}}]",
    "{}",
    "{\"action\":\"await\"}",
    "{\"command\":null}",
    "{\"command\":[]}",
    "{\"command\":{},\"extra\":0}",
    "{\"command\":{\"action\":\"await\"},\"extra\":0}",
    "{\"command\":{}}",
    "{\"command\":{\"action\":7}}",
    "{\"command\":{\"action\":\"await\",\"arg\":\"\"}}",
    "{\"command\":{\"action\":\"read\"}}",
    "{\"command\":{\"action\":\"write\",\"arg\":\"scratch\",\"body\":\"text\"}}",
    "{\"command\":{\"action\":\"spawn\",\"arg\":\"proof\",\"profile\":null}}",
    "{\"command\":{\"action\":\"tool_output\",\"result_id\":\"\",\"start_line\":1,\"line_count\":1,\"tail\":false,\"raw_width\":false,\"byte_offset\":0,\"path\":\"/tmp/raw\"}}",
    "{\"command\":{\"action\":\"checkpoint\",\"route\":\"a\",\"observation\":\"b\"}}",
  ], fn(raw) {
    let assert Error(InvalidStructure) = proof_action_wire.unwrap(ProofLead, parse(raw))
  })
}

pub fn unwrap_distinguishes_wrong_role_and_unknown_discriminators_test() {
  let assert Error(WrongRole) = proof_action_wire.unwrap(
    ProofLead,
    parse("{\"command\":{\"action\":\"report\",\"arg\":\"done\"}}"),
  )
  list.each(["submit", "finish", "checkpoint"], fn(name) {
    let assert Error(WrongRole) = proof_action_wire.unwrap(
      ProofSpecialist,
      parse("{\"command\":{\"action\":\"" <> name <> "\"}}"),
    )
  })
  let assert Error(UnknownAction) = proof_action_wire.unwrap(
    ProofSpecialist,
    parse("{\"command\":{\"action\":\"invented\"}}"),
  )
}

pub fn unwrap_returns_unmodified_arguments_for_pinned_validation_test() {
  list.each([
    "{\"action\":\"await\"}",
    "{\"action\":\"read\",\"arg\":\"../outside\"}",
    "{\"action\":\"solve\",\"argv\":[]}",
    "{\"action\":\"send\",\"target\":3,\"text\":\"hi\"}",
    "{\"action\":\"tool_output\",\"result_id\":\"opaque\",\"start_line\":10,\"line_count\":1,\"tail\":false,\"raw_width\":true,\"byte_offset\":8}",
    "{\"action\":\"send\",\"target\":\"abc\",\"text\":\"hi\"}",
    "{\"action\":\"finish\",\"arg\":\"not_a_desk_reason\"}",
  ], fn(body) {
    let assert Ok(inner) =
      proof_action_wire.unwrap(ProofLead, parse("{\"command\":" <> body <> "}"))
    assert inner == parse(body)
  })
}

pub fn indexed_output_planner_rejects_wrong_argument_types_after_unwrap_test() {
  let raw = parse("{\"command\":{\"action\":\"tool_output\",\"result_id\":\""
    <> string.repeat("a", 64)
    <> "\",\"start_line\":\"1\",\"line_count\":1,\"tail\":false,\"raw_width\":false,\"byte_offset\":0}}")
  let assert Ok(inner) = proof_action_wire.unwrap(ProofLead, raw)
  let assert Error(_) = decode.run(inner, proof_action_wire.tool_output_decoder())
}
