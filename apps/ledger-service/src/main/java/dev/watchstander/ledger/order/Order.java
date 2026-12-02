package dev.watchstander.ledger.order;

import jakarta.persistence.Column;
import jakarta.persistence.Entity;
import jakarta.persistence.EnumType;
import jakarta.persistence.Enumerated;
import jakarta.persistence.Id;
import jakarta.persistence.Table;
import java.time.Instant;
import java.util.UUID;

@Entity
@Table(name = "orders")
public class Order {

	public enum Status { PENDING, SETTLED, REJECTED }

	@Id
	private UUID id;

	@Column(name = "account_id", nullable = false)
	private String accountId;

	/** Amount in minor units (paise, cents). Never a float: money is counted, not measured. */
	@Column(name = "amount_minor", nullable = false)
	private long amountMinor;

	@Column(nullable = false, length = 3)
	private String currency;

	@Column(name = "idempotency_key", nullable = false, unique = true)
	private String idempotencyKey;

	@Enumerated(EnumType.STRING)
	@Column(nullable = false)
	private Status status;

	@Column(name = "created_at", nullable = false)
	private Instant createdAt;

	protected Order() {
	}

	public Order(String accountId, long amountMinor, String currency, String idempotencyKey) {
		this.id = UUID.randomUUID();
		this.accountId = accountId;
		this.amountMinor = amountMinor;
		this.currency = currency;
		this.idempotencyKey = idempotencyKey;
		this.status = Status.PENDING;
		this.createdAt = Instant.now();
	}

	public UUID getId() {
		return id;
	}

	public String getAccountId() {
		return accountId;
	}

	public long getAmountMinor() {
		return amountMinor;
	}

	public String getCurrency() {
		return currency;
	}

	public String getIdempotencyKey() {
		return idempotencyKey;
	}

	public Status getStatus() {
		return status;
	}

	public Instant getCreatedAt() {
		return createdAt;
	}
}
