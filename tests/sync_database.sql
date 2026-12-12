-- Synthetic accounts and snapshots are rolled back together.
do $test$
declare
    owner_a constant uuid := '93b73d25-e0c9-4a63-826e-81010db9c899';
    owner_b constant uuid := '85c0ea70-d801-429d-b3de-00f83d6facd5';
    device_a constant uuid := 'efe200a6-99f7-42d8-af1f-0e769647fc40';
    device_b constant uuid := '7109e1e8-eadb-4990-a7d0-031257254f3c';
    email_a constant text := 'pilot-sync-fixture-a@example.invalid';
    email_b constant text := 'pilot-sync-fixture-b@example.invalid';
    usage_day constant date := '2026-10-09';
    base_row constant jsonb := '{"source_id":"codex","model":"fixture","tokens":100,"input":null,"output":null}';
    day_a constant jsonb := jsonb_build_object('day', usage_day, 'revision', 0, 'rows', jsonb_build_array(base_row));
    day_b constant jsonb := day_a || jsonb_build_object(
        'rows', jsonb_build_array(base_row || '{"tokens":200}'::jsonb));
    corrected_a constant jsonb := day_a || jsonb_build_object(
        'revision', 1, 'rows', jsonb_build_array(base_row || '{"tokens":80}'::jsonb));
    receipt jsonb;
    total bigint;
    result_page jsonb;
begin
    begin
        if has_function_privilege('anon', 'public.sync_pull_v1(date,date,date,uuid)', 'EXECUTE') then
            raise exception 'Anonymous access to sync RPC';
        end if;
        insert into sync_private.invites(email_hash) values
            (encode(sha256(convert_to(email_a, 'UTF8')), 'hex')),
            (encode(sha256(convert_to(email_b, 'UTF8')), 'hex'));

        if not has_function_privilege('supabase_auth_admin', 'sync_private.invite_gate(jsonb)', 'EXECUTE')
           or has_function_privilege('authenticated', 'sync_private.invite_gate(jsonb)', 'EXECUTE')
           or not has_table_privilege('supabase_auth_admin', 'sync_private.invites', 'SELECT') then
            raise exception 'Invitation hook privileges are incorrect';
        end if;
        if sync_private.invite_gate(jsonb_build_object(
                'user',jsonb_build_object('email',email_a,'app_metadata','{"provider":"github"}'::jsonb))) <> '{}'::jsonb
           or not sync_private.invite_gate('{"user":{"email":"unknown@example.invalid","app_metadata":{"provider":"github"}}}') ? 'error' then
            raise exception 'Invitation gate did not isolate signups';
        end if;
        insert into auth.users(id, email, email_confirmed_at, raw_app_meta_data)
        values (owner_a, email_a, now(), '{"provider":"github"}'),
               (owner_b, email_b, now(), '{"provider":"github"}');

        set local role authenticated;
        perform set_config('request.jwt.claims', jsonb_build_object('sub', owner_a)::text, true);
        perform public.sync_register_v1(device_a, 'Fixture A');
        perform public.sync_register_v1(device_b, 'Fixture B');
        receipt := public.sync_push_v1(device_a, jsonb_build_array(day_a));
        if receipt->0->>'revision' <> '1' or receipt->0->>'accepted' <> 'true' then
            raise exception 'Initial upload was not accepted';
        end if;
        perform public.sync_push_v1(device_b, jsonb_build_array(day_b));
        receipt := public.sync_push_v1(device_a, jsonb_build_array(day_a));
        if receipt->0->>'revision' <> '1' or receipt->0->>'accepted' <> 'true' then
            raise exception 'Duplicate delivery was not idempotent';
        end if;
        result_page := public.sync_pull_v1(usage_day, usage_day, null, null);
        select sum((model->>'tokens')::bigint) into total
        from jsonb_array_elements(result_page->'days') day_rows, jsonb_array_elements(day_rows->'rows') model;
        if total is distinct from 300 or jsonb_array_length(result_page->'devices') <> 2 then
            raise exception 'Expected two devices and 300 Tokens after retries';
        end if;
        perform public.sync_register_v1(device_a, 'Office PC');
        perform public.sync_register_v1(device_a, 'Office PC');
        result_page := public.sync_pull_v1(usage_day, usage_day, null, null);
        if jsonb_array_length(result_page->'devices') <> 2
           or not (result_page->'devices' @> jsonb_build_array(jsonb_build_object(
               'device_id', device_a, 'label', 'Office PC')))
           or not exists (select 1 from sync_private.days where device_id = device_a
                           and day = usage_day and revision = 1 and rows = day_a->'rows') then
            raise exception 'Renaming a device changed its identity or daily snapshot';
        end if;

        receipt := public.sync_push_v1(device_a, jsonb_build_array(corrected_a));
        if receipt->0->>'revision' <> '2' or receipt->0->>'accepted' <> 'true' then
            raise exception 'Corrected day was not accepted';
        end if;
        receipt := public.sync_push_v1(device_a, jsonb_build_array(day_a));
        if receipt->0->>'revision' <> '2' or receipt->0->>'accepted' <> 'false' then
            raise exception 'Stale retry changed the latest snapshot';
        end if;
        result_page := public.sync_pull_v1(usage_day, usage_day, null, null);
        select sum((model->>'tokens')::bigint) into total
        from jsonb_array_elements(result_page->'days') day_rows, jsonb_array_elements(day_rows->'rows') model;
        if total is distinct from 280 then raise exception 'Expected 280 Tokens after correction'; end if;

        perform set_config('request.jwt.claims', jsonb_build_object('sub', owner_b)::text, true);
        result_page := public.sync_pull_v1(usage_day, usage_day, null, null);
        if jsonb_array_length(result_page->'days') <> 0 or exists (select 1 from sync_private.days) then
            raise exception 'Cross-account access to usage';
        end if;
        begin
            perform public.sync_push_v1(device_a, jsonb_build_array(day_a));
            raise exception 'Cross-account write to an existing device';
        exception when insufficient_privilege then null;
        end;

        reset role;
        update sync_private.invites set enabled = false
        where email_hash = encode(sha256(convert_to(email_a, 'UTF8')), 'hex');
        set local role authenticated;
        perform set_config('request.jwt.claims', jsonb_build_object('sub', owner_a)::text, true);
        begin
            perform public.sync_pull_v1(usage_day, usage_day, null, null);
            raise exception 'Revoked invitation still permits access';
        exception when insufficient_privilege then null;
        end;
        reset role;
        raise sqlstate 'ZP001';
    exception when sqlstate 'ZP001' then null;
    end;
end;
$test$;
select 'Cloud sync database checks passed' as result;
