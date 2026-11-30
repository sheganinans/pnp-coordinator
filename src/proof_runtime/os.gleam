//// Local operator transport and trusted filesystem effects.

/// Serve one length-prefixed UTF-8 request/reply per connection. The socket's
/// parent must already be owner-private. The CLI owns pathname cleanup.
@external(erlang, "proof_os_ffi", "listen")
pub fn listen(
  socket: String,
  handler: fn(String) -> String,
) -> Result(Nil, String)

/// Send one request to an owner-private local socket. A transport error does
/// not establish whether the daemon acted on the request.
@external(erlang, "proof_os_ffi", "request")
pub fn request(socket: String, message: String) -> Result(String, String)

@internal
@external(erlang, "proof_os_ffi", "intake_request")
pub fn intake_request(socket: String, message: String) -> Result(String, String)

/// UTC milliseconds since the Unix epoch.
@external(erlang, "proof_os_ffi", "millis")
pub fn millis() -> Int

/// Monotonic milliseconds, for differences within this BEAM instance only.
@external(erlang, "proof_os_ffi", "monotonic_ms")
pub fn monotonic_ms() -> Int

/// Lowercase hex SHA-256 for opaque local session identities.
@external(erlang, "proof_os_ffi", "sha256")
pub fn sha256(text: String) -> String

@external(erlang, "proof_os_ffi", "sleep")
pub fn sleep(milliseconds: Int) -> Nil

@external(erlang, "proof_os_ffi", "args")
pub fn args() -> List(String)

@external(erlang, "proof_os_ffi", "env")
pub fn env(name: String) -> Result(String, Nil)

/// Create missing parents and an owner-only final directory on a trusted path.
@external(erlang, "proof_os_ffi", "mkdir_private")
pub fn mkdir_private(path: String) -> Result(Nil, String)

/// Read a bounded UTF-8 regular file on a trusted operator/config path.
@external(erlang, "proof_os_ffi", "read")
pub fn read(path: String) -> Result(String, String)

/// Atomically replace a bounded UTF-8 regular file on a trusted path.
@external(erlang, "proof_os_ffi", "write")
pub fn write(path: String, data: String) -> Result(Nil, String)

/// Copy a single scratch basename without following symlinks. Return the
/// absolute path of the fresh read-only candidate and its lowercase SHA-256.
@external(erlang, "proof_os_ffi", "freeze")
pub fn freeze(
  scratch: String,
  filename: String,
  output_dir: String,
) -> Result(#(String, String), String)
