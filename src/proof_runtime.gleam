import gleam/dynamic/decode
import gleam/erlang/process
import gleam/int
import gleam/io
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string
import proof_runtime/first_read
import proof_runtime/generation
import proof_runtime/github
import proof_runtime/handoff
import proof_runtime/intake_owner
import proof_runtime/model
import proof_runtime/ordinary_canary
import proof_runtime/os
import proof_runtime/proof_inputs
import proof_runtime/protocol
import proof_runtime/provider
import proof_runtime/runtime
import proof_runtime/scratch_volume

pub fn main() {
  case run(os.args()) {
    Ok(reply) -> io.println(reply)
    Error(reason) -> {
      io.println_error(reason)
      halt(1)
    }
  }
}

@external(erlang, "erlang", "halt")
fn halt(status: Int) -> Nil

fn read_json(path, decoder) {
  use body <- result.try(os.read(path))
  json.parse(body, decoder)
  |> result.map_error(fn(_) { "invalid JSON file: " <> path })
}

fn start_config() {
  use input <- decode.then(proof_inputs.decoder())
  use provider <- decode.optional_field(
    "provider",
    None,
    decode.optional(provider_decoder()),
  )
  use reload_supervisor <- decode.optional_field(
    "reload_supervisor",
    None,
    decode.optional(decode.string),
  )
  use github <- decode.optional_field("github", None, decode.optional(github_decoder()))
  use scratch <- decode.optional_field("scratch_volume", None, decode.optional(scratch_decoder()))
  use notes <- decode.optional_field("first_read", [], decode.list(first_read.decoder()))
  use index <- decode.optional_field(
    "first_read_index", None, decode.optional(first_read_index_decoder()),
  )
  decode.success(#(input, provider, github, reload_supervisor, scratch, notes, index))
}

fn first_read_index_decoder() {
  use path <- decode.field("path", decode.string)
  use digest <- decode.field("sha256", decode.string)
  decode.success(#(path, digest))
}

fn scratch_decoder() {
  use root <- decode.field("root", decode.string)
  use image <- decode.field("image", decode.string)
  use max_bytes <- decode.field("max_bytes", decode.int)
  decode.success(#(root, image, max_bytes))
}

fn select_scratch(state: String, choice: Option(#(String, String, Int))) -> Result(Option(String), String) {
  case choice {
    None -> scratch_volume.require_local(state) |> result.map(fn(_) { None })
    Some(#(path, image, limit)) -> scratch_volume.open(state, path, image, limit) |> result.map(Some)
  }
}

fn github_decoder() {
  use name <- decode.field("supervisor", decode.string)
  use owner <- decode.field("owner", decode.string)
  use repo <- decode.field("repo", decode.string)
  use actor <- decode.field("actor", decode.string)
  use key <- decode.field("key_file", decode.string)
  use notices <- decode.optional_field("notification_key_file", None, decode.optional(decode.string))
  use writes <- decode.optional_field("writes", False, decode.bool)
  use api <- decode.optional_field("api", "https://api.github.com", decode.string)
  let config = github.Config(name, owner, repo, actor, key, notices, writes, api)
  case list.all([name, owner, repo, actor], runtime.identifier)
    && proof_inputs.valid_path(key)
    && case notices {
      Some(path) -> proof_inputs.valid_path(path)
      None -> True
    }
  {
    True -> decode.success(config)
    False -> decode.failure(config, "valid Discussion identities and credential paths")
  }
}

fn provider_decoder() {
  use kind <- decode.optional_field("kind", "https", decode.string)
  case kind {
    "https" -> {
      use endpoint <- decode.field("endpoint", decode.string)
      use model <- decode.field("model", decode.string)
      use key_file <- decode.field("key_file", decode.string)
      decode.success(provider.Config(endpoint, model, key_file))
    }
    "codex" -> {
      use executable <- decode.field("executable", decode.string)
      use args <- decode.field("args", decode.list(decode.string))
      use accounts <- decode.field("accounts", decode.list(decode.int))
      use profile <- decode.then(model.defaulted_decoder())
      case
        proof_inputs.valid_path(executable)
        && list.length(args) <= 16
        && list.all(args, fn(arg) {
          valid_input(arg) && string.byte_size(arg) <= 4096
        })
        && !list.is_empty(accounts)
        && list.length(accounts) <= 12
        && list.length(accounts) == list.length(list.unique(accounts))
        && list.all(accounts, fn(id) { id > 0 && id <= 2_147_483_647 })
      {
        True -> decode.success(provider.CodexBridge(executable, args, accounts, profile))
        False ->
          decode.failure(
            provider.CodexBridge("", [], [], profile),
            "absolute executable, bounded arguments, and unique credential IDs",
          )
      }
    }
    _ -> decode.failure(provider.Config("", "", ""), "https or codex provider")
  }
}

fn running_context(config: runtime.Config, identity: Option(generation.Identity)) -> Result(Nil, String) {
  let input = proof_inputs.Inputs(config.pin, config.sandbox)
  // The bootstrap is immutable for a state root. Future admissions can
  // select another registered pin without rewriting it.
  let path = config.state <> "/proof-pin"
  let db = config.state <> "/runtime.sqlite3"
  let inputs = proof_inputs.encode(input)
  let owner = case identity {
    None -> "standalone"
    Some(identity) -> identity.router_identity <> ":" <> identity.identity
  }
  let notes = first_read.binding(config.first_read)
  let versioned = "runtime-state-v1\n" <> owner <> "\n" <> inputs
    <> case notes {
      "" -> ""
      _ -> "\nfirst-read-v1\n" <> notes
    }
  case os.read(path), exists(db), exists(path) {
    Ok(before), True, _ if before == versioned -> Ok(Nil)
    Ok(before), False, _ if before == versioned ->
      Error("runtime journal is missing; restore the original state")
    Ok(_), _, _ -> Error("state root has a different format, owner, bootstrap inputs, or first-read profile; use a fresh root")
    Error(_), True, _ ->
      Error("existing SQLite file has no readable proof pin binding")
    Error(reason), _, True -> Error(reason)
    Error(_), False, False -> os.write(path, versioned)
  }
}

@external(erlang, "proof_sandbox_ffi", "exists")
fn exists(path: String) -> Bool

fn valid_input(text: String) -> Bool {
  text != "" && !string.contains(text, "\n") && !string.contains(text, "\u{0}")
}

fn run(args: List(String)) -> Result(String, String) {
  case args {
    ["serve", state, file] -> serve(state, file, None)
    ["serve-managed", state, generation, router, file] ->
      serve(state, file, Some(#(generation, router)))
    ["handoff", root, "init"] -> handoff.init(root) |> checked_response
    ["handoff", root, "enroll", generation, state] ->
      handoff.enroll(root, generation, state) |> checked_response
    ["handoff", root, "cutover", generation] ->
      handoff.cutover(root, generation) |> checked_response
    ["handoff", root, "admit", file] -> {
      use body <- result.try(os.read(file))
      handoff.admit(root, body) |> checked_response
    }
    ["handoff", root, "route", grant, file] -> {
      use body <- result.try(os.read(file))
      handoff.route(root, grant, body) |> checked_response
    }
    ["handoff", root, "status"] -> handoff.status(root) |> checked_response
    ["ordinary", state, ..rest] -> ordinary_canary.run(state, rest)
    ["desk-owner", state, ..rest] -> intake_owner.run(state, rest)
    ["status", state] -> rpc(state, [#("command", json.string("status"))])
    ["peers", state] -> peers(state, "")
    ["peers", state, name] -> peers(state, name)
    ["persistent", state, name, ..rest] -> {
      let fields = [#("command", json.string("persistent")), #("name", json.string(name))]
      case rest {
        [] -> rpc(state, fields)
        [instructions] ->
          rpc(state, [#("instructions", json.string(instructions)), ..fields])
        _ -> Error("persistent expects NAME and optional INSTRUCTIONS")
      }
    }
    ["provider-status", state] ->
      rpc(state, [#("command", json.string("provider_status"))])
    ["provider-select", state, id] -> {
      use account <- result.try(
        int.parse(id) |> result.map_error(fn(_) { "expected a credential ID" }),
      )
      rpc(state, [
        #("command", json.string("provider_select")),
        #("account", json.int(account)),
      ])
    }
    ["reload", state, path] ->
      rpc(state, [
        #("command", json.string("reload")),
        #("path", json.string(path)),
      ])
    ["events", state] -> events(state, 0)
    ["events", state, after] -> {
      use cursor <- result.try(parse_cursor(after, "events"))
      events(state, cursor)
    }
    ["watch-reports", state, after] -> {
      use cursor <- result.try(parse_cursor(after, "watch-reports"))
      watch_reports(state, cursor)
    }
    ["attempt", state, id] -> {
      use attempt <- result.try(parse_positive_id(id, "attempt"))
      rpc(state, [
        #("command", json.string("attempt")),
        #("id", json.int(attempt)),
      ])
    }
    ["message", state, agent_id, message_id] -> {
      use target <- result.try(recipient(agent_id))
      use id <- result.try(parse_positive_id(message_id, "message"))
      rpc(state, [
        #("command", json.string("message")),
        #("target", target),
        #("id", json.int(id)),
      ])
    }
    ["inbox", state, id] -> inbox(state, id, 0)
    ["inbox", state, id, after] -> {
      use cursor <- result.try(parse_cursor(after, "inbox"))
      inbox(state, id, cursor)
    }
    ["trace", state, scope] -> trace(state, scope, 0)
    ["trace", state, scope, from] -> {
      use cursor <- result.try(
        int.parse(from)
        |> result.map_error(fn(_) { "trace cursor must be an integer" }),
      )
      trace(state, scope, cursor)
    }
    ["send", state, id, message] -> {
      use target <- result.try(recipient(id))
      rpc(state, [
        #("command", json.string("send")),
        #("target", target),
        #("text", json.string(message)),
      ])
    }
    ["resolve", state, scope, reason] ->
      rpc(state, [
        #("command", json.string("resolve")),
        #("grant", json.string(scope)),
        #("reason", json.string(reason)),
      ])
    ["rpc", state, file] -> {
      use body <- result.try(os.read(file))
      request(state, body)
    }
    _ ->
      Error(
        "usage: proof-runtime serve STATE CONFIG | serve-managed STATE GENERATION HANDOFF_ROOT CONFIG | handoff ROOT (init | enroll GENERATION STATE | cutover GENERATION | admit FILE | route GRANT FILE | status) | ordinary STATE COMMAND (one-slot handoff) | desk-owner STATE (init CONFIG | status | arm | pause | serve | clear-stop) | status STATE | events STATE [AFTER] | watch-reports STATE AFTER | peers STATE [AFTER_NAME] | persistent STATE NAME [INSTRUCTIONS] | attempt STATE ATTEMPT_ID | message STATE AGENT MESSAGE_ID | inbox STATE AGENT [AFTER] | provider-status STATE | provider-select STATE CREDENTIAL_ID | trace STATE SCOPE [AFTER] | send STATE AGENT MESSAGE | resolve STATE GRANT REASON | reload STATE ABSOLUTE_BEAM | rpc STATE FILE\nAGENT: numeric ID or persistent:NAME",
      )
  }
}

fn serve(state, file, managed) {
  use _ <- result.try(os.mkdir_private(state))
  use #(input, provider, github, reload_supervisor, scratch, notes, index) <-
    result.try(read_json(file, start_config()))
  use _ <- result.try(proof_inputs.validate(input))
  let catalog = case managed {
    Some(_) -> first_read.prepare_managed(input, notes, index)
    None -> first_read.prepare(input, [])
  }
  let config = runtime.Config(state, input.pin, input.environment, provider, github, catalog)
  use _ <- result.try(case managed, config.github {
    Some(_), Some(_) -> Error("managed generations cannot own GitHub Discussions")
    _, _ -> Ok(Nil)
  })
  // Claim managed state before running_context could create its first pin
  // marker. Standalone startup cannot reuse that state.
  use machine <- result.try(case managed {
    None -> {
      use _ <- result.try(generation.check_standalone(state))
      use scratch_root <- result.try(select_scratch(state, scratch))
      use _ <- result.try(running_context(config, None))
      runtime.start(config, reload_supervisor, scratch_root)
    }
    Some(#(name, router)) -> {
      use router_identity <- result.try(handoff.registry_identity(router))
      use identity <- result.try(generation.open(state, name, router, router_identity))
      use scratch_root <- result.try(select_scratch(state, scratch))
      use _ <- result.try(running_context(config, Some(identity)))
      runtime.start_managed(config, reload_supervisor, identity, scratch_root)
    }
  })
  let socket = state <> "/operator.sock"
  io.println("Starting proof daemon: " <> socket)
  use _ <- result.try(os.listen(socket, fn(raw) {
    case protocol.parse_request(raw) {
      Ok(request) -> runtime.request(machine, request)
      Error(reason) -> protocol.error(reason)
    }
  }))
  Ok("proof daemon stopped")
}

fn parse_cursor(text: String, view: String) -> Result(Int, String) {
  case int.parse(text) {
    Ok(cursor) if cursor >= 0 -> Ok(cursor)
    _ -> Error(view <> " cursor must be a nonnegative integer")
  }
}

fn parse_positive_id(text: String, kind: String) -> Result(Int, String) {
  case int.parse(text) {
    Ok(id) if id > 0 -> Ok(id)
    _ -> Error(kind <> " ID must be a positive integer")
  }
}

fn events(state, cursor) {
  rpc(state, [
    #("command", json.string("events")),
    #("after", json.int(cursor)),
  ])
}

fn watch_reports(state: String, cursor: Int) -> Result(String, String) {
  use response <- result.try(rpc(state, [
    #("command", json.string("events")),
    #("after", json.int(cursor)),
    #("limit", json.int(100)),
    #("kind", json.string("persistent_report")),
  ]))
  let page = json.parse(response, decode.field("data", {
    use next <- decode.field("cursor", decode.int)
    use more <- decode.field("more", decode.bool)
    use events <- decode.field("events", decode.list(decode.dynamic))
    decode.success(#(next, more, list.length(events)))
  }, decode.success))
  case page {
    Ok(#(next, more, count)) if next > cursor || { next == cursor && !more && count == 0 } -> {
      case count {
        0 -> Nil
        _ ->
          // Omp can truncate a matching output line. Keep the replay bounds
          // and count on one short line; inbox bodies stay in the journal.
          io.println("gleam-report " <> json.to_string(json.object([
            #("after", json.int(cursor)),
            #("cursor", json.int(next)),
            #("count", json.int(count)),
          ])))
      }
      case more {
        True -> Nil
        False -> process.sleep(1000)
      }
      watch_reports(state, next)
    }
    _ -> Error("runtime returned an invalid report page or cursor")
  }
}

fn peers(state, after) {
  rpc(state, [
    #("command", json.string("peers")),
    #("after", json.string(after)),
  ])
}

fn recipient(text: String) -> Result(json.Json, String) {
  case string.starts_with(text, "persistent:") {
    True -> Ok(json.string(text))
    False -> parse_positive_id(text, "agent") |> result.map(json.int)
  }
}

fn inbox(state, id, cursor) {
  use target <- result.try(recipient(id))
  rpc(state, [
    #("command", json.string("inbox")),
    #("target", target),
    #("after", json.int(cursor)),
  ])
}

fn trace(state, scope, cursor) {
  rpc(state, [
    #("command", json.string("trace")),
    #("scope", json.string(scope)),
    #("after", json.int(cursor)),
  ])
}

fn rpc(state, fields) {
  request(state, json.to_string(json.object(fields)))
}

fn request(state, body) {
  os.request(state <> "/operator.sock", body) |> checked_response
}

fn checked_response(value: Result(String, String)) -> Result(String, String) {
  use response <- result.try(value)
  let decoder = {
    use ok <- decode.field("ok", decode.bool)
    decode.success(ok)
  }
  case json.parse(response, decoder) {
    Ok(True) -> Ok(response)
    _ -> Error(response)
  }
}
