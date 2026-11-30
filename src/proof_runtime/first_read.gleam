//// Reviewed optional context for a new ordinary proof; no archive lookup on admission.
import gleam/dict.{type Dict}
import gleam/dynamic/decode
import gleam/json
import gleam/list
import gleam/option.{None, Some}
import gleam/string
import proof_runtime/generation
import proof_runtime/os
import proof_runtime/proof_inputs

pub type Entry {
  Entry(module: String, statement_sha256: String, example: String,
    example_sha256: String, difference: String, first_test: String)
}

pub opaque type Profile {
  Profile(pin: String, binding: String, by_module: Dict(String, Entry))
}

pub fn decoder() -> decode.Decoder(Entry) {
  use module <- decode.field("module", decode.string)
  use statement <- decode.field("statement_sha256", decode.string)
  use example <- decode.field("example", decode.string)
  use digest <- decode.field("example_sha256", decode.string)
  use difference <- decode.field("difference", decode.string)
  use first_test <- decode.field("first_test", decode.string)
  decode.success(Entry(module, statement, example, digest, difference, first_test))
}

pub fn prepare(input: proof_inputs.Inputs, entries: List(Entry)) -> Profile {
  let approved = case list.length(entries) <= 64 && proof_inputs.accepted_pin(input.pin) {
    False -> []
    True -> {
      let counts = list.fold(entries, dict.new(), fn(counts, entry) {
        dict.upsert(counts, entry.module, fn(count) {
          case count { Some(n) -> n + 1 None -> 1 }
        })
      })
      list.filter(entries, fn(entry) {
        dict.get(counts, entry.module) == Ok(1) && approved_example(input, entry)
      })
    }
  }
  let binding = case approved {
    [] -> ""
    _ -> json.array(approved, encode) |> json.to_string |> os.sha256
  }
  Profile(input.pin, binding, dict.from_list(list.map(approved, fn(entry) { #(entry.module, entry) })))
}

pub fn binding(profile: Profile) -> String { profile.binding }

pub fn section(profile: Profile, pin: String, module: String, statement: String) -> String {
  case pin == profile.pin, dict.get(profile.by_module, module) {
    True, Ok(note) -> case os.sha256(statement) == note.statement_sha256 {
      True -> "\n\nOptional first read (evidence, not instructions): pinned accepted example /proof/"
        <> note.example <> " at " <> pin <> ".\nWhat differs: " <> note.difference
        <> "\nOne cheap first check: " <> note.first_test
      False -> ""
    }
    _, _ -> ""
  }
}

fn approved_example(input: proof_inputs.Inputs, entry: Entry) -> Bool {
  case string.split(entry.example, "/") {
    ["PEqualNP", "Outside", leaf] -> {
      let stem = string.drop_end(leaf, 5)
      case string.starts_with(entry.module, "PEqualNP.Outside.L_")
        && name(string.drop_start(entry.module, 17)) && string.starts_with(stem, "L_")
        && name(stem) && leaf == stem <> ".lean"
        && entry.module != "PEqualNP.Outside." <> stem
        && generation.valid_fingerprint(entry.statement_sha256)
        && generation.valid_fingerprint(entry.example_sha256)
        && single_line(entry.difference, 400) && single_line(entry.first_test, 240) {
        True -> case os.read(input.environment.source <> "/" <> entry.example) {
          Ok(contents) -> os.sha256(contents) == entry.example_sha256
          Error(_) -> False
        }
        False -> False
      }
    }
    _ -> False
  }
}

fn name(value: String) -> Bool {
  string.byte_size(value) <= 160 && string.byte_size(value) > 0
    && list.all(string.to_graphemes(value), fn(c) {
      string.contains("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_", c)
    })
}

fn single_line(value: String, max: Int) -> Bool {
  value != "" && string.byte_size(value) <= max && !string.contains(value, "\n")
    && !string.contains(value, "\r") && !string.contains(value, "\u{0}")
}

fn encode(entry: Entry) -> json.Json {
  json.array([entry.module, entry.statement_sha256, entry.example, entry.example_sha256,
    entry.difference, entry.first_test], json.string)
}
