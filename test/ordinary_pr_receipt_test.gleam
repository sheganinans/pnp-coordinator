import gleam/list
import gleam/option.{None, Some}
import gleam/string
import proof_runtime/ordinary_pr_receipt.{
  AddedFileUnconfirmed, ContentsReadback, Expected, InvalidExpectation,
  MergeContentsUnconfirmed, MergedExact, OpenPending, PullUnconfirmed, Readback,
  ViewerUnconfirmed,
}

const viewer = "{\"login\":\"Proof-Operator\"}"

const lease = "00000000-0000-4000-8000-000000000017"

const gap = "L-meta-18823"

const pin = "1234567890123456789012345678901234567890"

const head = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

const base = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

const blob = "cccccccccccccccccccccccccccccccccccccccc"

const merge = "dddddddddddddddddddddddddddddddddddddddd"

const fork = "proof-operator/pequalnp-proofs"

const upstream = "open-goat/pequalnp-proofs"

const branch = "L-meta-18823-1234567890123456"

const url = "https://github.com/open-goat/pequalnp-proofs/pull/17"

const path = "lean/PEqualNP/Outside/L_meta_18823.lean"

fn expected() {
  Expected("proof-operator", gap, pin, lease, head, blob, 17)
}

fn pull() {
  "{\"number\":17,\"html_url\":\"" <> url
  <> "\",\"user\":{\"login\":\"PROOF-OPERATOR\"},\"base\":{\"ref\":\"main\",\"sha\":\""
  <> base <> "\",\"repo\":{\"full_name\":\"" <> upstream
  <> "\"}},\"head\":{\"ref\":\"" <> branch <> "\",\"sha\":\"" <> head
  <> "\",\"repo\":{\"full_name\":\"" <> fork <> "\"}},\"body\":\"Lease: "
  <> lease <> "\\r\\nIgnored description\",\"changed_files\":1,\"state\":\"open\",\"merged\":false,\"merge_commit_sha\":null}"
}

fn file() {
  "{\"filename\":\"" <> path <> "\",\"status\":\"added\",\"sha\":\"" <> blob
  <> "\",\"patch\":\"Ignored patch\"}"
}

fn files() {
  "[" <> file() <> "]"
}

fn contents() {
  "{\"path\":\"" <> path <> "\",\"type\":\"file\",\"sha\":\"" <> blob <> "\"}"
}

pub fn exact_open_receipt_is_only_pending_test() {
  let assert Ok(OpenPending(number: 17, url: confirmed)) = ordinary_pr_receipt.confirm(
    expected(),
    Readback(viewer, pull(), files(), None),
  )
  assert confirmed == url
}

pub fn authentication_and_exact_pull_identity_reject_decoys_test() {
  let assert Error(ViewerUnconfirmed) = ordinary_pr_receipt.confirm(
    expected(),
    Readback("{\"login\":\"other-person\"}", pull(), files(), None),
  )
  let mutations = [
    #("\"number\":17", "\"number\":18"),
    #(url, url <> "?view=decoy"),
    #("https://github.com/", "https://github.example/"),
    #("\"ref\":\"main\"", "\"ref\":\"other\""),
    #("\"full_name\":\"" <> upstream, "\"full_name\":\"decoy/pequalnp-proofs"),
    #(base, "not-a-commit"),
    #("PROOF-OPERATOR", "other-person"),
    #(branch, branch <> "-decoy"),
    #(fork, "other-person/pequalnp-proofs"),
    #(head, base),
    #("Lease: " <> lease, "not the first line\\nLease: " <> lease),
    #(lease, lease <> "x"),
    #("Lease: " <> lease, "Lease: 00000000-0000-4000-8000-000000000018"),
    #("\"state\":\"open\"", "\"state\":\"closed\""),
    #("\"merged\":false", "\"merged\":true"),
  ]
  list.each(mutations, fn(mutation) {
    let #(old, new) = mutation
    let assert Error(PullUnconfirmed) = ordinary_pr_receipt.confirm(
      expected(),
      Readback(viewer, string.replace(pull(), old, new), files(), None),
    )
    Nil
  })
  let expected = expected()
  let assert Error(InvalidExpectation) = ordinary_pr_receipt.confirm(
    Expected(..expected, lease: "other\nLease: " <> lease),
    Readback(viewer, pull(), files(), None),
  )
}

pub fn pull_and_file_list_must_agree_on_one_exact_addition_test() {
  list.each(["2", "1.0", "true", "\"1\""], fn(count) {
    let wrong_count = string.replace(pull(), "\"changed_files\":1", "\"changed_files\":" <> count)
    let assert Error(PullUnconfirmed) = ordinary_pr_receipt.confirm(
      expected(),
      Readback(viewer, wrong_count, files(), None),
    )
    Nil
  })
  list.each([
    file(),
    "[]",
    "[" <> file() <> "," <> file() <> "]",
    string.replace(files(), path, "lean/PEqualNP/Outside/L_meta_1.lean"),
    string.replace(files(), "\"added\"", "\"modified\""),
    string.replace(files(), blob, head),
  ], fn(changed_files) {
    let assert Error(AddedFileUnconfirmed) = ordinary_pr_receipt.confirm(
      expected(),
      Readback(viewer, pull(), changed_files, None),
    )
    Nil
  })
}

pub fn merged_requires_exact_contents_at_reported_merge_commit_test() {
  let merged_pull = pull()
    |> string.replace("\"state\":\"open\"", "\"state\":\"closed\"")
    |> string.replace("\"merged\":false", "\"merged\":true")
    |> string.replace("\"merge_commit_sha\":null", "\"merge_commit_sha\":\"" <> merge <> "\"")
  list.each([
    None,
    Some(ContentsReadback(head, contents())),
    Some(ContentsReadback(merge, string.replace(contents(), blob, head))),
    Some(ContentsReadback(merge, string.replace(contents(), path, "wrong.lean"))),
    Some(ContentsReadback(merge, string.replace(contents(), "\"type\":\"file\"", "\"type\":\"symlink\""))),
    Some(ContentsReadback(merge, "[]")),
  ], fn(unconfirmed) {
    let assert Error(MergeContentsUnconfirmed) = ordinary_pr_receipt.confirm(
      expected(),
      Readback(viewer, merged_pull, files(), unconfirmed),
    )
    Nil
  })
  let assert Error(PullUnconfirmed) = ordinary_pr_receipt.confirm(
    expected(),
    Readback(viewer, string.replace(merged_pull, merge, "main"), files(), None),
  )
  let assert Ok(MergedExact(number: 17, url: confirmed, merge_commit: commit)) =
    ordinary_pr_receipt.confirm(
      expected(),
      Readback(viewer, merged_pull, files(), Some(ContentsReadback(merge, contents()))),
    )
  assert confirmed == url
  assert commit == merge
}

pub fn ambiguous_json_or_oversized_response_cannot_be_evidence_test() {
  let duplicate_number = string.replace(pull(), "\"number\":17", "\"number\":11,\"number\":17")
  let assert Error(PullUnconfirmed) = ordinary_pr_receipt.confirm(
    expected(),
    Readback(viewer, duplicate_number, files(), None),
  )
  let duplicate_blob = string.replace(files(), "\"sha\":", "\"sha\":\"" <> head <> "\",\"sha\":")
  let assert Error(AddedFileUnconfirmed) = ordinary_pr_receipt.confirm(
    expected(),
    Readback(viewer, pull(), duplicate_blob, None),
  )
  let oversized = string.replace(pull(), "Ignored description", string.repeat("x", 524_288))
  let assert Error(PullUnconfirmed) = ordinary_pr_receipt.confirm(
    expected(),
    Readback(viewer, oversized, files(), None),
  )
  let assert Error(AddedFileUnconfirmed) = ordinary_pr_receipt.confirm(
    expected(),
    Readback(viewer, pull(), files() <> "[]", None),
  )
}
