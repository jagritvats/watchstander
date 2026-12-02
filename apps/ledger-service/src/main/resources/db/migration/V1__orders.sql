create table orders (
    id               uuid primary key,
    account_id       text        not null,
    amount_minor     bigint      not null check (amount_minor > 0),
    currency         varchar(3)  not null check (currency ~ '^[A-Z]{3}$'),
    idempotency_key  text        not null unique,
    status           text        not null,
    created_at       timestamptz not null
);

create index orders_account_idx on orders (account_id);
