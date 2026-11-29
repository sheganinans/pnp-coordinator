defmodule PnpReplay.Groq do
  @moduledoc """
  Non-streaming Groq Chat Completions adapter for the replay worker.

  TLS verifies the peer and hostname using the OTP system CA store. If set,
  `SSL_CERT_FILE` selects a trusted PEM CA bundle instead. The bearer key is
  supplied in memory and is not included in errors.
  """

  @endpoint ~c"https://api.groq.com/openai/v1/chat/completions"
  @gpt_oss ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "openai/gpt-oss-safeguard-20b"]
  @max_completion_tokens 4_096
  @max_retry_after_s 75
  @connect_timeout 8_000
  @request_timeout 90_000

  @spec complete(map(), list(), list()) :: {:ok, map()} | {:error, String.t()}
  def complete(%{"model" => model, "key" => key, "tool_choice" => tool_choice}, messages, tools)
      when is_binary(model) and byte_size(model) > 0 and is_binary(key) and
             byte_size(key) > 0 and is_list(messages) and is_list(tools) do
    with :ok <- validate_key(key),
         {:ok, body} <- request_body(model, messages, tools, tool_choice),
         {:ok, ssl} <- tls_options() do
      case request(body, key, ssl) do
        {:rate_limited, seconds} ->
          Process.sleep(seconds * 1_000)

          case request(body, key, ssl) do
            {:rate_limited, _} -> {:error, "groq_rate_limited"}
            result -> result
          end

        result ->
          result
      end
    end
  end

  def complete(_, _, _), do: {:error, "groq_invalid_request_config"}

  defp validate_key(key) do
    # RFC 6750 bearer token alphabet, not arbitrary HTTP header bytes.
    if Regex.match?(~r/\A[A-Za-z0-9._~+\/-]+=*\z/, key),
      do: :ok,
      else: {:error, "groq_invalid_request_config"}
  end

  defp request_body(model, messages, tools, tool_choice) do
    gpt_oss? = model in @gpt_oss

    payload = %{
      "model" => model,
      "messages" => messages,
      "max_completion_tokens" => @max_completion_tokens
    }

    payload =
      if tools == [] do
        payload
      else
        payload = Map.merge(payload, %{"tools" => tools, "tool_choice" => tool_choice})
        if gpt_oss?, do: payload, else: Map.put(payload, "parallel_tool_calls", false)
      end

    # GPT-OSS uses include_reasoning rather than reasoning_format.
    payload =
      if gpt_oss?,
        do: Map.merge(payload, %{"include_reasoning" => false, "reasoning_effort" => "low"}),
        else: payload

    {:ok, JSON.encode_to_iodata!(payload)}
  rescue
    _ -> {:error, "groq_invalid_request_json"}
  end

  defp tls_options do
    case System.get_env("SSL_CERT_FILE") do
      unset when unset in [nil, ""] ->
        {:ok, :httpc.ssl_verify_host_options(true)}

      path ->
        if File.regular?(path) do
          {:ok,
           [
             verify: :verify_peer,
             cacertfile: String.to_charlist(path),
             customize_hostname_check: [
               match_fun: :public_key.pkix_verify_hostname_match_fun(:https)
             ]
           ]}
        else
          {:error, "groq_tls_trust_unavailable"}
        end
    end
  rescue
    _ -> {:error, "groq_tls_trust_unavailable"}
  end

  # The response timeout below cancels an assigned HTTP request. This outer
  # limit also bounds the call if Inets stalls before assigning a request ID.
  defp request(body, key, ssl) do
    task = Task.async(fn -> send_request(body, key, ssl) end)

    case Task.yield(task, @request_timeout + 1_000) || Task.shutdown(task, :brutal_kill) do
      {:ok, result} -> result
      {:exit, _} -> {:error, "groq_transport_error"}
      nil -> {:error, "groq_timeout"}
    end
  end

  defp send_request(body, key, ssl) do
    receiver = :erlang.alias()

    try do
      headers = [{~c"authorization", "Bearer " <> key}]

      options = [
        ssl: ssl,
        autoredirect: false,
        connect_timeout: @connect_timeout,
        timeout: @request_timeout
      ]

      request = {@endpoint, headers, ~c"application/json", body}

      case :httpc.request(:post, request, options,
             sync: false,
             receiver: receiver,
             socket_opts: [send_timeout: @connect_timeout, send_timeout_close: true]
           ) do
        {:ok, id} -> await_response(id)
        {:error, reason} -> transport_error(reason)
      end
    rescue
      _ -> {:error, "groq_transport_error"}
    catch
      _, _ -> {:error, "groq_transport_error"}
    after
      :erlang.unalias(receiver)
    end
  end

  defp await_response(id) do
    receive do
      {:http, {^id, {{_, 200, _}, _headers, body}}} -> assistant(body)
      {:http, {^id, {{_, 429, _}, headers, _body}}} -> rate_limit(headers)
      {:http, {^id, {{_, 400, _}, _headers, body}}} -> bad_request(body)
      {:http, {^id, {{_, status, _}, _headers, _body}}} -> http_error(status)
      {:http, {^id, {:error, reason}}} -> transport_error(reason)
    after
      @request_timeout ->
        :httpc.cancel_request(id)
        {:error, "groq_timeout"}
    end
  end

  defp http_error(status) when status in [401, 403], do: {:error, "groq_auth_failed"}
  defp http_error(408), do: {:error, "groq_timeout"}

  defp http_error(status) when status in 400..499,
    do: {:error, "groq_request_rejected_http_#{status}"}

  defp http_error(status) when status in 500..599, do: {:error, "groq_unavailable_http_#{status}"}
  defp http_error(_), do: {:error, "groq_unexpected_http_status"}

  defp bad_request(body) do
    case JSON.decode(IO.iodata_to_binary(body)) do
      {:ok, %{"error" => %{"code" => "tool_use_failed"}}} -> {:error, "groq_tool_use_failed"}
      _ -> http_error(400)
    end
  end

  # Rejected admission is not an ambiguous completion. Respect only an explicit,
  # bounded server-provided delay, once. Never replay a timeout or lost reply.
  defp rate_limit(headers) do
    with {_, value} <- List.keyfind(headers, ~c"retry-after", 0),
         {seconds, ""} <- value |> List.to_string() |> Integer.parse(),
         true <- seconds in 1..@max_retry_after_s do
      {:rate_limited, seconds}
    else
      _ -> {:error, "groq_rate_limited"}
    end
  end

  defp transport_error(reason) when reason in [:timeout, :etimedout], do: {:error, "groq_timeout"}

  defp transport_error({:failed_connect, details}) when is_list(details) do
    cond do
      Enum.any?(details, &tls_error?/1) -> {:error, "groq_tls_error"}
      Enum.any?(details, &timeout?/1) -> {:error, "groq_timeout"}
      true -> {:error, "groq_transport_error"}
    end
  end

  defp transport_error(reason) do
    if tls_error?(reason), do: {:error, "groq_tls_error"}, else: {:error, "groq_transport_error"}
  end

  defp tls_error?({:tls_alert, _}), do: true
  defp tls_error?({:options, {:cacertfile, _, _}}), do: true
  defp tls_error?({_, _, reason}), do: tls_error?(reason)
  defp tls_error?(_), do: false

  defp timeout?({_, _, reason}), do: reason in [:timeout, :etimedout]
  defp timeout?(_), do: false

  defp assistant(body) when is_binary(body) do
    case JSON.decode(body) do
      {:ok, %{"choices" => [%{"finish_reason" => "length"} | _]}} ->
        {:error, "groq_completion_truncated"}

      {:ok, %{"choices" => [%{"message" => %{"role" => "assistant"} = message} | _]}} ->
        assistant_message(Map.get(message, "content"), Map.get(message, "tool_calls"))

      _ ->
        {:error, "groq_invalid_response"}
    end
  end

  defp assistant(body) when is_list(body), do: assistant(IO.iodata_to_binary(body))
  defp assistant(_), do: {:error, "groq_invalid_response"}

  defp assistant_message(content, calls) when is_binary(content) and calls in [nil, []] do
    {:ok, %{"role" => "assistant", "content" => content}}
  end

  defp assistant_message(content, [_ | _] = calls) when is_binary(content) or is_nil(content) do
    with {:ok, calls} <- history_calls(calls, []) do
      {:ok, %{"role" => "assistant", "content" => content, "tool_calls" => calls}}
    end
  end

  defp assistant_message(_, _), do: {:error, "groq_invalid_response"}

  defp history_calls(
         [
           %{
             "id" => id,
             "type" => "function",
             "function" => %{"name" => name, "arguments" => args}
           }
           | rest
         ],
         acc
       )
       when is_binary(id) and byte_size(id) > 0 and is_binary(name) and byte_size(name) > 0 and
              is_binary(args) do
    call = %{
      "id" => id,
      "type" => "function",
      "function" => %{"name" => name, "arguments" => args}
    }

    history_calls(rest, [call | acc])
  end

  defp history_calls([], acc), do: {:ok, Enum.reverse(acc)}
  defp history_calls(_, _), do: {:error, "groq_invalid_response"}
end
