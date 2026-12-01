{
  security.sudo.extraRules = [
    {
      users = [ "ace" ];
      runAs = "root:root";
      commands = [
        {
          command = "/usr/local/libexec/pnp-prepare-generation-scratch ^[A-Za-z0-9][A-Za-z0-9._-]*$";
          options = [ "NOPASSWD" "NOSETENV" ];
        }
      ];
    }
  ];
}
