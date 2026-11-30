import gleam/json
import gleam/option.{None, Some}
import proof_runtime/intake_publish.{Candidate}
import proof_runtime/os
import sqlight

const lease = "11111111-2222-3333-4444-555555555555"
const pin = "1111111111111111111111111111111111111111"
const commit = "2222222222222222222222222222222222222222"
const blob = "3333333333333333333333333333333333333333"
const digest = "4444444444444444444444444444444444444444444444444444444444444444"
const path = "/not-created/candidates/9/L_meta_1.lean"
const assignment = "{\"gaps\":[{\"id\":\"L-meta-1\",\"file\":\"lean/PEqualNP/Outside/L_meta_1.lean\",\"module\":\"PEqualNP.Outside.L_meta_1\",\"statement\":\"True\",\"imports\":[],\"kind\":\"check\"}]}"
const config_prefix = "{\"owner\":\"Donor\",\"key_file\":\"/absent/token\",\"source\":\"/absent/source\",\"guard\":\"/absent/guard\""

pub fn authority_cannot_switch_origins_or_act_as_another_holder_test() {
  let assert Ok(live) = intake_publish.configure(config_prefix <> "}")
  let assert True = intake_publish.matches_owner(live, "DONOR", True)
  let assert False = intake_publish.matches_owner(live, "another-donor", True)
  let assert False = intake_publish.matches_owner(live, "donor", False)
  let assert Ok(fixture) = intake_publish.configure(config_prefix
    <> ",\"loopback\":\"https://localhost:1337\",\"ca_file\":\"/absent/ca\"}")
  let assert True = intake_publish.matches_owner(fixture, "donor", False)
  let assert False = intake_publish.matches_owner(fixture, "donor", True)
  let assert Error(_) = intake_publish.configure(config_prefix
    <> ",\"loopback\":\"https://localhost:1337\"}")
  let assert Error(_) = intake_publish.configure(config_prefix
    <> ",\"loopback\":\"https://localhost:1337@outside.example\",\"ca_file\":\"/absent/ca\"}")
  let assert Error(_) = intake_publish.configure(config_prefix
    <> ",\"loopback\":\"https://localhost:65536\",\"ca_file\":\"/absent/ca\"}")
}

fn forbidden_callback() -> Result(Nil, String) {
  panic as "no external write authority should be requested"
}

pub fn invalid_candidate_cannot_create_a_publication_fence_test() {
  let assert Ok(db) = sqlight.open(":memory:")
  let assert Ok(Nil) = intake_publish.init(db)
  let assert Ok(config) = intake_publish.configure(config_prefix <> "}")
  let candidate = Candidate(lease, "L-meta-1", pin, path, "wrong-digest")
  let assert Error("invalid checked publication candidate") =
    intake_publish.poll(db, config, candidate, forbidden_callback, forbidden_callback, assignment)
  let assert Ok(False) = intake_publish.pending(db, lease)
  let assert Ok([]) = intake_publish.outstanding(db)
  let assert Ok(None) = intake_publish.reconcile(db, config, lease)
}

pub fn pending_fences_do_not_turn_into_receipts_until_the_exact_pr_is_committed_test() {
  let assert Ok(db) = sqlight.open(":memory:")
  let assert Ok(Nil) = intake_publish.init(db)
  let assert Ok(config) = intake_publish.configure(config_prefix <> "}")
  let binding = json.array(["donor", "https://api.github.com", "https://github.com", "",
    "/absent/source", "/absent/guard"], json.string) |> json.to_string |> os.sha256
  let assert Ok(_) = sqlight.exec("INSERT INTO intake_publication
    (lease,gap,pin,candidate_path,digest,binding,commit_sha,blob_sha,phase)
    VALUES('" <> lease <> "','L-meta-1','" <> pin <> "','" <> path <> "','" <> digest
    <> "','" <> binding <> "','" <> commit <> "','" <> blob <> "','push')", db)
  let assert Ok([blocked]) = intake_publish.outstanding(db)
  let assert True = blocked == lease
  let assert Ok(True) = intake_publish.pending(db, lease)
  let assert Error(_) = intake_publish.head(db, lease, 17)
  let assert Ok(_) = sqlight.exec("UPDATE intake_publication SET phase='fork'", db)
  let assert Ok(True) = intake_publish.pending(db, lease)
  let assert Ok(None) = intake_publish.reconcile(db, config, lease)
  let assert Ok(_) = sqlight.exec("UPDATE intake_publication SET phase='pull',pr_number=17", db)
  let assert Ok(True) = intake_publish.pending(db, lease)
  let assert Error(_) = intake_publish.head(db, lease, 17)

  let assert Ok(_) = sqlight.exec("UPDATE intake_publication SET phase='confirmed'", db)
  let assert Ok(False) = intake_publish.pending(db, lease)
  let assert Ok([]) = intake_publish.outstanding(db)
  let assert Ok(Some(17)) = intake_publish.reconcile(db, config, lease)
  let assert Error(_) = intake_publish.head(db, lease, 18)
  let assert Ok(observed) = intake_publish.head(db, lease, 17)
  let assert True = observed == commit
  let candidate = Candidate(lease, "L-meta-1", pin, path, digest)
  let assert Ok(17) = intake_publish.poll(db, config, candidate, forbidden_callback, forbidden_callback, assignment)
  let assert Error(_) = intake_publish.poll(db, config, Candidate(..candidate, path: "/different/candidates/9/L_meta_1.lean"),
    forbidden_callback, forbidden_callback, assignment)
}
