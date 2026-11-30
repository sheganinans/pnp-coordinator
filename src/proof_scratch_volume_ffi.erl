-module(proof_scratch_volume_ffi).
-export([open/4, require_local/1]).
-include_lib("kernel/include/file.hrl").

-define(MARKER, <<".proof-scratch-volume">>).
-define(STAT_LIMIT, 1024).
-define(STAT_TIMEOUT_MS, 3000).
-define(MOUNTINFO_LIMIT, (1024 * 1024)).

open(State, Root, Image, MaxBytes) when is_integer(MaxBytes), MaxBytes > 0 ->
    maybe
        {ok, Uid} ?= effective_uid(),
        {ok, {StateDevice, StateInode}} ?= private_directory(State, Uid),
        {ok, {RootDevice, RootInode}} ?= private_directory(Root, Uid),
        Parent = filename:dirname(Root),
        ok ?= separate_directories(State, Root, Parent, StateDevice, RootDevice),
        {ok, Stat} ?= stat_executable(),
        {ok, Dev} ?= scratch_device(Stat, Root, Parent),
        ok ?= check_mount(Dev, Root, Parent),
        {ok, ImageInode} ?= check_image(Stat, Dev, Parent, Image, MaxBytes),
        {ok, StateFs, ScratchFs} ?= check_capacity(Stat, State, Parent, MaxBytes),
        Digest = proof_os_ffi:sha256(term_to_binary(
            {scratch_volume_v2, Uid, State, StateFs, StateInode, Root, ScratchFs,
             RootInode, Image, ImageInode})),
        Contents = <<"proof-scratch-volume-v2 ", Digest/binary, "\n">>,
        ok ?= bind(State, Root, Uid, Contents),
        {ok, Root}
    end;
open(_, _, _, _) -> {error, <<"scratch volume max_bytes must be a positive integer">>}.

require_local(State) ->
    case file:read_link_info(filename:join(State, ?MARKER), [raw]) of
        {error, enoent} -> {ok, nil};
        {ok, _} -> {error, <<"scratch_volume configuration is required for this state">>};
        {error, _} -> {error, <<"cannot inspect the state scratch volume marker">>}
    end.

private_directory(<<"/", Rest/binary>> = Path, Uid) when byte_size(Path) < 4096 ->
    Parts = binary:split(Rest, <<"/">>, [global]),
    case binary:match(Path, <<0>>) =:= nomatch andalso real_directories(<<>>, Parts) of
        {ok, #file_info{uid = Uid, mode = Mode, major_device = Device, inode = Inode}}
          when Mode band 8#7777 =:= 8#700 ->
            {ok, {Device, Inode}};
        _ -> {error, <<"scratch and state must be canonical real owner-private (0700) directories">>}
    end;
private_directory(_, _) ->
    {error, <<"scratch and state must be absolute canonical directories">>}.

real_directories(Parent, [Part | Rest])
  when Part =/= <<>>, Part =/= <<".">>, Part =/= <<"..">> ->
    Path = <<Parent/binary, "/", Part/binary>>,
    case file:read_link_info(Path, [raw]) of
        {ok, #file_info{type = directory}} = Info when Rest =:= [] -> Info;
        {ok, #file_info{type = directory}} -> real_directories(Path, Rest);
        _ -> false
    end;
real_directories(_, _) -> false.

separate_directories(State, Root, Parent, StateDevice, RootDevice) ->
    case Parent =/= <<"/">> andalso StateDevice =/= RootDevice
        andalso not at_or_below(State, Root) andalso not at_or_below(Root, State) of
        true -> ok;
        false -> {error, <<"scratch volume and journal state must be disjoint and on separate devices">>}
    end.

at_or_below(Path, Path) -> true;
at_or_below(Path, Directory) ->
    Size = byte_size(Directory),
    case Path of
        <<Directory:Size/binary, "/", _/binary>> -> true;
        _ -> false
    end.

effective_uid() ->
    case read_bounded(<<"/proc/self/status">>, 65536) of
        {ok, Status} ->
            case binary:split(Status, <<"\nUid:\t">>) of
                [_, Uids] ->
                    case binary:split(Uids, <<"\t">>, [global]) of
                        [_, Effective | _] -> {ok, binary_to_integer(Effective)};
                        _ -> uid_error()
                    end;
                _ -> uid_error()
            end;
        _ -> uid_error()
    end.

uid_error() -> {error, <<"cannot read effective UID from Linux procfs">>}.

stat_executable() ->
    case os:find_executable("stat") of
        false -> {error, <<"scratch volume requires GNU coreutils stat on PATH">>};
        Stat -> {ok, Stat}
    end.

scratch_device(Stat, Root, Parent) ->
    case stat(Stat, ["--format=%Hd:%Ld", "--", Root, Parent]) of
        {ok, Output} ->
            case binary:split(Output, <<"\n">>, [global]) of
                [Dev, Dev, <<>>] ->
                    case re:run(Dev, <<"^[0-9]+:[0-9]+$">>, [{capture, none}]) of
                        match -> {ok, Dev};
                        _ -> stat_error()
                    end;
                [_, _, <<>>] ->
                    {error, <<"scratch must be a direct child on its parent's filesystem">>};
                _ -> stat_error()
            end;
        {error, _} = Error -> Error
    end.

check_mount(Dev, Root, Parent) ->
    maybe
        {ok, MountInfo} ?= read_bounded(<<"/proc/self/mountinfo">>, ?MOUNTINFO_LIMIT),
        Lines = binary:split(MountInfo, <<"\n">>, [global]),
        mount_layout(Lines, Dev, Root, Parent, false)
    else
        {error, _} -> {error, <<"cannot read Linux mount topology">>}
    end.

mount_layout([<<>>], _, _, _, true) -> ok;
mount_layout([<<>>], _, _, _, false) ->
    {error, <<"scratch parent must be the exact mountpoint of a separate filesystem">>};
mount_layout([Line | Rest], Dev, Root, Parent, Found) ->
    case parse_mount(Line) of
        {ok, Dev, <<"/">>, Parent, Vfs, <<"ext4">>, FsOpts} when not Found ->
            case valid_mount_options(Vfs, FsOpts) of
                true -> mount_layout(Rest, Dev, Root, Parent, true);
                false -> {error, <<"scratch ext4 mount requires rw,nosuid,nodev and no project quota">>}
            end;
        {ok, _, _, Parent, _, _, _} ->
            {error, <<"scratch parent must be a single mount of an entire ext4 filesystem">>};
        {ok, Dev, _, _, _, _, _} ->
            {error, <<"scratch filesystem has another mount or bind alias">>};
        {ok, _, _, Target, _, _, _} ->
            case at_or_below(Target, Root) of
                true -> {error, <<"scratch directory must not contain or be an additional mount">>};
                false -> mount_layout(Rest, Dev, Root, Parent, Found)
            end;
        error -> {error, <<"cannot parse Linux mount topology">>}
    end;
mount_layout([], _, _, _, _) -> {error, <<"incomplete Linux mount topology">>}.

parse_mount(Line) ->
    case binary:split(Line, <<" - ">>) of
        [Before, After] ->
            case {binary:split(Before, <<" ">>, [global]), binary:split(After, <<" ">>, [global])} of
                {[_Id, _Parent, Dev, FsRoot, Target, Vfs | _], [FsType, _Source, FsOpts]} ->
                    {ok, Dev, FsRoot, unescape_mount_path(Target), Vfs, FsType, FsOpts};
                _ -> error
            end;
        _ -> error
    end.

unescape_mount_path(Path) ->
    case binary:split(Path, <<"\\">>, [global]) of
        [Path] -> Path;
        [First | Rest] -> iolist_to_binary([First | lists:map(fun unescape/1, Rest)])
    end.

unescape(<<"040", Rest/binary>>) -> [<<" ">>, Rest];
unescape(<<"011", Rest/binary>>) -> [<<"\t">>, Rest];
unescape(<<"012", Rest/binary>>) -> [<<"\n">>, Rest];
unescape(<<"134", Rest/binary>>) -> [<<"\\">>, Rest];
unescape(Rest) -> [<<"\\">>, Rest].

valid_mount_options(Vfs, FsOpts) ->
    Flags = binary:split(Vfs, <<",">>, [global]),
    SuperblockFlags = binary:split(FsOpts, <<",">>, [global]),
    lists:all(fun(Flag) -> lists:member(Flag, Flags) end, [<<"rw">>, <<"nosuid">>, <<"nodev">>])
        andalso lists:member(<<"rw">>, SuperblockFlags)
        andalso not lists:member(<<"prjquota">>, SuperblockFlags).

% The quota is the kernel filesystem on this exact, fully allocated image.
% Require a whole-device loop mapping (no offset/window) rather than trust
% the mount source spelling, which may be an alias.
check_image(Stat, Dev, Mount, Image, MaxBytes) ->
    Sysfs = <<"/sys/dev/block/", Dev/binary>>,
    case file:read_link(Sysfs) of
        {ok, Relative} ->
            case unicode:characters_to_binary(Relative) of
                <<"../../devices/virtual/block/loop", Suffix/binary>> ->
                    case re:run(Suffix, <<"^[0-9]+$">>, [{capture, none}]) of
                        match ->
                            maybe
                                ok ?= check_loop(Sysfs, Image),
                                image_file(Stat, Mount, Image, MaxBytes)
                            end;
                        _ -> image_error()
                    end;
                _ -> image_error()
            end;
        _ -> image_error()
    end.

check_loop(Sysfs, Image) ->
    case {read_bounded(<<Sysfs/binary, "/loop/backing_file">>, 4096),
          read_bounded(<<Sysfs/binary, "/loop/offset">>, 32),
          read_bounded(<<Sysfs/binary, "/loop/sizelimit">>, 32)} of
        {{ok, Backing}, {ok, <<"0\n">>}, {ok, <<"0\n">>}}
          when Backing =:= <<Image/binary, "\n">> -> ok;
        _ -> image_error()
    end.

image_file(Stat, Mount, <<"/", Rest/binary>> = Image, MaxBytes)
  when byte_size(Image) < 4096 ->
    ImageParent = filename:dirname(Image),
    Parts = binary:split(Rest, <<"/">>, [global]),
    case not at_or_below(Image, Mount) andalso
         binary:match(Image, [<<0>>, <<"\n">>]) =:= nomatch andalso
         filename:join([<<"/">> | Parts]) =:= Image andalso
         real_directories(<<>>, lists:droplast(Parts)) of
        {ok, #file_info{uid = 0, mode = DirMode, major_device = Device}}
          when DirMode band 8#022 =:= 0 ->
            case {file:read_file_info(filename:dirname(Mount), [raw]),
                  file:read_link_info(Image, [raw])} of
                {{ok, #file_info{type = directory, major_device = Device}},
                 {ok, #file_info{type = regular, uid = 0, mode = Mode,
                                 links = 1, inode = Inode, size = Size,
                                 major_device = Device}}}
                  when Mode band 8#7777 =:= 8#600, Size > 0, Size =< MaxBytes,
                       ImageParent =/= <<"/">> ->
                    case allocated_image(Stat, Image, Size) of
                        ok -> {ok, Inode};
                        {error, _} = Error -> Error
                    end;
                _ -> image_error()
            end;
        _ -> image_error()
    end;
image_file(_, _, _, _) -> image_error().

allocated_image(Stat, Image, Size) ->
    case stat(Stat, ["--format=%s %b %B", "--", Image]) of
        {ok, Output} ->
            case binary:split(Output, [<<" ">>, <<"\n">>], [global]) of
                [Length, Blocks, Unit, <<>>] ->
                    try
                        case binary_to_integer(Length) =:= Size andalso
                            binary_to_integer(Blocks) * binary_to_integer(Unit) >= Size of
                            true -> ok;
                            false -> image_error()
                        end
                    catch error:_ -> image_error()
                    end;
                _ -> image_error()
            end;
        {error, _} = Error -> Error
    end.

image_error() ->
    {error, <<"scratch requires the configured root-owned preallocated loop image on its host filesystem">>}.

check_capacity(Stat, State, Parent, MaxBytes) ->
    case stat(Stat, ["--file-system", "--format=%t %i %b %S", "--", State, Parent]) of
        {ok, Output} ->
            case binary:split(Output, [<<" ">>, <<"\n">>], [global]) of
                [_, StateFs, _, _, <<"ef53">>, ScratchFs, Blocks, Unit, <<>>] ->
                    try
                        true = (binary_to_integer(StateFs, 16) > 0),
                        true = (binary_to_integer(ScratchFs, 16) > 0),
                        B = binary_to_integer(Blocks),
                        U = binary_to_integer(Unit),
                        true = (B > 0 andalso U > 0),
                        case B * U =< MaxBytes of
                            true -> {ok, StateFs, ScratchFs};
                            false -> {error, <<"scratch filesystem capacity exceeds max_bytes">>}
                        end
                    catch
                        error:_ -> stat_error()
                    end;
                _ -> stat_error()
            end;
        {error, _} = Error -> Error
    end.

bind(State, Root, Uid, Contents) ->
    StatePath = filename:join(State, ?MARKER),
    RootPath = filename:join(Root, ?MARKER),
    case {marker(StatePath, Uid, Contents), marker(RootPath, Uid, Contents)} of
        {present, present} -> sync_pair(State, Root);
        {absent, absent} ->
            maybe
                ok ?= fresh_state(State, [<<>>, <<"-wal">>, <<"-shm">>, <<"-journal">>]),
                ok ?= empty_root(Root),
                % Publish and sync the state marker first: even an interrupted
                % initial bind cannot allow local startup or a different root.
                ok ?= publish(State, StatePath, Contents),
                ok ?= sync_directory(State),
                ok ?= publish(Root, RootPath, Contents),
                sync_directory(Root)
            end;
        _ -> {error, <<"scratch volume markers are missing or do not match this state and filesystem">>}
    end.

marker(Path, Uid, Contents) ->
    case file:read_link_info(Path, [raw]) of
        {error, enoent} -> absent;
        {ok, #file_info{type = regular, uid = Uid, mode = Mode, size = Size}}
          when Mode band 8#7777 =:= 8#600, Size =:= byte_size(Contents) ->
            case read_bounded(Path, Size) of
                {ok, Contents} -> present;
                _ -> invalid
            end;
        _ -> invalid
    end.

fresh_state(_, []) -> ok;
fresh_state(State, [Suffix | Rest]) ->
    case file:read_link_info(<<State/binary, "/runtime.sqlite3", Suffix/binary>>, [raw]) of
        {error, enoent} -> fresh_state(State, Rest);
        _ -> {error, <<"scratch volume must be bound before creating the runtime journal">>}
    end.

empty_root(Root) ->
    case file:list_dir_all(Root) of
        {ok, []} -> ok;
        _ -> {error, <<"unbound scratch volume directory must be empty">>}
    end.

publish(Directory, Path, Contents) ->
    Id = proof_generation_ffi:new_identity(),
    Temp = filename:join(Directory, <<".proof-scratch-", Id/binary, ".tmp">>),
    case proof_generation_ffi:publish_marker(Path, Temp, Contents) of
        {ok, nil} -> ok;
        {error, _} -> {error, <<"cannot exclusively publish scratch volume marker">>}
    end.

sync_pair(State, Root) ->
    maybe
        ok ?= sync_directory(State),
        sync_directory(Root)
    end.

sync_directory(Directory) ->
    case proof_generation_ffi:sync_directory(Directory) of
        {ok, nil} -> ok;
        {error, _} -> {error, <<"cannot durably sync scratch volume binding">>}
    end.

stat(Executable, Args) ->
    try erlang:open_port({spawn_executable, Executable},
                         [binary, exit_status, use_stdio, eof, stderr_to_stdout,
                          {args, Args}, {env, [{"LC_ALL", "C"}]}]) of
        Port ->
            Deadline = erlang:monotonic_time(millisecond) + ?STAT_TIMEOUT_MS,
            try collect_stat(Port, Deadline, <<>>, false, false)
            after
                catch erlang:port_close(Port)
            end
    catch
        error:_ -> stat_error()
    end.

collect_stat(_, _, Output, true, true) -> {ok, Output};
collect_stat(Port, Deadline, Output, Eof, Exited) ->
    case Deadline - erlang:monotonic_time(millisecond) of
        Remaining when Remaining > 0 ->
            receive
                {Port, {data, Data}} when byte_size(Output) + byte_size(Data) =< ?STAT_LIMIT ->
                    collect_stat(Port, Deadline, <<Output/binary, Data/binary>>, Eof, Exited);
                {Port, eof} -> collect_stat(Port, Deadline, Output, true, Exited);
                {Port, {exit_status, 0}} -> collect_stat(Port, Deadline, Output, Eof, true);
                {Port, _} -> stat_error()
            after Remaining -> stat_error()
            end;
        _ -> stat_error()
    end.

stat_error() -> {error, <<"GNU stat failed to report valid scratch device or filesystem data">>}.

read_bounded(Path, Limit) ->
    case file:open(Path, [raw, read, binary]) of
        {ok, File} ->
            try read_bounded(File, Limit, [])
            after file:close(File)
            end;
        {error, _} = Error -> Error
    end.

read_bounded(File, Remaining, Chunks) ->
    case file:read(File, min(Remaining + 1, 32768)) of
        {ok, Chunk} when byte_size(Chunk) =< Remaining ->
            read_bounded(File, Remaining - byte_size(Chunk), [Chunk | Chunks]);
        eof -> {ok, iolist_to_binary(lists:reverse(Chunks))};
        _ -> {error, unreadable_or_oversized}
    end.
