import gleam/dynamic/decode
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/string
import proof_runtime/console_facts
import proof_runtime/github
import proof_runtime/github_journal as journal
import proof_runtime/os
import proof_runtime/store

pub type Operation {
  Call(github.Request)
  Reconcile(Option(String))
}

pub opaque type Work {
  Fetch(github.Config, github.Request)
  Publish(github.Config, github.Request, String)
  LookUp(github.Config, github.Request, journal.Write, Intent)
  Refuse(String)
}

pub type Outcome {
  Page(Result(github.Reply, String))
  Published(String, Result(github.Reply, String))
  Found(String, String)
  Information(String)
}

type Intent {
  NewThread(category: String, title: String, body: String)
  NewComment(number: Int, parent: Option(String), body: String)
}

pub fn scope(config: github.Config) -> String {
  "persistent:" <> config.supervisor
}

pub fn allowed(config: github.Config, agent: store.Agent) -> Bool {
  agent.role == "persistent" && agent.parent == 0 && agent.scope == scope(config)
}

pub fn bind(
  db: store.Db,
  config: Option(github.Config),
  agent: store.Agent,
  operation: Operation,
) -> Work {
  case config {
    Some(config) ->
      case allowed(config, agent) {
        False -> Refuse("Agent is not the configured Discussion supervisor")
        True ->
          case operation {
            Call(github.Create(category, title, body, _)) ->
              reserve(db, config, NewThread(category, title, body))
            Call(github.Comment(number, parent, body, _)) ->
              reserve(db, config, NewComment(number, parent, body))
            Call(request) -> Fetch(config, request)
            Reconcile(cursor) -> lookup(db, config, cursor)
          }
      }
    None -> Refuse("GitHub Discussions are not configured")
  }
}

fn reserve(db, config: github.Config, intent: Intent) -> Work {
  let #(kind, payload) = encode(intent)
  let key = os.sha256(
    "pnp-discussion-v1\u{0}" <> config.owner <> "/" <> config.repo <> "\u{0}"
    <> config.actor <> "\u{0}" <> kind <> "\u{0}" <> payload,
  )
  case config.writes, journal.receipt(db, key) {
    False, _ -> Refuse("GitHub Discussion writes are disabled")
    True, Some(url) -> Refuse("Already confirmed: " <> url)
    True, None ->
      case journal.reserve(db, key, kind, payload) {
        Error(reason) -> Refuse(reason)
        Ok(Nil) -> {
          let request = case intent {
            NewThread(category, title, body) -> github.Create(category, title, body, key)
            NewComment(number, parent, body) -> github.Comment(number, parent, body, key)
          }
          Publish(config, request, key)
        }
      }
  }
}

fn lookup(db, config, cursor) -> Work {
  case journal.pending(db) {
    None -> Refuse("No unconfirmed Discussion write")
    Some(write) ->
      case decode_intent(write) {
        Error(_) -> Refuse("Pending Discussion intent cannot be decoded")
        Ok(intent) -> {
          let request = case intent {
            NewThread(..) -> github.Discussions(cursor)
            NewComment(number, None, _) -> github.Comments(number, cursor)
            NewComment(number, Some(parent), _) -> github.Replies(number, parent, cursor)
          }
          LookUp(config, request, write, intent)
        }
      }
  }
}

pub fn run(work: Work) -> Outcome {
  case work {
    Fetch(config, request) -> Page(github.request(config, request))
    Publish(config, request, key) -> Published(key, github.request(config, request))
    Refuse(reason) -> Information(reason)
    LookUp(config, request, write, intent) ->
      case github.request(config, request) {
        Ok(github.Items(items, next)) ->
          case list.filter(items, fn(item) { matches(item, config.actor, write.key, intent) }) {
            [item] -> Found(write.key, item.url)
            [] -> Information(case next {
              Some(cursor) ->
                "Not on this page; write remains fenced. Next reconciliation cursor: " <> cursor
              None -> "No exact receipt found; the write remains fenced. Do not resend."
            })
            _ -> Information("Multiple possible receipts; the write remains fenced")
          }
        _ -> Information("Discussion readback unavailable; the write remains fenced")
      }
  }
}

pub fn settle(db: store.Db, outcome: Outcome) -> Outcome {
  case outcome {
    Published(key, Ok(github.Posted(item))) -> finish(db, key, item.url)
    Published(key, Ok(github.NotSent(reason))) ->
      Information(case journal.not_sent(db, key) {
        Ok(Nil) -> "Discussion write not sent: " <> reason
        Error(_) -> "Could not record the unsent outcome; inspect the pending write"
      })
    Published(key, _) -> {
      console_facts.audit(db, "discussion_write_fenced", key)
      Information("Discussion write unconfirmed; further writes fenced. Use discussion_reconcile; do not resend.")
    }
    Found(key, url) -> {
      let result = finish(db, key, url)
      case journal.receipt(db, key) {
        Some(_) -> console_facts.audit(db, "discussion_write_reconciled", key)
        None -> Nil
      }
      result
    }
    other -> other
  }
}

fn finish(db, key, url) -> Outcome {
  Information(case journal.confirm(db, key, url) {
    Ok(Nil) -> "Discussion write confirmed: " <> url
    Error(_) -> "Discussion receipt could not be committed; inspect the pending write"
  })
}

fn matches(item: github.Item, actor, key, intent: Intent) -> Bool {
  string.lowercase(item.writer) == string.lowercase(actor)
  && case intent {
    NewThread(_, title, body) ->
      item.title == title && item.body == body <> "\n\n" <> github.marker(key)
    NewComment(number, _, body) ->
      item.number == number && item.body == body <> "\n\n" <> github.marker(key)
  }
}

fn encode(intent: Intent) -> #(String, String) {
  let #(kind, fields) = case intent {
    NewThread(category, title, body) -> #("create", [
      #("category", json.string(category)), #("title", json.string(title)),
      #("body", json.string(body)),
    ])
    NewComment(number, parent, body) -> #("comment", [
      #("number", json.int(number)), #("parent", json.nullable(parent, json.string)),
      #("body", json.string(body)),
    ])
  }
  #(kind, json.to_string(json.object(fields)))
}

fn decode_intent(write: journal.Write) {
  json.parse(write.payload, case write.kind {
    "create" -> {
      use category <- decode.field("category", decode.string)
      use title <- decode.field("title", decode.string)
      use body <- decode.field("body", decode.string)
      decode.success(NewThread(category, title, body))
    }
    "comment" -> {
      use number <- decode.field("number", decode.int)
      use parent <- decode.field("parent", decode.optional(decode.string))
      use body <- decode.field("body", decode.string)
      decode.success(NewComment(number, parent, body))
    }
    _ -> decode.failure(NewThread("", "", ""), "Discussion intent")
  })
}
