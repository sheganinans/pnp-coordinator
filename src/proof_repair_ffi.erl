-module(proof_repair_ffi).
-export([evidence/3, step/3]).
-include_lib("kernel/include/file.hrl").

-define(MAX_FRAME, 4096).
-define(MAX_HELPER, 1024 * 1024).
-define(INFO, [raw, {time, posix}]).

evidence(Executable, Sha256, Request) ->
    gate(<<"exact authoritative rejection could not be confirmed">>, fun() ->
        true = is_binary(Request) andalso byte_size(Request) < ?MAX_FRAME,
        nomatch = binary:match(Request, [<<"\r">>, <<"\n">>]),
        Original = strict_json(Request),
        true = valid_request(Original),
        Receipt = run(Executable, Sha256, [], Request, 150,
                      ["HOME", "PYTHONPATH", "GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN"]),
        #{<<"kind">> := <<"check">>, <<"verdict">> := <<"REJECTED">>,
          <<"attempt">> := Attempt, <<"checker_base">> := Base,
          <<"workflow_blob">> := Workflow} = Receipt,
        true = positive(Attempt) andalso hex(Base, 40) andalso hex(Workflow, 40),
        Original = maps:without([<<"kind">>, <<"verdict">>, <<"attempt">>,
                                 <<"checker_base">>, <<"workflow_blob">>], Receipt)
    end).

step(Executable, Sha256, Gap) ->
    gate(<<"open desk step could not be confirmed">>, fun() ->
        true = valid_gap(Gap),
        Receipt = run(Executable, Sha256, ["step"], json:encode(#{<<"gap">> => Gap}), 9, []),
        #{<<"gap">> := Gap, <<"state">> := State} = Receipt,
        true = map_size(Receipt) =:= 2 andalso (State =:= <<"open">> orelse State =:= <<"leased">>)
    end).

gate(Error, Verify) ->
    try
        _ = Verify(),
        {ok, nil}
    catch
        _:_ -> {error, Error}
    end.

valid_request(#{<<"pr">> := Pr, <<"run">> := Run, <<"gap">> := Gap,
                <<"head">> := Head, <<"blob">> := Blob, <<"path">> := Path,
                <<"digest">> := Digest, <<"statement_sha256">> := Statement} = Request)
  when map_size(Request) =:= 8 ->
    positive(Pr) andalso positive(Run) andalso valid_gap(Gap) andalso
        hex(Head, 40) andalso hex(Blob, 40) andalso hex(Digest, 64) andalso hex(Statement, 64)
        andalso Path =:= <<"lean/PEqualNP/Outside/",
                           (binary:replace(Gap, <<"-">>, <<"_">>, [global]))/binary, ".lean">>;
valid_request(_) -> false.

positive(N) -> is_integer(N) andalso N > 0 andalso N < 1000000000000000000.
valid_gap(Gap) ->
    is_binary(Gap) andalso byte_size(Gap) < ?MAX_FRAME andalso
        re:run(Gap, <<"\\AL-[a-z0-9]+(?:-[a-z0-9]+)+\\z">>, [{capture, none}]) =:= match.
hex(Value, Size) ->
    is_binary(Value) andalso byte_size(Value) =:= Size andalso
        re:run(Value, <<"\\A[0-9a-f]+\\z">>, [{capture, none}]) =:= match.

strict_json(Body) ->
    {Object, nil, <<>>} = json:decode(Body, nil, #{
        object_start => fun(_) -> #{} end,
        object_push => fun(Key, Value, Map) ->
            false = maps:is_key(Key, Map),
            Map#{Key => Value}
        end,
        object_finish => fun(Map, Outer) -> {Map, Outer} end
    }),
    Object.

run(Executable, Sha256, Args, Request, Seconds, AllowEnv) ->
    ok = trusted(Executable, Sha256),
    Deadline = erlang:monotonic_time(millisecond) + (Seconds + 3) * 1000,
    Port = open_port({spawn_executable, timeout_executable()},
        [binary, eof, exit_status, stderr_to_stdout, {cd, "/"}, {env, environment(AllowEnv)},
         {args, ["--kill-after=1s", integer_to_list(Seconds) ++ "s", Executable | Args]}]),
    try
        true = erlang:port_command(Port, [Request, <<"\n">>], [nosuspend]),
        Line = collect(Port, Deadline, 0, [], false, false),
        [Body, <<>>] = binary:split(Line, <<"\n">>, [global]),
        nomatch = binary:match(Body, <<"\r">>),
        strict_json(Body)
    after
        catch port_close(Port)
    end.

%% Fixed system coreutils; never consult an executable path supplied by a worker.
timeout_executable() ->
    case filelib:is_regular("/run/current-system/sw/bin/timeout") of
        true -> "/run/current-system/sw/bin/timeout";
        false -> "/usr/bin/timeout"
    end.

environment(Allow) ->
    Base = #{"PATH" => os:getenv("PATH", "/usr/bin:/bin"), "LC_ALL" => "C.UTF-8",
             "HOME" => "/nonexistent", "PYTHONSAFEPATH" => "1", "PYTHONDONTWRITEBYTECODE" => "1",
             "PYTHONNOUSERSITE" => "1"},
    Settings = maps:merge(Base, maps:from_list([{K, V} || K <- Allow, (V = os:getenv(K)) =/= false])),
    maps:to_list(Settings) ++
        [{K, false} || Var <- os:getenv(), K <- [hd(string:split(Var, "=", leading))],
                       not maps:is_key(K, Settings)].

trusted(<<"/", Rel/binary>> = Path, Expected) ->
    true = hex(Expected, 64),
    Parts = binary:split(Rel, <<"/">>, [global]),
    true = lists:all(fun(Part) ->
        Part =/= <<>> andalso Part =/= <<".">> andalso Part =/= <<"..">>
            andalso binary:match(Part, <<0>>) =:= nomatch
    end, Parts),
    {ok, Status} = file:read_file(<<"/proc/self/status">>),
    [_, Uids] = binary:split(Status, <<"\nUid:\t">>),
    [_, Effective | _] = binary:split(Uids, <<"\t">>, [global]),
    Uid = binary_to_integer(Effective),
    ok = directories(<<"/">>, Parts, Uid),
    {ok, #file_info{type = regular, mode = Mode, uid = Uid, links = 1, size = Size} = Entry} =
        file:read_link_info(Path, ?INFO),
    true = Mode band 8#7777 =:= 8#500 andalso Size > 0 andalso Size =< ?MAX_HELPER,
    {ok, File} = file:open(Path, [raw, binary, read]),
    try
        {ok, Opened} = file:read_file_info(File, [{time, posix}]),
        true = same_file(Entry, Opened),
        {ok, Bytes} = file:read(File, Size + 1),
        Size = byte_size(Bytes),
        eof = file:read(File, 1),
        Expected = proof_os_ffi:sha256(Bytes),
        {ok, After} = file:read_link_info(Path, ?INFO),
        true = same_file(Opened, After),
        ok
    after
        file:close(File)
    end.

directories(Path, [_], Uid) ->
    {ok, #file_info{type = directory, uid = Uid, mode = Mode}} = file:read_link_info(Path, ?INFO),
    true = Mode band 8#7777 =:= 8#700,
    ok;
directories(Path, [Part | Rest], Uid) ->
    {ok, #file_info{type = directory, uid = Owner, mode = Mode}} = file:read_link_info(Path, ?INFO),
    true = (Owner =:= 0 orelse Owner =:= Uid) andalso Mode band 8#022 =:= 0,
    directories(filename:join(Path, Part), Rest, Uid).

same_file(#file_info{type = regular, uid = Uid, gid = Gid, mode = Mode, links = 1,
                     size = Size, inode = Inode, major_device = Major, minor_device = Minor,
                     mtime = Mtime, ctime = Ctime},
          #file_info{type = regular, uid = Uid, gid = Gid, mode = Mode, links = 1,
                     size = Size, inode = Inode, major_device = Major, minor_device = Minor,
                     mtime = Mtime, ctime = Ctime}) -> true;
same_file(_, _) -> false.

collect(_, _, _, Chunks, true, true) -> iolist_to_binary(lists:reverse(Chunks));
collect(Port, Deadline, Size, Chunks, Eof, Exited) ->
    receive
        {Port, {data, Bytes}} when Size + byte_size(Bytes) =< ?MAX_FRAME ->
            collect(Port, Deadline, Size + byte_size(Bytes), [Bytes | Chunks], Eof, Exited);
        {Port, {data, _}} -> error(oversized_output);
        {Port, eof} -> collect(Port, Deadline, Size, Chunks, true, Exited);
        {Port, {exit_status, 0}} -> collect(Port, Deadline, Size, Chunks, Eof, true);
        {Port, {exit_status, _}} -> error(helper_failed)
    after max(0, Deadline - erlang:monotonic_time(millisecond)) -> error(helper_timeout)
    end.
