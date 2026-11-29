defmodule PnpReplay.BuildVersion.JsonDiagnostics do
  def command(file), do: ["-DwarningAsError=true", "--json", file]
end
