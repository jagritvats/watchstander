package dev.watchstander.ledger.order;

import dev.watchstander.faults.FaultRegistry;
import jakarta.persistence.EntityManager;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.ThreadLocalRandom;
import org.springframework.kafka.core.KafkaTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;
import tools.jackson.databind.json.JsonMapper;

@Service
public class OrderService {

	public static final String TOPIC = "orders.placed";

	private final OrderRepository orders;
	private final KafkaTemplate<String, String> kafka;
	private final JsonMapper json;
	private final FaultRegistry faults;
	private final EntityManager entityManager;

	/** Shared monitor for the pinning fault; one lock for the whole service, like a bad cache. */
	private final Object auditLock = new Object();

	/** Retained buffers for the leak fault. Cleared only when the process restarts. */
	private final List<byte[]> retained = new ArrayList<>();

	public OrderService(
			OrderRepository orders,
			KafkaTemplate<String, String> kafka,
			JsonMapper json,
			FaultRegistry faults,
			EntityManager entityManager) {
		this.orders = orders;
		this.kafka = kafka;
		this.json = json;
		this.faults = faults;
		this.entityManager = entityManager;
	}

	/**
	 * Places an order once per idempotency key. A retried request returns the original order and
	 * publishes nothing, so a client retry never double-charges.
	 */
	@Transactional
	public Order place(String accountId, long amountMinor, String currency, String idempotencyKey) {
		var existing = orders.findByIdempotencyKey(idempotencyKey);
		if (existing.isPresent()) {
			return existing.get();
		}
		writeAuditTrail();
		var order = orders.save(new Order(accountId, amountMinor, currency, idempotencyKey));
		publishAfterCommit(order);
		return order;
	}

	@Transactional(readOnly = true)
	public Order get(UUID id) {
		return orders.findById(id).orElseThrow(() -> new OrderNotFound(id));
	}

	@Transactional(readOnly = true)
	public long balance(String accountId) {
		return orders.totalForAccount(accountId);
	}

	// Fault switches sit under a business-sounding name on purpose: stack traces and thread dumps
	// must never name the fault (CLAUDE.md invariant 1).
	private void writeAuditTrail() {
		var slow = faults.get(LedgerFaults.SLOW_QUERY);
		if (slow.enabled()) {
			// Runs inside the transaction, so the connection stays checked out for the whole sleep.
			entityManager.createNativeQuery("select pg_sleep(:s)")
					.setParameter("s", slow.intensity())
					.getSingleResult();
		}
		var pin = faults.get(LedgerFaults.PINNING);
		if (pin.enabled()) {
			synchronized (auditLock) {
				sleepMillis(pin.intensity() * 100L);
			}
		}
		var leak = faults.get(LedgerFaults.LEAK);
		if (leak.enabled()) {
			synchronized (retained) {
				retained.add(new byte[leak.intensity() * 1024]);
			}
		}
	}

	private void publishAfterCommit(Order order) {
		String payload = shouldPoison() ? "{\"orderId\":" : json.writeValueAsString(OrderPlacedEvent.of(order));
		String key = order.getAccountId();
		if (TransactionSynchronizationManager.isSynchronizationActive()) {
			TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
				@Override
				public void afterCommit() {
					kafka.send(TOPIC, key, payload);
				}
			});
		} else {
			kafka.send(TOPIC, key, payload);
		}
	}

	private boolean shouldPoison() {
		var poison = faults.get(LedgerFaults.POISON);
		return poison.enabled() && ThreadLocalRandom.current().nextInt(100) < poison.intensity();
	}

	private static void sleepMillis(long millis) {
		try {
			Thread.sleep(millis);
		} catch (InterruptedException e) {
			Thread.currentThread().interrupt();
		}
	}

	public static class OrderNotFound extends RuntimeException {
		OrderNotFound(UUID id) {
			super("order " + id + " not found");
		}
	}
}
