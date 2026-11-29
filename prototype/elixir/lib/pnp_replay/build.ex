defmodule PnpReplay.Build do
  @moduledoc false
  @prefix "Elixir.PnpReplay.BuildVersion."
  @limit 512 * 1024

  def command(file), do: ["-DwarningAsError=true", file]

  def install(_dir, "default", known), do: {:ok, "default", __MODULE__, known}

  def install(dir, file, known) do
    with {:ok, bytes} <- read_beam(file),
         digest = digest(bytes),
         {:ok, module, known} <- load(bytes, digest, known),
         :ok <- persist(Path.join(dir, digest <> ".beam"), bytes) do
      {:ok, digest, module, known}
    end
  end

  def restore(_dir, "default"), do: {__MODULE__, %{}}

  def restore(dir, digest) do
    {:ok, bytes} = read_beam(Path.join(dir, digest <> ".beam"))
    ^digest = digest(bytes)
    {:ok, module, known} = load(bytes, digest, %{})
    {module, known}
  end

  defp read_beam(file) do
    case File.lstat(file) do
      {:ok, %{type: :regular, size: size}} when size <= @limit -> File.read(file)
      _ -> {:error, "expected a regular BEAM file of at most #{@limit} bytes"}
    end
  end

  defp load(bytes, digest, known) do
    with info when is_list(info) <- :beam_lib.info(bytes),
         module when is_atom(module) <- Keyword.get(info, :module),
         true <- String.starts_with?(Atom.to_string(module), @prefix),
         {:ok, exports} <- :beam_lib.chunks(bytes, [:exports]),
         {^module, [exports: functions]} = exports,
         true <- {:command, 1} in functions do
      cond do
        known[module] == digest ->
          {:ok, module, known}

        :code.is_loaded(module) != false ->
          {:error, "handler module name is already loaded; use a new versioned name"}

        true ->
          case :code.load_binary(module, String.to_charlist(digest <> ".beam"), bytes) do
            {:module, ^module} -> {:ok, module, Map.put(known, module, digest)}
            {:error, reason} -> {:error, "cannot load handler: #{reason}"}
          end
      end
    else
      _ -> {:error, "handler must be a PnpReplay.BuildVersion module exporting command/1"}
    end
  end

  defp persist(path, bytes) do
    case File.write(path, bytes, [:binary, :exclusive, :sync]) do
      {:error, :eexist} -> if File.read(path) == {:ok, bytes}, do: :ok, else: {:error, :conflict}
      result -> result
    end
  end

  defp digest(bytes), do: Base.encode16(:crypto.hash(:sha256, bytes), case: :lower)
end
