create table settlements (
    order_id           uuid primary key,
    account_id         text          not null,
    amount_minor       bigint        not null,
    currency           varchar(3)    not null,
    fx_rate            numeric(18,6) not null,
    settled_inr_minor  bigint        not null,
    settled_at         timestamptz   not null
);
