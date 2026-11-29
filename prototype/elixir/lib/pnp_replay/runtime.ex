defmodule PnpReplay.Runtime do
  @moduledoc false
  use GenServer

  alias PnpReplay.{Agents, Build, Groq, Journal, Roles, Sandbox}

  @max_turns 24
  @slots 2
  @text_limit 6_000

  def start_link(config), do: GenServer.start_link(__MODULE__, config, name: __MODULE__)
  def request(pid, request), do: GenServer.call(pid, request, 30_000)

  @impl true
  def init(%{dir: dir, fixture: fixture} = config) do
    builds = Path.join(dir, "handlers")
    File.mkdir_p!(builds)
    journal = Journal.open(Path.join(dir, "replay.sqlite3"))
    digest = :crypto.hash(:sha256, JSON.encode!(fixture)) |> Base.encode16(case: :lower)

    state = %{
      config: config,
      builds: builds,
      journal: journal,
      handler: "default",
      build_module: Build,
      known_builds: %{},
      agents: %{},
      events: [],
      seq: 0,
      held: MapSet.new(),
      jobs: %{}
    }

    state =
      case Journal.read(journal) do
        [] ->
          record(state, %{"kind" => "init", "fixture" => digest})

        [%{"kind" => "init", "fixture" => ^digest} | _] = events ->
          Enum.reduce(events, state, &apply_event(&2, &1))

        _ ->
          raise "replay fixture does not match the existing journal"
      end

    {module, known} = Build.restore(builds, state.handler)
    state = %{state | build_module: module, known_builds: known}

    state =
      Enum.reduce(state.agents, state, fn {id, agent}, acc ->
        if agent.status in ~w(calling executing) do
          terminal(
            acc,
            id,
            "uncertain",
            "Interrupted #{agent.status} attempt; it was not retried"
          )
        else
          acc
        end
      end)

    {:ok, state, {:continue, :tick}}
  end

  @impl true
  def handle_continue(:tick, state), do: {:noreply, tick(state)}

  @impl true
  def handle_call(request, _from, state) do
    {reply, state} = control(request, state)
    {:reply, reply, state, {:continue, :tick}}
  end

  @impl true
  def handle_info({ref, result}, state) when is_reference(ref) do
    case Map.pop(state.jobs, ref) do
      {nil, _} ->
        {:noreply, state}

      {job, jobs} ->
        Process.demonitor(ref, [:flush])
        {:noreply, job_result(%{state | jobs: jobs}, job, result), {:continue, :tick}}
    end
  end

  def handle_info({:DOWN, ref, :process, _, _reason}, state) do
    case Map.pop(state.jobs, ref) do
      {nil, _} ->
        {:noreply, state}

      {%{id: id}, jobs} ->
        state = %{state | jobs: jobs}

        state =
          if Agents.terminal?(state.agents[id].status),
            do: state,
            else:
              terminal(state, id, "uncertain", "Execution task exited before committing a result")

        {:noreply, state, {:continue, :tick}}
    end
  end

  defp control(%{"action" => "start"}, %{agents: agents} = state) when map_size(agents) == 0 do
    fixture = state.config.fixture
    task = fixture["prompt"] <> "\nWrite your candidate as #{fixture["candidate"]}."
    {ok(%{"id" => 1}), record(state, %{"kind" => "start", "id" => 1, "task" => task})}
  end

  defp control(%{"action" => "start"}, state),
    do: {error("this journal already has a replay"), state}

  defp control(%{"action" => "status"}, state) do
    agents =
      state.agents
      |> Map.values()
      |> Enum.sort_by(& &1.id)
      |> Enum.map(fn agent ->
        Map.take(agent, [:id, :parent, :child, :status, :turns, :detail, :candidate])
        |> Map.put(:pending_messages, length(agent.inbox))
        |> Map.put(:held, MapSet.member?(state.held, agent.id))
      end)

    {ok(%{
       "agents" => agents,
       "active" => map_size(state.jobs),
       "handler" => state.handler,
       "seq" => state.seq
     }), state}
  end

  defp control(%{"action" => "tail", "after" => after_seq}, state)
       when is_integer(after_seq) and after_seq >= 0 do
    events =
      state.events |> Enum.take_while(&(&1["seq"] > after_seq)) |> Enum.reverse() |> Enum.take(50)

    {ok(%{"events" => events}), state}
  end

  defp control(%{"action" => "send", "id" => id, "text" => text}, state)
       when is_binary(text) and byte_size(text) in 1..@text_limit do
    with %{status: status, inbox: inbox} <- state.agents[id],
         false <- Agents.terminal?(status),
         true <- Enum.reduce(inbox, byte_size(text), &(byte_size(&1) + &2 + 1)) <= @text_limit do
      {ok(), record(state, %{"kind" => "message", "id" => id, "text" => text})}
    else
      _ -> {error("agent is not active or its pending inbox is full"), state}
    end
  end

  defp control(%{"action" => action, "id" => id}, state) when action in ["hold", "unhold"] do
    case state.agents[id] do
      nil ->
        {error("no agent with that ID"), state}

      _ ->
        held =
          if action == "hold", do: MapSet.put(state.held, id), else: MapSet.delete(state.held, id)

        {ok(), %{state | held: held}}
    end
  end

  defp control(%{"action" => "cancel", "id" => id}, state) do
    case state.agents[id] do
      nil ->
        {error("no agent with that ID"), state}

      agent ->
        # The experiment has a single delegation level and at most one child.
        targets =
          Enum.reject(
            [id, agent.child],
            &(is_nil(&1) or Agents.terminal?(state.agents[&1].status))
          )

        state = record(state, %{"kind" => "cancel", "id" => id, "targets" => targets})

        for {ref, %{id: target, task: task, operation: operation}} <- state.jobs,
            target in targets do
          if operation == "model",
            do: Task.Supervisor.terminate_child(PnpReplay.Tasks, task.pid),
            else: send(task.pid, {:cancel, ref})
        end

        {ok(%{"targets" => targets}), state}
    end
  end

  defp control(%{"action" => "handler", "handler" => path}, state) when is_binary(path) do
    case Build.install(state.builds, path, state.known_builds) do
      {:ok, digest, module, known} ->
        state = record(state, %{"kind" => "handler", "version" => digest})
        {ok(%{"handler" => digest}), %{state | build_module: module, known_builds: known}}

      {:error, reason} ->
        {error(to_string(reason)), state}
    end
  end

  defp control(_, state), do: {error("bad request"), state}

  defp tick(state) when map_size(state.jobs) >= @slots, do: state

  defp tick(state) do
    agent =
      state.agents
      |> Map.values()
      |> Enum.reject(&MapSet.member?(state.held, &1.id))
      |> Enum.filter(&(&1.status in ~w(ready tool_pending)))
      |> Enum.min_by(& &1.id, fn -> nil end)

    case agent do
      nil ->
        state

      %{status: "ready", turns: turns, id: id} when turns >= @max_turns ->
        state |> terminal(id, "failed", "Turn limit reached") |> tick()

      %{status: "ready", id: id} ->
        state |> start_model(id) |> tick()

      %{status: "tool_pending"} ->
        state |> start_tool(agent) |> tick()
    end
  end

  defp start_model(state, id) do
    state = record(state, %{"kind" => "model_start", "id" => id})
    %{history: history, parent: parent, child: child} = state.agents[id]
    config = state.config.groq
    messages = Roles.history(history)

    role =
      cond do
        parent -> :specialist
        is_nil(child) -> :delegate
        Agents.terminal?(state.agents[child].status) -> :lead
        true -> :wait
      end

    tools = Roles.tools(role)

    tool_choice =
      case tools do
        [%{"function" => %{"name" => name}}] ->
          %{"type" => "function", "function" => %{"name" => name}}

        _ ->
          if role == :specialist, do: "auto", else: "required"
      end

    schedule(state, id, "model", fn ->
      case File.read(config["key_file"]) do
        {:ok, key} ->
          case String.trim(key) do
            "" ->
              {:error, "API key file is empty"}

            key ->
              provider = %{"key" => key, "model" => config["model"], "tool_choice" => tool_choice}
              Groq.complete(provider, messages, tools)
          end

        {:error, _} ->
          {:error, "could not read API key file"}
      end
    end)
  end

  defp start_tool(
         state,
         %{id: id, call: %{"function" => %{"name" => "pnp_" <> name, "arguments" => json}}} =
           agent
       ) do
    case JSON.decode(json) do
      {:ok, args} when is_map(args) -> invoke(state, agent, name, args)
      _ -> reply_tool(state, id, %{"error" => "arguments must be a JSON object"})
    end
  end

  defp invoke(state, %{id: id, parent: nil, child: nil}, "spawn", %{}) do
    fixture = state.config.fixture

    record(state, %{
      "kind" => "spawn",
      "id" => id,
      "child" => 2,
      "task" => fixture["prompt"] <> "\n\n" <> fixture["probe"]
    })
  end

  defp invoke(state, %{id: id, parent: nil, child: child, inbox: inbox}, "await", _args) do
    if child do
      status =
        if inbox == [] and not Agents.terminal?(state.agents[child].status),
          do: "waiting",
          else: "ready"

      record(state, %{"kind" => "await", "id" => id, "status" => status})
    else
      reply_tool(state, id, %{"error" => "spawn your specialist first"})
    end
  end

  defp invoke(state, %{id: id, parent: nil, child: child}, "finish", %{}) do
    if child && Agents.terminal?(state.agents[child].status) do
      start_shell(state, id, "finish", "build", %{"file" => state.config.fixture["candidate"]})
    else
      reply_tool(state, id, %{"error" => "wait for the specialist before finishing"})
    end
  end

  defp invoke(state, %{id: id}, name, args) when name in ~w(shell build) do
    start_shell(state, id, name, name, args)
  end

  defp invoke(state, %{id: id}, _name, _args),
    do: reply_tool(state, id, %{"error" => "invalid or unavailable tool"})

  defp start_shell(state, id, operation, name, args) do
    fixture = state.config.fixture
    scratch = Path.join(state.config.dir, "agent-#{id}")
    File.mkdir_p!(scratch)
    handler = state.build_module

    state =
      record(state, %{
        "kind" => "tool_start",
        "id" => id,
        "operation" => operation,
        "handler" => if(name == "build", do: state.handler)
      })

    schedule(state, id, operation, fn -> Sandbox.run(fixture, scratch, name, args, handler) end)
  end

  defp schedule(state, id, operation, fun) do
    task = Task.Supervisor.async_nolink(PnpReplay.Tasks, fun)
    %{state | jobs: Map.put(state.jobs, task.ref, %{id: id, task: task, operation: operation})}
  end

  defp job_result(state, %{id: id} = job, result) do
    if Agents.terminal?(state.agents[id].status),
      do: state,
      else: accept_result(state, job, result)
  end

  defp accept_result(state, %{id: id, operation: "model"}, {:ok, answer}) do
    case answer["tool_calls"] do
      [%{"id" => call_id, "function" => %{"name" => name, "arguments" => args}} = call]
      when is_binary(call_id) and is_binary(name) and is_binary(args) ->
        record(state, %{"kind" => "model_result", "id" => id, "answer" => answer, "call" => call})

      nil when id == 2 ->
        case {state.agents[id].last_build, answer["content"]} do
          {last_build, report}
          when is_integer(last_build) and is_binary(report) and
                 byte_size(report) in 1..@text_limit ->
            terminal(state, id, "done", report)

          _ ->
            terminal(
              state,
              id,
              "failed",
              "Specialist ended without a Lean probe and a concise report"
            )
        end

      _ ->
        terminal(
          state,
          id,
          "failed",
          "Model ended without making exactly one supported tool call"
        )
    end
  end

  defp accept_result(state, %{id: id, operation: "model"}, {:error, "groq_tool_use_failed"}) do
    if state.agents[id].corrections < 2 do
      record(state, %{
        "kind" => "model_correction",
        "id" => id,
        "text" =>
          "The provider rejected the previous invocation; no tool ran. Use exactly one listed tool and match its argument names and types."
      })
    else
      terminal(state, id, "failed", "Groq repeatedly rejected the generated tool call")
    end
  end

  defp accept_result(state, %{id: id, operation: "model"}, {:error, "groq_timeout"}),
    do: terminal(state, id, "uncertain", "Model request timed out without a result")

  defp accept_result(state, %{id: id, operation: "model"}, {:error, reason}),
    do: terminal(state, id, "failed", reason)

  defp accept_result(state, %{id: id, operation: "finish"}, %{"status" => 0} = result) do
    record(state, %{
      "kind" => "tool_result",
      "id" => id,
      "result" => result,
      "candidate" => state.config.fixture["candidate"]
    })
  end

  defp accept_result(state, %{id: id, operation: "build"}, %{} = result) do
    record(state, %{
      "kind" => "tool_result",
      "id" => id,
      "operation" => "build",
      "result" => result
    })
  end

  defp accept_result(state, %{id: id}, %{} = result), do: reply_tool(state, id, result)

  defp terminal(state, id, status, text),
    do: record(state, %{"kind" => "terminal", "id" => id, "status" => status, "text" => text})

  defp reply_tool(state, id, result),
    do: record(state, %{"kind" => "tool_result", "id" => id, "result" => result})

  defp record(state, event) do
    :ok = Journal.append(state.journal, event)
    apply_event(state, event)
  end

  defp apply_event(state, event) do
    seq = state.seq + 1
    handler = if event["kind"] == "handler", do: event["version"], else: state.handler

    %{
      state
      | agents: Agents.apply(event, state.agents),
        handler: handler,
        seq: seq,
        events: [Map.put(event, "seq", seq) | state.events]
    }
  end

  defp ok(fields \\ %{}), do: Map.put(fields, "ok", true)
  defp error(text), do: %{"ok" => false, "error" => text}
end
