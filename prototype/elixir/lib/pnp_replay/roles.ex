defmodule PnpReplay.Roles do
  @moduledoc false

  @common """
  This is an offline replay of an already-accepted Lean problem. The exact historical
  goal is in your task. The current directory is your private writable scratch.
  Read the pinned project at /proof, mounted read-only, for definitions and examples.
  Do not look for the original accepted answer. Use pnp_shell with a string
  command (not an argv array) for file work, and pnp_build with a filename to
  run pinned Lean on a top-level .lean file. Nothing here publishes. Never use
  sorry, axioms, native_decide, or the network. Make one tool call per turn.
  """

  def prompt(nil) do
    @common <>
      """
      You are the proof lead. Call pnp_spawn to launch the specialist's
      operator-pinned probe, then pnp_await for its result. Write the exact
      requested theorem name and type in the named top-level .lean file.
      Use the argument-free pnp_finish for final validation. Do not finish in prose.
      """
  end

  def prompt(_parent) do
    @common <>
      """
      You are the sole specialist. Use pnp_shell to write a probe and pnp_build
      to run it. When done, send a short plain-text report with the build verdict
      and limits; this automatically goes into the proof lead's inbox.
      """
  end

  # Keep the fixed prompt and a contiguous suffix of complete tool exchanges.
  # The full transcript stays in SQLite; large command listings cannot crowd
  # the task out of the provider request.
  def history(reversed) do
    {recent, [task, system]} = Enum.split(reversed, -2)

    messages =
      case recent do
        [%{"role" => "user"} = inbox | rest] ->
          take_recent(rest, 10_000 - encoded_size(inbox), [inbox])

        _ ->
          take_recent(recent, 10_000, [])
      end

    [system, task | messages]
  end

  defp take_recent(
         [%{"role" => "tool"} = tool, %{"role" => "assistant"} = answer | rest],
         budget,
         acc
       ),
       do: take_group([answer, tool], rest, budget, acc)

  defp take_recent([message | rest], budget, acc),
    do: take_group([message], rest, budget, acc)

  defp take_recent([], _budget, acc), do: acc

  defp take_group(group, rest, budget, acc) do
    bytes = encoded_size(group)
    if bytes <= budget, do: take_recent(rest, budget - bytes, group ++ acc), else: acc
  end

  defp encoded_size(value), do: value |> JSON.encode_to_iodata!() |> :erlang.iolist_size()

  def tools(:delegate) do
    [tool("spawn", "Start one specialist on the operator-pinned Lean premise")]
  end

  def tools(:wait), do: [tool("await", "Wait for the specialist result")]

  def tools(:lead) do
    common_tools() ++ [tool("finish", "Validate the fixture candidate file")]
  end

  def tools(:specialist), do: common_tools()

  defp common_tools do
    [
      tool(
        "shell",
        "Run a bounded shell command in sandboxed scratch; /proof is read-only",
        "command"
      ),
      tool("build", "Run pinned Lean on a top-level scratch .lean file", "file")
    ]
  end

  defp tool(name, description, parameter \\ nil) do
    {properties, required} =
      if parameter, do: {%{parameter => %{"type" => "string"}}, [parameter]}, else: {%{}, []}

    %{
      "type" => "function",
      "function" => %{
        "name" => "pnp_" <> name,
        "description" => description,
        "parameters" => %{
          "type" => "object",
          "additionalProperties" => is_nil(parameter),
          "properties" => properties,
          "required" => required
        }
      }
    }
  end
end
