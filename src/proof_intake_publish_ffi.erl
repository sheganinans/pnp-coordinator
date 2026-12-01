-module(proof_intake_publish_ffi).
-export([endpoints/2, session/4, checked_bytes/3, preflight_source/3,
         with_prepared/10, push/4, push_repair/5, get/2, post/3]).
-include_lib("kernel/include/file.hrl").

-define(API, <<"https://api.github.com">>).
-define(GIT_ORIGIN, <<"https://github.com">>).
-define(PROFILE, proof_intake_publication_http).
-define(MAX_PROOF, 524288).
-define(MAX_HTTP, 2097152).
-define(MAX_COMMAND, 65536).
-define(HTTP_MS, 10000).
-define(CONNECT_MS, 3000).
-define(INFO, [{time, posix}]).

endpoints(none, none) -> {ok, {?API, ?GIT_ORIGIN}};
endpoints({some, Origin}, {some, _Ca}) when byte_size(Origin) =< 32 ->
    case re:run(Origin,
                <<"\\Ahttps://(?:localhost|127\\.0\\.0\\.1|\\[::1\\]):([1-9][0-9]{0,4})\\z">>,
                [{capture, [1], binary}]) of
        {match, [Port]} ->
            case binary_to_integer(Port) =< 65535 of
                true -> {ok, {Origin, Origin}};
                false -> endpoint_error()
            end;
        nomatch -> endpoint_error()
    end;
endpoints(_, _) -> endpoint_error().

endpoint_error() -> {error, <<"publication needs fixed GitHub origins or an explicit HTTPS loopback port and CA">>}.

session(Api, Git, KeyFile, Ca) ->
    try
        maybe
            {ok, {Api, Git}} ?= case Ca of
                none -> endpoints(none, none);
                {some, _} -> endpoints({some, Api}, Ca)
            end,
            ok ?= http_start(),
            {ok, Tls} ?= tls_options(Ca),
            {ok, Token} ?= token(KeyFile),
            {ok, {Api, Git, Ca, Tls, Token}}
        else
            {error, _} = Error -> Error;
            _ -> endpoint_error()
        end
    catch
        _:_ -> transport_error()
    end.

http_start() ->
    case application:ensure_all_started([inets, ssl]) of
        {ok, _} ->
            {ok, Version} = application:get_key(inets, vsn),
            case [list_to_integer(N) || N <- string:split(Version, ".", all)] >= [9, 6, 2, 3] of
                true ->
                    case inets:start(httpc, [{profile, ?PROFILE}]) of
                        {ok, _} -> ok;
                        {error, {already_started, _}} -> ok;
                        _ -> transport_error()
                    end;
                false -> {error, <<"publication needs OTP inets 9.6.2.3 or newer">>}
            end;
        _ -> transport_error()
    end.

tls_options(none) -> {ok, httpc:ssl_verify_host_options(true)};
tls_options({some, Ca}) ->
    maybe
        {ok, #file_info{type = regular, size = Size}} ?= file:read_link_info(Ca, ?INFO),
        true ?= Size > 0 andalso Size =< ?MAX_PROOF,
        {ok, Pem} ?= file:read_file(Ca),
        true ?= byte_size(Pem) =< ?MAX_PROOF,
        Certs = [Der || {'Certificate', Der, not_encrypted} <- public_key:pem_decode(Pem)],
        true ?= Certs =/= [],
        Options = httpc:ssl_verify_host_options(true),
        {ok, [{cacerts, Certs} | proplists:delete(cacertfile, proplists:delete(cacerts, Options))]}
    else
        _ -> {error, <<"publication fixture TLS CA is unavailable">>}
    end.

token(Path) ->
    Error = {error, <<"publication requires a private 0600 GitHub token file in a 0700 directory">>},
    case proof_os_ffi:read_private(Path, 4096) of
        {ok, Bytes} ->
            Token = proof_os_ffi:trim_json_space(Bytes),
            case re:run(Token, <<"\\A[A-Za-z0-9._~+/-]+=*\\z">>, [{capture, none}]) of
                match -> {ok, Token};
                nomatch -> Error
            end;
        _ -> Error
    end.

get(Session, Path) -> request(Session, get, Path, <<>>).
post(Session, Path, Body) -> request(Session, post, Path, Body).

request({Origin, _, _, Tls, Token}, Method, <<"/", _/binary>> = Path, Body) ->
    try
        URL = binary_to_list(<<Origin/binary, Path/binary>>),
        Headers = [{"authorization", ["Bearer ", Token]},
                   {"accept", "application/vnd.github+json"},
                   {"cache-control", "no-cache, no-store"},
                   {"user-agent", "pnp-proof-runtime"},
                   {"x-github-api-version", "2022-11-28"}],
        Request = case Method of
            get -> {URL, Headers};
            post -> {URL, Headers, "application/json", Body}
        end,
        HTTP = [{ssl, Tls}, {autoredirect, false}, {autoretry, 0},
                {connect_timeout, ?CONNECT_MS}, {timeout, ?HTTP_MS}],
        % A fresh socket avoids httpc's pooled-connection requeue behavior.
        Options = [{sync, false}, {body_format, binary}, {full_result, true},
                   {max_header_size, 16384}, {max_body_size, ?MAX_HTTP},
                   {socket_opts, [{send_timeout, ?CONNECT_MS}, {send_timeout_close, true}]}],
        case httpc:request(Method, Request, HTTP, Options, ?PROFILE) of
            {ok, Id} -> http_response(Id);
            _ -> transport_error()
        end
    catch
        _:_ -> transport_error()
    end.

http_response(Id) ->
    receive
        {http, {Id, {{_, Status, _}, Headers, Data}}}
          when Status >= 100, Status =< 599, is_binary(Data), byte_size(Data) =< ?MAX_HTTP ->
            % A paginated response is not a complete file/PR listing. Do not
            % infer completeness by trying to parse arbitrary Link syntax.
            Complete = not lists:any(fun({Name, _}) -> string:lowercase(Name) =:= "link" end, Headers),
            {ok, {Status, Data, Complete}};
        {http, {Id, _}} -> transport_error()
    after ?HTTP_MS ->
        httpc:cancel_request(Id, ?PROFILE),
        transport_error()
    end.

transport_error() -> {error, <<"authenticated GitHub publication transport was not confirmed">>}.

checked_bytes(Path, Name, Digest) ->
    case candidate(Path, Name, Digest) of
        {ok, _} -> {ok, nil};
        {error, _} = Error -> Error
    end.

candidate(Path, Name, Digest) ->
    try
        Parts = binary:split(Path, <<"/">>, [global]),
        [Name, Attempt, <<"candidates">>, _ | _] = lists:reverse(Parts),
        match = re:run(Attempt, <<"\\A[1-9][0-9]{0,18}\\z">>, [{capture, none}]),
        [<<>> | Components] = Parts,
        true = lists:all(fun(C) ->
            C =/= <<>> andalso C =/= <<".">> andalso C =/= <<"..">>
                andalso binary:match(C, [<<0>>, <<"\n">>]) =:= nomatch
        end, Components),
        Dir = filename:dirname(Path),
        Candidates = filename:dirname(Dir),
        State = filename:dirname(Candidates),
        {ok, Uid} = effective_uid(),
        ok = private_directory(State, Uid),
        ok = private_directory(Candidates, Uid),
        ok = private_directory(Dir, Uid),
        {ok, Bytes} = regular_bytes(Path, Uid),
        Digest = proof_os_ffi:sha256(Bytes),
        {ok, Bytes}
    catch
        _:_ -> {error, <<"frozen publication path or checked SHA-256 did not match">>}
    end.

private_directory(Path, Uid) ->
    case file:read_link_info(Path, ?INFO) of
        {ok, #file_info{type = directory, uid = Uid, mode = Mode}} when Mode band 8#7777 =:= 8#700 -> ok;
        _ -> error
    end.

effective_uid() ->
    {ok, Status} = file:read_file(<<"/proc/self/status">>),
    [_, <<_/binary>> = Uids] = binary:split(Status, <<"\nUid:\t">>),
    [_, Effective | _] = binary:split(Uids, <<"\t">>, [global]),
    {ok, binary_to_integer(Effective)}.

regular_bytes(Path, Uid) ->
    maybe
        {ok, #file_info{type = regular, uid = Uid, mode = Mode, size = Size} = Entry} ?=
            file:read_link_info(Path, ?INFO),
        true ?= Mode band 8#7777 =:= 8#400 andalso Size > 0 andalso Size =< ?MAX_PROOF,
        {ok, File} ?= file:open(Path, [raw, binary, read]),
        try
            maybe
                {ok, Opened} ?= file:read_file_info(File, ?INFO),
                true ?= same_file(Entry, Opened),
                {ok, Data} ?= file:read(File, Size + 1),
                true ?= byte_size(Data) =:= Size,
                eof ?= file:read(File, 1),
                {ok, After} ?= file:read_link_info(Path, ?INFO),
                true ?= same_file(Opened, After),
                {ok, Data}
            end
        after
            file:close(File)
        end
    end.

same_file(#file_info{type = regular, uid = Uid, mode = Mode, size = Size,
                     inode = Inode, major_device = Major, minor_device = Minor},
          #file_info{type = regular, uid = Uid, mode = Mode, size = Size,
                     inode = Inode, major_device = Major, minor_device = Minor}) -> true;
same_file(_, _) -> false.

with_prepared(Source, Guard, Owner, Gap, Pin, Lease, Path, Digest, Assignment, Proceed) ->
    Name = <<(binary:replace(Gap, <<"-">>, <<"_">>, [global]))/binary, ".lean">>,
    maybe
        {ok, Bytes} ?= candidate(Path, Name, Digest),
        {ok, Temp} ?= private_temp(),
        try
            case prepare(Temp, Source, Guard, Owner, Gap, Pin, Lease, Name, Digest, Bytes, Assignment) of
                {ok, Handle, Commit, Blob} -> Proceed(Handle, Commit, Blob);
                {error, _} = Error -> Error
            end
        after
            file:del_dir_r(Temp)
        end
    end.

private_temp() ->
    Id = binary:encode_hex(crypto:strong_rand_bytes(16), lowercase),
    Dir = <<"/tmp/pnp-publication-", Id/binary>>,
    case file:make_dir(Dir) of
        ok ->
            case file:change_mode(Dir, 8#700) of
                ok -> {ok, Dir};
                _ -> file:del_dir(Dir), stage_error()
            end;
        _ -> stage_error()
    end.

preflight_source(Source, Guard, Pin) ->
    try
        case validated_source(Source, Guard, Pin) of
            {ok, _, _} -> {ok, nil};
            _ -> stage_error()
        end
    catch
        _:_ -> stage_error()
    end.

validated_source(Source, Guard, Pin) ->
    maybe
        {ok, Git, Timeout} ?= executables(Guard),
        Control = {Git, Timeout},
        Base = #{},
        {ok, <<"true\n">>} ?= git(Control, Source, Base, ["rev-parse", "--is-inside-work-tree"]),
        {ok, <<"sha1\n">>} ?= git(Control, Source, Base, ["rev-parse", "--show-object-format"]),
        {ok, <<Pin:40/binary, "\n">>} ?= git(Control, Source, Base, ["rev-parse", "--verify", "HEAD^{commit}"]),
        {ok, RawObjects} ?= git(Control, Source, Base,
                                ["rev-parse", "--path-format=absolute", "--git-path", "objects"]),
        {ok, Objects} ?= alternate_objects(RawObjects),
        {ok, Control, #{"GIT_ALTERNATE_OBJECT_DIRECTORIES" => Objects}}
    end.

prepare(Temp, Source, Guard, Owner, Gap, Pin, Lease, Name, Digest, Bytes, Assignment) ->
    try
        maybe
            {ok, {_, Timeout} = Control, Environment} ?= validated_source(Source, Guard, Pin),
            Worktree = filename:join(Temp, <<"guards">>),
            ok ?= file:make_dir(Worktree),
            {ok, _} ?= init_git(Control, Worktree),
            {ok, _} ?= git(Control, Worktree, Environment, ["symbolic-ref", "HEAD", "refs/heads/publication-base"]),
            {ok, _} ?= git(Control, Worktree, Environment, ["update-ref", "refs/heads/publication-base", Pin]),
            {ok, _} ?= git(Control, Worktree, Environment, ["read-tree", Pin]),
            Assigned = <<"lean/PEqualNP/Outside/", Name/binary>>,
            {ok, <<>>} ?= git(Control, Worktree, Environment, ["ls-files", "--", Assigned]),
            ok ?= checkout_guards(Control, Worktree, Environment),
            {ok, Dir} ?= make_parents(Worktree, [<<"lean">>, <<"PEqualNP">>, <<"Outside">>]),
            Staged = filename:join(Dir, Name),
            ok ?= file:write_file(Staged, Bytes, [raw, binary, exclusive]),
            ok ?= file:change_mode(Staged, 8#400),
            {ok, Uid} ?= effective_uid(),
            Terms = filename:join(Temp, <<"assignment.json">>),
            ok ?= file:write_file(Terms, Assignment, [raw, binary, exclusive]),
            ok ?= file:change_mode(Terms, 8#400),
            Output = filename:join(Temp, <<"guard-output">>),
            ok ?= file:make_dir(Output),
            ok ?= file:change_mode(Output, 8#700),
            ok ?= guards(Timeout, Guard, Worktree, Environment, Pin, Gap, Staged, Digest, Uid,
                         {Terms, Assignment, Output}, [<<"gap">>, <<"imports">>, <<"closure">>]),
            % Use a fresh Git configuration for the credential-bearing
            % push, independent of what the guard's local tools wrote.
            Repository = filename:join(Temp, <<"publish">>),
            ok ?= file:make_dir(Repository),
            {ok, _} ?= init_git(Control, Repository),
            Blob = binary:encode_hex(crypto:hash(sha,
                       [<<"blob ">>, integer_to_binary(byte_size(Bytes)), <<0>>, Bytes]), lowercase),
            {ok, Commit, Blob} ?= make_commit(Control, Repository, Environment, Owner,
                                               Pin, Lease, Gap, Digest, Assigned, Staged),
            {ok, {Control, Repository, Environment, Commit}, Commit, Blob}
        else
            {error, {guard, Mode}} -> {error, <<"pinned upstream ", Mode/binary, " guard was not confirmed">>};
            {error, {guard_checkout, Reason}} -> {error, Reason};
            _ -> stage_error()
        end
    catch
        _:_ -> stage_error()
    end.

stage_error() -> {error, <<"cannot prepare an exact single-file commit from the pinned proof repository">>}.

checkout_guards({Git, Timeout}, Dir, Env) ->
    % Guards still see the entire immutable pinned tree. Only this local
    % materialization gets a longer wall budget; no remote effect is reserved.
    Args = git_args(["checkout-index", "-a"]),
    case command_result(Timeout, Git, Dir, Env, Args, 60) of
        {ok, _} -> ok;
        {error, Cause} ->
            Detail = case Cause of
                {exit, 124} -> <<"deadline exceeded">>;
                {exit, 137} -> <<"command killed">>;
                {exit, Status} -> <<"command failed (exit ", (integer_to_binary(Status))/binary, ")">>;
                collector_deadline -> <<"completion not observed before collector deadline">>;
                output_limit -> <<"command output exceeded the capture limit">>;
                port_error -> <<"command port could not be opened or monitored">>
            end,
            {error, {guard_checkout, <<"pinned guard tree checkout-index -a: ", Detail/binary>>}}
    end.

init_git(Control, Dir) ->
    git(Control, Dir, #{}, ["init", "--quiet", "--object-format=sha1", "--template=", "."]).

executables(Guard) ->
    Path = executable_path(),
    {ok, Uid} = effective_uid(),
    case {os:find_executable("git", Path), os:find_executable("timeout", Path),
          file:read_file_info(Guard, ?INFO)} of
        {Git, Timeout, {ok, #file_info{type = regular, uid = GuardUid, mode = Mode}}}
          when is_list(Git), is_list(Timeout), Mode band 8#111 =/= 0,
               Mode band 8#6022 =:= 0, (GuardUid =:= Uid orelse GuardUid =:= 0) ->
            {ok, Git, Timeout};
        _ -> error
    end.

alternate_objects(Raw) ->
    case Raw of
        <<"/", _/binary>> when byte_size(Raw) > 2 ->
            Size = byte_size(Raw) - 1,
            <<Path:Size/binary, "\n">> = Raw,
            case binary:match(Path, [<<0>>, <<"\n">>, <<"\r">>, <<":">>, <<"\\">>, <<"\"">>]) of
                nomatch -> {ok, Path};
                _ -> error
            end;
        _ -> error
    end.

make_parents(Dir, []) -> {ok, Dir};
make_parents(Dir, [Component | Rest]) ->
    New = filename:join(Dir, Component),
    case file:read_link_info(New, ?INFO) of
        {ok, #file_info{type = directory}} -> make_parents(New, Rest);
        {error, enoent} ->
            maybe
                ok ?= file:make_dir(New),
                make_parents(New, Rest)
            end;
        _ -> error
    end.

guards(_, _, _, _, _, _, _, _, _, _, []) -> ok;
guards(Timeout, Guard, Temp, Env, Pin, Gap, Path, Digest, Uid,
       {Terms, Assignment, Output} = Input, [Mode | Rest]) ->
    case command(Timeout, Guard, Temp, Env, [Mode, Temp, Pin, Gap, Path, Terms, Output], 45) of
        {ok, _} ->
            case {regular_bytes(Path, Uid), regular_bytes(Terms, Uid)} of
                {{ok, Data}, {ok, Assignment}} when is_binary(Data) ->
                    case proof_os_ffi:sha256(Data) of
                        Digest -> guards(Timeout, Guard, Temp, Env, Pin, Gap, Path, Digest, Uid, Input, Rest);
                        _ -> {error, {guard, Mode}}
                    end;
                _ -> {error, {guard, Mode}}
            end;
        _ -> {error, {guard, Mode}}
    end.

make_commit(Control, Temp, Env, Owner, Pin, Lease, Gap, Digest, Assigned, Staged) ->
    Email = <<Owner/binary, "@users.noreply.github.com">>,
    Author = Env#{"GIT_AUTHOR_NAME" => Owner, "GIT_COMMITTER_NAME" => Owner,
                  "GIT_AUTHOR_EMAIL" => Email, "GIT_COMMITTER_EMAIL" => Email,
                  "GIT_AUTHOR_DATE" => "946684800 +0000", "GIT_COMMITTER_DATE" => "946684800 +0000"},
    Message = <<"Prove ", Gap/binary, "\n\nLease: ", Lease/binary,
                "\nChecked-SHA256: ", Digest/binary>>,
    maybe
        % Add the checked raw blob without filters or executable mode.
        {ok, _} ?= git(Control, Temp, Env, ["read-tree", Pin]),
        {ok, Blob} ?= git_sha(git(Control, Temp, Env, ["hash-object", "--no-filters", "-w", "--", Staged])),
        {ok, _} ?= git(Control, Temp, Env, ["update-index", "--add", "--cacheinfo",
                                          <<"100644,", Blob/binary, ",", Assigned/binary>>]),
        {ok, Tree} ?= git_sha(git(Control, Temp, Env, ["write-tree"])),
        {ok, Commit} ?= git_sha(git(Control, Temp, Author, ["commit-tree", Tree, "-p", Pin, "-m", Message])),
        {ok, <<Commit:40/binary, " ", Pin:40/binary, "\n">>} ?=
            git(Control, Temp, Env, ["rev-list", "--parents", "--max-count=1", Commit]),
        Zero = <<"0000000000000000000000000000000000000000">>,
        Expected = <<":000000 100644 ", Zero/binary, " ", Blob/binary,
                     " A", 0, Assigned/binary, 0>>,
        {ok, Expected} ?= git(Control, Temp, Env,
                              ["diff-tree", "--raw", "--no-commit-id", "--no-abbrev", "--no-renames",
                               "-r", "-z", Pin, Commit]),
        {ok, Commit, Blob}
    end.

git_sha({ok, <<Sha:40/binary, "\n">>}) ->
    case re:run(Sha, <<"\\A[0-9a-f]{40}\\z">>, [{capture, none}]) of
        match -> {ok, Sha};
        _ -> error
    end;
git_sha(_) -> error.

push(Session, Prepared, Owner, Branch) ->
    push_leased(Session, Prepared, Owner, Branch, <<>>).

push_repair(Session, Prepared, Owner, Branch, OldHead) ->
    case git_sha({ok, <<OldHead/binary, "\n">>}) of
        {ok, OldHead} when OldHead =/= <<"0000000000000000000000000000000000000000">> ->
            push_leased(Session, Prepared, Owner, Branch, OldHead);
        _ -> {error, <<"invalid exact fork lease for repair">>}
    end.

push_leased({_, GitOrigin, Ca, _, Token}, {Control, Temp, Env, Commit}, Owner, Branch, OldHead) ->
    Prefix = <<"Authorization: Basic ">>,
    Encoded = base64:encode(<<"x-access-token:", Token/binary>>),
    Header = <<Prefix/binary, Encoded/binary>>,
    Ref = <<"refs/heads/", Branch/binary>>,
    Destination = <<GitOrigin/binary, "/", Owner/binary, "/pequalnp-proofs.git">>,
    Options = [{"http.extraHeader", Header}, {"http.sslVerify", "true"},
               {"http.followRedirects", "false"}, {"http.version", "HTTP/1.1"},
               {"http.lowSpeedLimit", "1"}, {"http.lowSpeedTime", "15"}],
    Config = case Ca of none -> Options; {some, Path} -> [{"http.sslCAInfo", Path} | Options] end,
    GitEnv = git_config(Config, 0, Env#{"GIT_CONFIG_COUNT" => integer_to_list(length(Config))}),
    case git(Control, Temp, GitEnv,
             ["-c", "credential.helper=", "push", "--porcelain", "--no-verify", "--no-follow-tags", "--signed=false",
              <<"--force-with-lease=", Ref/binary, ":", OldHead/binary>>, "--", Destination,
              <<Commit/binary, ":", Ref/binary>>], 60) of
        {ok, _} -> {ok, nil};
        _ -> {error, <<"fork push acknowledgement was not confirmed">>}
    end.

git_config([], _, Acc) -> Acc;
git_config([{Key, Value} | Rest], Number, Acc) ->
    Suffix = integer_to_list(Number),
    git_config(Rest, Number + 1, Acc#{("GIT_CONFIG_KEY_" ++ Suffix) => Key,
                                     ("GIT_CONFIG_VALUE_" ++ Suffix) => Value}).

git(Control, Dir, Env, Args) -> git(Control, Dir, Env, Args, 15).
git({Git, Timeout}, Dir, Env, Args, Seconds) ->
    command(Timeout, Git, Dir, Env, git_args(Args), Seconds).

git_args(Args) ->
    ["-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", "-c", "protocol.file.allow=never" | Args].

command(Timeout, Program, Dir, Env, Args, Seconds) ->
    case command_result(Timeout, Program, Dir, Env, Args, Seconds) of
        {ok, _} = Ok -> Ok;
        {error, _} -> error
    end.

command_result(Timeout, Program, Dir, Env, Args, Seconds) ->
    try
        % Do not inherit shell, credential, proxy, trace, or Git configuration
        % variables. The explicit Git authorization header exists only in the
        % trusted subprocess environment, never argv, disk, or returned output.
        Base = #{"PATH" => executable_path(), "LC_ALL" => "C", "HOME" => "/nonexistent",
                 "GIT_CONFIG_NOSYSTEM" => "1", "GIT_CONFIG_GLOBAL" => "/dev/null",
                 "GIT_NO_REPLACE_OBJECTS" => "1", "GIT_TERMINAL_PROMPT" => "0",
                 "GIT_OPTIONAL_LOCKS" => "0", "GIT_ALLOW_PROTOCOL" => "https"},
        Inherited = [{hd(string:split(Var, "=", leading)), false} || Var <- os:getenv()],
        Settings = [{Key, os_string(Value)} || {Key, Value} <- maps:to_list(maps:merge(Base, Env))],
        Clear = [{Key, false} || {Key, false} <- Inherited, not lists:keymember(Key, 1, Settings)],
        Port = open_port({spawn_executable, Timeout}, [binary, eof, exit_status, stderr_to_stdout,
            {cd, Dir}, {env, Clear ++ Settings},
            {args, ["--kill-after=2s", integer_to_list(Seconds) ++ "s", Program | Args]}]),
        try collect(Port, erlang:monotonic_time(millisecond) + (Seconds + 3) * 1000, 0, [], false, false)
        after catch port_close(Port) end
    catch
        _:_ -> {error, port_error}
    end.

executable_path() ->
    LaunchPath = os:getenv("PATH", "/usr/bin:/bin"),
    string:join([Dir || [$/ | _] = Dir <- string:split(LaunchPath, ":", all)], ":").

os_string(Value) when is_binary(Value) -> binary_to_list(Value);
os_string(Value) -> Value.

collect(_, _, _, Chunks, true, true) -> {ok, iolist_to_binary(lists:reverse(Chunks))};
collect(Port, Deadline, Size, Chunks, End, Exited) ->
    receive
        {Port, {data, Bytes}} when Size + byte_size(Bytes) =< ?MAX_COMMAND ->
            collect(Port, Deadline, Size + byte_size(Bytes), [Bytes | Chunks], End, Exited);
        {Port, {data, _}} -> {error, output_limit};
        {Port, eof} -> collect(Port, Deadline, Size, Chunks, true, Exited);
        {Port, {exit_status, 0}} -> collect(Port, Deadline, Size, Chunks, End, true);
        {Port, {exit_status, Status}} -> {error, {exit, Status}}
    after max(0, Deadline - erlang:monotonic_time(millisecond)) -> {error, collector_deadline}
    end.
