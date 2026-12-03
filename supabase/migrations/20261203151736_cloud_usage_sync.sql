create schema sync_private;
revoke all on schema sync_private from public, anon;
grant usage on schema sync_private to authenticated, supabase_auth_admin;

create table sync_private.invites (
    email_hash text primary key check (email_hash ~ '^[0-9a-f]{64}$'),
    enabled boolean not null default true
);

create table sync_private.members (
    owner_id uuid primary key references auth.users(id) on delete cascade,
    email_hash text not null references sync_private.invites(email_hash) on delete cascade
);
create index sync_members_invite on sync_private.members(email_hash);

create table sync_private.devices (
    owner_id uuid not null references sync_private.members(owner_id) on delete cascade,
    device_id uuid not null,
    label text not null check (char_length(label) between 1 and 64 and label !~ '[[:cntrl:]]'),
    last_sync timestamptz,
    primary key (owner_id, device_id)
);

create table sync_private.days (
    owner_id uuid not null,
    device_id uuid not null,
    day date not null,
    revision bigint not null check (revision > 0),
    rows jsonb not null,
    primary key (owner_id, device_id, day),
    foreign key (owner_id, device_id) references sync_private.devices(owner_id, device_id) on delete cascade
);
create index sync_days_window on sync_private.days(owner_id, day, device_id);

alter table sync_private.invites enable row level security;
alter table sync_private.members enable row level security;
alter table sync_private.devices enable row level security;
alter table sync_private.days enable row level security;

grant select on sync_private.invites to supabase_auth_admin, authenticated;
grant select on sync_private.members to authenticated;
grant select, insert, update on sync_private.devices, sync_private.days to authenticated;

create policy sync_auth_invites on sync_private.invites for select to supabase_auth_admin using (true);
create policy sync_members_own on sync_private.members for select to authenticated
    using (owner_id = (select auth.uid()));
create policy sync_invites_own on sync_private.invites for select to authenticated
    using (exists (
        select 1 from sync_private.members m
        where m.owner_id = (select auth.uid()) and m.email_hash = invites.email_hash
    ));

create function sync_private.admitted() returns boolean
language sql stable security invoker set search_path = '' as $$
    select exists (
        select 1 from sync_private.members m join sync_private.invites i using (email_hash)
        where m.owner_id = (select auth.uid()) and i.enabled
    );
$$;
revoke all on function sync_private.admitted() from public, anon;
grant execute on function sync_private.admitted() to authenticated;

create policy sync_devices_own on sync_private.devices for all to authenticated
    using (owner_id = (select auth.uid()) and (select sync_private.admitted()))
    with check (owner_id = (select auth.uid()) and (select sync_private.admitted()));
create policy sync_days_own on sync_private.days for all to authenticated
    using (owner_id = (select auth.uid()) and (select sync_private.admitted()))
    with check (owner_id = (select auth.uid()) and (select sync_private.admitted()));

create function sync_private.invite_gate(event jsonb) returns jsonb
language sql stable security invoker set search_path = '' as $$
    select case when event->'user'->'app_metadata'->>'provider' = 'github' and exists (
        select 1 from sync_private.invites i
        where i.email_hash = encode(sha256(convert_to(lower(btrim(event->'user'->>'email')), 'UTF8')), 'hex')
          and i.enabled
    ) then '{}'::jsonb else jsonb_build_object('error',
        jsonb_build_object('http_code', 403, 'message', 'This account is not invited to the AIUsageTracker pilot.')) end;
$$;
revoke all on function sync_private.invite_gate(jsonb) from public, anon, authenticated;
grant execute on function sync_private.invite_gate(jsonb) to supabase_auth_admin;

create function sync_private.bind_verified_member() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
    if new.email_confirmed_at is not null and new.raw_app_meta_data->>'provider' = 'github' then
        insert into sync_private.members(owner_id, email_hash)
        select new.id, i.email_hash from sync_private.invites i
        where i.email_hash = encode(sha256(convert_to(lower(btrim(new.email)), 'UTF8')), 'hex') and i.enabled
        on conflict (owner_id) do nothing;
    end if;
    return new;
end;
$$;
revoke all on function sync_private.bind_verified_member() from public, anon, authenticated;
create trigger sync_bind_verified_member after insert or update of email_confirmed_at on auth.users
for each row execute function sync_private.bind_verified_member();

create function public.sync_register_v1(device uuid, label text) returns void
language plpgsql security invoker set search_path = '' as $$
begin
    if not sync_private.admitted() then raise insufficient_privilege; end if;
    insert into sync_private.devices(owner_id, device_id, label)
    values (auth.uid(), device, btrim(label))
    on conflict (owner_id, device_id) do update set label = excluded.label;
end;
$$;

create function sync_private.validate_snapshot_rows(snapshot_rows jsonb) returns jsonb
language plpgsql immutable security invoker set search_path = '' as $$
declare
    item jsonb;
    field text;
begin
    if jsonb_typeof(snapshot_rows) is distinct from 'array' then
        raise invalid_parameter_value using message = 'Invalid usage rows';
    end if;
    if jsonb_array_length(snapshot_rows) not between 1 and 4096
       or octet_length(snapshot_rows::text) > 262144 then
        raise invalid_parameter_value using message = 'Invalid usage row count or size';
    end if;
    for item in select value from jsonb_array_elements(snapshot_rows)
    loop
        if jsonb_typeof(item) is distinct from 'object'
           or not (item ?& array['source_id', 'model', 'tokens', 'input', 'output'])
           or item - array['source_id','model','tokens','input','output'] <> '{}'::jsonb
           or jsonb_typeof(item->'source_id') <> 'string'
           or jsonb_typeof(item->'model') <> 'string'
           or char_length(item->>'source_id') not between 1 and 100
           or char_length(item->>'model') not between 1 and 200
           or (item->>'source_id') ~ '[[:cntrl:]]'
           or (item->>'model') ~ '[[:cntrl:]]' then
            raise invalid_parameter_value using message = 'Invalid usage row';
        end if;
        foreach field in array array['tokens','input','output']
        loop
            if field <> 'tokens' and item->field = 'null'::jsonb then continue; end if;
            if jsonb_typeof(item->field) <> 'number' or item->>field !~ '^[0-9]{1,16}$' then
                raise invalid_parameter_value using message = 'Invalid token count';
            end if;
            if (item->>field)::bigint > 9007199254740991 then
                raise invalid_parameter_value using message = 'Token count outside the supported range';
            end if;
        end loop;
    end loop;
    if (select count(distinct (v->>'source_id', v->>'model')) from jsonb_array_elements(snapshot_rows) as t(v))
       <> jsonb_array_length(snapshot_rows) then
        raise invalid_parameter_value using message = 'Duplicate model in day snapshot';
    end if;
    return (select jsonb_agg(v order by v->>'source_id' collate "C", v->>'model' collate "C")
            from jsonb_array_elements(snapshot_rows) as t(v));
end;
$$;
revoke all on function sync_private.validate_snapshot_rows(jsonb) from public, anon;
grant execute on function sync_private.validate_snapshot_rows(jsonb) to authenticated;

create function public.sync_push_v1(device uuid, snapshots jsonb) returns jsonb
language plpgsql security invoker set search_path = '' as $$
declare
    owner uuid := auth.uid();
    item jsonb;
    usage_day date;
    expected bigint;
    body jsonb;
    actual_revision bigint;
    actual_rows jsonb;
    receipts jsonb := '[]'::jsonb;
    dated date[] := array[]::date[];
    recorded boolean := false;
    accepted boolean;
begin
    if not sync_private.admitted() then raise insufficient_privilege; end if;
    if not exists (
        select 1 from sync_private.devices d where d.owner_id = owner and d.device_id = device
    ) then raise insufficient_privilege using message = 'Register the device first'; end if;
    if (jsonb_typeof(snapshots) is distinct from 'array' or octet_length(snapshots::text) > 524288)
       or jsonb_array_length(snapshots) not between 1 and 31 then
        raise invalid_parameter_value using message = 'Invalid snapshot batch';
    end if;

    for item in select value from jsonb_array_elements(snapshots) order by value->>'day'
    loop
        if jsonb_typeof(item) is distinct from 'object'
           or not (item ?& array['day','revision','rows'])
           or item - array['day','revision','rows'] <> '{}'::jsonb
           or jsonb_typeof(item->'day') <> 'string'
           or item->>'day' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
           or jsonb_typeof(item->'revision') <> 'number'
           or item->>'revision' !~ '^[0-9]{1,16}$' then
            raise invalid_parameter_value using message = 'Invalid day snapshot';
        end if;
        usage_day := (item->>'day')::date;
        if usage_day = any(dated) then
            raise invalid_parameter_value using message = 'Duplicate day in snapshot batch';
        end if;
        dated := array_append(dated, usage_day);
        expected := (item->>'revision')::bigint;
        body := sync_private.validate_snapshot_rows(item->'rows');
        if expected = 0 then
            insert into sync_private.days(owner_id, device_id, day, revision, rows)
            values (owner, device, usage_day, 1, body)
            on conflict (owner_id, device_id, day) do nothing;
        else
            update sync_private.days d set revision = d.revision + 1, rows = body
            where d.owner_id = owner and d.device_id = device and d.day = usage_day
              and d.revision = expected and d.rows is distinct from body;
        end if;
        select d.revision, d.rows into actual_revision, actual_rows
        from sync_private.days d where d.owner_id = owner and d.device_id = device and d.day = usage_day;
        accepted := coalesce(actual_rows = body, false);
        recorded := recorded or accepted;
        receipts := receipts || jsonb_build_array(jsonb_build_object(
            'day', usage_day, 'revision', coalesce(actual_revision, 0), 'accepted', accepted));
    end loop;
    if recorded then
        update sync_private.devices d set last_sync = now() where d.owner_id = owner and d.device_id = device;
    end if;
    return receipts;
end;
$$;

create function public.sync_pull_v1(first_day date, last_day date, after_day date, after_device uuid)
returns jsonb language plpgsql stable security invoker set search_path = '' as $$
declare
    owner uuid := auth.uid();
    page jsonb;
    inventory jsonb;
begin
    if not sync_private.admitted() then raise insufficient_privilege; end if;
    if first_day is null or last_day is null or last_day - first_day not between 0 and 365
       or (after_day is null) <> (after_device is null) then
        raise invalid_parameter_value using message = 'Invalid usage window';
    end if;
    select coalesce(jsonb_agg(to_jsonb(d) order by d.day, d.device_id), '[]'::jsonb)
    into page from (
        select s.day, s.device_id, s.rows from sync_private.days s
        where s.owner_id = owner and s.day between first_day and last_day
          and (after_day is null or (s.day, s.device_id) > (after_day, after_device))
        order by s.day, s.device_id limit 16
    ) d;
    if after_day is null then
        select coalesce(jsonb_agg(to_jsonb(d) order by d.label, d.device_id), '[]'::jsonb)
        into inventory from (
            select s.device_id, s.label, s.last_sync,
               (select min(u.day) from sync_private.days u where u.owner_id = owner and u.device_id = s.device_id) first_day
            from sync_private.devices s where s.owner_id = owner
        ) d;
    end if;
    return jsonb_build_object('devices', inventory, 'days', page);
end;
$$;

revoke all on function public.sync_register_v1(uuid, text), public.sync_push_v1(uuid, jsonb),
    public.sync_pull_v1(date, date, date, uuid) from public, anon;
grant execute on function public.sync_register_v1(uuid, text), public.sync_push_v1(uuid, jsonb),
    public.sync_pull_v1(date, date, date, uuid) to authenticated;
