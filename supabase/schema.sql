-- =====================================================================
-- MarginBack — Supabase / PostgreSQL schema (v1)
-- Run this once in: Supabase Dashboard -> SQL Editor -> New query -> Run
-- Safe to re-run: every statement uses IF NOT EXISTS / OR REPLACE.
--
-- How access works (first principles):
--   * Supabase exposes your tables through a public API using the "anon"
--     key (which ships inside browsers) and "authenticated" users.
--   * Row Level Security (RLS) is a lock on each table. With RLS ON and
--     NO policies, anon/authenticated can read and write NOTHING.
--   * Your FastAPI server uses the service_role key, which bypasses RLS.
--     That key lives only in .enQv on the server. Never ship it to a browser.
--   * Result: the database is closed to the public; only your backend
--     can touch it.
-- =====================================================================


-- ---------------------------------------------------------------------
-- Helper: keep updated_at fresh automatically
-- ---------------------------------------------------------------------
create or replace function public.set_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;


-- ---------------------------------------------------------------------
-- 1. restaurants — one row per restaurant client
-- ---------------------------------------------------------------------
create table if not exists public.restaurants (
  id                  uuid primary key default gen_random_uuid(),

  -- slug is the public part of the QR link: marginback.ca/r/{slug}
  -- lowercase letters, digits and single hyphens only, max 60 chars
  slug                text not null unique
                        check (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$' and length(slug) <= 60),

  name                text not null,
  city                text not null default 'Brantford',
  address             text,
  phone               text,
  email               text,
  website_url         text,   -- their existing website (Apify scrapes this)
  logo_url            text,

  -- Where the QR code sends customers (their direct ordering page).
  -- The /r/{slug} route redirects ONLY to this stored value, which is
  -- what prevents open-redirect abuse. The check blocks javascript:,
  -- data:, ftp: and anything else that is not plain http(s).
  direct_url          text
                        check (direct_url is null or direct_url ~* '^https?://[^[:space:]]+$'),

  -- Pause switch: false = QR link stops redirecting, restaurant is hidden
  is_active           boolean not null default true,

  -- Raw snapshot cache for Apify. We store the untouched JSON once and
  -- re-use it, so we never pay to scrape the same restaurant twice.
  raw_snapshot        jsonb,
  snapshot_fetched_at timestamptz,
  apify_run_id        text,

  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now()
);

drop trigger if exists trg_restaurants_updated_at on public.restaurants;
create trigger trg_restaurants_updated_at
  before update on public.restaurants
  for each row execute function public.set_updated_at();

-- slug already has a unique index (that is what makes /r/{slug} lookups fast).
-- This partial index speeds up "list my active restaurants" and stays small.
create index if not exists idx_restaurants_active
  on public.restaurants (created_at desc)
  where is_active;


-- ---------------------------------------------------------------------
-- 2. menu_items — what the restaurant sells on its OWN site (direct price)
-- ---------------------------------------------------------------------
create table if not exists public.menu_items (
  id            uuid primary key default gen_random_uuid(),
  restaurant_id uuid not null references public.restaurants(id) on delete cascade,
  name          text not null,
  description   text,
  category      text,
  direct_price  numeric(8,2) check (direct_price is null or direct_price >= 0),
  is_available  boolean not null default true,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),

  -- re-running extraction updates the row instead of duplicating it
  unique (restaurant_id, name)
);

drop trigger if exists trg_menu_items_updated_at on public.menu_items;
create trigger trg_menu_items_updated_at
  before update on public.menu_items
  for each row execute function public.set_updated_at();

-- "show me all menu items for restaurant X" is the main query
create index if not exists idx_menu_items_restaurant
  on public.menu_items (restaurant_id);


-- ---------------------------------------------------------------------
-- 3. platform_prices — what the SAME item costs on each delivery app
-- ---------------------------------------------------------------------
create table if not exists public.platform_prices (
  id           uuid primary key default gen_random_uuid(),
  menu_item_id uuid not null references public.menu_items(id) on delete cascade,
  platform     text not null check (platform in ('uber_eats', 'doordash', 'skip')),
  price        numeric(8,2) not null check (price >= 0),
  fetched_at   timestamptz not null default now(),

  -- one current price per item per platform
  -- (this unique index also covers lookups by menu_item_id)
  unique (menu_item_id, platform)
);


-- ---------------------------------------------------------------------
-- 4. qr_scans — one row per real human scan (bots are filtered in code)
-- ---------------------------------------------------------------------
create table if not exists public.qr_scans (
  id            bigint generated always as identity primary key,
  restaurant_id uuid not null references public.restaurants(id) on delete cascade,
  scanned_at    timestamptz not null default now(),
  user_agent    text,
  referer       text,
  -- We store a salted hash, never the raw IP address (privacy by default)
  ip_hash       text
);

-- "scans for restaurant X, newest first / in a date range" — the dashboard query
create index if not exists idx_qr_scans_restaurant_time
  on public.qr_scans (restaurant_id, scanned_at desc);


-- ---------------------------------------------------------------------
-- Row Level Security: ON for every table, with NO policies.
-- Only the service_role key (your FastAPI server) can read or write.
-- ---------------------------------------------------------------------
alter table public.restaurants     enable row level security;
alter table public.menu_items      enable row level security;
alter table public.platform_prices enable row level security;
alter table public.qr_scans        enable row level security;

-- Belt and braces: also remove the table privileges from the public roles,
-- so even a future mistaken policy can't expose these tables by accident.
revoke all on public.restaurants     from anon, authenticated;
revoke all on public.menu_items      from anon, authenticated;
revoke all on public.platform_prices from anon, authenticated;
revoke all on public.qr_scans        from anon, authenticated;


-- ---------------------------------------------------------------------
-- Optional: one sample row so /r/willow-table works once you wire it up.
-- Uncomment, then replace the direct_url with a real page you control.
-- ---------------------------------------------------------------------
-- insert into public.restaurants (slug, name, address, direct_url)
-- values ('willow-table', 'The Willow Table', '123 Colborne St, Brantford, ON',
--         'https://example.com/order')
-- on conflict (slug) do nothing;