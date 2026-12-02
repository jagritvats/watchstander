package dev.watchstander.ledger.order;

import static org.assertj.core.api.Assertions.assertThat;

import dev.watchstander.faults.FaultRegistry;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.apache.kafka.clients.consumer.ConsumerConfig;
import org.apache.kafka.clients.consumer.ConsumerRecord;
import org.apache.kafka.clients.consumer.KafkaConsumer;
import org.apache.kafka.common.serialization.StringDeserializer;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.testcontainers.service.connection.ServiceConnection;
import org.testcontainers.kafka.KafkaContainer;
import org.testcontainers.postgresql.PostgreSQLContainer;
import tools.jackson.databind.json.JsonMapper;

/** The real thing: Postgres and Kafka in containers, Flyway migrations, and the after-commit publish. */
@SpringBootTest
class OrderFlowIT {

	// Started once and left running until the JVM exits (Testcontainers' reaper removes them).
	// With @Container, JUnit stopped them before Spring closed its cached context, and the
	// app's Kafka and connection-pool threads then retried a dead broker until CI timed out.
	@ServiceConnection
	static final PostgreSQLContainer postgres = new PostgreSQLContainer("postgres:17-alpine");

	@ServiceConnection
	static final KafkaContainer kafka = new KafkaContainer("apache/kafka:3.9.1");

	static {
		postgres.start();
		kafka.start();
	}

	@Autowired
	OrderService service;

	@Autowired
	FaultRegistry faults;

	@Autowired
	JsonMapper json;

	@AfterEach
	void clearFaults() {
		faults.reset();
	}

	@Test
	void anOrderIsStoredOnceAndAnnouncedOnce() {
		String account = "acct-" + UUID.randomUUID();
		var first = service.place(account, 12_500, "INR", "key-" + account);
		var retry = service.place(account, 12_500, "INR", "key-" + account);

		assertThat(retry.getId()).isEqualTo(first.getId());
		assertThat(service.balance(account)).isEqualTo(12_500);

		var events = recordsFor(account);
		assertThat(events).hasSize(1);
		var event = json.readValue(events.getFirst().value(), OrderPlacedEvent.class);
		assertThat(event.orderId()).isEqualTo(first.getId());
		assertThat(event.amountMinor()).isEqualTo(12_500);
	}

	@Test
	void poisonFaultPublishesPayloadsNoConsumerCanParse() {
		faults.enable(LedgerFaults.POISON, 100);
		String account = "acct-" + UUID.randomUUID();
		service.place(account, 900, "USD", "key-" + account);

		var events = recordsFor(account);
		assertThat(events).hasSize(1);
		assertThat(events.getFirst().value()).doesNotEndWith("}");
	}

	private List<ConsumerRecord<String, String>> recordsFor(String account) {
		var props = Map.<String, Object>of(
				ConsumerConfig.BOOTSTRAP_SERVERS_CONFIG, kafka.getBootstrapServers(),
				ConsumerConfig.GROUP_ID_CONFIG, "test-" + UUID.randomUUID(),
				ConsumerConfig.AUTO_OFFSET_RESET_CONFIG, "earliest");
		var found = new ArrayList<ConsumerRecord<String, String>>();
		try (var consumer = new KafkaConsumer<>(props, new StringDeserializer(), new StringDeserializer())) {
			consumer.subscribe(List.of(OrderService.TOPIC));
			long deadline = System.currentTimeMillis() + 15_000;
			while (System.currentTimeMillis() < deadline) {
				for (var record : consumer.poll(Duration.ofMillis(500))) {
					if (account.equals(record.key())) {
						found.add(record);
					}
				}
				if (!found.isEmpty()) {
					// One more poll to catch a duplicate that should not exist.
					consumer.poll(Duration.ofSeconds(2)).forEach(r -> {
						if (account.equals(r.key())) {
							found.add(r);
						}
					});
					break;
				}
			}
		}
		return found;
	}
}
