-- The hosted pilot provides these roles, claims helpers, and the Auth user table.
create role anon nologin;
create role authenticated nologin;
create role supabase_auth_admin nologin;
create schema auth;
grant usage on schema auth to authenticated;
create table auth.users (
    id uuid primary key,
    email text,
    email_confirmed_at timestamptz,
    raw_app_meta_data jsonb
);

create function auth.uid() returns uuid
language sql stable as $$
    select (nullif(current_setting('request.jwt.claims', true), '')::jsonb->>'sub')::uuid;
$$;
