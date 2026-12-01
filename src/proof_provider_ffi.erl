-module(proof_provider_ffi).
-export([post/3, decode_json/1, bridge/3, github_graphql/3,
         github_notifications/3, utc_second/1, desk_request/5,
         desk_lease_id/1, desk_expiry/1, desk_statement/1,
         desk_gap_id/1, desk_handle/1, desk_imports/1, desk_release_reason/1,
         desk_json/1, strict_json/1, intake_fixture_origin/1, intake_request/6,
         intake_delay_ms/1, intake_trusted_stop/2, intake_owner_locked/1]).
-include_lib("kernel/include/file.hrl").

-define(PROFILE, proof_provider_https).
-define(GITHUB_PROFILE, proof_github_https).
-define(DESK_PROFILE, proof_desk_https).
-define(INTAKE_PROFILE, proof_intake_https).
-define(INTAKE_DEADLINE_MS, 8000).
-define(INTAKE_REQUEST_MS, 7000).
-define(INTAKE_CONNECT_MS, 2500).
-define(INTAKE_MAX_DELAY_S, 2147483647).
-define(INTAKE_STOP_MAX, 4096).
-define(DEADLINE_MS, 120000).
-define(REQUEST_MS, 110000).
-define(CONNECT_MS, 10000).
-define(MAX_KEY_BYTES, 8192).
-define(MAX_RESPONSE_BYTES, 2097152).

%% One newline-delimited request to an operator-selected executable, no shell.
%% The result is committed only after a single framed response and clean exit.
bridge(Executable, Args, Request) when byte_size(Request) < 131072 ->
    try
        Port = open_port({spawn_executable, Executable},
                         [{args, Args}, binary, use_stdio, exit_status,
                          {line, ?MAX_RESPONSE_BYTES}]),
        try
            true = erlang:port_command(Port, [Request, $\n], [nosuspend]),
            await_bridge(Port, erlang:monotonic_time(millisecond) + ?DEADLINE_MS, none)
        after
            catch port_close(Port)
        end
    catch
        _:_ -> bridge_error()
    end;
bridge(_, _, _) -> bridge_error().

await_bridge(Port, Deadline, Answer) ->
    receive
        {Port, {data, {eol, Body}}} when Answer =:= none ->
            await_bridge(Port, Deadline, Body);
        {Port, {data, _}} -> bridge_error();
        {Port, {exit_status, 0}} when is_binary(Answer) -> {ok, Answer};
        {Port, {exit_status, _}} -> bridge_error()
    after max(0, Deadline - erlang:monotonic_time(millisecond)) ->
        {error, <<"Codex bridge deadline expired">>}
    end.

bridge_error() -> {error, <<"Codex bridge did not return a confirmed result">>}.

-spec post(binary(), binary(), iodata()) -> {ok, binary()} | {error, binary()}.
post(Endpoint, KeyFile, Payload) ->
    exchange(Endpoint, KeyFile, provider, Payload).

github_graphql(Origin, KeyFile, Payload) ->
    case github_origin(Origin) of
        true -> exchange(<<Origin/binary, "/graphql">>, KeyFile, graphql, Payload);
        false -> github_origin_error()
    end.

github_notifications(Origin, KeyFile, Page)
  when is_integer(Page), Page > 0, Page =< 2147483647 ->
    case github_origin(Origin) of
        true ->
            URL = <<Origin/binary, "/notifications?all=true&participating=true",
                    "&per_page=50&page=", (integer_to_binary(Page))/binary>>,
            exchange(URL, KeyFile, notifications, []);
        false -> github_origin_error()
    end;
github_notifications(_, _, _) -> {error, <<"GitHub notification page is invalid">>}.

github_origin(<<"https://api.github.com">>) -> true;
github_origin(Origin) -> loopback_origin(Origin).

loopback_origin(Origin) ->
    case re:run(Origin,
                <<"\\Ahttps://(?:localhost|127\\.0\\.0\\.1|\\[::1\\])(?::[0-9]{1,5})?\\z">>,
                [{capture, none}]) of
        match ->
            case https_endpoint(Origin) of {ok, _} -> true; _ -> false end;
        nomatch -> false
    end.

github_origin_error() ->
    {error, <<"GitHub API origin must be https://api.github.com or a loopback HTTPS origin">>}.

desk_request(Origin, Fixture, Action, Lease, Reason) ->
    case desk_origin(Origin, Fixture) andalso desk_lease_id(Lease) of
        true ->
            case desk_path(Action, Lease, Reason) of
                {ok, Path} ->
                    exchange(<<Origin/binary, Path/binary>>, none, {desk, Action, nil}, []);
                error -> {error, <<"Invalid desk request">>}
            end;
        false -> {error, <<"Invalid desk origin or lease identity">>}
    end.

desk_origin(<<"https://pequalnp.com">>, false) -> true;
desk_origin(Origin, true) when is_binary(Origin), byte_size(Origin) =< 32 ->
    loopback_origin(Origin);
desk_origin(_, _) -> false.

desk_path(<<"lease">>, Lease, <<>>) -> {ok, <<"/desk/lease?id=", Lease/binary>>};
desk_path(<<"beat">>, Lease, <<>>) -> {ok, <<"/desk/beat?lease=", Lease/binary>>};
desk_path(<<"release">>, Lease, Reason) ->
    case desk_release_reason(Reason) of
        true -> {ok, <<"/desk/release?lease=", Lease/binary, "&reason=", Reason/binary>>};
        false -> error
    end;
desk_path(_, _, _) -> error.

intake_fixture_origin(Origin) -> desk_origin(Origin, true).

intake_request(Origin, Fixture, Action, First, Second, Level) ->
    case desk_origin(Origin, Fixture) andalso (Fixture orelse intake_owner()) of
        true ->
            case intake_path(Action, First, Second, Level) of
                {ok, Path} ->
                    exchange(<<Origin/binary, Path/binary>>, none,
                             {intake, Action, nil}, []);
                error -> {error, <<"Invalid native desk request">>}
            end;
        false -> {error, <<"Native desk request lacks an authorized owner or valid origin">>}
    end.

intake_path(Action, Handle, Model, Level)
  when Action =:= <<"take">>; Action =:= <<"take-another">> ->
    case desk_handle(Handle) andalso intake_model(Model)
        andalso (Level =:= <<"solid">> orelse Level =:= <<"warmup">>) of
        true ->
            Another = case Action of
                <<"take-another">> -> <<"&another=1">>;
                _ -> <<>>
            end,
            {ok, <<"/desk/next?handle=", Handle/binary, "&model=", Model/binary,
                   "&kind=prove&level=", Level/binary, Another/binary>>};
        false -> error
    end;
intake_path(Action, Lease, Reason, <<>>) ->
    case desk_lease_id(Lease) of
        true -> desk_path(Action, Lease, Reason);
        false -> error
    end;
intake_path(_, _, _, _) -> error.

intake_model(Model) when is_binary(Model), byte_size(Model) =< 96 ->
    re:run(Model, <<"\\A[A-Za-z0-9][A-Za-z0-9._-]*\\z">>,
           [{capture, none}]) =:= match;
intake_model(_) -> false.

%% The launcher clears the selector, validates the native owner config, and
%% takes its own flock before exporting the canonical private root to BEAM.
%% A selector alone never authorizes requests; fd 9 must still own that inode.
intake_owner() ->
    case proof_os_ffi:env(<<"PNP_NATIVE_INTAKE_OWNER">>) of
        {ok, State} -> intake_lock_held(State);
        _ -> false
    end.

intake_owner_locked(State) ->
    proof_os_ffi:env(<<"PNP_NATIVE_INTAKE_OWNER">>) =:= {ok, State}
        andalso intake_lock_held(State).

intake_lock_held(State) ->
    try
        maybe
            {ok, #file_info{uid = Uid, mode = Mode}} ?= intake_real_dir(State),
            true ?= Mode band 8#7777 =:= 8#700,
            Lock = filename:join(State, <<"intake.lock">>),
            {ok, #file_info{type = regular, uid = Uid, mode = LockMode,
                            links = 1} = OnDisk} ?= file:read_link_info(Lock, [raw]),
            true ?= LockMode band 8#7777 =:= 8#600,
            {ok, Open} ?= file:read_file_info(<<"/proc/self/fd/9">>, [raw]),
            true ?= intake_same_entry(OnDisk, Open),
            {ok, Info} ?= file:read_file(<<"/proc/self/fdinfo/9">>),
            re:run(Info, <<"(?m)^lock:[ \\t]+[0-9]+:[ \\t]+FLOCK[ \\t]+ADVISORY[ \\t]+WRITE[ \\t]+">>,
                   [{capture, none}]) =:= match
        else
            _ -> false
        end
    catch
        _:_ -> false
    end.

%% The accepted-state publisher, not a worker worktree, controls this root.
%% An absent marker is the only unambiguous false result. STOP contents are
%% opaque; only the presence of a bounded, regular accepted marker matters.
intake_trusted_stop(State, Live) ->
    Error = {error, <<"Trusted accepted STOP state could not be confirmed">>},
    try
        maybe
            {ok, #file_info{mode = Mode} = Before} ?= intake_real_dir(State),
            true ?= Mode band 8#022 =:= 0,
            Stop = filename:join(State, <<"STOP">>),
            {ok, Stopped} ?= intake_stop_entry(Stop),
            true ?= Stopped orelse not Live orelse intake_recent_check(State),
            {ok, After} ?= intake_real_dir(State),
            true ?= intake_same_entry(Before, After),
            {ok, Stopped}
        else
            _ -> Error
        end
    catch
        _:_ -> Error
    end.

intake_stop_entry(Path) ->
    case file:read_link_info(Path, [raw]) of
        {error, enoent} -> {ok, false};
        {ok, #file_info{type = regular, size = Size, mode = Mode, links = 1}}
          when Size =< ?INTAKE_STOP_MAX, Mode band 8#022 =:= 0 ->
            {ok, true};
        _ -> error
    end.

%% A fresh absence attestation comes from the trusted accepted-main watcher.
%% A STOP always wins, including when the watcher is stale.
intake_recent_check(State) ->
    Checked = filename:join(State, <<"checked-at">>),
    case file:read_link_info(Checked, [raw, {time, posix}]) of
        {ok, #file_info{type = regular, size = 0, mode = Mode, links = 1, mtime = At}}
          when Mode band 8#022 =:= 0 ->
            Age = erlang:system_time(second) - At,
            Age >= -2 andalso Age =< 120;
        _ -> false
    end.

intake_real_dir(Path) when is_binary(Path), byte_size(Path) =< 4096 ->
    case binary:split(Path, <<"/">>, [global]) of
        [<<>> | [_ | _] = Parts] -> intake_dir_parts(<<"/">>, Parts);
        _ -> error
    end;
intake_real_dir(_) -> error.

intake_dir_parts(Parent, [Part | Rest])
  when Part =/= <<>>, Part =/= <<".">>, Part =/= <<"..">> ->
    Dir = filename:join(Parent, Part),
    case file:read_link_info(Dir, [raw]) of
        {ok, #file_info{type = directory}} = Result when Rest =:= [] -> Result;
        {ok, #file_info{type = directory}} -> intake_dir_parts(Dir, Rest);
        _ -> error
    end;
intake_dir_parts(_, _) -> error.

intake_same_entry(#file_info{type = Type, uid = Uid, mode = Mode, inode = Inode,
                             major_device = Major, minor_device = Minor},
                  #file_info{type = Type, uid = Uid, mode = Mode, inode = Inode,
                             major_device = Major, minor_device = Minor}) -> true;
intake_same_entry(_, _) -> false.

intake_delay_ms(Value) when is_integer(Value), Value >= 0, Value =< ?INTAKE_MAX_DELAY_S ->
    {ok, Value * 1000};
intake_delay_ms(Value) when is_float(Value), Value >= 0, Value =< ?INTAKE_MAX_DELAY_S ->
    {ok, ceil(Value * 1000)};
intake_delay_ms(_) -> {error, nil}.

desk_release_reason(<<"submitted">>) -> true;
desk_release_reason(<<"hypothesis_too_weak">>) -> true;
desk_release_reason(<<"missing_lemma">>) -> true;
desk_release_reason(<<"statement_seems_false">>) -> true;
desk_release_reason(<<"does_not_elaborate">>) -> true;
desk_release_reason(<<"out_of_time">>) -> true;
desk_release_reason(<<"other">>) -> true;
desk_release_reason(_) -> false.

desk_lease_id(Lease) when is_binary(Lease), byte_size(Lease) =:= 36 ->
    re:run(Lease,
           <<"\\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\\z">>,
           [{capture, none}]) =:= match;
desk_lease_id(_) -> false.

desk_gap_id(Gap) when is_binary(Gap), byte_size(Gap) =< 160 ->
    re:run(Gap, <<"\\AL-[a-z0-9]+(?:-[a-z0-9]+)+\\z">>,
           [{capture, none}]) =:= match;
desk_gap_id(_) -> false.

desk_handle(Handle) when is_binary(Handle), byte_size(Handle) =< 39 ->
    re:run(Handle, <<"\\A[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*\\z">>,
           [{capture, none}]) =:= match;
desk_handle(_) -> false.

desk_imports([]) -> true;
desk_imports(Imports) ->
    {ok, Pattern} = re:compile(<<"\\A(?:PEqualNP|Mathlib)(?:\\.[A-Za-z0-9_]+)*\\z">>),
    lists:all(fun(Module) -> re:run(Module, Pattern, [{capture, none}]) =:= match end,
              Imports).

%% Accept an explicit RFC3339 timezone. Sub-millisecond precision rounds
%% down, never extending the lease. Refuse invalid dates and offsets.
desk_expiry(Stamp) when is_binary(Stamp), byte_size(Stamp) =< 32 ->
    case re:run(Stamp,
                <<"\\A([0-9]{4})-([0-9]{2})-([0-9]{2})T"
                  "(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
                  "(?:\\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])\\z">>,
                [{capture, all_but_first, binary}]) of
        {match, [Y, M, D]} ->
            case calendar:valid_date(binary_to_integer(Y), binary_to_integer(M),
                                     binary_to_integer(D)) of
                true ->
                    try calendar:rfc3339_to_system_time(Stamp, [{unit, microsecond}]) of
                        Micros when Micros >= 1000 -> {ok, Micros div 1000};
                        _ -> {error, nil}
                    catch
                        error:_ -> {error, nil}
                    end;
                false -> {error, nil}
            end;
        nomatch -> {error, nil}
    end;
desk_expiry(_) -> {error, nil}.

desk_json(Body) ->
    case strict_json(Body) of
        {ok, Object} when is_map(Object) -> {ok, Object};
        _ -> {error, nil}
    end.

%% Exact readbacks cannot admit contradictory duplicate keys.
%% Do not return parser exceptions or raw inputs.
strict_json(Body) when is_binary(Body), byte_size(Body) =< ?MAX_RESPONSE_BYTES ->
    try json:decode(Body, nil, #{
        object_start => fun(_) -> #{} end,
        object_push => fun strict_object_push/3,
        object_finish => fun(Object, Outer) -> {Object, Outer} end
    }) of
        {Value, nil, <<>>} -> {ok, Value};
        _ -> {error, nil}
    catch
        error:_ -> {error, nil}
    end;
strict_json(_) -> {error, nil}.

strict_object_push(Key, _, Object) when is_map_key(Key, Object) ->
    error(duplicate_key);
strict_object_push(Key, Value, Object) ->
    Object#{Key => Value}.

%% Lexical term guard from the public reference client. This is not Lean
%% verification; the accepted bytes still require the pinned sandbox checker.
desk_statement(Statement) when is_binary(Statement), byte_size(Statement) =< 80000 ->
    try
        statement_brackets(Statement, [], 0) andalso
        re:run(Statement, <<"[^\\p{Z}\\n]">>, [unicode, {capture, none}]) =:= match
        andalso
        re:run(Statement,
               <<"[#\"`$«»]|(?!\\n)[\\p{Cc}\\p{Cf}\\p{Zl}\\p{Zp}\\p{Co}]"
                 "|--|/-|-/|@\\[|(?<![\\p{L}\\p{N}_'!?])'|[\\p{L}\\p{N}_'!?]%"/utf8>>,
               [unicode, {capture, none}]) =:= nomatch
        andalso
        re:run(Statement,
               <<"(?:by|by_elab|run_tac|run_cmd|run_elab|run_meta|native_decide|native|"
                 "unsafe|implemented_by|extern|initialize|builtin_initialize|macro|"
                 "macro_rules|syntax|elab|elab_rules|notation|notation3|infix|infixl|infixr|"
                 "prefix|postfix|def|theorem|lemma|example|abbrev|instance|axiom|opaque|"
                 "structure|class|inductive|attribute|set_option|open|import|namespace|"
                 "section|end|mutual|deriving|simproc|dsimproc|termination_by|decreasing_by|"
                 "Lean|IO|EIO|BaseIO|System|reduceBool|reduceNat|ofReduceBool|ofReduceNat|"
                 "evalExpr|unsafeIO|unsafeBaseIO|unsafeEIO|unsafeCast)(?![A-Za-z0-9_'!?])"
                 "|[A-Za-z_][A-Za-z0-9_'!?]*(*SKIP)(*F)">>,
               [{capture, none}]) =:= nomatch
    catch
        error:_ -> false
    end;
desk_statement(_) -> false.

statement_brackets(<<>>, Stack, _) -> Stack =:= [];
statement_brackets(<<C/utf8, Rest/binary>>, Stack, Count) when Count < 20000 ->
    case C of
        $( -> statement_brackets(Rest, [$) | Stack], Count + 1);
        $[ -> statement_brackets(Rest, [$] | Stack], Count + 1);
        ${ -> statement_brackets(Rest, [$} | Stack], Count + 1);
        $⟨ -> statement_brackets(Rest, [$⟩ | Stack], Count + 1);
        $⦃ -> statement_brackets(Rest, [$⦄ | Stack], Count + 1);
        $⟦ -> statement_brackets(Rest, [$⟧ | Stack], Count + 1);
        $‹ -> statement_brackets(Rest, [$› | Stack], Count + 1);
        _ when C =:= $); C =:= $]; C =:= $}; C =:= $⟩; C =:= $⦄;
               C =:= $⟧; C =:= $› ->
            case Stack of
                [C | Outer] -> statement_brackets(Rest, Outer, Count + 1);
                _ -> false
            end;
        _ -> statement_brackets(Rest, Stack, Count + 1)
    end;
statement_brackets(_, _, _) -> false.

utc_second(Millis) ->
    Second = erlang:convert_time_unit(Millis, millisecond, second),
    list_to_binary(calendar:system_time_to_rfc3339(Second, [{offset, "Z"}])).

exchange(Endpoint, KeyFile, Mode, Payload) ->
    Deadline = case Mode of
        {intake, _, _} -> ?INTAKE_DEADLINE_MS;
        _ -> ?DEADLINE_MS
    end,
    Owner = self(),
    % Bound the caller's wait even during OTP startup and request dispatch.
    Reply = alias(),
    {Worker, Monitor} = spawn_monitor(fun() ->
        process_flag(sensitive, true),
        Cancellation = {monitor(process, Owner), Reply},
        Reply ! {Reply, guarded_request(Endpoint, KeyFile, Mode, Payload, Cancellation)}
    end),
    try
        receive
            {Reply, Result} -> sanitize(Mode, Result);
            {'DOWN', Monitor, process, Worker, _} -> sanitize(Mode, transport_error())
        after Deadline ->
            Worker ! {cancel, Reply},
            sanitize(Mode, timeout_error())
        end
    after
        unalias(Reply),
        demonitor(Monitor, [flush]),
        receive {Reply, _} -> ok after 0 -> ok end
    end.

-spec decode_json(binary()) -> {ok, term()} | {error, binary()}.
decode_json(Response) ->
    % Never return an OTP parser exception: it may carry raw response bytes.
    try
        {ok, json:decode(Response)}
    catch
        error:_ -> {error, <<"Provider response is not valid JSON">>}
    end.

guarded_request(Endpoint, KeyFile, Mode, Payload, Cancellation) ->
    try
        maybe
            {ok, URL} ?= https_endpoint(Endpoint),
            ok ?= start_transport(profile(Mode)),
            {ok, TLS} ?= tls_options(),
            {ok, Token} ?= request_token(Mode, KeyFile),
            send_if_active(URL, TLS, Token, Mode, Payload, Cancellation)
        end
    catch
        _:_ -> transport_error()
    end.

request_token({desk, _, _}, none) -> {ok, none};
request_token({intake, _, _}, none) -> {ok, none};
request_token(_, KeyFile) -> read_token(KeyFile).

https_endpoint(Endpoint) ->
    case uri_string:normalize(Endpoint, [return_map]) of
        #{scheme := <<"https">>, host := Host} = URI
          when Host =/= <<>>, not is_map_key(userinfo, URI),
               not is_map_key(fragment, URI) ->
            case maps:get(port, URI, 443) of
                Port when is_integer(Port), Port > 0, Port =< 65535 ->
                    {ok, uri_string:recompose(URI)};
                _ -> endpoint_error()
            end;
        _ -> endpoint_error()
    end.

profile(provider) -> ?PROFILE;
profile({desk, _, _}) -> ?DESK_PROFILE;
profile({intake, _, _}) -> ?INTAKE_PROFILE;
profile(_) -> ?GITHUB_PROFILE.

start_transport(Profile) ->
    case application:ensure_all_started([inets, ssl]) of
        {ok, _} ->
            case supported_inets() of
                true -> start_profile(Profile);
                false -> {error, <<"Provider requires OTP inets 9.6.2.3 or newer">>}
            end;
        {error, _} -> {error, <<"Provider could not start OTP HTTPS services">>}
    end.

% Older httpc builds silently ignore request limits or autoretry=0.
supported_inets() ->
    case application:get_key(inets, vsn) of
        {ok, Version} ->
            [list_to_integer(Part) || Part <- string:split(Version, ".", all)]
                >= [9, 6, 2, 3];
        undefined -> false
    end.

start_profile(Profile) ->
    % Do not inherit cookies, proxies, or pooled sessions from the default profile.
    case inets:start(httpc, [{profile, Profile}]) of
        {ok, _} -> ok;
        {error, {already_started, _}} -> ok;
        {error, _} -> {error, <<"Provider could not start its OTP HTTP client">>}
    end.

tls_options() ->
    % Explicit verify_peer with OS roots and HTTPS hostname matching.
    try httpc:ssl_verify_host_options(true) of
        Options -> {ok, Options}
    catch
        _:_ -> {error, <<"Provider could not load trusted TLS CA certificates">>}
    end.

read_token(Path) ->
    case file:open(Path, [read, raw, binary]) of
        {ok, File} ->
            try file:read(File, ?MAX_KEY_BYTES + 1) of
                {ok, Bytes} when byte_size(Bytes) =< ?MAX_KEY_BYTES ->
                    validate_token(Bytes);
                {ok, _} -> {error, <<"Provider key file exceeds the size limit">>};
                eof -> invalid_token();
                {error, _} -> {error, <<"Provider key file could not be read">>}
            after
                file:close(File)
            end;
        {error, enoent} -> {error, <<"Provider key file was not found">>};
        {error, eacces} -> {error, <<"Provider key file is not readable">>};
        {error, _} -> {error, <<"Provider key file could not be opened">>}
    end.

validate_token(Bytes) ->
    try string:trim(Bytes, both, " \t\r\n") of
        Token ->
            % Bearer token grammar (RFC 6750); disallows header injection.
            case re:run(Token, <<"^[A-Za-z0-9._~+/-]+=*$">>,
                        [dollar_endonly, {capture, none}]) of
                match -> {ok, Token};
                nomatch -> invalid_token()
            end
    catch
        _:_ -> invalid_token()
    end.

send_if_active(URL, TLS, Token, Mode, Payload, {OwnerMonitor, Reply} = Cancellation) ->
    receive
        {'DOWN', OwnerMonitor, process, _, _} -> timeout_error();
        {cancel, Reply} -> timeout_error()
    after 0 ->
        request(URL, TLS, Token, Mode, Payload, Cancellation)
    end.

request(URL, TLS, Token, Mode, Payload, Cancellation) ->
    {Method, Request} = http_request(Mode, URL, Token, Payload),
    {Connect, RequestTimeout} = request_timeouts(Mode),
    HTTP = [{ssl, TLS}, {autoredirect, false}, {autoretry, 0},
            {connect_timeout, Connect}, {timeout, RequestTimeout}],
    % Nonempty per-request socket options force a fresh Connection: close
    % handler; inets does not requeue its current request on a remote close.
    Options = [{sync, false}, {full_result, Mode =/= provider}, {body_format, binary},
               {max_header_size, 16384},
               {max_body_size, ?MAX_RESPONSE_BYTES},
               {socket_opts, [{send_timeout, Connect}, {send_timeout_close, true}]}],
    Sent = erlang:system_time(second),
    case httpc:request(Method, Request, HTTP, Options, profile(Mode)) of
        {ok, RequestId} ->
            await_response(RequestId, sent_mode(Mode, Sent), Cancellation, RequestTimeout);
        {error, Reason} -> response_result(Mode, {error, Reason})
    end.

request_timeouts({intake, _, _}) -> {?INTAKE_CONNECT_MS, ?INTAKE_REQUEST_MS};
request_timeouts(_) -> {?CONNECT_MS, ?REQUEST_MS}.

http_request(provider, URL, Token, Payload) ->
    {post, {URL, [{"authorization", ["Bearer ", Token]}, {"accept", "application/json"}],
            "application/json", Payload}};
http_request({desk, Action, _}, URL, none, []) ->
    Headers = [{"accept", "application/json"}, {"user-agent", "pnp-proof-runtime"}],
    case Action of
        <<"lease">> -> {get, {URL, [{"cache-control", "no-store"} | Headers]}};
        _ -> {post, {URL, Headers, "application/json", <<>>}}
    end;
http_request({intake, Action, _}, URL, none, []) ->
    case Action of
        Action when Action =:= <<"take">>; Action =:= <<"take-another">> ->
            {get, {URL, [{"cache-control", "no-cache, no-store"},
                         {"accept", "application/json"},
                         {"user-agent", "pnp-proof-runtime"}]}};
        _ -> http_request({desk, Action, nil}, URL, none, [])
    end;
http_request(Mode, URL, Token, Payload) ->
    Headers = [{"authorization", ["Bearer ", Token]},
               {"accept", "application/vnd.github+json"},
               {"user-agent", "pnp-proof-runtime"},
               {"x-github-api-version", "2022-11-28"}],
    case Mode of
        graphql -> {post, {URL, Headers, "application/json", Payload}};
        notifications -> {get, {URL, Headers}}
    end.

await_response(RequestId, Mode, {OwnerMonitor, Reply}, RequestTimeout) ->
    receive
        {http, {RequestId, Response}} -> response_result(Mode, Response);
        {'DOWN', OwnerMonitor, process, _, _} -> cancel_request(RequestId, Mode);
        {cancel, Reply} -> cancel_request(RequestId, Mode)
    after RequestTimeout ->
        cancel_request(RequestId, Mode)
    end.

cancel_request(RequestId, Mode) ->
    httpc:cancel_request(RequestId, profile(Mode)),
    timeout_error().

sent_mode({desk, <<"lease">>, _}, Sent) -> {desk, <<"lease">>, Sent};
sent_mode({intake, <<"lease">>, _}, Sent) -> {intake, <<"lease">>, Sent};
sent_mode(Mode, _) -> Mode.

fresh_desk_read(Headers, Sent) ->
    case {[Value || {"date", Value} <- Headers],
          [Value || {"cache-control", Value} <- Headers],
          [Value || {"age", Value} <- Headers]} of
        {[Date], ["no-store"], Age} when Age =:= []; Age =:= ["0"] ->
            try
                DateTime = httpd_util:convert_request_date(Date),
                Stamp = calendar:datetime_to_gregorian_seconds(DateTime) - 62167219200,
                Sent =< Stamp andalso Stamp =< erlang:system_time(second)
            catch _:_ -> false
            end;
        _ -> false
    end.

response_result(provider, Response) -> response_result(Response);
response_result({desk, <<"lease">>, Sent}, {{_, 200, _}, Headers, Body})
  when is_integer(Sent), is_binary(Body), byte_size(Body) =< ?MAX_RESPONSE_BYTES ->
    case fresh_desk_read(Headers, Sent) of
        true -> {ok, {200, Body}};
        false -> transport_error()
    end;
response_result({desk, _, _}, {{_, Status, _}, _, Body})
  when is_integer(Status), Status >= 100, Status =< 599,
       is_binary(Body), byte_size(Body) =< ?MAX_RESPONSE_BYTES ->
    {ok, {Status, Body}};
response_result({desk, _, _}, _) -> transport_error();
response_result({intake, <<"lease">>, Sent}, {{_, 200, _}, Headers, Body})
  when is_integer(Sent), is_binary(Body), byte_size(Body) =< ?MAX_RESPONSE_BYTES ->
    case fresh_desk_read(Headers, Sent) of
        true -> {ok, {200, Body, none}};
        false -> transport_error()
    end;
response_result({intake, _, _}, {{_, Status, _}, Headers, Body})
  when is_integer(Status), Status >= 100, Status =< 599,
       is_binary(Body), byte_size(Body) =< ?MAX_RESPONSE_BYTES ->
    {ok, {Status, Body, intake_retry_after(Headers)}};
response_result({intake, _, _}, _) -> transport_error();
response_result(Mode, {{_, 200, _}, Headers, Body}) when is_binary(Body) ->
    case {Mode, byte_size(Body) =< ?MAX_RESPONSE_BYTES} of
        {graphql, true} -> {ok, Body};
        {notifications, true} -> {ok, {Body, has_next(Headers), poll_interval(Headers)}};
        {_, false} -> response_size_error()
    end;
response_result(_, {{_, Status, _}, _, _}) when Status >= 100, Status =< 599,
                                              is_integer(Status) ->
    {error, {http_status, Status}};
response_result(_, _) -> transport_error().

has_next(Headers) ->
    lists:any(fun
        ({"link", Value}) ->
            re:run(Value, <<";[ \\t]*rel[ \\t]*=[ \\t]*(?:\"next\"|next)(?=[,; \\t]|$)">>,
                   [caseless, {capture, none}]) =:= match;
        (_) -> false
    end, Headers).

poll_interval(Headers) ->
    case proplists:get_value("x-poll-interval", Headers) of
        undefined -> 60;
        Value ->
            case string:to_integer(string:trim(Value)) of
                {Seconds, []} when Seconds > 0, Seconds =< 2147483647 -> Seconds;
                _ -> 60
            end
    end.

intake_retry_after(Headers) ->
    case [Value || {"retry-after", Value} <- Headers] of
        [Value] -> retry_delay(string:trim(Value, both, " \t"));
        _ -> none
    end.

retry_delay(Value) ->
    case re:run(Value, <<"\\A[0-9]{1,10}\\z">>, [{capture, none}]) of
        match ->
            Millis = min(list_to_integer(Value), ?INTAKE_MAX_DELAY_S) * 1000,
            {some, Millis};
        nomatch -> retry_date(Value)
    end.

retry_date(Value) when length(Value) =:= 29 ->
    try
        DateTime = httpd_util:convert_request_date(Value),
        Seconds = calendar:datetime_to_gregorian_seconds(DateTime) - 62167219200,
        Millis = max(0, Seconds * 1000 - erlang:system_time(millisecond)),
        {some, Millis}
    catch
        _:_ -> none
    end;
retry_date(_) -> none.

sanitize(provider, Result) -> Result;
sanitize(_, {ok, _} = Result) -> Result;
sanitize({desk, _, _}, {error, _}) -> {error, <<"Desk HTTPS result unconfirmed">>};
sanitize({intake, _, _}, {error, _}) -> {error, <<"Native desk HTTPS result unconfirmed">>};
sanitize(_, {error, {http_status, Status}}) ->
    {error, <<"GitHub returned HTTP ", (integer_to_binary(Status))/binary>>};
sanitize(_, {error, _}) -> {error, <<"GitHub HTTPS request failed">>}.

response_result({200, Body}) when is_binary(Body) ->
    % inets bounds framed bodies; additionally reject oversized close-delimited bodies.
    case byte_size(Body) =< ?MAX_RESPONSE_BYTES of
        true -> {ok, Body};
        false -> response_size_error()
    end;
response_result({Status, _Body}) when is_integer(Status) ->
    {error, <<"Provider returned HTTP ", (integer_to_binary(Status))/binary>>};
response_result({error, timeout}) -> timeout_error();
response_result({error, body_too_big}) -> response_size_error();
response_result({error, {body_too_long, _}}) -> response_size_error();
response_result({error, {header_too_long, _}}) ->
    {error, <<"Provider response headers exceed the size limit">>};
response_result({error, {failed_connect, Details}}) when is_list(Details) ->
    case lists:any(fun
        ({_, _, {tls_alert, _}}) -> true;
        (_) -> false
    end, Details) of
        true -> {error, <<"Provider TLS handshake failed">>};
        false -> {error, <<"Provider HTTPS connection failed">>}
    end;
response_result(_) -> transport_error().

endpoint_error() ->
    {error, <<"Provider endpoint must be an absolute HTTPS URL with no userinfo or fragment">>}.
invalid_token() -> {error, <<"Provider key file does not contain a valid bearer token">>}.
timeout_error() -> {error, <<"Provider HTTPS request timed out">>}.
response_size_error() -> {error, <<"Provider response body exceeds the size limit">>}.
transport_error() -> {error, <<"Provider HTTPS request failed">>}.
