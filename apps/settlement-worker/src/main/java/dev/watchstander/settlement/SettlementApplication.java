package dev.watchstander.settlement;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;

/**
 * Settles placed orders: reads {@code orders.placed}, prices non-INR orders through the pricing
 * API, and records one settlement per order.
 *
 * <p>Failures are retried on delayed retry topics; messages that can never succeed (unparseable
 * payloads) skip the retries and land on the dead-letter topic at once. That split is what makes
 * the Kafka faults in the benchmark distinguishable: a slow dependency shows up as retry traffic
 * and lag, a poison message as dead-letter traffic with healthy lag.
 */
@SpringBootApplication
public class SettlementApplication {

	public static void main(String[] args) {
		SpringApplication.run(SettlementApplication.class, args);
	}
}
