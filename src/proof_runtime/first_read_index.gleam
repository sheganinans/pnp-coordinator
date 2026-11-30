//// A pinned, offline-built exact declaration index. Never searches the corpus.
import gleam/bit_array
import gleam/dict.{type Dict}
import gleam/dynamic/decode
import gleam/json
import gleam/list
import gleam/result
import gleam/string
import proof_runtime/generation
import proof_runtime/os
import proof_runtime/proof_inputs

pub opaque type Index {
  Index(source: String, by_statement: Dict(String, Donor))
}

type Donor {
  Donor(key: String, example: String, digest: String, offset: Int, length: Int)
}

const max_rows = 12_000
const max_source_bytes = 262_144
const max_statement_bytes = 20_000
const prefix = "PEqualNP/Outside/"
const module_prefix = "PEqualNP.Outside."
const proof_start = ":= by"

@external(erlang, "proof_os_ffi", "trim_json_space")
fn trim_ascii(text: String) -> String

pub fn load(input: proof_inputs.Inputs, path: String, expected: String) -> Result(Index, Nil) {
  use _ <- result.try(require(proof_inputs.accepted_pin(input.pin)
    && proof_inputs.valid_path(path) && generation.valid_fingerprint(expected)))
  use raw <- result.try(os.read(path) |> result.replace_error(Nil))
  use _ <- result.try(require(os.sha256(raw) == expected))
  use #(version, pin, rows) <- result.try(json.parse(raw, decoder()) |> result.replace_error(Nil))
  use _ <- result.try(require(version == 1 && pin == input.pin
    && rows != [] && list.length(rows) <= max_rows))
  use entries <- result.try(collect(rows, dict.new()))
  Ok(Index(input.environment.source, entries))
}

fn decoder() -> decode.Decoder(#(Int, String, List(Donor))) {
  use version <- decode.field("version", decode.int)
  use pin <- decode.field("pin", decode.string)
  use entries <- decode.field("entries", decode.list(donor_decoder()))
  decode.success(#(version, pin, entries))
}

fn donor_decoder() -> decode.Decoder(Donor) {
  use key <- decode.field("statement_sha256", decode.string)
  use example <- decode.field("example", decode.string)
  use digest <- decode.field("example_sha256", decode.string)
  use offset <- decode.field("statement_offset", decode.int)
  use length <- decode.field("statement_length", decode.int)
  decode.success(Donor(key, example, digest, offset, length))
}

fn collect(rows: List(Donor), entries: Dict(String, Donor)) -> Result(Dict(String, Donor), Nil) {
  case rows {
    [] -> Ok(entries)
    [row, ..rest] -> {
      use _ <- result.try(stem(row.example))
      use _ <- result.try(require(generation.valid_fingerprint(row.key)
        && generation.valid_fingerprint(row.digest) && row.offset > 0
        && row.length > 0 && row.length <= max_statement_bytes
        && row.offset + row.length <= max_source_bytes
        && !dict.has_key(entries, row.key)))
      collect(rest, dict.insert(entries, row.key, row))
    }
  }
}

pub fn find(index: Index, module: String, statement: String) -> Result(String, Nil) {
  use _ <- result.try(require(string.starts_with(module, module_prefix)))
  let name = string.drop_start(module, string.length(module_prefix))
  use _ <- result.try(stem(prefix <> name <> ".lean"))
  let target = trim_ascii(statement)
  use _ <- result.try(require(target != "" && string.byte_size(target) <= max_statement_bytes))
  use row <- result.try(dict.get(index.by_statement, os.sha256(target)))
  use donor <- result.try(stem(row.example))
  use _ <- result.try(require(name != donor))
  use source <- result.try(os.read(index.source <> "/" <> row.example) |> result.replace_error(Nil))
  use _ <- result.try(require(string.byte_size(source) <= max_source_bytes
    && os.sha256(source) == row.digest))
  let header = "theorem " <> module_prefix <> donor <> " :"
  let header_offset = row.offset - string.byte_size(header)
  let bits = bit_array.from_string(source)
  use _ <- result.try(require(header_offset >= 0))
  use actual_header <- result.try(slice(bits, header_offset, string.byte_size(header)))
  use _ <- result.try(require(actual_header == header))
  use _ <- result.try(case header_offset {
    0 -> Ok(Nil)
    _ -> slice(bits, header_offset - 1, 1) |> result.try(fn(previous) { require(previous == "\n") })
  })
  use start <- result.try(slice(bits, row.offset + row.length, string.byte_size(proof_start)))
  use _ <- result.try(require(start == proof_start))
  use declared <- result.try(slice(bits, row.offset, row.length))
  use _ <- result.try(require(trim_ascii(declared) == target))
  Ok(row.example)
}

fn slice(bits: BitArray, offset: Int, length: Int) -> Result(String, Nil) {
  bit_array.slice(bits, offset, length) |> result.try(bit_array.to_string)
}

fn stem(path: String) -> Result(String, Nil) {
  case string.split(path, "/") {
    ["PEqualNP", "Outside", leaf] -> {
      let name = string.drop_end(leaf, 5)
      use _ <- result.try(require(leaf == name <> ".lean"
        && string.starts_with(name, "L_") && string.byte_size(name) <= 160
        && list.all(string.to_graphemes(name), fn(c) {
          string.contains("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_", c)
        })))
      Ok(name)
    }
    _ -> Error(Nil)
  }
}

fn require(valid: Bool) -> Result(Nil, Nil) {
  case valid { True -> Ok(Nil) False -> Error(Nil) }
}
