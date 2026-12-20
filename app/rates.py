-- =====================================================================
-- MarginBack — Direct & platform rate storage (supabase/rates_migration.sql)
-- Run in Supabase Dashboard -> SQL Editor after supabase/schema.sql.
-- Safe to re-run: preserves existing RLS/privilege locks.
-- =====================================================================

create table if not exists public.restaurant_rates (
  id                  uuid primary key default gen_random_uuid(),
  restaurant_id       uuid not null references public.restaurants(id) on delete cascade,

  -- Direct checkout processing fees (defaults match Canada standard online card)
  direct_pct          numeric(6,4) not null default 0.0290
                        check (direct_pct >= 0 and direct_pct <= 0.50),
  direct_flat_cad     numeric(6,2) not null default 0.30
                        check (direct_flat_cad >= 0 and direct_flat_cad <= 10.00),

  -- Commission rates by delivery app (nullable = fall back to audit default)
  uber_eats_pct       numeric(6,4) check (uber_eats_pct is null or (uber_eats_pct >= 0 and uber_eats_pct <= 0.60)),
  doordash_pct        numeric(6,4) check (doordash_pct is null or (doordash_pct >= 0 and doordash_pct <= 0.60)),
  skip_pct            numeric(6,4) check (skip_pct is null or (skip_pct >= 0 and skip_pct <= 0.60)),

  -- Optional baseline order volume used by /audit/{slug} when available
  avg_order_cad       numeric(8,2) not null default 40.00
                        check (avg_order_cad > 0 and avg_order_cad <= 1000.00),
  monthly_uber_orders integer not null default 0 check (monthly_uber_orders >= 0),
  monthly_dd_orders   integer not null default 0 check (monthly_dd_orders >= 0),
  monthly_skip_orders integer not null default 0 check (monthly_skip_orders >= 0),

  -- Provenance: 'estimated' | 'owner_submitted' | 'invoice_verified'
  rate_source         text not null default 'estimated'
                        check (rate_source in ('estimated', 'owner_submitted', 'invoice_verified')),
  notes               text,

  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),

  unique (restaurant_id)
);

drop trigger if exists trg_restaurant_rates_updated_at on public.restaurant_rates;
create trigger trg_restaurant_rates_updated_at
  before update on public.restaurant_rates
  for each row execute function public.set_updated_at();

create index if not exists idx_restaurant_rates_restaurant
  on public.restaurant_rates (restaurant_id);

-- Append-only history log so rate changes are auditable over time
create table if not exists public.restaurant_rate_history (
  id                  bigint generated always as identity primary key,
  restaurant_id       uuid not null references public.restaurants(id) on delete cascade,
  direct_pct          numeric(6,4) not null,
  direct_flat_cad     numeric(6,2) not null,
  uber_eats_pct       numeric(6,4),
  doordash_pct        numeric(6,4),
  skip_pct            numeric(6,4),
  rate_source         text not null,
  recorded_at         timestamptz not null default now()
);

create index if not exists idx_rate_history_restaurant_time
  on public.restaurant_rate_history (restaurant_id, recorded_at desc);

alter table public.restaurant_rates         enable row level security;
alter table public.restaurant_rate_history enable row level security;

revoke all on public.restaurant_rates         from anon, authenticated;
revoke all on public.restaurant_rate_history from anon, authenticated;
