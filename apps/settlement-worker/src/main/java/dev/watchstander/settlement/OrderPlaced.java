package dev.watchstander.settlement;

import java.time.Instant;
import java.util.UUID;

/** Consumer-side copy of the ledger's event. Duplicated on purpose: services share topics, not code. */
public record OrderPlaced(UUID orderId, String accountId, long amountMinor, String currency, Instant placedAt) {

	boolean isComplete() {
		return orderId != null && accountId != null && currency != null && amountMinor > 0;
	}
}
