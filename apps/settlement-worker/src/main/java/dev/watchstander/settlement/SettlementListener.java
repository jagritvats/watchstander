package dev.watchstander.settlement;

import dev.watchstander.faults.FaultRegistry;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.kafka.annotation.BackOff;
import org.springframework.kafka.annotation.DltHandler;
import org.springframework.kafka.annotation.KafkaListener;
import org.springframework.kafka.annotation.RetryableTopic;
import org.springframework.kafka.support.KafkaHeaders;
import org.springframework.messaging.handler.annotation.Header;
import org.springframework.stereotype.Component;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.json.JsonMapper;

@Component
public class SettlementListener {

	private static final Logger log = LoggerFactory.getLogger(SettlementListener.class);

	private final JsonMapper json;
	private final PricingClient pricing;
	private final SettlementStore store;
	private final FaultRegistry faults;
	private final Counter settled;
	private final Counter duplicates;
	private final Counter deadLettered;

	public SettlementListener(JsonMapper json, PricingClient pricing, SettlementStore store,
			FaultRegistry faults, MeterRegistry meters) {
		this.json = json;
		this.pricing = pricing;
		this.store = store;
		this.faults = faults;
		this.settled = Counter.builder("settlement.orders.settled").register(meters);
		this.duplicates = Counter.builder("settlement.orders.duplicate").register(meters);
		this.deadLettered = Counter.builder("settlement.dlt.messages").register(meters);
	}

	@RetryableTopic(
			attempts = "4",
			backOff = @BackOff(delay = 500, multiplier = 2.0, maxDelay = 4000),
			exclude = MalformedEvent.class,
			dltTopicSuffix = "-dlt",
			numPartitions = "3",
			replicationFactor = "1")
	@KafkaListener(topics = "orders.placed", groupId = "settlement", concurrency = "3")
	public void onOrderPlaced(String payload) {
		loadSettlementRules();
		var event = parse(payload);
		var rate = fetchSettlementRate(event.currency());
		if (store.settle(event, rate)) {
			settled.increment();
		} else {
			duplicates.increment();
		}
	}

	@DltHandler
	public void onDeadLetter(String payload, @Header(KafkaHeaders.ORIGINAL_TOPIC) String topic,
			@Header(value = KafkaHeaders.EXCEPTION_MESSAGE, required = false) String reason) {
		deadLettered.increment();
		log.warn("dead-lettered message from {}: {} (payload {} bytes)", topic, reason, payload.length());
	}

	private OrderPlaced parse(String payload) {
		OrderPlaced event;
		try {
			event = json.readValue(payload, OrderPlaced.class);
		} catch (JacksonException e) {
			throw new MalformedEvent("unparseable order event", e);
		}
		if (event == null || !event.isComplete()) {
			throw new MalformedEvent("order event is missing required fields", null);
		}
		return event;
	}

	// Fault switches sit under a business-sounding name on purpose: stack traces and thread dumps
	// must never name the fault (CLAUDE.md invariant 1).
	private java.math.BigDecimal fetchSettlementRate(String currency) {
		var burst = faults.get(SettlementFaults.RETRY_STORM);
		if (burst.enabled() && !"INR".equals(currency)) {
			int attempts = burst.intensity();
			for (int i = 0; i < attempts; i++) {
				pricing.rateToInr(currency);
			}
			throw new IllegalStateException(
					"pricing quote confirmation failed after " + attempts + " retries");
		}
		return pricing.rateToInr(currency);
	}

	private void loadSettlementRules() {
		var slow = faults.get(SettlementFaults.SLOW_PROCESSING);
		if (slow.enabled()) {
			sleepMillis(slow.intensity() * 100L);
		}
		var stall = faults.get(SettlementFaults.STALL);
		if (stall.enabled()) {
			// Longer than max.poll.interval.ms: the broker evicts the consumer and rebalances the group.
			sleepMillis(stall.intensity() * 1000L);
		}
	}

	private static void sleepMillis(long millis) {
		try {
			Thread.sleep(millis);
		} catch (InterruptedException e) {
			Thread.currentThread().interrupt();
		}
	}
}
