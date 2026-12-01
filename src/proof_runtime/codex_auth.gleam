//// The broker owns credential refresh. The worker never stores OAuth credentials.
import gleam/bit_array
import gleam/dynamic/decode
import gleam/dict.{type Dict}
import gleam/int
import gleam/json
import gleam/list
import gleam/option.{type Option, None, Some}
import gleam/result
import gleam/string
import proof_runtime/os

const provider = "openai-codex"
const usage_error = "Codex: OAuth broker usage not qualified"
pub const credential_preflight_error = "Codex: OAuth broker credential not qualified"
pub const credential_refresh_error = "Codex: OAuth broker credential refresh not qualified"

pub type Credential {
  Credential(access: String, account: String, residency: Option(String))
}

pub type Window {
  Window(id: Int, remaining: Float, reset_expiry: Int, reset_eligible: Bool)
}

type Stored {
  Stored(id: Int, provider: String, oauth: Option(OAuth), holds: List(Hold))
}

type OAuth {
  OAuth(access: String, expires: Int, account: Option(String))
}

type Hold {
  Hold(provider: String, scope: String, until: Int)
}

@external(erlang, "codex_http_ffi", "broker")
fn broker(method: String, path: String, token_file: String) -> Result(String, String)

@external(erlang, "codex_http_ffi", "rfc3339_ms")
fn rfc3339_ms(value: String) -> Int

pub fn credential(token_file: String, id: Int, scope: String) -> Result(Credential, String) {
  use data <- result.try(
    broker("GET", "/v1/snapshot", token_file)
    |> result.replace_error(credential_preflight_error),
  )
  let decoder = {
    use now <- decode.field("serverNowMs", decode.int)
    use entries <- decode.field("credentials", decode.list(stored()))
    decode.success(#(now, entries))
  }
  use #(now, entries) <- result.try(
    json.parse(data, decoder) |> result.replace_error(credential_preflight_error),
  )
  use entry <- result.try(case list.filter(entries, fn(e) { e.id == id }), now > 0 {
    [entry], True if entry.provider == provider -> Ok(entry)
    _, _ -> Error(credential_preflight_error)
  })
  use _ <- result.try(case list.any(entry.holds, fn(hold) {
    { hold.provider == provider || hold.provider == provider <> ":oauth" }
      && { hold.scope == scope || { hold.scope != "chat" && hold.scope != "spark" } }
      && hold.until > now
  }) {
    False -> Ok(Nil)
    True -> Error(credential_preflight_error)
  })
  use oauth <- result.try(option.to_result(entry.oauth, credential_preflight_error))
  case oauth.expires <= os.millis() + 30_000 {
    False -> access(oauth, credential_preflight_error)
    True -> refresh_credential(token_file, id)
  }
}

fn refresh_credential(token_file: String, id: Int) -> Result(Credential, String) {
  let path = "/v1/credential/" <> int.to_string(id) <> "/refresh"
  use data <- result.try(
    broker("POST", path, token_file) |> result.replace_error(credential_refresh_error),
  )
  use fresh <- result.try(
    json.parse(data, decode.field("entry", stored(), decode.success))
    |> result.replace_error(credential_refresh_error),
  )
  case fresh.id == id && fresh.provider == provider, fresh.oauth {
    True, Some(oauth) -> access(oauth, credential_refresh_error)
    _, _ -> Error(credential_refresh_error)
  }
}

fn stored() -> decode.Decoder(Stored) {
  use id <- decode.field("id", decode.int)
  use source <- decode.field("provider", decode.string)
  let oauth = case source {
    "openai-codex" -> decode.field("credential", decode.map(oauth(), Some), decode.success)
    _ -> decode.success(None)
  }
  use credential <- decode.then(oauth)
  use holds <- decode.optional_field("blocks", [], decode.list(hold()))
  decode.success(Stored(id, source, credential, holds))
}

fn hold() -> decode.Decoder(Hold) {
  use source <- decode.field("providerKey", decode.string)
  use scope <- decode.optional_field("blockScope", "", decode.string)
  use until <- decode.field("blockedUntilMs", decode.int)
  decode.success(Hold(source, scope, until))
}

fn oauth() -> decode.Decoder(OAuth) {
  use kind <- decode.field("type", decode.string)
  use refresh <- decode.field("refresh", decode.string)
  use access <- decode.field("access", decode.string)
  use expires <- decode.field("expires", decode.int)
  use account <- decode.optional_field("accountId", None, decode.map(decode.string, Some))
  case kind, refresh {
    "oauth", "__remote__" -> decode.success(OAuth(access, expires, account))
    _, _ -> decode.failure(OAuth("", 0, None), "broker-owned OAuth credential")
  }
}

fn access(oauth: OAuth, invalid: String) -> Result(Credential, String) {
  use payload <- result.try(case string.split(oauth.access, "."), oauth.expires > os.millis() {
    [_, payload, _], True -> bit_array.base64_url_decode(payload)
      |> result.try(bit_array.to_string)
      |> result.replace_error(invalid)
    _, _ -> Error(invalid)
  })
  let claims = decode.field("https://api.openai.com/auth", {
    use id <- decode.field("chatgpt_account_id", decode.string)
    use data <- decode.optional_field("chatgpt_data_residency", None, decode.map(decode.string, Some))
    use compute <- decode.optional_field("chatgpt_compute_residency", None, decode.map(decode.string, Some))
    let data = string.trim(option.unwrap(data, ""))
    let compute = string.trim(option.unwrap(compute, ""))
    let selected = case data == "" { True -> compute False -> data }
    let residency = case string.lowercase(selected) {
      "" | "no_constraint" -> None
      _ -> Some(selected)
    }
    decode.success(#(id, residency))
  }, decode.success)
  use #(account, residency) <- result.try(json.parse(payload, claims) |> result.replace_error(invalid))
  // The OAuth endpoint verifies the token. Local claim extraction only fences
  // routing against the account the already-authenticated broker selected.
  case account != "" && option.unwrap(oauth.account, account) == account {
    True -> Ok(Credential(oauth.access, account, residency))
    False -> Error(invalid)
  }
}

pub fn usage(token_file: String, accounts: List(Int)) -> Result(List(Window), String) {
  let start = os.monotonic_ms()
  use stale <- result.try(broker("POST", "/v1/usage/stale?provider=openai-codex", token_file))
  use acknowledged <- result.try(json.parse(stale, decode.field("ok", decode.bool, decode.success))
    |> result.replace_error(usage_error))
  use _ <- result.try(case acknowledged {
    True -> Ok(Nil)
    False -> Error(usage_error)
  })
  use data <- result.try(broker("GET", "/v1/usage?provider=openai-codex", token_file))
  project_usage(data, accounts, os.millis(), os.monotonic_ms() - start)
}

@internal
pub fn project_usage(data: String, accounts: List(Int), wall: Int, elapsed: Int) -> Result(List(Window), String) {
  let decoder = {
    use generated <- decode.field("generatedAt", decode.int)
    use reports <- decode.field("reports", decode.list(report()))
    decode.success(#(generated, reports))
  }
  use #(generated, reports) <- result.try(json.parse(data, decoder) |> result.replace_error(usage_error))
  case generated > 0 {
    False -> Error(usage_error)
    True -> {
      let oldest = generated - int.max(0, elapsed) - 1000
      let now = int.max(wall, generated)
      Ok(list.filter_map(accounts, fn(id) {
        case list.filter(reports, fn(report) { list.contains(report.ids, id) }) {
          [report] if report.ids == [id] && report.fetched > 0
            && report.fetched >= oldest && report.fetched <= generated ->
            account_window(report, id, now)
          _ -> Error(Nil)
        }
      }))
    }
  }
}

type Report {
  Report(ids: List(Int), fetched: Int, limits: List(Meter), meters: Dict(String, Bool), legacy_blocked: Bool, credits: Credits)
}

type Meter {
  Meter(id: String, source: String, model: Option(String), tier: String, window: String, duration: Int,
    resets: Int, status: String, amount: Option(Float))
}

type Credits {
  Credits(available: Int, redeemable: Bool, entries: List(Credit))
}

type Credit {
  Credit(status: String, expiry: Int, remaining: Option(Int), usable: Option(Bool), clears: List(String), blocked: Bool)
}

fn report() -> decode.Decoder(Report) {
  use source <- decode.field("provider", decode.string)
  case source == provider {
    False -> decode.success(Report([], 0, [], dict.new(), False, Credits(0, False, [])))
    True -> {
      use fetched <- decode.field("fetchedAt", decode.int)
      use limits <- decode.field("limits", decode.list(meter()))
      use info <- decode.optional_field("metadata", #([], dict.new(), False), metadata())
      use credits <- decode.optional_field("resetCredits", Credits(0, False, []), credits())
      decode.success(Report(info.0, fetched, limits, info.1, info.2, credits))
    }
  }
}

fn metadata() -> decode.Decoder(#(List(Int), Dict(String, Bool), Bool)) {
  use id <- decode.optional_field("credentialId", 0, decode.int)
  use ids <- decode.optional_field("credentialIds", [], decode.list(decode.int))
  use states <- decode.optional_field("meterStates", dict.new(), decode.dict(decode.string, blocked()))
  use legacy <- decode.then(blocked())
  let identity = list.unique(case id > 0 { True -> [id, ..ids] False -> ids })
  // A merged record with no specific credential ID has no attribution.
  decode.success(#(case id > 0 { True -> identity False -> [0, ..identity] }, states, legacy))
}

fn blocked() -> decode.Decoder(Bool) {
  use allowed <- decode.optional_field("allowed", True, decode.bool)
  use reached <- decode.optional_field("limitReached", False, decode.bool)
  decode.success(!allowed || reached)
}

fn meter() -> decode.Decoder(Meter) {
  use id <- decode.field("id", decode.string)
  let scope = {
    use source <- decode.field("provider", decode.string)
    use model <- decode.optional_field("modelId", None, decode.map(decode.string, Some))
    use tier <- decode.optional_field("tier", "", decode.string)
    use window <- decode.optional_field("windowId", "", decode.string)
    decode.success(#(source, model, tier, window))
  }
  use s <- decode.field("scope", scope)
  let timing = {
    use id <- decode.optional_field("id", "", decode.string)
    use duration <- decode.optional_field("durationMs", 0, decode.int)
    use resets <- decode.optional_field("resetsAt", 0, decode.int)
    decode.success(#(id, duration, resets))
  }
  use w <- decode.optional_field("window", #("", 0, 0), timing)
  use status <- decode.optional_field("status", "", decode.string)
  use amount <- decode.field("amount", amount())
  let window = case w.0 { "" -> s.3 value -> value }
  decode.success(Meter(id, s.0, option.map(s.1, normalize_model), s.2, window, w.1, w.2, status, amount))
}

fn normalize_model(id: String) -> String {
  id
  |> string.trim
  |> string.lowercase
  |> string.to_graphemes
  |> list.map(fn(c) {
    case c == "_" || string.trim(c) == "" {
      True -> " "
      False -> c
    }
  })
  |> string.concat
  |> string.split(" ")
  |> list.filter(fn(p) { p != "" })
  |> string.join("-")
}

@external(erlang, "erlang", "float")
fn int_to_float(value: Int) -> Float

fn number() -> decode.Decoder(Option(Float)) {
  decode.map(decode.one_of(decode.float, [decode.map(decode.int, int_to_float)]), Some)
}

fn amount() -> decode.Decoder(Option(Float)) {
  use unit <- decode.field("unit", decode.string)
  use remaining <- decode.optional_field("remaining", None, number())
  use used <- decode.optional_field("used", None, number())
  use cap <- decode.optional_field("limit", None, number())
  use remaining_fraction <- decode.optional_field("remainingFraction", None, number())
  use used_fraction <- decode.optional_field("usedFraction", None, number())
  decode.success(case unit, remaining, used, cap, remaining_fraction, used_fraction {
    "percent", Some(value), _, _, _, _ -> Some(value)
    _, _, _, _, Some(value), _ -> Some(value *. 100.0)
    _, _, _, _, _, Some(value) -> Some(100.0 -. value *. 100.0)
    _, Some(value), _, Some(cap), _, _ if cap >. 0.0 -> Some(value *. 100.0 /. cap)
    _, _, Some(value), Some(cap), _, _ if cap >. 0.0 -> Some(100.0 -. value *. 100.0 /. cap)
    "percent", _, Some(value), _, _, _ -> Some(100.0 -. value)
    _, _, _, _, _, _ -> None
  })
}

fn main(meter: Meter) -> Bool {
  meter.source == provider && meter.model == None && {
    meter.id == "openai-codex:primary" || meter.id == "openai-codex:secondary"
  }
}

fn account_window(report: Report, id: Int, now: Int) -> Result(Window, Nil) {
  let has_plan = list.any(report.limits, main)
  let plan = fn(m) { main(m) || !has_plan && m.source == provider && m.model == None && m.id == "openai-codex:spend-cap" }
  use _ <- result.try(case list.any(report.limits, plan) { True -> Ok(Nil) False -> Error(Nil) })
  let relevant = list.filter(report.limits, fn(m) { plan(m) || m.source == provider && m.model == Some("gpt-6.2-sol") })
  use #(remaining, low) <- result.try(list.try_fold(relevant, #(100.0, []), fn(acc, m) {
    let low = case m.amount {
      Some(amount) if amount <=. 10.0 -> case main(m) && {
        m.window == "5h" || m.window == "7d" || int.absolute_value(m.duration - 18_000_000) <= 60_000 || int.absolute_value(m.duration - 604_800_000) <= 60_000
      } { True -> [m.id, ..acc.1] False -> acc.1 }
      _ -> acc.1
    }
    case m.resets > report.fetched && m.resets <= now, m.status, m.amount {
      True, _, _ -> Error(Nil)
      False, "exhausted", _ -> Ok(#(0.0, low))
      False, _, Some(amount) -> {
        let blocked = case plan(m) {
          True -> result.unwrap(dict.get(report.meters, "chat"), report.legacy_blocked)
          False -> result.unwrap(dict.get(report.meters, m.tier), False)
        }
        let remaining = case blocked || amount <. 0.0 {
          True -> 0.0
          False -> case amount <. acc.0 { True -> amount False -> acc.0 }
        }
        Ok(#(remaining, low))
      }
      False, _, None -> Error(Nil)
    }
  }))
  let #(expiry, eligible) = reset(report.credits, low, now)
  Ok(Window(id, remaining, expiry, eligible))
}

fn credits() -> decode.Decoder(Credits) {
  use available <- decode.field("availableCount", decode.int)
  use redeemable <- decode.optional_field("redeemableCount", 1, decode.int)
  use eligible <- decode.optional_field("eligible", True, decode.bool)
  use entries <- decode.optional_field("credits", [], decode.list(credit()))
  decode.success(Credits(available, redeemable > 0 && eligible, entries))
}

fn credit() -> decode.Decoder(Credit) {
  use status <- decode.optional_field("status", "", decode.string)
  use expiry <- decode.optional_field("expiresAt", "", decode.string)
  use remaining <- decode.optional_field("remainingCount", None, decode.map(decode.int, Some))
  use usable <- decode.optional_field("usable", None, decode.map(decode.bool, Some))
  use clears <- decode.optional_field("clears", [], decode.list(decode.string))
  use blocking <- decode.optional_field("blocking", [], decode.list(decode.dynamic))
  decode.success(Credit(status, rfc3339_ms(expiry), remaining, usable, clears, !list.is_empty(blocking)))
}

fn reset(credits: Credits, low: List(String), now: Int) -> #(Int, Bool) {
  let picked = case credits.available > 0 {
    False -> None
    True -> credits.entries
      |> list.filter(fn(c) { c.expiry > now && c.status != "redeemed" && c.status != "expired"
        && option.unwrap(c.remaining, 1) > 0 && { c.status == "" || c.status == "available" || option.unwrap(c.remaining, 0) > 0 } })
      |> list.sort(fn(a, b) { int.compare(a.expiry, b.expiry) })
      |> list.first
      |> option.from_result
  }
  case picked {
    Some(c) -> #(c.expiry, credits.redeemable && !list.is_empty(low) && !c.blocked
      && c.usable != Some(False) && { c.usable == Some(True) || c.status == "available" }
      && { list.is_empty(c.clears) || list.any(c.clears, fn(id) { list.contains(low, id) }) })
    None -> #(0, False)
  }
}
