package dev.watchstander.settlement;

import java.math.BigDecimal;
import java.math.RoundingMode;
import java.sql.Timestamp;
import java.time.Instant;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Repository;

@Repository
public class SettlementStore {

	private final JdbcTemplate jdbc;

	public SettlementStore(JdbcTemplate jdbc) {
		this.jdbc = jdbc;
	}

	/**
	 * Records the settlement once. A redelivered message (rebalance, retry after a timeout that
	 * actually succeeded) hits the primary key and changes nothing.
	 *
	 * @return true if this call created the settlement
	 */
	public boolean settle(OrderPlaced event, BigDecimal fxRate) {
		long settledInrMinor = BigDecimal.valueOf(event.amountMinor())
				.multiply(fxRate)
				.setScale(0, RoundingMode.HALF_EVEN)
				.longValueExact();
		int rows = jdbc.update("""
				insert into settlement.settlements (order_id, account_id, amount_minor, currency, fx_rate,
				                         settled_inr_minor, settled_at)
				values (?, ?, ?, ?, ?, ?, ?)
				on conflict (order_id) do nothing
				""",
				event.orderId(), event.accountId(), event.amountMinor(), event.currency(), fxRate,
				settledInrMinor, Timestamp.from(Instant.now()));
		return rows == 1;
	}
}
