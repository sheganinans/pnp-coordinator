-module(proof_sandbox_ffi).
-export([execute/5, execute_captured/4, read_captured/6, monotonic_ms/0, is_directory/1, is_regular/1,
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
                    try
                        case collect(Port, Limit + 15, monotonic_ms() + Wall + 5000, []) of
                            {ok, Frame} -> decode(Frame, FaultStatus);
                            {error, Message} -> fault(FaultStatus, Message)
                        end
                    after catch erlang:port_close(Port)
                    end
            catch
                error:_ -> fault(FaultStatus, <<"sandbox: could not start the native driver\n">>)
            end;
        {error, Message} -> fault(FaultStatus, Message)
    end.

execute_captured(Wall, AddressMiB, [<<"run">> | Args], Path) ->
    case executables() of
        {ok, Driver, Bubblewrap} ->
            PortArgs = [Bubblewrap, integer_to_binary(Wall), <<"1">>, integer_to_binary(AddressMiB),
                        <<"run-captured">>, Path | Args],
            case capture_port(Driver, PortArgs, 50 * 1024 + 512 + 40, Wall + 5000) of
                {ok, <<"PNPC1", 0, Reason, Status, Peak:64, Bytes:64, Lines:64, Retained:64, Output/binary>>}
                  when (Reason =< 2 orelse Reason =:= 4), Lines =< Bytes, Retained =< Bytes,
                       Retained =< 16 * 1024 * 1024 ->
                    {ok, {Reason, Status, Peak, Bytes, Lines, Retained, Output}};
                {ok, <<"PNPC1", 1, Message/binary>>} -> {error, text(Message)};
                {ok, _} -> {error, <<"sandbox: invalid indexed capture response; command completion is unknown\n">>};
                {error, Message} -> {error, <<Message/binary, "Command completion is unknown.\n">>}
            end;
        {error, _} = Error -> Error
    end;
execute_captured(_, _, _, _) ->
    {error, <<"sandbox: indexed capture only accepts normal run plans\n">>}.

read_captured(Path, Start, Count, Tail, Raw, Offset)
  when is_integer(Start), Start >= 0, Start =< 16#7fffffffffffffff - 200,
       is_integer(Count), Count >= 1, Count =< 200,
       is_boolean(Tail), is_boolean(Raw),
       is_integer(Offset), Offset >= 0, Offset =< 16#7fffffffffffffff,
       (Tail =:= (Start =:= 0)),
       (not Raw orelse (not Tail andalso Count =:= 1)), (Raw orelse Offset =:= 0) ->
    case driver_executable() of
        {ok, Driver} ->
            Args = [<<"read-captured">>, Path, integer_to_binary(Start), integer_to_binary(Count),
                    bool_arg(Tail), bool_arg(Raw), integer_to_binary(Offset)],
            case capture_port(Driver, Args, 880 + 6, 5000) of
                {ok, <<"PNPR1", 0, Output/binary>>} -> {ok, Output};
                {ok, <<"PNPR1", 1, Message/binary>>} -> {error, text(Message)};
                {ok, _} -> {error, <<"sandbox: invalid output artifact reader response\n">>};
                {error, _} = Error -> Error
            end;
        error -> {error, <<"sandbox: native output artifact reader is unavailable\n">>}
    end;
read_captured(_, _, _, _, _, _) ->
    {error, <<"sandbox: invalid output page coordinates\n">>}.

bool_arg(true) -> <<"1">>;
bool_arg(false) -> <<"0">>.

capture_port(Driver, Args, Limit, Wall) ->
    try open_port({spawn_executable, Driver},
                  [binary, use_stdio, exit_status, hide, {cd, "/"}, {args, Args}]) of
        Port ->
            try collect(Port, Limit, monotonic_ms() + Wall, [])
            after catch erlang:port_close(Port)
            end
    catch
        error:_ -> {error, <<"sandbox: could not start the native driver\n">>}
    end.

executables() ->
    case driver_executable() of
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

driver_executable() ->
    trusted_path("PNP_SANDBOX_DRIVER", filename:absname(".workdir/proof-sandbox-driver")).

trusted_path(Key, Default) ->
    Path = case os:getenv(Key) of false -> Default; Value -> Value end,
    case filename:pathtype(Path) =:= absolute andalso filelib:is_regular(Path) of
        true -> {ok, unicode:characters_to_binary(Path)};
        false -> error
    end.

collect(Port, Remaining, Deadline, Chunks) ->
    receive
        {Port, {data, Data}} when byte_size(Data) =< Remaining ->
            collect(Port, Remaining - byte_size(Data), Deadline, [Data | Chunks]);
        {Port, {data, _}} -> {error, <<"sandbox: oversized driver response\n">>};
        {Port, {exit_status, 0}} -> {ok, iolist_to_binary(lists:reverse(Chunks))};
        {Port, {exit_status, _}} -> {error, <<"sandbox: native driver failed\n">>}
    after max(0, Deadline - monotonic_ms()) ->
        {error, <<"sandbox: native driver did not complete cleanup\n">>}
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
