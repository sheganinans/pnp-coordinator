-module(proof_reload_ffi).
-export([load_loop/1, load_approved/2, boot_loop_digest/0, active_loop_digest/1,
         pack_policy/2, policy_value/2, guard_step/2, on_owner/1,
         rollback_loop/0, note_policy_success/0, forget_policy_success/0, loop_abi/0]).
-include_lib("kernel/include/file.hrl").

-define(LOOP, 'proof_runtime@loop').
-define(LOOP_STEP, step_v14).
-define(LOOP_ABI, 14).
-define(MAX_BEAM, (1024 * 1024)).
-define(POLICY, {?MODULE, policy_artifacts}).
-define(OWNER, {?MODULE, policy_owner}).

-record(artifact, {path, beam, digest}).
-record(policy, {boot_digest = undefined, active = none, active_good = false, fallback = none}).

loop_abi() -> ?LOOP_ABI.

%% A dirty NIF can outlive the process that called it. Run SQL on the
%% dispatcher, never in the guarded child, so DOWN fences all policy writes.
on_owner(Fun) ->
    case get(?OWNER) of
        undefined -> Fun();
        {Owner, OwnerMonitor} ->
            Owner ! {Owner, sql, Fun},
            receive
                {Owner, sql_reply, Value} -> Value;
                {'DOWN', OwnerMonitor, process, _, _} -> exit(policy_owner_down)
            end
    end.

guard_step(Fun, TimeoutMs)
  when is_function(Fun, 0), is_integer(TimeoutMs), TimeoutMs >= 0, TimeoutMs =< 16#ffffffff ->
    Deadline = erlang:monotonic_time(millisecond) + TimeoutMs,
    Owner = alias(),
    Parent = self(),
    {Worker, Monitor} = spawn_monitor(fun() ->
        put(?OWNER, {Owner, monitor(process, Parent)}),
        try Fun() of
            Value -> Owner ! {Owner, result, Value}
        catch
            _:_ -> ok
        end
    end),
    guard_wait(Owner, Worker, Monitor, Deadline);
guard_step(_, _) -> guard_error(failed).

guard_wait(Owner, Worker, Monitor, Deadline) ->
    receive
        {Owner, sql, Fun} ->
            case remaining(Deadline) > 0 of
                true -> guard_sql(Fun, Owner, Worker, Monitor, Deadline);
                false -> guard_stop(Owner, Worker, Monitor, timeout)
            end;
        {'DOWN', Monitor, process, Worker, normal} ->
            Outcome = case remaining(Deadline) > 0 of true -> completed; false -> timeout end,
            guard_done(Owner, Outcome);
        {'DOWN', Monitor, process, Worker, _} ->
            guard_done(Owner, failed)
    after max(0, remaining(Deadline)) ->
        guard_stop(Owner, Worker, Monitor, timeout)
    end.

guard_sql(Fun, Owner, Worker, Monitor, Deadline) ->
    case try {ok, Fun()} catch _:_ -> error end of
        {ok, Value} ->
            case remaining(Deadline) > 0 of
                true ->
                    Worker ! {Owner, sql_reply, Value},
                    guard_wait(Owner, Worker, Monitor, Deadline);
                false -> guard_stop(Owner, Worker, Monitor, timeout)
            end;
        error -> guard_stop(Owner, Worker, Monitor, failed)
    end.

remaining(Deadline) -> Deadline - erlang:monotonic_time(millisecond).

guard_stop(Owner, Worker, Monitor, Outcome) ->
    exit(Worker, kill),
    receive {'DOWN', Monitor, process, Worker, _} -> ok end,
    guard_done(Owner, Outcome).

guard_done(Owner, Outcome) ->
    unalias(Owner),
    guard_result(Owner, Outcome).

%% The result, if any, precedes DOWN. By waiting for DOWN before draining
%% we need neither a second wait nor a demonitor that could race the result.
guard_result(Owner, Outcome) ->
    receive
        {Owner, sql, _} -> guard_result(Owner, Outcome);
        {Owner, result, Value} when Outcome =:= completed -> {ok, Value};
        {Owner, result, _} -> guard_error(Outcome)
    after 0 -> guard_error(Outcome)
    end.

guard_error(timeout) -> {error, <<"policy_timeout">>};
guard_error(_) -> {error, <<"policy_crash">>}.

boot_loop_digest() ->
    Policy = policy(),
    case Policy#policy.boot_digest of
        undefined ->
            case code:get_object_code(?LOOP) of
                {?LOOP, Beam, Path} ->
                    Digest = proof_os_ffi:sha256(Beam),
                    persistent_term:put(?POLICY, remember_boot(Policy, Path, Beam, Digest)),
                    Digest;
                error -> <<>>
            end;
        Digest -> Digest
    end.

remember_boot(#policy{active = none} = Policy, Path, Beam, Digest) ->
    case prepare(Path, Beam) of
        {ok, _} -> Policy#policy{boot_digest = Digest,
                                active = #artifact{path = Path, beam = Beam, digest = Digest}};
        {error, _} -> Policy#policy{boot_digest = Digest}
    end;
remember_boot(Policy, _, _, Digest) -> Policy#policy{boot_digest = Digest}.

active_loop_digest(BootDigest) ->
    case (policy())#policy.active of
        #artifact{digest = Digest} -> Digest;
        none -> BootDigest
    end.

policy() -> persistent_term:get(?POLICY, #policy{}).

note_policy_success() ->
    case policy() of
        #policy{active = #artifact{}, active_good = false} = Policy ->
            persistent_term:put(?POLICY, Policy#policy{active_good = true});
        _ -> ok
    end,
    nil.

forget_policy_success() -> forget_policy_success(policy()).

forget_policy_success(#policy{active_good = true} = Policy) ->
    persistent_term:put(?POLICY, Policy#policy{active_good = false}),
    nil;
forget_policy_success(_) -> nil.

rollback_loop() ->
    Policy = policy(),
    Fallback = Policy#policy.fallback,
    case reinstall(Fallback) of
        ok ->
            persistent_term:put(?POLICY,
                Policy#policy{active = Fallback, active_good = true, fallback = none}),
            {ok, Fallback#artifact.digest};
        {error, _} = Error ->
            %% A later install must not promote this failed version even when
            %% the retained fallback could not be loaded.
            forget_policy_success(Policy),
            Error
    end.

reinstall(none) -> {error, <<"no previous successful loop is retained">>};
reinstall(#artifact{path = Path, beam = Beam}) ->
    case prepare(Path, Beam) of
        {ok, Prepared} -> install(Prepared);
        {error, _} = Error -> Error
    end.

%% Reviewed policy code changes the tag when it changes the term's shape.
policy_value({Tag, Value}, Tag) -> {some, Value};
policy_value(_, _) -> none.

pack_policy(Tag, Value) -> {Tag, Value}.

%% Both callers run on the coordinator between events. The owner socket can
%% name a trusted file; the agent route can only address owner-approved bytes.
load_loop(<<"/", _/binary>> = Path) when byte_size(Path) < 4096 ->
    case binary:match(Path, <<0>>) of
        nomatch -> load_file(Path, owner_socket);
        _ -> invalid_path()
    end;
load_loop(_) -> invalid_path().

load_approved(State, Digest) when byte_size(Digest) =:= 64 ->
    case digest_chars(Digest) of
        true ->
            Stage = <<State/binary, "/approved-loops">>,
            case {file:read_link_info(State, [raw]), file:read_link_info(Stage, [raw])} of
                {{ok, #file_info{type = directory, uid = Owner, mode = RootMode}},
                 {ok, #file_info{type = directory, uid = Owner, mode = StageMode}}}
                  when RootMode band 8#777 =:= 8#700, StageMode band 8#777 =:= 8#700 ->
                    load_file(<<Stage/binary, "/", Digest/binary, ".beam">>, {Owner, Digest});
                _ ->
                    {error, <<"expected owner-private approved-loops directory">>}
            end;
        false -> invalid_digest()
    end;
load_approved(_, _) -> invalid_digest().

digest_chars(<<>>) -> true;
digest_chars(<<C, Rest/binary>>) when C >= $0, C =< $9; C >= $a, C =< $f ->
    digest_chars(Rest);
digest_chars(_) -> false.

invalid_digest() -> {error, <<"expected a lowercase SHA-256 digest">>}.

load_file(Path, Approval) ->
    case read_beam(Path, Approval) of
        {ok, Beam} ->
            Digest = proof_os_ffi:sha256(Beam),
            case Approval of
                {_, Expected} when Digest =/= Expected ->
                    {error, <<"approved BEAM bytes do not match digest">>};
                _ ->
                    Filename = binary_to_list(Path),
                    case prepare(Filename, Beam) of
                        {ok, Prepared} ->
                            activate(Prepared, #artifact{path = Filename, beam = Beam, digest = Digest});
                        {error, _} = Error -> Error
                    end
            end;
        {error, _} = Error -> Error
    end.

read_beam(Path, Approval) ->
    Result = maybe
        {ok, #file_info{type = regular, size = Size, uid = Uid, mode = Mode}} ?=
            file:read_link_info(Path, [raw]),
        true ?= case Approval of
            owner_socket -> true;
            {Uid, _} -> Mode band 8#077 =:= 0;
            _ -> false
        end,
        true ?= Size > 0 andalso Size =< ?MAX_BEAM,
        {ok, Io} ?= file:open(Path, [read, raw, binary]),
        try
            case file:read(Io, Size + 1) of
                {ok, Data} when byte_size(Data) =:= Size -> {ok, Data};
                _ -> unavailable
            end
        after file:close(Io)
        end
    end,
    case Result of
        {ok, Beam} when is_binary(Beam) -> {ok, Beam};
        _ -> {error, <<"expected a readable regular BEAM file of at most 1 MiB">>}
    end.

prepare(Path, Beam) ->
    case beam_lib:chunks(Beam, [exports]) of
        {ok, {?LOOP, [{exports, Exports}]}} ->
            case lists:member({?LOOP_STEP, 3}, Exports) of
                true ->
                    case code:prepare_loading([{?LOOP, Path, Beam}]) of
                        {ok, _} = Prepared -> Prepared;
                        {error, _} -> {error, <<"loop BEAM failed OTP validation (on_load is not allowed)">>}
                    end;
                false -> {error, <<"loop BEAM does not export the required step_v14/3">>}
            end;
        _ -> {error, <<"expected BEAM code for proof_runtime/loop">>}
    end.

activate(Prepared, #artifact{digest = Digest} = Artifact) ->
    case policy() of
        #policy{active = #artifact{digest = Digest}} -> {ok, Digest};
        Policy ->
            case install(Prepared) of
                ok ->
                    persistent_term:put(?POLICY, replace_active(Policy, Artifact)),
                    {ok, Digest};
                {error, _} = Error -> Error
            end
    end.

%% When replacing an untested loop, retain the previous successful loop.
%% If its digest is being reinstalled, it is again active, not a fallback.
replace_active(#policy{active_good = true, active = Active} = Policy, Artifact) ->
    Policy#policy{active = Artifact, active_good = false, fallback = Active};
replace_active(#policy{fallback = #artifact{digest = Digest}} = Policy,
               #artifact{digest = Digest} = Artifact) ->
    Policy#policy{active = Artifact, active_good = true, fallback = none};
replace_active(Policy, Artifact) ->
    Policy#policy{active = Artifact, active_good = false}.

install(Prepared) ->
    % Purge only the previous inactive version. Never kill a process to reload.
    case code:soft_purge(?LOOP) of
        false -> {error, <<"old loop code is still in use; reload not applied">>};
        true ->
            case code:finish_loading(Prepared) of
                ok -> ok;
                {error, _} -> {error, <<"OTP could not install the prepared loop">>}
            end
    end.

invalid_path() -> {error, <<"reload needs an absolute BEAM path on the daemon host">>}.
