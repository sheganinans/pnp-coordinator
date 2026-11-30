import gleam/bit_array
import gleam/dynamic/decode
import gleam/string

pub type Profile {
  Profile(id: String, reasoning: String)
}

pub const sol_high = Profile("gpt-6.2-sol", "high")

pub fn decoder() -> decode.Decoder(Profile) {
  use id <- decode.field("model", decode.string)
  use reasoning <- decode.field("reasoning", decode.string)
  decode_profile(Profile(id, reasoning))
}

pub fn defaulted_decoder() -> decode.Decoder(Profile) {
  use id <- decode.optional_field("model", sol_high.id, decode.string)
  use reasoning <- decode.optional_field("reasoning", sol_high.reasoning, decode.string)
  decode_profile(Profile(id, reasoning))
}

fn decode_profile(profile: Profile) -> decode.Decoder(Profile) {
  case valid(profile) {
    True -> decode.success(profile)
    False -> decode.failure(profile, "a GPT model ID and minimal, low, medium, high, or xhigh reasoning")
  }
}

pub fn valid(profile: Profile) -> Bool {
  string.byte_size(profile.id) <= 100 && {
    case bit_array.from_string(profile.id) {
      <<"gpt-":utf8, first, rest:bits>> if first >= 97 && first <= 122 || first >= 48 && first <= 57 ->
        valid_suffix(rest)
      _ -> False
    }
  } && case profile.reasoning {
    "minimal" | "low" | "medium" | "high" | "xhigh" -> True
    _ -> False
  }
}

fn valid_suffix(bytes: BitArray) -> Bool {
  case bytes {
    <<>> -> True
    <<char, rest:bits>> if char >= 97 && char <= 122 || char >= 48 && char <= 57 || char == 45 || char == 46 ->
      valid_suffix(rest)
    _ -> False
  }
}
