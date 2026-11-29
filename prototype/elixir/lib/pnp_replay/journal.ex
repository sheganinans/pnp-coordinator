defmodule PnpReplay.Journal do
  @moduledoc false

  def open(path) do
    executable = System.find_executable("sqlite3") || raise "sqlite3 is required"

    port =
      Port.open({:spawn_executable, executable}, [
        :binary,
        :use_stdio,
        :exit_status,
        :hide,
        {:args, ["-batch", "-bail", "-init", "/dev/null", path]}
      ])

    query(port, """
    PRAGMA journal_mode = WAL;
    PRAGMA synchronous = FULL;
    CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, body TEXT NOT NULL);
    """)

    port
  end

  def read(port) do
    query(port, "SELECT body FROM events ORDER BY seq;")
    |> String.split("\n", trim: true)
    |> Enum.map(&JSON.decode!/1)
  end

  def append(port, event) do
    body = event |> JSON.encode!() |> String.replace("'", "''")
    "" = query(port, "INSERT INTO events(body) VALUES ('#{body}');")
    :ok
  end

  defp query(port, sql) do
    # JSON encodes embedded newlines; a sentinel on its own line cannot be an event.
    true = Port.command(port, [sql, "\n.print PNP_REPLAY_END\n"])
    receive_query(port, ":", [])
  end

  defp receive_query(port, suffix, chunks) do
    receive do
      {^port, {:data, bytes}} ->
        data = suffix <> bytes
        marker = "PNP_REPLAY_END\n"

        if String.ends_with?(data, marker) do
          size = byte_size(data) - byte_size(marker)

          IO.iodata_to_binary(Enum.reverse([binary_part(data, 0, size) | chunks]))
          |> binary_part_after_prefix()
        else
          size = max(byte_size(data) - byte_size(marker) + 1, 0)
          <<head::binary-size(size), tail::binary>> = data
          receive_query(port, tail, [head | chunks])
        end

      {^port, {:exit_status, status}} ->
        raise "sqlite3 exited (#{status})"
    after
      10_000 -> raise "sqlite3 did not commit or respond"
    end
  end

  defp binary_part_after_prefix(<<":", data::binary>>), do: data
end
