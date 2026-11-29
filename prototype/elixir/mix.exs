defmodule PnpReplay.MixProject do
  use Mix.Project

  def project do
    [
      app: :pnp_replay,
      version: "0.1.0",
      elixir: "~> 1.18",
      escript: [main_module: PnpReplay.CLI, name: "pnp-replay-core"],
      deps: []
    ]
  end

  def application do
    [extra_applications: [:crypto, :inets, :ssl]]
  end
end
