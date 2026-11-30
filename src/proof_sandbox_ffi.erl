-module(proof_sandbox_ffi).
-export([execute/5, monotonic_ms/0, is_directory/1, is_regular/1,
         exists/1, list_directory/1, system_executable/1]).

monotonic_ms() -> erlang:monotonic_time(millisecond).
is_directory(Path) -> filelib:is_dir(Path).
is_regular(Path) -> filelib:is_regular(Path).
exists(Path) ->
    case file:read_link_info(Path) of
        {ok, _} -> true;
        {error, enoent} -> false;
        {error, enotdir} -> false;
        {error, _} -> true
    end.
list_directory(Path) ->
    case file:list_dir(Path) of
        {ok, Names} -> {ok, lists:sort([unicode:characters_to_binary(N) || N <- Names])};
        {error, _} -> {error, nil}
    end.

system_executable(Name) ->
    Prefix = "/usr/bin:/bin:/run/current-system/sw/bin",
    Path = case os:getenv("USER") of
        User when is_list(User), User =/= "", User =/= ".", User =/= ".." ->
            case filename:basename(User) =:= User andalso not lists:member($:, User) of
                true -> Prefix ++ ":/etc/profiles/per-user/" ++ User ++ "/bin";
                false -> Prefix
            end;
        _ -> Prefix
    end,
    case os:find_executable(binary_to_list(Name), Path) of
        false -> {error, nil};
        File -> {ok, unicode:characters_to_binary(File)}
    end.

execute(Wall, Limit, AddressMiB, Args, FaultStatus) ->
    case executables() of
        {ok, Driver, Bubblewrap} ->
            PortArgs = [Bubblewrap, integer_to_binary(Wall), integer_to_binary(Limit),
                        integer_to_binary(AddressMiB) | Args],
            try open_port({spawn_executable, Driver},
                          [binary, use_stdio, exit_status, hide,
                           {cd, "/"}, {args, PortArgs}]) of
                Port ->
                    try collect(Port, Limit + 15, monotonic_ms() + Wall + 5000, [], FaultStatus)
                    after catch erlang:port_close(Port)
                    end
            catch
                error:_ -> fault(FaultStatus, <<"sandbox: could not start the native driver\n">>)
            end;
        {error, Message} -> fault(FaultStatus, Message)
    end.

executables() ->
    case trusted_path("PNP_SANDBOX_DRIVER", filename:absname(".workdir/proof-sandbox-driver")) of
        {ok, Driver} ->
            Default = case system_executable(<<"bwrap">>) of
                {ok, Path} -> Path;
                {error, _} -> ""
            end,
            case trusted_path("PNP_BWRAP", Default) of
                {ok, Bubblewrap} -> {ok, Driver, Bubblewrap};
                error -> {error, <<"sandbox: install Bubblewrap or set PNP_BWRAP to its absolute executable\n">>}
            end;
        error -> {error, <<"sandbox: compile tools/proof_sandbox_driver.c or set PNP_SANDBOX_DRIVER\n">>}
    end.

trusted_path(Key, Default) ->
    Path = case os:getenv(Key) of false -> Default; Value -> Value end,
    case filename:pathtype(Path) =:= absolute andalso filelib:is_regular(Path) of
        true -> {ok, unicode:characters_to_binary(Path)};
        false -> error
    end.

collect(Port, Remaining, Deadline, Chunks, FaultStatus) ->
    receive
        {Port, {data, Data}} when byte_size(Data) =< Remaining ->
            collect(Port, Remaining - byte_size(Data), Deadline, [Data | Chunks], FaultStatus);
        {Port, {data, _}} -> fault(FaultStatus, <<"sandbox: oversized driver response\n">>);
        {Port, {exit_status, 0}} -> decode(iolist_to_binary(lists:reverse(Chunks)), FaultStatus);
        {Port, {exit_status, _}} -> fault(FaultStatus, <<"sandbox: native driver failed\n">>)
    after max(0, Deadline - monotonic_ms()) ->
        fault(FaultStatus, <<"sandbox: native driver did not complete cleanup\n">>)
    end.

fault(Status, Message) -> {1, Status, 0, 0, Message, <<>>}.

decode(<<Reason, Status, Phase, Peak:64, Split:32, Output/binary>>, _)
  when Reason =< 4, Phase =< 2, Split =< byte_size(Output) ->
    case Phase of
        2 ->
            <<Build:Split/binary, Check/binary>> = Output,
            {Reason, Status, Phase, Peak, text(Build), text(Check)};
        _ -> {Reason, Status, Phase, Peak, text(Output), <<>>}
    end;
decode(_, FaultStatus) -> fault(FaultStatus, <<"sandbox: invalid native driver response\n">>).

%% Preserve Lean's UTF-8 diagnostic text. Replace invalid bytes and strip
%% terminal control effects; neither Lean nor Shell output is trusted text.
text(Data) ->
    binary:replace(utf8(Data, []), control_bytes(), <<"?">>, [global]).

utf8(Data, Acc) ->
    case unicode:characters_to_binary(Data, utf8, utf8) of
        {error, Good, <<_, Rest/binary>>} -> utf8(Rest, [<<"�"/utf8>>, Good | Acc]);
        {incomplete, Good, _} -> iolist_to_binary(lists:reverse([<<"�"/utf8>>, Good | Acc]));
        Good -> iolist_to_binary(lists:reverse([Good | Acc]))
    end.

control_bytes() -> [<<N>> || N <- lists:seq(0, 31), N =/= 9, N =/= 10, N =/= 13] ++ [<<127>>].
