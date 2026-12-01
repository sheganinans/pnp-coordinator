-module(codex_http_ffi).
-export([stream/5, broker/3, rfc3339_ms/1, action_schema_failure/1]).
-include_lib("kernel/include/file.hrl").

-define(CODEX_HOST, "chatgpt.com").
-define(CODEX_PATH, <<"/backend-api/codex/responses">>).
-define(BROKER_HOST, <<"127.0.0.1:14625">>).
-define(BROKER_PORT, 14625).
-define(CONNECT_MS, 10000).
-define(STREAM_TOTAL_MS, 120000).
-define(STREAM_IDLE_MS, 30000).
-define(HEADER_LIMIT, 16384).
-define(CHUNK_LINE_LIMIT, 1024).
-define(STREAM_LIMIT, 16777216).
-define(BROKER_LIMIT, 2097152).
-define(TOKEN_LIMIT, 8192).
-define(MAX_SAFE_INTEGER, 9007199254740991).
-define(UNIX_EPOCH_GREGORIAN_SECONDS, 62167219200).

-record(wire, {transport, socket, deadline, idle, left}).
-record(fold, {kind, state, step, finish, left}).

%% inets stream_start omits the status for both 200 and 206. Rejecting
%% Content-Range cannot distinguish a malformed 206 from headerless 200 SSE.
%% Keep the status line and own one fresh HTTP/1.1 connection, with no path
%% that follows Location, retries, shares cookies, or consults a proxy.
stream(Headers, Body, Init, Step, End) ->
    bounded(?STREAM_TOTAL_MS, fun(Deadline) ->
        Fold = #fold{kind = stream, state = Init, step = Step, finish = End,
                     left = ?STREAM_LIMIT},
        Media = <<"\r\nAccept: text/event-stream\r\nContent-Type: application/json">>,
        Request = request(<<"POST">>, ?CODEX_PATH, ?CODEX_HOST, Media, Headers, Body),
        exchange(ssl, Request, Deadline, ?STREAM_IDLE_MS, Fold)
    end).

broker(Method, Path, TokenFile) ->
    case broker_route(Method, Path) of
        {Timeout, ExtraHeaders} ->
            bounded(Timeout, fun(Deadline) ->
                Token = broker_token(TokenFile),
                Headers = [{<<"authorization">>, <<"Bearer ", Token/binary>>} | ExtraHeaders],
                Media = <<"\r\nAccept: application/json">>,
                Request = request(Method, Path, ?BROKER_HOST, Media, Headers, []),
                Fold = #fold{kind = broker, state = [], step = fun broker_part/2,
                             finish = fun broker_end/1, left = ?BROKER_LIMIT},
                exchange(gen_tcp, Request, Deadline, Timeout, Fold)
            end);
        error -> {error, <<"invalid_broker_request">>}
    end.

broker_route(<<"GET">>, <<"/v1/snapshot">>) ->
    {10000, [{<<"OMP-Auth-Broker-Capabilities">>, <<"codex-meter-block-scopes">>}]};
broker_route(<<"GET">>, <<"/v1/usage?provider=openai-codex">>) -> {60000, []};
broker_route(<<"POST">>, <<"/v1/usage/stale?provider=openai-codex">>) -> {10000, []};
broker_route(<<"POST">>, <<"/v1/credential/", Tail/binary>>) when byte_size(Tail) =< 24 ->
    case re:run(Tail, <<"\\A[1-9][0-9]*/refresh\\z">>, [{capture, none}]) of
        match -> {10000, []};
        nomatch -> error
    end;
broker_route(_, _) -> error.

broker_part(Acc, Bytes) -> {ok, [Bytes | Acc]}.
broker_end([Bytes]) -> {ok, Bytes};
broker_end(Acc) -> {ok, iolist_to_binary(lists:reverse(Acc))}.

%% The connection belongs to the private worker. The caller bounds even OTP
%% startup and an in-progress send; the guard kills the worker if the caller
%% dies during any phase, including before there is a socket to cancel.
bounded(Milliseconds, Work) ->
    Owner = self(),
    Deadline = now_ms() + Milliseconds,
    Reply = alias(),
    {Worker, Monitor} = spawn_monitor(fun() ->
        process_flag(sensitive, true),
        Self = self(),
        Guard = spawn_link(fun() -> guard_owner(Owner, Self) end),
        receive {Guard, ready} -> ok end,
        Result = try Work(Deadline) catch
            throw:{codex_http, Reason} -> {error, Reason};
            _:_ -> {error, <<"transport_error">>}
        end,
        Reply ! {Reply, Result}
    end),
    try
        receive
            {Reply, Result} ->
                case remaining(Deadline) of
                    0 -> {error, <<"total_timeout">>};
                    _ -> Result
                end;
            {'DOWN', Monitor, process, Worker, _} -> {error, <<"transport_error">>}
        after remaining(Deadline) ->
            exit(Worker, kill),
            {error, <<"total_timeout">>}
        end
    after
        unalias(Reply),
        demonitor(Monitor, [flush]),
        receive {Reply, _} -> ok after 0 -> ok end
    end.

guard_owner(Owner, Worker) ->
    process_flag(trap_exit, true),
    Monitor = monitor(process, Owner),
    case is_process_alive(Owner) of
        true ->
            Worker ! {self(), ready},
            receive
                {'DOWN', Monitor, process, Owner, _} -> exit(Worker, kill);
                {'EXIT', Worker, _} -> ok
            end;
        false -> exit(Worker, kill)
    end.

now_ms() -> erlang:monotonic_time(millisecond).
remaining(Deadline) -> max(0, Deadline - now_ms()).
fail(Reason) -> throw({codex_http, Reason}).

request(Method, Path, Host, Media, Headers, Body) ->
    Fields = request_headers(Headers, ?HEADER_LIMIT),
    Length = case Method of
        <<"POST">> -> [<<"Content-Length: ">>, integer_to_binary(iolist_size(Body)), <<"\r\n">>];
        <<"GET">> -> []
    end,
    [Method, <<" ">>, Path, <<" HTTP/1.1\r\nHost: ">>, Host, Media,
     <<"\r\nConnection: close\r\nAccept-Encoding: identity\r\n">>, Fields, Length,
     <<"\r\n">>, Body].

request_headers([], _) -> [];
request_headers([{Name, Value} | Tail], Left)
  when is_binary(Name), is_binary(Value), byte_size(Name) + byte_size(Value) + 4 =< Left ->
    case header_name(Name) andalso header_value(Value) andalso request_field(lower(Name)) of
        true -> [[Name, <<": ">>, Value, <<"\r\n">>] |
                 request_headers(Tail, Left - byte_size(Name) - byte_size(Value) - 4)];
        false -> fail(<<"invalid_request_headers">>)
    end;
request_headers(_, _) -> fail(<<"invalid_request_headers">>).

request_field(<<"proxy-", _/binary>>) -> false;
request_field(Name) ->
    not lists:member(Name, [<<"host">>, <<"connection">>, <<"content-length">>,
                            <<"transfer-encoding">>, <<"accept-encoding">>, <<"cookie">>,
                            <<"accept">>, <<"content-type">>,
                            <<"te">>, <<"trailer">>, <<"upgrade">>, <<"keep-alive">>, <<"expect">>]).

exchange(Transport, Request, Deadline, Idle, #fold{left = Limit} = Fold) ->
    case connect(Transport, Deadline) of
        {ok, Socket} ->
            try
                remaining(Deadline) > 0 orelse fail(<<"total_timeout">>),
                %% One send of one complete request; never replay an uncertain POST.
                case Transport:send(Socket, Request) of
                    ok ->
                        Wire = #wire{transport = Transport, socket = Socket,
                                     deadline = Deadline, idle = Idle,
                                     left = ?HEADER_LIMIT + 2 * Limit},
                        response(Wire, <<>>, ?HEADER_LIMIT, Fold);
                    {error, timeout} -> fail(timeout_reason(Deadline));
                    {error, _} -> fail(<<"transport_error">>)
                end
            after
                close(Transport, Socket)
            end;
        {error, timeout} -> fail(timeout_reason(Deadline));
        {error, {tls_alert, _}} -> fail(<<"tls_handshake_failed">>);
        {error, _} -> fail(<<"connect_failed">>)
    end.

socket_options() ->
    [binary, {active, false}, {packet, 0}, {buffer, ?HEADER_LIMIT},
     {send_timeout, ?CONNECT_MS}, {send_timeout_close, true}].

connect(ssl, Deadline) ->
    case application:ensure_all_started(ssl) of
        {ok, _} -> ok;
        {error, _} -> fail(<<"tls_unavailable">>)
    end,
    CAs = try public_key:cacerts_get() catch _:_ -> fail(<<"tls_ca_unavailable">>) end,
    case CAs of [] -> fail(<<"tls_ca_unavailable">>); _ -> ok end,
    TLS = [{verify, verify_peer}, {cacerts, CAs}, {server_name_indication, ?CODEX_HOST},
           {customize_hostname_check, [{match_fun, public_key:pkix_verify_hostname_match_fun(https)}]},
           {versions, ['tlsv1.3', 'tlsv1.2']}, {session_tickets, disabled}, {reuse_sessions, false},
           {alpn_advertised_protocols, [<<"http/1.1">>]}],
    ssl:connect(?CODEX_HOST, 443, TLS ++ socket_options(), connect_budget(Deadline));
connect(gen_tcp, Deadline) ->
    gen_tcp:connect({127, 0, 0, 1}, ?BROKER_PORT, socket_options(), connect_budget(Deadline)).

connect_budget(Deadline) ->
    case remaining(Deadline) of
        0 -> fail(<<"total_timeout">>);
        Time -> min(?CONNECT_MS, Time)
    end.

close(ssl, Socket) -> ssl:close(Socket, 0);
close(gen_tcp, Socket) -> gen_tcp:close(Socket).

timeout_reason(Deadline) ->
    case remaining(Deadline) of
        0 -> <<"total_timeout">>;
        _ -> <<"idle_timeout">>
    end.

read_more(#wire{transport = Transport, socket = Socket, deadline = Deadline,
                idle = Idle, left = Left} = Wire) ->
    case min(Idle, remaining(Deadline)) of
        0 -> fail(<<"total_timeout">>);
        _ when Left =< 0 -> fail(<<"response_too_large">>);
        Wait ->
            case Transport:recv(Socket, 0, Wait) of
                {ok, Bytes} when byte_size(Bytes) =< Left ->
                    {Wire#wire{left = Left - byte_size(Bytes)}, Bytes};
                {ok, _} -> fail(<<"response_too_large">>);
                {error, closed} -> eof;
                {error, timeout} -> fail(timeout_reason(Deadline));
                {error, _} -> fail(<<"transport_error">>)
            end
    end.

response(Wire, Bytes, Limit, Fold) ->
    {Wire1, StatusLine, Rest, Left} = line(Wire, Bytes, Limit, <<"eof_before_headers">>),
    case status(StatusLine) of
        200 ->
            {Wire2, Fields, Payload} = fields(Wire1, Rest, Left, <<"eof_before_headers">>, #{}),
            check_representation(Fields, Fold#fold.kind),
            body(framing(Fields, Fold#fold.left), Wire2, Payload, Fold);
        Informational when Informational =:= 100; Informational =:= 102; Informational =:= 103 ->
            {Wire2, _, Next, HeadLeft} = fields(Wire1, Rest, Left, <<"eof_before_headers">>, skip),
            response(Wire2, Next, HeadLeft, Fold);
        429 when Fold#fold.kind =:= stream -> fail(rate_limit(Wire1, Rest, Left));
        Code when Fold#fold.kind =:= stream, (Code =:= 400 orelse Code =:= 422) ->
            fail(action_schema_status(Code, Wire1, Rest, Left));
        Code -> fail(<<"http_status:", (integer_to_binary(Code))/binary>>)
    end.

%% Only a bounded, exact machine error can distinguish an unsupported
%% format from an ordinary 4xx. Never return provider message text.
action_schema_status(Code, Wire0, Bytes, Limit) ->
    Fallback = <<"http_status:", (integer_to_binary(Code))/binary>>,
    Deadline = min(Wire0#wire.deadline, now_ms() + 1000),
    Wire = Wire0#wire{deadline = Deadline},
    try
        {Wire1, Fields, Payload} = fields(Wire, Bytes, Limit, <<"eof_before_headers">>, #{}),
        check_representation(Fields, broker),
        Mode = framing(Fields, 8192),
        ErrorFold = #fold{kind = stream, state = [], step = fun broker_part/2,
                          finish = fun broker_end/1, left = 8192},
        {ok, Json} = body(Mode, Wire1, Payload, ErrorFold),
        {ok, Envelope} = proof_provider_ffi:strict_json(Json),
        {ok, Failure} = action_schema_failure(Envelope),
        Failure
    catch _:_ -> Fallback end.

action_schema_failure(#{<<"error">> := Error}) -> schema_error(Error);
action_schema_failure(#{<<"response">> := #{<<"error">> := Error}}) -> schema_error(Error);
action_schema_failure(Error) -> schema_error(Error).

schema_error(#{<<"code">> := <<"invalid_json_schema">>}) ->
    {ok, <<"action_schema_rejected">>};
schema_error(#{<<"code">> := <<"unsupported_parameter">>, <<"param">> := Field})
  when Field =:= <<"text.format">>; Field =:= <<"text.format.type">> ->
    {ok, <<"action_schema_unsupported">>};
schema_error(_) -> {error, nil}.

%% Match the deployed bridge: a non-past, safe Unix-ms numeric hint or
%% canonical GMT day/date, otherwise preserve the unqualified 429.
rate_limit(Wire, Bytes, Limit) ->
    try
        {_, Fields, _} = fields(Wire, Bytes, Limit, <<"eof_before_headers">>, #{}),
        Value = maps:get(<<"retry-after">>, Fields),
        Now = erlang:system_time(millisecond),
        At = retry_at(Value, Now),
        true = At >= Now andalso At =< ?MAX_SAFE_INTEGER,
        <<"rate_limit:", (integer_to_binary(At))/binary>>
    catch _:_ -> <<"rate_limit">> end.

retry_at(Value, Now) ->
    case re:run(Value, <<"\\A[0-9]+\\z">>, [{capture, none}]) of
        match -> Now + bounded_number(Value, 10, (?MAX_SAFE_INTEGER - Now) div 1000) * 1000;
        nomatch -> retry_date(Value)
    end.

retry_date(Value) when byte_size(Value) =:= 29 ->
    {match, [Weekday]} = re:run(Value,
        <<"\\A([A-Z][a-z]{2}), [0-9]{2} [A-Z][a-z]{2} [0-9]{4} "
          "(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9] GMT\\z">>,
        [{capture, all_but_first, binary}]),
    {Date, _} = DateTime = httpd_util:convert_request_date(binary_to_list(Value)),
    true = calendar:valid_date(Date),
    Weekday = element(calendar:day_of_the_week(Date),
                      {<<"Mon">>, <<"Tue">>, <<"Wed">>, <<"Thu">>, <<"Fri">>, <<"Sat">>, <<"Sun">>}),
    (calendar:datetime_to_gregorian_seconds(DateTime) - ?UNIX_EPOCH_GREGORIAN_SECONDS) * 1000.

status(<<Version:8/binary, $\s, A, B, C, $\s, Message/binary>>)
  when (Version =:= <<"HTTP/1.1">> orelse Version =:= <<"HTTP/1.0">>),
       A >= $1, A =< $5, B >= $0, B =< $9, C >= $0, C =< $9 ->
    case header_value(Message) of
        true -> (A - $0) * 100 + (B - $0) * 10 + C - $0;
        false -> fail(<<"invalid_http_response">>)
    end;
status(_) -> fail(<<"invalid_http_response">>).

%% The header (or chunk line) cap includes the delimiter and bounds the
%% accumulated prefix before further reads, independently of the payload cap.
line(Wire, Bytes, Limit, Eof) -> line(Wire, Bytes, Limit, Eof, []).

line(Wire, Bytes, Limit, Eof, Acc) ->
    Size = byte_size(Bytes),
    case binary:match(Bytes, <<"\r\n">>, [{scope, {0, min(Size, Limit)}}]) of
        {At, 2} ->
            <<Line:At/binary, "\r\n", Rest/binary>> = Bytes,
            {Wire, assemble_line(Acc, Line), Rest, Limit - At - 2};
        nomatch when Size < Limit ->
            case read_more(Wire) of
                eof -> fail(Eof);
                {Wire1, More} when Size =:= 0 -> line(Wire1, More, Limit, Eof, Acc);
                {Wire1, More} -> line_fragment(Wire1, Bytes, Size, More, Limit, Eof, Acc)
            end;
        _ -> fail(<<"http_line_too_large">>)
    end.

line_fragment(Wire, Bytes, Size, <<"\n", Rest/binary>> = More, Limit, Eof, Acc) ->
    case binary:last(Bytes) of
        $\r ->
            Line = binary:part(Bytes, 0, Size - 1),
            {Wire, assemble_line(Acc, Line), Rest, Limit - Size - 1};
        _ -> line(Wire, More, Limit - Size, Eof, [Bytes | Acc])
    end;
line_fragment(Wire, Bytes, Size, More, Limit, Eof, Acc) ->
    line(Wire, More, Limit - Size, Eof, [Bytes | Acc]).

assemble_line([], Line) -> Line;
assemble_line(Acc, Line) -> iolist_to_binary(lists:reverse(Acc, [Line])).

fields(Wire, Bytes, Limit, Eof, Acc) ->
    case line(Wire, Bytes, Limit, Eof) of
        {Wire1, <<>>, Rest, Left} when Acc =:= skip -> {Wire1, skip, Rest, Left};
        {Wire1, <<>>, Rest, _} -> {Wire1, Acc, Rest};
        {Wire1, Line, Rest, Left} ->
            case binary:split(Line, <<":">>) of
                [Name, Value] ->
                    case header_name(Name) andalso header_value(Value) of
                        true -> fields(Wire1, Rest, Left, Eof, store_field(Acc, Name, Value));
                        false -> fail(<<"invalid_http_response">>)
                    end;
                _ -> fail(<<"invalid_http_response">>)
            end
    end.

store_field(skip, _, _) -> skip;
store_field(Fields, Original, Value) ->
    case lower(Original) of
        Name when Name =:= <<"content-length">>; Name =:= <<"transfer-encoding">>;
                  Name =:= <<"content-type">>; Name =:= <<"content-encoding">>;
                  Name =:= <<"retry-after">> ->
            case is_map_key(Name, Fields) of
                true -> fail(<<"invalid_http_response">>);
                false -> Fields#{Name => trim_ows(Value)}
            end;
        _ -> Fields
    end.

header_name(<<>>) -> false;
header_name(Name) -> token_chars(Name).

token_chars(<<>>) -> true;
token_chars(<<C, Rest/binary>>)
  when C >= $0, C =< $9; C >= $A, C =< $Z; C >= $a, C =< $z;
       C =:= $!; C =:= $#; C =:= $$; C =:= $%; C =:= $&; C =:= $';
       C =:= $*; C =:= $+; C =:= $-; C =:= $.; C =:= $^; C =:= $_;
       C =:= $`; C =:= $|; C =:= $~ -> token_chars(Rest);
token_chars(_) -> false.

header_value(<<>>) -> true;
header_value(<<C, Rest/binary>>) when C =:= $\t; C >= $\s, C =/= 127 -> header_value(Rest);
header_value(_) -> false.

lower(Bytes) -> << <<(lower_char(C))>> || <<C>> <= Bytes >>.
lower_char(C) when C >= $A, C =< $Z -> C + ($a - $A);
lower_char(C) -> C.

trim_ows(Bytes) -> trim_ows_end(trim_ows_start(Bytes)).
trim_ows_start(<<C, Rest/binary>>) when C =:= $\s; C =:= $\t -> trim_ows_start(Rest);
trim_ows_start(Bytes) -> Bytes.
trim_ows_end(<<>>) -> <<>>;
trim_ows_end(Bytes) ->
    case binary:last(Bytes) of
        C when C =:= $\s; C =:= $\t -> trim_ows_end(binary:part(Bytes, 0, byte_size(Bytes) - 1));
        _ -> Bytes
    end.

check_representation(Fields, Kind) ->
    case lower(maps:get(<<"content-encoding">>, Fields, <<"identity">>)) of
        <<"identity">> -> ok;
        _ -> fail(<<"unsupported_content_encoding">>)
    end,
    case {Kind, maps:find(<<"content-type">>, Fields)} of
        {stream, {ok, Type}} ->
            [Media | _] = binary:split(Type, <<";">>),
            case lower(trim_ows(Media)) of
                <<"text/event-stream">> -> ok;
                _ -> fail(<<"unsupported_content_type">>)
            end;
        _ -> ok
    end.

framing(Fields, Limit) ->
    case {maps:find(<<"transfer-encoding">>, Fields), maps:find(<<"content-length">>, Fields)} of
        {error, error} -> close_delimited;
        {error, {ok, Decimal}} -> {fixed, bounded_number(Decimal, 10, Limit)};
        {{ok, Encoding}, error} ->
            case lower(Encoding) of
                <<"chunked">> -> chunk_size;
                _ -> fail(<<"unsupported_transfer_encoding">>)
            end;
        _ -> fail(<<"invalid_http_response">>)
    end.

incomplete(#fold{kind = stream}) -> <<"eof_before_terminal">>;
incomplete(#fold{kind = broker}) -> <<"incomplete_broker_response">>.

body({fixed, 0}, _, Rest, Fold) -> framed_end(Rest, Fold);
body(chunk_size, Wire, Bytes, Fold) ->
    {Wire1, SizeLine, Rest, _} = line(Wire, Bytes, ?CHUNK_LINE_LIMIT, incomplete(Fold)),
    [Digits | Extension] = binary:split(SizeLine, <<";">>),
    case Extension of
        [Ext] -> header_value(Ext) orelse fail(<<"invalid_http_response">>);
        [] -> ok
    end,
    case bounded_number(Digits, 16, Fold#fold.left) of
        0 ->
            {_, skip, Tail, _} = fields(Wire1, Rest, ?HEADER_LIMIT, incomplete(Fold), skip),
            framed_end(Tail, Fold);
        Size -> body({chunk_data, Size}, Wire1, Rest, Fold)
    end;
body(chunk_end, Wire, Bytes, Fold) ->
    case Bytes of
        <<"\r\n", Rest/binary>> -> body(chunk_size, Wire, Rest, Fold);
        <<>> -> more_body(chunk_end, Wire, Bytes, Fold);
        <<"\r">> -> more_body(chunk_end, Wire, Bytes, Fold);
        _ -> fail(<<"invalid_http_response">>)
    end;
body(Mode, Wire, <<>>, Fold) -> more_body(Mode, Wire, <<>>, Fold);
body(close_delimited, Wire, Bytes, Fold) -> deliver(Bytes, close_delimited, Wire, <<>>, Fold);
body({Kind, Count}, Wire, Bytes, Fold) ->
    Size = min(Count, byte_size(Bytes)),
    <<Part:Size/binary, Rest/binary>> = Bytes,
    Next = case {Kind, Count - Size} of
        {chunk_data, 0} -> chunk_end;
        {_, N} -> {Kind, N}
    end,
    deliver(Part, Next, Wire, Rest, Fold).

more_body(Mode, Wire, Bytes, Fold) ->
    case read_more(Wire) of
        eof when Mode =:= close_delimited -> finish(Fold);
        eof -> fail(incomplete(Fold));
        {Wire1, More} when Bytes =:= <<>> -> body(Mode, Wire1, More, Fold);
        {Wire1, More} -> body(Mode, Wire1, <<Bytes/binary, More/binary>>, Fold)
    end.

deliver(Bytes, Next, Wire, Rest, #fold{step = Step, state = State, left = Left} = Fold)
  when byte_size(Bytes) =< Left ->
    case Step(State, Bytes) of
        {ok, State1} ->
            body(Next, Wire, Rest, Fold#fold{state = State1, left = Left - byte_size(Bytes)});
        {error, Reason} when is_binary(Reason) -> {error, Reason}
    end;
deliver(_, _, _, _, _) -> fail(<<"response_too_large">>).

%% On this fresh, non-pipelined connection a finite stream ends at its
%% length or final trailer delimiter, not at socket close. Extra bytes in
%% hand are invalid; don't wait for another read beyond the HTTP body.
framed_end(<<>>, Fold) -> finish(Fold);
framed_end(_, #fold{kind = stream}) -> fail(<<"invalid_http_response">>);
framed_end(_, Fold) -> finish(Fold).

finish(#fold{finish = End, state = State}) ->
    case End(State) of
        {ok, _} = Ok -> Ok;
        {error, Reason} when is_binary(Reason) -> {error, Reason}
    end.

%% Compare before multiplying so even an overlong number cannot allocate a
%% bignum. Leading zeroes are allowed by HTTP in both framing formats.
bounded_number(<<>>, _, _) -> fail(<<"invalid_http_response">>);
bounded_number(Bytes, Base, Limit) -> bounded_number(Bytes, Base, Limit, 0).

bounded_number(<<>>, _, _, Number) -> Number;
bounded_number(<<C, Rest/binary>>, Base, Limit, Number) ->
    Digit = digit(C),
    if
        Digit >= Base -> fail(<<"invalid_http_response">>);
        Number * Base + Digit > Limit -> fail(<<"response_too_large">>);
        true -> bounded_number(Rest, Base, Limit, Number * Base + Digit)
    end.

digit(C) when C >= $0, C =< $9 -> C - $0;
digit(C) when C >= $A, C =< $F -> C - $A + 10;
digit(C) when C >= $a, C =< $f -> C - $a + 10;
digit(_) -> 16.

broker_token(Path) ->
    try read_broker_token(Path) catch _:_ -> fail(<<"broker_credential_unavailable">>) end.

read_broker_token(Path) when is_binary(Path), byte_size(Path) > 1, byte_size(Path) =< 4096 ->
    [<<"/">> | Parts] = filename:split(Path),
    Path = filename:join([<<"/">> | Parts]),
    true = lists:all(fun(C) -> C =/= <<".">> andalso C =/= <<"..">> end, Parts),
    Uid = effective_uid(),
    Dir = filename:dirname(Path),
    %% This is the launcher's systemd directory selector, not a token value
    %% or an alternate endpoint. A non-root token must be a direct child.
    FromSystemd = case os:getenv("CREDENTIALS_DIRECTORY") of
        false -> false;
        CredDir -> unicode:characters_to_binary(CredDir) =:= Dir
    end,
    trusted_dirs(Dir, Uid),
    Before = credential_entry(Path, FromSystemd, Uid),
    {ok, File} = file:open(Path, [raw, read, binary]),
    try
        {ok, Opened} = file:read_file_info(File, [{time, posix}]),
        Before = file_identity(Opened),
        %% Read no bytes until the regular, private entry and descriptor agree.
        Before = credential_entry(Path, FromSystemd, Uid),
        {ok, Bytes} = file:read(File, ?TOKEN_LIMIT + 1),
        true = byte_size(Bytes) =:= Opened#file_info.size,
        Before = credential_entry(Path, FromSystemd, Uid),
        {ok, Read} = file:read_file_info(File, [{time, posix}]),
        Before = file_identity(Read),
        Token = string:trim(Bytes, both, " \t\r\n"),
        %% Preserve the existing broker credential's opaque ASCII format.
        match = re:run(Token, <<"\\A[!-~]+\\z">>, [{capture, none}]),
        Token
    after
        file:close(File)
    end.

%% Each ancestor must be a real root/service-owned directory. In a sticky
%% directory, an unrelated user still cannot replace a trusted child entry.
trusted_dirs(Dir, Uid) ->
    case Dir of
        <<"/">> -> ok;
        _ -> trusted_dirs(filename:dirname(Dir), Uid)
    end,
    {ok, #file_info{type = directory, uid = Owner, mode = Mode}} = file:read_link_info(Dir, [raw]),
    true = (Owner =:= 0 orelse Owner =:= Uid),
    true = (Mode band 8#022 =:= 0 orelse Mode band 8#1000 =/= 0).

credential_entry(Path, FromSystemd, Uid) ->
    {ok, #file_info{type = regular, uid = Owner, size = Size, mode = Mode} = Info} =
        file:read_link_info(Path, [raw, {time, posix}]),
    true = (Owner =:= 0 orelse (FromSystemd andalso Owner =:= Uid)),
    true = (Mode band 8#7777 =:= 8#600 orelse Mode band 8#7777 =:= 8#400),
    true = Size > 0 andalso Size =< ?TOKEN_LIMIT,
    file_identity(Info).

file_identity(#file_info{type = Type, inode = Inode, major_device = Major, minor_device = Minor,
                         uid = Owner, mode = Mode, size = Size, mtime = Mtime, ctime = Ctime}) ->
    {Type, Inode, Major, Minor, Owner, Mode, Size, Mtime, Ctime}.

effective_uid() ->
    {ok, Status} = file:read_file(<<"/proc/self/status">>),
    [_, Uids] = binary:split(Status, <<"\nUid:\t">>),
    [_, Tail] = binary:split(Uids, <<"\t">>),
    [Effective, _] = binary:split(Tail, <<"\t">>),
    binary_to_integer(Effective).

rfc3339_ms(Stamp) when is_binary(Stamp), byte_size(Stamp) =< 64 ->
    try
        {match, [Y, M, D]} = re:run(Stamp,
            <<"\\A([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt]"
              "(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
              "(?:\\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])\\z">>,
            [{capture, all_but_first, binary}]),
        true = calendar:valid_date(binary_to_integer(Y), binary_to_integer(M), binary_to_integer(D)),
        Seconds = calendar:rfc3339_to_system_time(Stamp),
        <<_:19/binary, Tail/binary>> = Stamp,
        case Tail of
            <<$., Fraction/binary>> -> Seconds * 1000 + millis(Fraction, 100);
            _ -> Seconds * 1000
        end
    catch _:_ -> 0 end;
rfc3339_ms(_) -> 0.

%% Truncate rather than using calendar's fractional rounding (which can
%% carry a timestamp into the next second).
millis(_, 0) -> 0;
millis(<<C, Rest/binary>>, Place) when C >= $0, C =< $9 ->
    (C - $0) * Place + millis(Rest, Place div 10);
millis(_, _) -> 0.
