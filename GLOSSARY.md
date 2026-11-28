# PNP glossary

## Roles

| Term | Meaning |
|---|---|
| **Project Lead** | Sets research priorities, develops reusable methods, and handles escalated decisions. Does not approve routine grants or operate the live desk. |
| **Proof Ops** | Owns live desk authority, dispatch, the checker, publication, services, and operational improvements. **Native Main** is the live Omp host that attaches proof workers; it is not a separate authority. |
| **Proof Worker** | Is assigned one exact leased proof, from search through checked submission or release. Proof Ops retains desk authority. Older records call this role a *proof lead*. |
| **Specialist** | An optional child of a proof worker, delegated a specific premise or method. It has neither the lease nor the completion tool. |
| **Recovery Researcher** | An independent, non-lease worker that tests reuse on a bounded example. A finding is advice, not a checked proof or permission to request work. |

## Evidence and state

| Term | Meaning |
|---|---|
| **Desk / grant / lease** | The desk issues a grant for a gap (one exact posted unit). Its lease is the exact generation that grants authority; a reoffer has a different lease even if the gap ID is unchanged. |
| **Run / pin** | A private workspace and record for one lease generation; its pin is the exact accepted Git commit used to prepare it. |
| **Frozen candidate / checked artifact** | Immutable proposed proof bytes versus those exact bytes after a trusted isolated build. Neither means a PR was confirmed or upstream accepted the proof. |
| **Proof-of** | The scheduler's `--proof-of` route for retained, checked bytes of an exact unit. Publication still requires its normal authority and checks. |
| **Frontier** | Retained public Git, board, or PR evidence used to find reusable methods. A snapshot is not desk state or an upstream verdict. |

Use these role names in operator summaries and new guidance. Historic receipts, CLI names, and state fields keep their original spelling.
