//// Read-only model projection of journal mail attributed to agents.

import gleam/bit_array
import gleam/dynamic/decode
import gleam/json
import gleam/list
import gleam/option.{type Option}
import gleam/result
import proof_runtime/journal
import proof_runtime/store
import sqlight

const max_rowid = 9_223_372_036_854_775_807

const scan_size = 128

const page_size = 5

// Numeric metadata and at most 110 Unicode code points leave room for both
// JSON encodings (including escaped controls) in a single inbox excerpt.
const chunk_size = 110

type Message {
  Message(id: Int, sender: Int, recipient: Int)
}

const agent_endpoints = "
  CROSS JOIN agents AS sender ON sender.id=m.sender
  CROSS JOIN agents AS recipient ON recipient.id=m.recipient
"

// Seek a physical ID window independently of search selectivity. Drive the
// matching pass from that rowid range, not an agent, scope, or mailbox index.
// The extra match is a lookahead; the zero row carries only scan bookkeeping.
const page_sql = "
  WITH latest(id) AS MATERIALIZED (
    SELECT coalesce(max(id),?1) FROM inbox
  ), cutoff(id) AS MATERIALIZED (
    SELECT coalesce((SELECT id FROM inbox WHERE id>?1 ORDER BY id LIMIT 1 OFFSET ?4),
                    max(?1,latest.id)) FROM latest
  ), matches AS (
    SELECT m.id,m.sender,m.recipient FROM inbox AS m " <> agent_endpoints <> "
    WHERE m.id>?1 AND m.id<=(SELECT id FROM cutoff) AND m.sender>0
      AND (?2 IS NULL OR sender.scope=?2 OR recipient.scope=?2)
      AND (?3 IS NULL OR instr(CAST(m.body AS BLOB),CAST(?3 AS BLOB))>0)
    ORDER BY m.id LIMIT ?5
  )
  SELECT 0,cutoff.id,latest.id FROM cutoff,latest
  UNION ALL SELECT id,sender,recipient FROM matches
  ORDER BY 1"

fn message_decoder() -> decode.Decoder(Message) {
  use id <- decode.field(0, decode.int)
  use sender <- decode.field(1, decode.int)
  use recipient <- decode.field(2, decode.int)
  decode.success(Message(id, sender, recipient))
}

fn metadata(
  message: Message,
  fields: List(#(String, json.Json)),
) -> List(#(String, json.Json)) {
  [
    #("id", json.int(message.id)),
    #("sender", json.int(message.sender)),
    #("recipient", json.int(message.recipient)),
    ..fields
  ]
}

/// Start at after=0. Continue at the returned cursor while more is true, even
/// if this scan found nothing. Scope matches either endpoint's exact scope;
/// query is a literal, case-sensitive body substring. No phases are excluded.
pub fn page(
  db: store.Db,
  scope: Option(String),
  query: Option(String),
  after: Int,
) -> Result(String, String) {
  case after >= 0 && after <= max_rowid {
    False -> Error("invalid message history cursor")
    True -> {
      use rows <- result.try(
        journal.query(
          page_sql,
          db,
          [
            sqlight.int(after),
            sqlight.nullable(sqlight.text, scope),
            sqlight.nullable(sqlight.text, query),
            sqlight.int(scan_size - 1),
            sqlight.int(page_size + 1),
          ],
          message_decoder(),
        )
        |> result.replace_error("message history unavailable"),
      )
      case rows {
        [Message(0, cutoff, latest), ..matches] -> {
          let messages = list.take(matches, page_size)
          let #(cursor, more) = case list.length(matches) > page_size {
            True -> {
              let assert Ok(last) = list.last(messages)
              #(last.id, True)
            }
            False -> #(cutoff, latest > cutoff)
          }
          Ok(json.to_string(json.object([
            #("messages", json.array(messages, fn(message) {
              json.object(metadata(message, []))
            })),
            #("cursor", json.int(cursor)),
            #("more", json.bool(more)),
          ])))
        }
        _ -> Error("message history unavailable")
      }
    }
  }
}

const read_sql = "
  SELECT m.id,m.sender,m.recipient,m.body FROM inbox AS m " <> agent_endpoints <> "
  WHERE m.id=? AND m.sender>0"

/// Read an agent-authored body at a zero-based Unicode code point offset.
/// Follow next while more is true; at or past EOF text is empty and next is
/// unchanged. This does not acknowledge or otherwise change the inbox row.
pub fn read(db: store.Db, id: Int, offset: Int) -> Result(String, String) {
  case id > 0 && id <= max_rowid, offset >= 0 {
    False, _ -> Error("message not found")
    True, False -> Error("invalid message offset")
    True, True -> {
      let decoder = {
        use message <- decode.then(message_decoder())
        use body <- decode.field(3, decode.string)
        decode.success(#(message, body))
      }
      use rows <- result.try(
        journal.query(read_sql, db, [sqlight.int(id)], decoder)
        |> result.replace_error("message history unavailable"),
      )
      case rows {
        [#(message, body)] -> read_chunk(message, body, offset)
        _ -> Error("message not found")
      }
    }
  }
}

fn read_chunk(
  message: Message,
  body: String,
  offset: Int,
) -> Result(String, String) {
  // SQLite TEXT length/substr stop at embedded NULs. Walk UTF-8 directly and
  // take one slice, without allocating a code point list for the entire body.
  let #(start, _) = drop_codepoints(bit_array.from_string(body), offset, 0)
  let #(rest, count) = drop_codepoints(start, chunk_size, 0)
  case rest {
    <<>> | <<_:utf8_codepoint, _:bytes>> -> {
      let bytes = bit_array.byte_size(start) - bit_array.byte_size(rest)
      use text <- result.try(
        bit_array.slice(start, 0, bytes)
        |> result.try(bit_array.to_string)
        |> result.replace_error("message body is not UTF-8"),
      )
      Ok(json.to_string(json.object(metadata(message, [
        #("text", json.string(text)),
        #("next", json.int(offset + count)),
        #("more", json.bool(rest != <<>>)),
      ]))))
    }
    _ -> Error("message body is not UTF-8")
  }
}

fn drop_codepoints(
  text: BitArray,
  limit: Int,
  count: Int,
) -> #(BitArray, Int) {
  case text {
    <<_:utf8_codepoint, rest:bytes>> if count < limit ->
      drop_codepoints(rest, limit, count + 1)
    _ -> #(text, count)
  }
}
