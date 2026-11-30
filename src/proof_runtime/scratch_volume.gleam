/// Open an existing, operator-provisioned file-backed scratch filesystem.
/// Call under the state owner's lock, before opening the runtime journal.
@external(erlang, "proof_scratch_volume_ffi", "open")
pub fn open(state: String, root: String, image: String, max_bytes: Int) -> Result(String, String)

/// Refuse the rehearsal default if this generation ever bound external scratch.
@external(erlang, "proof_scratch_volume_ffi", "require_local")
pub fn require_local(state: String) -> Result(Nil, String)
