defmodule PnpReplay.Operator do
  @moduledoc """
  One JSON object per request and response over a private Linux Unix socket.

  The launcher must provision a caller-owned mode 0700 directory under a
  trusted parent. A pre-existing socket path is never reclaimed here; after
  an abrupt shutdown only the launcher holding the lifetime lock may do so.
  """

  use GenServer
  import Bitwise, only: [band: 2]

  @acceptors 4
  @connect_timeout 2_000
  @request_timeout 5_000
  @reply_timeout 15_000
  @send_timeout 5_000
  @packet_size 4 * 1024 * 1024
  @socket_options [
    {:inet_backend, :socket},
    :binary,
    {:active, false},
    {:packet, 4},
    {:packet_size, @packet_size},
    {:send_timeout, @send_timeout},
    {:send_timeout_close, true}
  ]

  def start_link({socket_path, runtime}) do
    GenServer.start_link(__MODULE__, {socket_path, runtime})
  end

  @spec call(String.t(), map()) :: {:ok, map()} | {:error, term()}
  def call(socket_path, request) do
    with {:ok, path, uid} <- private_path(socket_path),
         {:ok, _identity, mode} when band(mode, 0o7777) == 0o600 <- socket_file(path, uid),
         {:ok, body} <- encode_object(request),
         {:ok, socket} <- :gen_tcp.connect({:local, path}, 0, @socket_options, @connect_timeout) do
      try do
        with :ok <- :gen_tcp.send(socket, body),
             {:ok, reply} <- :gen_tcp.recv(socket, 0, @reply_timeout) do
          decode_object(reply, :invalid_response)
        end
      after
        :gen_tcp.close(socket)
      end
    else
      {:ok, _identity, _mode} -> {:error, :insecure_socket}
      {:error, _} = error -> error
    end
  end

  @impl true
  def init({socket_path, runtime}) do
    Process.flag(:trap_exit, true)

    with {:ok, path, uid} <- private_path(socket_path),
         {:ok, listener} <-
           :gen_tcp.listen(0, @socket_options ++ [ifaddr: {:local, path}, backlog: 16]),
         {:ok, identity} <- secure_new_socket(path, uid, listener) do
      acceptors = for _ <- 1..@acceptors, do: spawn_link(fn -> accept(listener, runtime) end)
      {:ok, {listener, path, uid, identity, acceptors}}
    else
      {:error, reason} -> {:stop, reason}
    end
  end

  @impl true
  def handle_info({:EXIT, pid, reason}, {_listener, _path, _uid, _identity, acceptors} = state) do
    if pid in acceptors do
      {:stop, {:shutdown, {:operator_acceptor_exit, reason}}, state}
    else
      {:noreply, state}
    end
  end

  @impl true
  def terminate(_reason, {listener, path, uid, identity, acceptors}) do
    :gen_tcp.close(listener)
    Enum.each(acceptors, &Process.exit(&1, :shutdown))
    remove_own_socket(path, uid, identity)
  end

  defp accept(listener, runtime) do
    case :gen_tcp.accept(listener) do
      {:ok, socket} ->
        try do
          serve(socket, runtime)
        after
          :gen_tcp.close(socket)
        end

        accept(listener, runtime)

      {:error, :closed} ->
        :ok

      {:error, reason} ->
        exit({:accept_failed, reason})
    end
  end

  defp serve(socket, runtime) do
    with {:ok, body} <- :gen_tcp.recv(socket, 0, @request_timeout) do
      case decode_object(body, :invalid_request) do
        {:ok, request} ->
          case encode_object(dispatch(runtime, request)) do
            {:ok, reply} -> :gen_tcp.send(socket, reply)
            {:error, reason} -> send_error(socket, reason)
          end

        {:error, reason} ->
          send_error(socket, reason)
      end
    end
  end

  defp dispatch(runtime, request) do
    PnpReplay.Runtime.request(runtime, request)
  rescue
    _ -> %{"ok" => false, "error" => "runtime_request_failed"}
  catch
    _, _ -> %{"ok" => false, "error" => "runtime_request_failed"}
  end

  defp send_error(socket, reason) do
    :gen_tcp.send(
      socket,
      JSON.encode_to_iodata!(%{"ok" => false, "error" => Atom.to_string(reason)})
    )
  end

  defp encode_object(object) when is_map(object) do
    body = JSON.encode_to_iodata!(object)

    if IO.iodata_length(body) <= @packet_size,
      do: {:ok, body},
      else: {:error, :message_too_large}
  rescue
    _ -> {:error, :invalid_json_object}
  end

  defp encode_object(_), do: {:error, :invalid_json_object}

  defp decode_object(body, error) do
    case JSON.decode(body) do
      {:ok, object} when is_map(object) -> {:ok, object}
      _ -> {:error, error}
    end
  rescue
    _ -> {:error, error}
  end

  defp private_path(path) when is_binary(path) and byte_size(path) > 0 do
    path = Path.expand(path)

    # sockaddr_un.sun_path on Linux has room for 107 bytes plus the NUL.
    with true <- byte_size(path) <= 107 and :binary.match(path, <<0>>) == :nomatch,
         {:ok, uid} <- effective_uid(),
         {:ok, %File.Stat{type: :directory, uid: ^uid, mode: mode}}
         when band(mode, 0o7777) == 0o700 <- File.lstat(Path.dirname(path)) do
      {:ok, path, uid}
    else
      false -> {:error, :invalid_socket_path}
      {:ok, %File.Stat{}} -> {:error, :insecure_runtime_directory}
      {:error, _} = error -> error
    end
  end

  defp private_path(_), do: {:error, :invalid_socket_path}

  defp effective_uid do
    # The Linux kernel provides real, effective, saved, and filesystem UIDs.
    with {:ok, status} <- File.read("/proc/self/status"),
         [uid] <-
           Regex.run(~r/^Uid:[ \t]+[0-9]+[ \t]+([0-9]+)[ \t]/m, status, capture: :all_but_first) do
      {:ok, String.to_integer(uid)}
    else
      _ -> {:error, :operator_uid_unavailable}
    end
  end

  defp secure_new_socket(path, uid, listener) do
    case socket_file(path, uid) do
      {:ok, identity, _mode} ->
        case File.chmod(path, 0o600) do
          :ok ->
            {:ok, identity}

          {:error, _} = error ->
            :gen_tcp.close(listener)
            remove_own_socket(path, uid, identity)
            error
        end

      {:error, _} = error ->
        :gen_tcp.close(listener)
        error
    end
  end

  defp socket_file(path, uid) do
    case File.lstat(path) do
      {:ok, %File.Stat{type: :other, uid: ^uid, mode: mode, major_device: device, inode: inode}}
      when band(mode, 0o170000) == 0o140000 ->
        {:ok, {device, inode}, mode}

      {:ok, _} ->
        {:error, :insecure_socket}

      {:error, _} = error ->
        error
    end
  end

  defp remove_own_socket(path, uid, identity) do
    case socket_file(path, uid) do
      {:ok, ^identity, _mode} -> File.rm(path)
      _ -> :ok
    end
  end
end
