-module(proof_generation_ffi).
-export([path_exists/1, new_identity/0, publish_marker/3, sync_directory/1,
         check_router/2]).
-include_lib("kernel/include/file.hrl").

path_exists(Path) ->
    case file:read_link_info(Path, [raw]) of
        {ok, _} -> {ok, true};
        {error, enoent} -> {ok, false};
        {error, _} -> {error, <<"cannot inspect generation state">>}
    end.

new_identity() -> binary:encode_hex(crypto:strong_rand_bytes(16), lowercase).

publish_marker(Path, Temp, Contents) ->
    % The existing writer syncs the inode and sets mode 0600. The hard link
    % publishes it without replacing a preexisting generation marker.
    case proof_os_ffi:write(Temp, Contents) of
        {ok, nil} ->
            try
                case file:make_link(Temp, Path) of
                    ok -> {ok, nil};
                    {error, _} -> {error, <<"cannot publish managed generation marker">>}
                end
            after
                file:delete(Temp)
            end;
        {error, _} = Error -> Error
    end.

sync_directory(State) ->
    case file:open(State, [raw, read, directory]) of
        {ok, Dir} ->
            try
                case file:sync(Dir) of
                    ok -> {ok, nil};
                    {error, _} -> {error, <<"cannot sync generation state directory">>}
                end
            after
                file:close(Dir)
            end;
        {error, _} -> {error, <<"cannot open generation state directory">>}
    end.

check_router(State, <<"/", _/binary>> = Router) ->
    % State has already passed mkdir_private; the launcher supplies canonical
    % paths. Also reject physical aliases of State and a non-private router.
    case {file:read_link_info(State, [raw]), file:read_link_info(Router, [raw])} of
        {{ok, #file_info{type = directory, uid = Uid, mode = SMode,
                         major_device = SDev, inode = SIno}},
         {ok, #file_info{type = directory, uid = Uid, mode = RMode,
                         major_device = RDev, inode = RIno}}}
          when SMode band 8#7777 =:= 8#700, RMode band 8#7777 =:= 8#700,
               SDev =/= RDev orelse SIno =/= RIno ->
            {ok, nil};
        _ -> {error, <<"expected a distinct owner-private handoff root">>}
    end;
check_router(_, _) -> {error, <<"expected an absolute handoff root">>}.
