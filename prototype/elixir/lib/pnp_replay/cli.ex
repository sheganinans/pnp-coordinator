defmodule PnpReplay.CLI do
  @moduledoc false
  alias PnpReplay.{Operator, Runtime}

  def main(["serve", dir, fixture_file, key_file, model]) do
    File.lstat!(dir)
    |> case do
      %{type: :directory, mode: mode} when Bitwise.band(mode, 0o777) == 0o700 -> :ok
      _ -> fail("state directory must have mode 0700")
    end

    fixture = fixture_file |> File.read!() |> JSON.decode!() |> fixture!()
    key_file = Path.expand(key_file)
    if not File.regular?(key_file), do: fail("expected an API key file")

    config = %{dir: dir, fixture: fixture, groq: %{"key_file" => key_file, "model" => model}}

    children = [
      {Task.Supervisor, name: PnpReplay.Tasks},
      {Runtime, config},
      {Operator, {socket(dir), Runtime}}
    ]

    case Supervisor.start_link(children, strategy: :one_for_all, max_restarts: 0) do
      {:ok, supervisor} ->
        Process.unlink(supervisor)
        ref = Process.monitor(supervisor)
        IO.puts("ready #{socket(dir)}")

        receive do
          {:DOWN, ^ref, :process, ^supervisor, _} -> fail("replay daemon stopped")
        end

      {:error, _} ->
        fail("replay daemon did not start; see runtime diagnostics")
    end
  end

  def main([action, dir | args]) do
    request =
      case {action, args} do
        {action, []} when action in ~w(start status) -> %{}
        {"tail", []} -> %{"after" => 0}
        {"tail", [seq]} -> %{"after" => integer!(seq)}
        {action, [id]} when action in ~w(cancel hold unhold) -> %{"id" => integer!(id)}
        {"send", [id, text]} -> %{"id" => integer!(id), "text" => text}
        {"handler", ["default"]} -> %{"handler" => "default"}
        {"handler", [path]} -> %{"handler" => Path.expand(path)}
        _ -> usage()
      end

    case Operator.call(socket(dir), Map.put(request, "action", action)) do
      {:ok, %{"ok" => true} = reply} -> IO.puts(JSON.encode!(reply))
      {:ok, %{"error" => error}} -> fail(error)
      {:error, reason} -> fail("operator connection: #{inspect(reason)}")
    end
  end

  def main(_), do: usage()

  defp fixture!(
         %{
           "prompt" => prompt,
           "probe" => probe,
           "source" => source,
           "lean" => lean,
           "lean_path" => paths,
           "candidate" => candidate
         } = fixture
       )
       when is_binary(prompt) and is_binary(source) and is_binary(lean) and is_list(paths) and
              is_binary(candidate) and is_binary(probe) do
    if Path.type(source) == :absolute and Path.type(lean) == :absolute and
         Enum.all?(paths, &(is_binary(&1) and Path.type(&1) == :absolute)) and
         Regex.match?(~r/\A[A-Za-z0-9_]+\.lean\z/, candidate) and File.dir?(source) and
         File.regular?(lean) and
         Enum.all?(paths, &File.dir?/1),
       do: fixture,
       else: fail("invalid replay fixture paths")
  end

  defp fixture!(_), do: fail("invalid replay fixture")
  defp socket(dir), do: Path.join(dir, "operator.sock")

  defp integer!(text) do
    case Integer.parse(text) do
      {n, ""} when n >= 0 -> n
      _ -> fail("expected a nonnegative integer")
    end
  end

  defp usage do
    fail(
      "usage: pnp-replay serve STATE REPLAY.json KEY_FILE MODEL | start/status STATE | tail STATE [SEQ] | send STATE ID TEXT | cancel/hold/unhold STATE ID | handler STATE BEAM_FILE/default"
    )
  end

  defp fail(text) do
    IO.puts(:stderr, text)
    System.halt(1)
  end
end
