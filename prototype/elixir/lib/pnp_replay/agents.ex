defmodule PnpReplay.Agents do
  @moduledoc false

  def terminal?(status), do: status in ~w(done failed cancelled uncertain)

  def apply(event, agents) do
    id = event["id"]

    case event["kind"] do
      "init" ->
        agents

      "handler" ->
        agents

      "start" ->
        Map.put(agents, id, new(id, nil, event["task"]))

      "spawn" ->
        child = event["child"]
        agent = agents[id]

        agents
        |> Map.put(id, %{tool_reply(agent, %{"child" => child}) | child: child})
        |> Map.put(child, new(child, id, event["task"]))

      "model_start" ->
        update(agents, id, fn agent ->
          history =
            case agent.inbox do
              [] ->
                agent.history

              inbox ->
                [
                  message(
                    "user",
                    "Inbox (oldest first):\n" <> Enum.join(Enum.reverse(inbox), "\n")
                  )
                  | agent.history
                ]
            end

          %{agent | history: history, inbox: [], turns: agent.turns + 1, status: "calling"}
        end)

      "model_result" ->
        update(agents, id, fn agent ->
          answer = event["answer"]

          %{
            agent
            | history: [answer | agent.history],
              status: "tool_pending",
              call: event["call"]
          }
        end)

      "model_correction" ->
        update(agents, id, fn agent ->
          %{
            agent
            | status: "ready",
              corrections: agent.corrections + 1,
              history: [message("user", event["text"]) | agent.history]
          }
        end)

      "tool_start" ->
        update(agents, id, &%{&1 | status: "executing"})

      "tool_result" ->
        result = event["result"]

        agents =
          update(agents, id, fn agent ->
            agent = tool_reply(agent, result)

            if event["operation"] == "build",
              do: %{agent | last_build: result["status"]},
              else: agent
          end)

        if event["candidate"] do
          terminal(agents, id, "done", "Pinned Lean build passed", event["candidate"])
        else
          agents
        end

      "await" ->
        update(agents, id, fn agent ->
          updated = tool_reply(agent, %{"status" => event["status"]})
          %{updated | status: event["status"]}
        end)

      "message" ->
        deliver(agents, id, "Operator: " <> event["text"])

      "terminal" ->
        terminal(agents, id, event["status"], event["text"], nil)

      "cancel" ->
        Enum.reduce(
          event["targets"],
          agents,
          &terminal(&2, &1, "cancelled", "Cancelled by operator", nil)
        )
    end
  end

  defp new(id, parent, task) do
    %{
      id: id,
      parent: parent,
      child: nil,
      status: "ready",
      history: [message("user", task), message("system", PnpReplay.Roles.prompt(parent))],
      inbox: [],
      call: nil,
      turns: 0,
      corrections: 0,
      detail: nil,
      last_build: nil,
      candidate: nil
    }
  end

  defp terminal(agents, id, status, detail, candidate) do
    parent = agents[id].parent

    agents =
      update(agents, id, &%{&1 | status: status, detail: detail, candidate: candidate, call: nil})

    if parent,
      do: deliver(agents, parent, "Specialist #{id} (#{status}): #{detail}"),
      else: agents
  end

  defp deliver(agents, id, text) do
    update(agents, id, fn agent ->
      if terminal?(agent.status) do
        agent
      else
        status = if agent.status == "waiting", do: "ready", else: agent.status
        %{agent | inbox: [text | agent.inbox], status: status}
      end
    end)
  end

  defp tool_reply(agent, result) do
    response = %{
      "role" => "tool",
      "tool_call_id" => agent.call["id"],
      "name" => agent.call["function"]["name"],
      "content" => result |> conversation_result() |> JSON.encode!()
    }

    %{agent | history: [response | agent.history], status: "ready", call: nil}
  end

  defp conversation_result(%{"output" => output} = result) when byte_size(output) > 2_000 do
    prefix = binary_part(output, 0, 2_000)
    output = :unicode.characters_to_binary(prefix)
    output = if is_binary(output), do: output, else: elem(output, 1)
    result |> Map.put("output", output) |> Map.put("context_truncated", true)
  end

  defp conversation_result(result), do: result

  defp update(agents, id, fun), do: Map.update!(agents, id, fun)
  defp message(role, content), do: %{"role" => role, "content" => content}
end
