-module(proof_build_scratch_ffi).
-export([prepare/2, remove/2]).
-include_lib("kernel/include/file.hrl").

-define(MARKER, <<".pnp-build-output">>).
-define(STAMP, <<"pnp-build-output-v1\n">>).
-define(EXPORTS, [<<"result.olean">>, <<"result.olean.server">>, <<"result.olean.private">>]).

%% Only this adapter writes directory entries. Bubblewrap mounts the directory
%% read-only and overlays fixed regular-file binds, never a writable directory.
%% Trusted ownership of each path component prevents other users from
%% replacing it between checks and use. Workers only see the fixed mounts.
prepare(Root, Agent) when is_integer(Agent), Agent > 0 ->
    as_result(maybe
        {ok, Build, Uid} ?= build_root(Root, true),
        Dir = filename:join(Build, integer_to_binary(Agent)),
        ok ?= ensure_generated(Dir, Uid),
        ok ?= check_exports(Dir, Uid, ?EXPORTS),
        ok ?= clear_exports(Dir, ?EXPORTS),
        ok ?= create_exports(Dir, ?EXPORTS),
        {ok, Dir}
    end).

%% No directory walk: foreign entries, including even very large child
%% directories, are never touched. rmdir refuses any unexpected remainder.
remove(Root, Agent) when is_integer(Agent), Agent > 0 ->
    as_result(case build_root(Root, false) of
        {ok, Build, Uid} -> remove_generated(filename:join(Build, integer_to_binary(Agent)), Uid);
        {error, enoent} -> {ok, false};
        {error, _} = Error -> Error
    end).

as_result({error, Reason}) -> {error, atom_to_binary(Reason, utf8)};
as_result({ok, _} = Result) -> Result.

build_root(Root, Create) ->
    maybe
        {ok, Uid} ?= verified_root(Root),
        Build = filename:join(Root, <<"build">>),
        ok ?= case Create of
            true -> ensure_private(Build, Uid);
            false -> private_dir(Build, Uid)
        end,
        {ok, Build, Uid}
    end.

verified_root(Root) ->
    case filename:split(Root) of
        [<<"/">>, Part | Parts] = Path ->
            case filename:join(Path) =:= Root of
                true -> maybe
                    {ok, Uid} ?= effective_uid(),
                    check_ancestors(<<"/">>, [Part | Parts], Uid)
                end;
                false -> {error, invalid_root}
            end;
        _ -> {error, invalid_root}
    end.

check_ancestors(Parent, [Part | Rest], Uid) when Part =/= <<".">>, Part =/= <<"..">> ->
    Path = filename:join(Parent, Part),
    case info(Path) of
        {ok, #file_info{type = directory, mode = Mode, uid = Uid}} when Rest =:= [] ->
            case Mode band 8#7777 of
                8#700 -> {ok, Uid};
                _ -> {error, unsafe_root}
            end;
        {ok, #file_info{type = directory, mode = Mode, uid = Owner}}
          when Rest =/= [], (Owner =:= 0 orelse Owner =:= Uid),
               ((Mode band 8#22) =:= 0 orelse (Mode band 8#1000) =/= 0) ->
            check_ancestors(Path, Rest, Uid);
        {ok, _} -> {error, unsafe_root};
        {error, enoent} -> {error, missing_scratch_root};
        {error, _} = Error -> Error
    end;
check_ancestors(_, _, _) -> {error, invalid_root}.

effective_uid() ->
    case file:read_file(<<"/proc/self/status">>) of
        {ok, Status} ->
            case binary:split(Status, <<"\nUid:\t">>) of
                [_, Uids] ->
                    case binary:split(Uids, <<"\t">>, [global]) of
                        [_, Effective | _] -> {ok, binary_to_integer(Effective)};
                        _ -> {error, effective_uid_unavailable}
                    end;
                _ -> {error, effective_uid_unavailable}
            end;
        {error, _} -> {error, effective_uid_unavailable}
    end.

info(Path) -> file:read_link_info(Path, [raw]).

private_dir(Path, Uid) ->
    case info(Path) of
        {ok, #file_info{type = directory, uid = Uid, mode = Mode}}
          when Mode band 8#7777 =:= 8#700 -> ok;
        {ok, _} -> {error, unsafe_directory};
        {error, _} = Error -> Error
    end.

ensure_private(Path, Uid) ->
    case private_dir(Path, Uid) of
        {error, enoent} ->
            case make_private(Path) of
                {error, eexist} -> private_dir(Path, Uid);
                Result -> Result
            end;
        Result -> Result
    end.

make_private(Path) ->
    maybe
        ok ?= file:make_dir(Path),
        ok ?= file:change_mode(Path, 8#700)
    end.

ensure_generated(Dir, Uid) ->
    case private_dir(Dir, Uid) of
        ok -> check_marker(Dir, Uid);
        {error, enoent} ->
            maybe
                ok ?= make_private(Dir),
                create_file(filename:join(Dir, ?MARKER), ?STAMP, 8#400)
            end;
        {error, _} = Error -> Error
    end.

check_marker(Dir, Uid) ->
    Path = filename:join(Dir, ?MARKER),
    Size = byte_size(?STAMP),
    case info(Path) of
        {ok, #file_info{type = regular, uid = Uid, links = 1, mode = Mode, size = Size}}
          when Mode band 8#7777 =:= 8#400 ->
            case file:read_file(Path) of
                {ok, ?STAMP} -> ok;
                _ -> {error, invalid_build_marker}
            end;
        _ -> {error, invalid_build_marker}
    end.

check_exports(_, _, []) -> ok;
check_exports(Dir, Uid, [Name | Rest]) ->
    case info(filename:join(Dir, Name)) of
        {ok, #file_info{type = regular, uid = Uid, links = 1}} -> check_exports(Dir, Uid, Rest);
        {error, enoent} -> check_exports(Dir, Uid, Rest);
        {ok, _} -> {error, unsafe_export};
        {error, _} = Error -> Error
    end.

clear_exports(_, []) -> ok;
clear_exports(Dir, [Name | Rest]) ->
    case file:delete(filename:join(Dir, Name)) of
        ok -> clear_exports(Dir, Rest);
        {error, enoent} -> clear_exports(Dir, Rest);
        {error, _} = Error -> Error
    end.

create_exports(_, []) -> ok;
create_exports(Dir, [Name | Rest]) ->
    maybe
        ok ?= create_file(filename:join(Dir, Name), <<>>, 8#600),
        create_exports(Dir, Rest)
    end.

create_file(Path, Data, Mode) ->
    maybe
        {ok, FD} ?= file:open(Path, [write, exclusive, binary, raw]),
        Written = file:write(FD, Data),
        Closed = file:close(FD),
        ok ?= Written,
        ok ?= Closed,
        file:change_mode(Path, Mode)
    end.

remove_generated(Dir, Uid) ->
    case private_dir(Dir, Uid) of
        ok -> maybe
            ok ?= check_marker(Dir, Uid),
            ok ?= check_exports(Dir, Uid, ?EXPORTS),
            ok ?= clear_exports(Dir, ?EXPORTS),
            Marker = filename:join(Dir, ?MARKER),
            ok ?= file:delete(Marker),
            case file:del_dir(Dir) of
                ok -> {ok, true};
                {error, _} = Error ->
                    _ = create_file(Marker, ?STAMP, 8#400),
                    Error
            end
        end;
        {error, enoent} -> {ok, false};
        {error, _} = Error -> Error
    end.
