package dev.watchstander.ledger.order;

import java.time.Instant;
import java.util.UUID;

/** The message on {@code orders.placed}. Keyed by account so one account's orders stay in order. */
public record OrderPlacedEvent(
		UUID orderId, String accountId, long amountMinor, String currency, Instant placedAt) {

	static OrderPlacedEvent of(Order order) {
		return new OrderPlacedEvent(
				order.getId(),
				order.getAccountId(),
				order.getAmountMinor(),
				order.getCurrency(),
				order.getCreatedAt());
	}
}
