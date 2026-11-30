-module(proof_os_ffi).
-export([listen/2, request/2, intake_request/2, millis/0, monotonic_ms/0, sleep/1, args/0, env/1,
         mkdir_private/1, read/1, read_private/2, trim_json_space/1,
         check_private_tree/1, mkdir_fresh_private/1, frozen_sha256/1,
         write/2, freeze/3, sha256/1]).
-include_lib("kernel/include/file.hrl").

-define(FRAME_LIMIT, (4 * 1024 * 1024)).
-define(FILE_LIMIT, (4 * 1024 * 1024)).
-define(CANDIDATE_LIMIT, (512 * 1024)).
-define(CONNECT_MS, 5000).
-define(IO_MS, 10000).
-define(REPLY_MS, 60000).
-define(FREEZE_MS, 30000).
-define(INFO_OPTS, [raw, {time, posix}]).

millis() -> erlang:system_time(millisecond).
monotonic_ms() -> erlang:monotonic_time(millisecond).
sleep(Ms) -> timer:sleep(max(0, Ms)), nil.
args() -> [unicode:characters_to_binary(Arg) || Arg <- init:get_plain_arguments()].

% Environment APIs take a Unicode character list, not UTF-8 bytes.
env(Name) ->
    try os:getenv(unicode:characters_to_list(Name)) of
        false -> {error, nil};
        Text ->
            case unicode:characters_to_binary(Text) of
                Value when is_binary(Value) -> {ok, Value};
                _ -> {error, nil}
            end
    catch
        error:badarg -> {error, nil}
    end.

sha256(Data) -> binary:encode_hex(crypto:hash(sha256, Data), lowercase).

listen(Path, Handler) ->
    Result = maybe
        {ok, SocketPath, _Uid} ?= private_socket_path(Path),
        {ok, Listener} ?= socket:open(local, stream, default),
        try
            maybe
                ok ?= socket:bind(Listener, address(SocketPath)),
                ok ?= file:change_mode(SocketPath, 8#600),
                ok ?= socket:listen(Listener, 32),
                accept(Listener, Handler)
            end
        after
            socket:close(Listener)
        end
    end,
    result(<<"listen">>, Result).

accept(Listener, Handler) ->
    case socket:accept(Listener) of
        {ok, Conn} ->
            Worker = spawn(fun() ->
                receive
                    {serve, Conn} -> serve(Conn, Handler)
                after ?CONNECT_MS ->
                    ok
                end
            end),
            case socket:setopt(Conn, otp, controlling_process, Worker) of
                ok -> Worker ! {serve, Conn};
                {error, _} ->
                    exit(Worker, kill),
                    socket:close(Conn)
            end,
            accept(Listener, Handler);
        {error, closed} -> ok;
        {error, _} = Error -> Error
    end.

serve(Conn, Handler) ->
    try
        case recv_frame(Conn, ?IO_MS) of
            {ok, Message} -> send_frame(Conn, Handler(Message));
            {error, _} -> ok
        end
    catch
        % Handler failures affect only this connection. Do not log the payload
        % or exception: both can contain private inputs.
        _:_ -> ok
    after
        socket:close(Conn)
    end.

request(Path, Message) ->
    request(Path, Message, fun(Conn, Addr) ->
        maybe
            ok ?= socket:connect(Conn, Addr, ?CONNECT_MS),
            ok ?= send_frame(Conn, Message),
            recv_frame(Conn, ?REPLY_MS)
        end
    end).

%% Desk owner control cannot wait behind an unresponsive generation.
intake_request(Path, Message) ->
    Deadline = monotonic_ms() + 2000,
    request(Path, Message, fun(Conn, Addr) ->
        maybe
            ok ?= socket:connect(Conn, Addr, remaining(Deadline)),
            ok ?= send_frame(Conn, Message, Deadline),
            recv_frame(Conn, remaining(Deadline))
        end
    end).

request(Path, Message, Exchange) ->
    Result = maybe
        ok ?= check_frame_size(Message),
        {ok, SocketPath, Uid} ?= private_socket_path(Path),
        ok ?= private_node(SocketPath, Uid, 8#140000, 8#600),
        {ok, Conn} ?= socket:open(local, stream, default),
        try
            Exchange(Conn, address(SocketPath))
        after
            socket:close(Conn)
        end
    end,
    result(<<"request">>, Result).

address(Path) -> #{family => local, path => Path}.

private_socket_path(Path) ->
    maybe
        {ok, Abs} ?= absolute_path(Path),
        ok ?= socket_path_length(Abs),
        {ok, Uid} ?= effective_uid(),
        ok ?= private_node(filename:dirname(Abs), Uid, 8#040000, 8#700),
        {ok, Abs, Uid}
    end.

socket_path_length(Path) when byte_size(Path) =< 107 -> ok;
socket_path_length(_) -> {error, socket_path_too_long}.

check_frame_size(Message) when byte_size(Message) =< ?FRAME_LIMIT -> ok;
check_frame_size(_) -> {error, frame_too_large}.

send_frame(Conn, Message) ->
    send_frame(Conn, Message, monotonic_ms() + ?IO_MS).

send_frame(Conn, Message, Deadline) ->
    case check_frame_size(Message) of
        ok ->
            Size = byte_size(Message),
            send_iov(Conn, [<<Size:32/big>>, Message], Deadline);
        {error, _} = Error -> Error
    end.

send_iov(Conn, Iov, Deadline) ->
    case socket:sendmsg(Conn, #{iov => Iov}, [], remaining(Deadline)) of
        ok -> ok;
        {ok, []} -> ok;
        {ok, Rest} ->
            case remaining(Deadline) of
                0 -> {error, timeout};
                _ -> send_iov(Conn, Rest, Deadline)
            end;
        {error, _} = Error -> Error
    end.

recv_frame(Conn, Timeout) ->
    Deadline = monotonic_ms() + Timeout,
    case socket:recv(Conn, 4, Timeout) of
        {ok, <<0:32>>} -> {ok, <<>>};
        {ok, <<Size:32/big>>} when Size =< ?FRAME_LIMIT ->
            case socket:recv(Conn, Size, remaining(Deadline)) of
                {ok, Data} when byte_size(Data) =:= Size -> utf8(Data);
                {ok, _} -> {error, incomplete_frame};
                {error, _} = Error -> Error
            end;
        {ok, <<_:32>>} -> {error, frame_too_large};
        {ok, _} -> {error, incomplete_frame};
        {error, _} = Error -> Error
    end.

remaining(Deadline) -> max(0, Deadline - monotonic_ms()).

mkdir_private(Path) ->
    Result = maybe
        {ok, _} ?= ensure_private_dir(Path),
        ok
    end,
    result(<<"mkdir_private">>, Result).

ensure_private_dir(Path) ->
    maybe
        {ok, Abs} ?= absolute_path(Path),
        {ok, Uid} ?= effective_uid(),
        ok ?= ensure_private_dir(Abs, Uid),
        {ok, Abs}
    end.

ensure_private_dir(Abs, Uid) ->
    case private_node(Abs, Uid, 8#040000, 8#700) of
        {error, enoent} ->
            maybe
                ok ?= filelib:ensure_dir(Abs),
                case file:make_dir(Abs) of
                    ok -> file:change_mode(Abs, 8#700);
                    {error, eexist} -> private_node(Abs, Uid, 8#040000, 8#700);
                    {error, _} = Error -> Error
                end
            end;
        Result -> Result
    end.

%% Repair paths are canonical and must not pass through symlinks or
%% directories where a different unprivileged UID could replace an entry.
check_private_tree(Path) ->
    Result = maybe
        {ok, Uid} ?= effective_uid(),
        ok ?= private_tree(Path, Uid)
    end,
    result(<<"private repair directory">>, Result).

mkdir_fresh_private(Path) ->
    Result = maybe
        ok ?= canonical_repair_path(Path),
        {ok, Uid} ?= effective_uid(),
        ok ?= private_tree(filename:dirname(Path), Uid),
        ok ?= file:make_dir(Path),
        ok ?= file:change_mode(Path, 8#700),
        ok ?= private_node(Path, Uid, 8#040000, 8#700)
    end,
    result(<<"fresh private repair directory">>, Result).

private_tree(Path, Uid) ->
    maybe
        ok ?= canonical_repair_path(Path),
        ok ?= trusted_ancestors(filename:dirname(Path), Uid),
        ok ?= private_node(Path, Uid, 8#040000, 8#700)
    end.

canonical_repair_path(<<"/", Rest/binary>>) when byte_size(Rest) < 4095 ->
    Valid = binary:match(Rest, [<<0>>, <<"\n">>]) =:= nomatch andalso
        lists:all(fun(P) -> P =/= <<>> andalso P =/= <<".">> andalso P =/= <<"..">> end,
                  binary:split(Rest, <<"/">>, [global])),
    case Valid of true -> ok; false -> {error, invalid_path} end;
canonical_repair_path(_) -> {error, invalid_path}.

trusted_ancestors(<<"/">> = Root, Uid) ->
    trusted_directory(Root, Uid);
trusted_ancestors(Path, Uid) ->
    maybe
        ok ?= trusted_ancestors(filename:dirname(Path), Uid),
        ok ?= trusted_directory(Path, Uid)
    end.

trusted_directory(Path, Uid) ->
    case file:read_link_info(Path, ?INFO_OPTS) of
        {ok, #file_info{type = directory, uid = Owner, mode = Mode}}
          when (Owner =:= Uid orelse Owner =:= 0),
               (Mode band 8#022 =:= 0 orelse Mode band 8#1000 =/= 0) -> ok;
        {ok, _} -> {error, untrusted_ancestor};
        {error, _} = Error -> Error
    end.

private_node(Path, Uid, Type, Perms) ->
    case file:read_link_info(Path, ?INFO_OPTS) of
        {ok, #file_info{uid = Uid, mode = Mode}}
          when Mode band 8#170000 =:= Type, Mode band 8#7777 =:= Perms -> ok;
        {ok, _} -> {error, not_owner_private};
        {error, _} = Error -> Error
    end.

% Linux procfs supplies the effective UID even for a non-dumpable node.
effective_uid() ->
    case file:read_file(<<"/proc/self/status">>) of
        {ok, Status} ->
            case binary:split(Status, <<"\nUid:\t">>) of
                [_, Uids] ->
                    case binary:split(Uids, <<"\t">>) of
                        [_, Tail] ->
                            case binary:split(Tail, <<"\t">>) of
                                [Effective, _] -> {ok, binary_to_integer(Effective)};
                                _ -> {error, effective_uid_unavailable}
                            end;
                        _ -> {error, effective_uid_unavailable}
                    end;
                _ -> {error, effective_uid_unavailable}
            end;
        {error, _} -> {error, effective_uid_unavailable}
    end.

read(Path) ->
    Result = maybe
        {ok, Abs} ?= absolute_path(Path),
        {ok, #file_info{type = regular}} ?= file:read_link_info(Abs, ?INFO_OPTS),
        {ok, File} ?= file:open(Abs, [raw, read, binary]),
        try read_trusted_file(File) after file:close(File) end
    else
        {ok, _} -> {error, not_regular};
        {error, _} = Error -> Error
    end,
    result(<<"read">>, Result).

%% An envelope or receipt may have JSON whitespace around the object.
trim_json_space(Text) -> string:trim(Text, both, [$\s, $\t, $\n, $\r, "\r\n"]).

%% Same-host owner provenance, not remote authentication. Read no content
%% until the private non-symlink entry and opened descriptor match.
read_private(Path, Limit) when Limit > 0, Limit =< ?FILE_LIMIT ->
    Result = maybe
        {ok, Abs} ?= absolute_path(Path),
        {ok, Uid} ?= effective_uid(),
        Dir = filename:dirname(Abs),
        ok ?= private_node(Dir, Uid, 8#040000, 8#700),
        {ok, Before} ?= private_regular(Abs, Uid),
        {ok, File} ?= file:open(Abs, [raw, read, binary]),
        try
            maybe
                {ok, Opened} ?= file:read_file_info(File, [{time, posix}]),
                true ?= same_entry(Before, Opened),
                ok ?= private_node(Dir, Uid, 8#040000, 8#700),
                {ok, After} ?= private_regular(Abs, Uid),
                true ?= same_entry(Opened, After),
                read_regular(File, Opened#file_info.size, Limit)
            else
                false -> {error, file_changed};
                {error, _} = Error -> Error
            end
        after
            file:close(File)
        end
    end,
    result(<<"read private transfer">>, Result).

frozen_sha256(Path) ->
    Result = maybe
        ok ?= canonical_repair_path(Path),
        {ok, Uid} ?= effective_uid(),
        ok ?= private_tree(filename:dirname(Path), Uid),
        {ok, Before} ?= private_regular(Path, Uid, 8#400),
        {ok, File} ?= file:open(Path, [raw, read, binary]),
        try
            maybe
                {ok, Opened} ?= file:read_file_info(File, [{time, posix}]),
                true ?= same_entry(Before, Opened),
                {ok, Bytes} ?= read_regular_bytes(File, Opened#file_info.size, ?CANDIDATE_LIMIT),
                {ok, After} ?= private_regular(Path, Uid, 8#400),
                true ?= same_entry(Opened, After),
                {ok, sha256(Bytes)}
            else
                false -> {error, file_changed};
                {error, _} = Error -> Error
            end
        after
            file:close(File)
        end
    end,
    result(<<"read frozen repair candidate">>, Result).

private_regular(Path, Uid) ->
    private_regular(Path, Uid, 8#600).

private_regular(Path, Uid, Perms) ->
    case file:read_link_info(Path, ?INFO_OPTS) of
        {ok, #file_info{type = regular, uid = Uid, mode = Mode} = Info}
          when Mode band 8#7777 =:= Perms -> {ok, Info};
        {ok, _} -> {error, not_owner_private};
        {error, _} = Error -> Error
    end.

same_entry(#file_info{type = regular, uid = Uid, mode = Mode,
                      inode = Inode, major_device = Major, minor_device = Minor},
           #file_info{type = regular, uid = Uid, mode = Mode,
                      inode = Inode, major_device = Major, minor_device = Minor}) -> true;
same_entry(_, _) -> false.

read_trusted_file(File) ->
    case file:read_file_info(File, [{time, posix}]) of
        {ok, #file_info{type = regular, size = Size}} -> read_regular(File, Size, ?FILE_LIMIT);
        {ok, _} -> {error, not_regular};
        {error, _} = Error -> Error
    end.

read_regular(File, Size, Limit) ->
    maybe
        {ok, Data} ?= read_regular_bytes(File, Size, Limit),
        utf8(Data)
    end.

read_regular_bytes(File, Size, Limit) when Size =< Limit ->
    case file:read(File, Size + 1) of
        eof when Size =:= 0 -> {ok, <<>>};
        {ok, Data} when byte_size(Data) =:= Size -> {ok, Data};
        eof -> {error, file_changed};
        {ok, _} -> {error, file_changed};
        {error, _} = Error -> Error
    end;
read_regular_bytes(_, _, _) -> {error, file_too_large}.

write(Path, Data) when byte_size(Data) =< ?FILE_LIMIT ->
    Result = maybe
        {ok, Abs} ?= absolute_path(Path),
        ok ?= regular_or_missing(Abs),
        Temp = temp_path(filename:dirname(Abs)),
        publish(Temp, Abs, Data, 8#600, fun file:rename/2)
    end,
    result(<<"write">>, Result);
write(_, _) -> result(<<"write">>, {error, file_too_large}).

regular_or_missing(Path) ->
    case file:read_link_info(Path, ?INFO_OPTS) of
        {ok, #file_info{type = regular}} -> ok;
        {ok, _} -> {error, not_regular};
        {error, enoent} -> ok;
        {error, _} = Error -> Error
    end.

freeze(Scratch, Name, OutputDir) ->
    Result = maybe
        ok ?= basename_only(Name),
        {ok, AbsScratch} ?= absolute_path(Scratch),
        {ok, Data} ?= read_candidate(AbsScratch, Name),
        {ok, AbsOutput} ?= ensure_private_dir(OutputDir),
        Id = unique_id(),
        % The output directory identifies the attempt; retain the bound basename.
        Final = filename:join(AbsOutput, Name),
        Temp = filename:join(AbsOutput, <<".proof-", Id/binary, ".tmp">>),
        % Linking the synced temporary inode fails if Final already exists;
        % unlike rename, this never replaces a published candidate.
        ok ?= publish(Temp, Final, Data, 8#400, fun file:make_link/2),
        {ok, {Final, sha256(Data)}}
    end,
    result(<<"freeze">>, Result).

basename_only(<<>>) -> {error, invalid_basename};
basename_only(<<".">>) -> {error, invalid_basename};
basename_only(<<"..">>) -> {error, invalid_basename};
basename_only(Name) ->
    case binary:match(Name, [<<"/">>, <<0>>]) of
        nomatch -> ok;
        _ -> {error, invalid_basename}
    end.

read_candidate(Scratch, Name) ->
    case env(<<"PROOF_FREEZE_BIN">>) of
        {ok, <<"/", _/binary>> = Bin} ->
            try open_port({spawn_executable, Bin}, [in, binary, eof, exit_status,
                                                    {args, [Scratch, Name]}]) of
                Port ->
                    try collect_candidate(Port, monotonic_ms() + ?FREEZE_MS, 0, [], false, false)
                    after
                        % With eof the port remains open until explicitly closed.
                        catch port_close(Port)
                    end
            catch
                error:_ -> {error, freeze_helper_unavailable}
            end;
        _ -> {error, freeze_helper_not_configured}
    end.

collect_candidate(_, _, _, Chunks, true, true) ->
    {ok, iolist_to_binary(lists:reverse(Chunks))};
collect_candidate(Port, Deadline, Count, Chunks, Eof, Exited) ->
    receive
        {Port, {data, Bytes}} when Count + byte_size(Bytes) =< ?CANDIDATE_LIMIT ->
            collect_candidate(Port, Deadline, Count + byte_size(Bytes), [Bytes | Chunks], Eof, Exited);
        {Port, {data, _}} -> {error, candidate_too_large};
        {Port, eof} -> collect_candidate(Port, Deadline, Count, Chunks, true, Exited);
        {Port, {exit_status, 0}} -> collect_candidate(Port, Deadline, Count, Chunks, Eof, true);
        {Port, {exit_status, Status}} -> {error, candidate_error(Status)}
    after remaining(Deadline) ->
        {error, freeze_timeout}
    end.

candidate_error(2) -> invalid_basename;
candidate_error(3) -> scratch_unavailable;
candidate_error(4) -> candidate_not_regular_or_missing;
candidate_error(5) -> candidate_too_large;
candidate_error(6) -> candidate_read_failed;
candidate_error(7) -> candidate_transfer_failed;
candidate_error(_) -> freeze_helper_failed.

publish(Temp, Final, Data, Mode, Commit) ->
    case file:open(Temp, [raw, write, binary, exclusive]) of
        {ok, File} ->
            try
                Written = try
                    maybe
                        ok ?= file:change_mode(Temp, Mode),
                        ok ?= file:write(File, Data),
                        file:sync(File)
                    end
                after
                    file:close(File)
                end,
                case Written of
                    ok -> Commit(Temp, Final);
                    {error, _} = Error -> Error
                end
            after
                file:delete(Temp)
            end;
        {error, _} = Error -> Error
    end.

unique_id() -> binary:encode_hex(crypto:strong_rand_bytes(16), lowercase).

temp_path(Directory) ->
    Id = unique_id(),
    filename:join(Directory, <<".proof-", Id/binary, ".tmp">>).

absolute_path(<<>>) -> {error, invalid_path};
absolute_path(Path) ->
    case binary:match(Path, <<0>>) of
        nomatch when binary_part(Path, 0, 1) =:= <<"/">> ->
            {ok, filename:absname(Path, <<"/">>)};
        nomatch -> {ok, filename:absname(Path)};
        _ -> {error, invalid_path}
    end.

utf8(Data) ->
    case unicode:characters_to_binary(Data, utf8, utf8) of
        Text when is_binary(Text) -> {ok, Text};
        _ -> {error, invalid_utf8}
    end.

result(_, ok) -> {ok, nil};
result(_, {ok, _} = Success) -> Success;
result(Action, {error, Reason}) ->
    % Some socket errors carry the partially received/sent bytes alongside
    % the errno. Never include those bytes in operator-facing errors.
    Code = atom_to_binary(error_code(Reason), utf8),
    {error, <<Action/binary, ": ", Code/binary>>}.

error_code(Reason) when is_atom(Reason) -> Reason;
error_code({Reason, _}) when is_atom(Reason) -> Reason;
error_code(_) -> failed.
