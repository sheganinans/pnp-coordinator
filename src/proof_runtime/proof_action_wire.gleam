import gleam/dict
import gleam/dynamic.{type Dynamic}
import gleam/dynamic/decode
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import proof_runtime/store

pub type Role {
  ProofLead
  ProofSpecialist
}

pub type WireError {
  InvalidStructure
  WrongRole
  UnknownAction
}

type FieldType {
  Text
  TextArray
  Recipient
  FinishReason
}

type Action {
  Action(name: String, only: Option(Role), fields: List(#(String, FieldType)))
}

const arg = [#("arg", Text)]

const actions = [
  Action("search", None, arg),
  Action("read", None, arg),
  Action("await", None, []),
  Action("write", None, [#("arg", Text), #("text", Text)]),
  Action("shell", None, arg),
  Action("lean", None, arg),
  Action("build", None, arg),
  Action("solve", None, [#("argv", TextArray)]),
  Action("spawn", None, arg),
  Action("send", None, [#("target", Recipient), #("text", Text)]),
  Action("submit", Some(ProofLead), arg),
  Action("finish", Some(ProofLead), [#("arg", FinishReason)]),
  Action("checkpoint", Some(ProofLead), [
    #("route", Text),
    #("observation", Text),
    #("next_check", Text),
  ]),
  Action("report", Some(ProofSpecialist), arg),
]

pub fn role(agent: store.Agent) -> Option(Role) {
  case store.ordinary_lead(agent) {
    True -> Some(ProofLead)
    False ->
      case
        agent.role == "specialist" && agent.parent > 0
        && store.ordinary_scope(agent.scope)
      {
        True -> Some(ProofSpecialist)
        False -> None
      }
  }
}

/// The `text` member of a Codex Responses request for this role.
pub fn format(role: Role) -> json.Json {
  let name = case role {
    ProofLead -> "pnp_proof_lead_v1"
    ProofSpecialist -> "pnp_proof_specialist_v1"
  }
  let variants = list.filter(actions, fn(action) { allowed(action, role) })
  let command = json.object([#("anyOf", json.array(variants, action_schema))])
  json.object([
    #("format", json.object([
      #("type", json.string("json_schema")),
      #("name", json.string(name)),
      #("strict", json.bool(True)),
      #("schema", closed_object([#("command", command)])),
    ])),
  ])
}

fn allowed(action: Action, role: Role) -> Bool {
  case action.only {
    None -> True
    Some(required) -> role == required
  }
}

fn closed_object(properties: List(#(String, json.Json))) -> json.Json {
  json.object([
    #("type", json.string("object")),
    #("properties", json.object(properties)),
    #("required", json.array(properties, fn(property) { json.string(property.0) })),
    #("additionalProperties", json.bool(False)),
  ])
}

fn action_schema(action: Action) -> json.Json {
  let discriminator = string_enum([action.name])
  let arguments = list.map(action.fields, fn(field) {
    #(field.0, field_schema(field.1))
  })
  closed_object([#("action", discriminator), ..arguments])
}

fn field_schema(kind: FieldType) -> json.Json {
  case kind {
    Text -> typed("string")
    TextArray ->
      json.object([#("type", json.string("array")), #("items", typed("string"))])
    Recipient ->
      json.object([#("anyOf", json.array(["integer", "string"], typed))])
    FinishReason -> string_enum(store.ordinary_finish_reasons)
  }
}

fn typed(kind: String) -> json.Json {
  json.object([#("type", json.string(kind))])
}

fn string_enum(values: List(String)) -> json.Json {
  json.object([
    #("type", json.string("string")),
    #("enum", json.array(values, json.string)),
  ])
}

/// Accept only the exact role-specific member set from strictly parsed JSON.
/// The pinned interpreter still validates argument values and permissions.
pub fn unwrap(role: Role, value: Dynamic) -> Result(Dynamic, WireError) {
  use root <- result.try(object(value))
  use command <- result.try(case dict.size(root) {
    1 -> get(root, "command")
    _ -> Error(InvalidStructure)
  })
  use inner <- result.try(object(command))
  use discriminator <- result.try(get(inner, "action"))
  use name <- result.try(
    decode.run(discriminator, decode.string) |> result.replace_error(InvalidStructure),
  )
  use action <- result.try(
    list.find(actions, fn(action) { action.name == name })
    |> result.replace_error(UnknownAction),
  )
  case allowed(action, role) {
    False -> Error(WrongRole)
    True ->
      case
        dict.size(inner) == list.length(action.fields) + 1
        && list.all(action.fields, fn(field) {
          dict.has_key(inner, dynamic.string(field.0))
        })
      {
        True -> Ok(command)
        False -> Error(InvalidStructure)
      }
  }
}

fn get(fields: dict.Dict(Dynamic, Dynamic), key: String) -> Result(Dynamic, WireError) {
  dict.get(fields, dynamic.string(key)) |> result.replace_error(InvalidStructure)
}

fn object(value: Dynamic) -> Result(dict.Dict(Dynamic, Dynamic), WireError) {
  case is_map(value) {
    True -> Ok(map_fields(value))
    False -> Error(InvalidStructure)
  }
}

// Erlang JSON objects and Gleam dictionaries share a map representation. The
// guard above lets us inspect the keys without decoding or copying the object.
@external(erlang, "erlang", "is_map")
fn is_map(value: Dynamic) -> Bool

@external(erlang, "gleam_stdlib", "identity")
fn map_fields(value: Dynamic) -> dict.Dict(Dynamic, Dynamic)
