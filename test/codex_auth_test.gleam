import proof_runtime/codex_auth.{Window}

const plan = "{\"id\":\"openai-codex:primary\",\"scope\":{\"provider\":\"openai-codex\",\"windowId\":\"5h\"},\"amount\":{\"unit\":\"percent\",\"remaining\":82}}"
const sol = "{\"id\":\"sol-limit\",\"scope\":{\"provider\":\"openai-codex\",\"modelId\":\"gpt-6.2-sol\",\"tier\":\"sol\"},\"amount\":{\"unit\":\"requests\",\"remainingFraction\":0.37}}"

fn report(fetched: String, metadata: String, limit: String) -> String {
  "{\"provider\":\"openai-codex\",\"fetchedAt\":" <> fetched
  <> ",\"metadata\":" <> metadata <> ",\"limits\":[" <> limit <> "]}"
}

fn project(reports: String) {
  codex_auth.project_usage("{\"generatedAt\":100000,\"reports\":[" <> reports <> "]}", [1, 2], 100000, 20)
}

pub fn budgets_only_the_tightest_window_for_the_exact_account_test() {
  let record = report("99990", "{\"credentialId\":1}", plan <> "," <> sol)
  let assert Ok([Window(1, 37.0, 0, False)]) = project(record)
  let held = report("99990", "{\"credentialId\":1,\"meterStates\":{\"sol\":{\"allowed\":false}}}", plan <> "," <> sol)
  let assert Ok([Window(1, 0.0, 0, False)]) = project(held)
}

pub fn excludes_merged_duplicate_stale_and_post_reset_evidence_test() {
  let exact = report("99990", "{\"credentialId\":1}", plan)
  let merged = report("99990", "{\"credentialId\":2,\"credentialIds\":[1,2]}", plan)
  let stale = report("90000", "{\"credentialId\":1}", plan)
  let reset_window = "{\"id\":\"openai-codex:primary\",\"scope\":{\"provider\":\"openai-codex\"},\"window\":{\"resetsAt\":99995},\"amount\":{\"unit\":\"percent\",\"remaining\":82}}"
  let reset = report("99990", "{\"credentialId\":1}", reset_window)
  let assert Ok([]) = project(exact <> "," <> merged)
  let assert Ok([]) = project(exact <> "," <> exact)
  let assert Ok([]) = project(stale)
  let assert Ok([]) = project(reset)
}
