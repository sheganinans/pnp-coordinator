-module(proof_tool_output_ffi).
-export([sealed_charge/1, discard/1]).
-include_lib("kernel/include/file.hrl").

sealed_charge(Path) ->
    case entry(Path) of
        {ok, #file_info{size = Size, mode = Mode}} when Size > 0, Mode band 8#222 =:= 0 ->
            case proof_generation_ffi:sync_directory(filename:dirname(Path)) of
                {ok, nil} -> {ok, ((Size + 4095) div 4096 + 1) * 4096};
                _ -> {error, <<"Tool output artifact could not be sealed">>}
            end;
        _ -> {error, <<"Tool output artifact was not retained">>}
    end.

discard(Path) ->
    case entry(Path) of
        {ok, _} ->
            case file:delete(Path) of
                ok -> proof_generation_ffi:sync_directory(filename:dirname(Path));
                _ -> {error, <<"Cannot remove unexposed tool output">>}
            end;
        {error, enoent} -> {ok, nil};
        _ -> {error, <<"Unexposed tool output is not a private regular file">>}
    end.

entry(Path) ->
    Dir = filename:dirname(Path),
    case file:read_link_info(Dir, [raw]) of
        {ok, #file_info{type = directory, uid = Owner, mode = DirMode}}
          when DirMode band 8#777 =:= 8#700 ->
            case file:read_link_info(Path, [raw]) of
                {ok, #file_info{type = regular, uid = Owner, links = 1, mode = Mode} = Info}
                  when Mode band 8#077 =:= 0 -> {ok, Info};
                {error, enoent} -> {error, enoent};
                _ -> {error, unbound_file}
            end;
        _ -> {error, unbound_directory}
    end.
