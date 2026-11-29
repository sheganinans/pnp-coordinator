defmodule PnpReplay.Sandbox do
  @moduledoc false

  @wall_ms 30_000
  @output_bytes 16_384
  @tools ~w(cat chmod cmp cp cut diff env find grep head id ls mkdir mv od printf
            printenv pwd readlink rm sed seq sleep sort stat tail tee touch tr uniq wc
            xargs yes)
  @library_dirs ~w(/lib /lib64 /usr/lib /usr/lib64 /nix/store)

  # The supervisor owns the exact Bubblewrap child, not a shell process group.
  # On Port EOF (including owner/VM death), cancellation, timeout, or overflow,
  # it kills that child. Bubblewrap's death signal and PID namespace take down
  # the entire sandbox, even children that start a new session or hold stdout.
  @supervisor ~S"""
  import os
  import select
  import subprocess
  import sys
  import time

  deadline = time.monotonic() + int(sys.argv[1]) / 1000
  limit = int(sys.argv[2])
  control = sys.stdin.fileno()
  output = bytearray()

  def supervise(child):
      pipe = child.stdout.fileno()
      while True:
          remaining = deadline - time.monotonic()
          if remaining <= 0:
              return b'T'
          if pipe is None:
              code = child.poll()
              if code is not None:
                  return b'X' + bytes([code if code >= 0 else 128 - code])
              ready, _, _ = select.select([control], [], [], min(remaining, 0.05))
          else:
              ready, _, _ = select.select([control, pipe], [], [], remaining)
          if control in ready:
              return b'C'
          if pipe in ready:
              data = os.read(pipe, limit + 1 - len(output))
              if not data:
                  pipe = None
              else:
                  output.extend(data)
                  if len(output) > limit:
                      del output[limit:]
                      return b'L'

  try:
      child = subprocess.Popen(sys.argv[3:], env={}, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
      try:
          status = supervise(child)
      finally:
          child.kill()
          child.stdout.close()
          try:
              child.wait(timeout=1)
          except subprocess.TimeoutExpired:
              pass
  except OSError:
      status = b'E'

  try:
      sys.stdout.buffer.write(status + output)
      sys.stdout.buffer.flush()
  except BrokenPipeError:
      pass
  """

  def run(config, scratch, name, args, handler) do
    with {:ok, command} <- command(name, args, handler),
         {:ok, bwrap} <- bubblewrap(),
         {:ok, python} <- executable("python3"),
         {:ok, argv} <- sandbox_args(config, scratch, command) do
      receive do
        {:cancel, _ref} -> result("cancelled", "")
      after
        0 -> execute(python, [bwrap | argv])
      end
    else
      {:error, status, message} -> result(status, message)
    end
  end

  defp command("shell", %{"command" => command}, _handler) when is_binary(command) do
    if String.valid?(command) and not String.contains?(command, <<0>>) do
      {:ok, {:shell, command}}
    else
      {:error, "invalid_argument", "Expected a UTF-8 shell command without NUL bytes."}
    end
  end

  defp command("build", %{"file" => file}, handler) when is_binary(file) do
    if String.valid?(file) and byte_size(file) > byte_size(".lean") and
         String.ends_with?(file, ".lean") and not String.contains?(file, ["/", <<0>>]) do
      # A top-level filename starting with "-" must not become a Lean option.
      arg = if String.starts_with?(file, "-"), do: "./" <> file, else: file
      {:ok, {:lean, handler.command(arg)}}
    else
      {:error, "invalid_argument", "Expected a top-level .lean filename."}
    end
  end

  defp command(_name, _args, _handler),
    do: {:error, "invalid_argument", "Expected shell with command or build with file."}

  defp bubblewrap do
    case System.get_env("PNP_BWRAP") do
      nil ->
        executable("bwrap")

      path ->
        if absolute?(path),
          do: executable(path),
          else: {:error, "sandbox_error", "PNP_BWRAP must be an absolute path."}
    end
  end

  defp executable(name) do
    case System.find_executable(name) do
      nil -> {:error, "sandbox_error", "Required sandbox executable is unavailable: #{name}"}
      path -> {:ok, Path.expand(path)}
    end
  end

  defp sandbox_args(%{"source" => source, "lean" => lean, "lean_path" => roots}, scratch, command)
       when is_list(roots) do
    with true <- project?(source),
         true <- directory?(scratch),
         true <- Enum.all?(roots, &directory?/1),
         {:ok, lib} <- lean_lib(lean),
         {:ok, bash} <- executable("bash") do
      {mounts, lean_path} =
        roots
        |> Enum.with_index()
        |> Enum.map_reduce([], fn {root, index}, paths ->
          target = "/oleans/#{index}"
          {["--ro-bind", root, target], [target | paths]}
        end)

      libraries =
        Enum.flat_map(@library_dirs, fn dir -> ["--ro-bind-try", dir, dir] end)

      tools =
        Enum.flat_map(@tools, fn name ->
          case System.find_executable(name) do
            nil -> []
            path -> ["--ro-bind", Path.expand(path), "/bin/#{name}"]
          end
        end)

      env = [
        {"HOME", "/tmp/home"},
        {"PATH", "/bin"},
        {"TMPDIR", "/tmp"},
        {"LC_ALL", "C"},
        {"TERM", "dumb"},
        {"LEAN_SYSROOT", "/toolchain"},
        {"LEAN_PATH", lean_path |> Enum.reverse() |> Enum.join(":")}
      ]

      argv =
        [
          "--unshare-all",
          "--unshare-user",
          "--disable-userns",
          "--die-with-parent",
          "--new-session",
          "--clearenv",
          "--hostname",
          "pnp-replay",
          "--cap-drop",
          "ALL",
          "--dev",
          "/dev",
          "--proc",
          "/proc",
          "--size",
          "67108864",
          "--tmpfs",
          "/tmp",
          "--dir",
          "/tmp/home",
          "--ro-bind",
          source,
          "/proof",
          "--bind",
          scratch,
          "/scratch",
          "--ro-bind",
          lean,
          "/toolchain/bin/lean",
          "--ro-bind",
          lib,
          "/toolchain/lib",
          "--ro-bind",
          bash,
          "/bin/bash",
          "--symlink",
          "/bin/bash",
          "/bin/sh",
          "--symlink",
          "/toolchain/bin/lean",
          "/bin/lean",
          "--symlink",
          "/bin/env",
          "/usr/bin/env"
        ] ++
          libraries ++
          List.flatten(mounts) ++
          tools ++
          Enum.flat_map(env, fn {key, value} -> ["--setenv", key, value] end) ++
          ["--remount-ro", "/", "--chdir", "/scratch", "--" | invocation(command)]

      {:ok, argv}
    else
      {:error, _, _} = error -> error
      _ -> invalid_inputs()
    end
  end

  defp sandbox_args(_config, _scratch, _command), do: invalid_inputs()

  defp invalid_inputs,
    do:
      {:error, "sandbox_error",
       "Expected absolute staged source, Lean binary, olean roots, and scratch."}

  defp lean_lib(lean) do
    if absolute?(lean) and Path.basename(lean) == "lean" and
         Path.basename(Path.dirname(lean)) == "bin" and File.regular?(lean) do
      lib = lean |> Path.dirname() |> Path.dirname() |> Path.join("lib")
      if File.dir?(Path.join(lib, "lean")), do: {:ok, lib}
    end
  end

  defp absolute?(path),
    do: is_binary(path) and String.starts_with?(path, "/") and not String.contains?(path, <<0>>)

  defp directory?(path), do: absolute?(path) and Path.expand(path) != "/" and File.dir?(path)

  defp project?(path) do
    directory?(path) and
      Enum.any?(~w(lakefile.toml lakefile.lean), &File.regular?(Path.join(path, &1)))
  end

  defp invocation({:shell, command}), do: ["/bin/bash", "--noprofile", "--norc", "-c", command]
  defp invocation({:lean, args}), do: ["/toolchain/bin/lean" | args]

  defp execute(python, args) do
    inherited = Enum.map(System.get_env(), fn {key, _} -> {String.to_charlist(key), false} end)

    argv = [
      "-I",
      "-S",
      "-c",
      @supervisor,
      Integer.to_string(@wall_ms),
      Integer.to_string(@output_bytes)
      | args
    ]

    port =
      Port.open({:spawn_executable, python}, [
        :binary,
        :use_stdio,
        :stderr_to_stdout,
        :exit_status,
        {:env, inherited},
        {:args, argv}
      ])

    try do
      collect(port, <<>>, now_ms() + @wall_ms + 2_000, nil)
    after
      close(port)
    end
  rescue
    ArgumentError -> result("sandbox_error", "Could not launch the sandbox supervisor.")
    ErlangError -> result("sandbox_error", "Could not launch the sandbox supervisor.")
  end

  defp collect(port, output, deadline, stopping) do
    receive do
      {^port, {:data, chunk}} ->
        bytes = min(byte_size(chunk), @output_bytes + 2 - byte_size(output))
        collect(port, output <> binary_part(chunk, 0, bytes), deadline, stopping)

      {^port, {:exit_status, code}} ->
        if code == 0,
          do: decode(output, stopping),
          else: result(stopping || "sandbox_error", output)

      {:cancel, _ref} when is_nil(stopping) ->
        cancel(port)
        collect(port, output, now_ms() + 2_000, "cancelled")
    after
      max(0, deadline - now_ms()) ->
        result(stopping || "timeout", "Sandbox supervisor did not respond.")
    end
  end

  defp decode(<<?X, code, output::binary>>, stopping), do: result(stopping || code, output)
  defp decode(<<?T, output::binary>>, stopping), do: result(stopping || "timeout", output)
  defp decode(<<?C, output::binary>>, stopping), do: result(stopping || "cancelled", output)
  defp decode(<<?L, output::binary>>, stopping), do: result(stopping || "output_limit", output)

  defp decode(<<?E, _::binary>>, stopping),
    do: result(stopping || "sandbox_error", "Could not start or supervise Bubblewrap.")

  defp decode(output, stopping), do: result(stopping || "sandbox_error", output)

  defp cancel(port) do
    Port.command(port, <<1>>, [:nosuspend])
  rescue
    ArgumentError -> :ok
  end

  defp close(port) do
    if Port.info(port), do: Port.close(port)
  rescue
    ArgumentError -> :ok
  end

  defp now_ms, do: System.monotonic_time(:millisecond)

  defp result(status, output) do
    bounded = binary_part(output, 0, min(byte_size(output), @output_bytes))
    %{"status" => status, "output" => String.replace_invalid(bounded, "?")}
  end
end
