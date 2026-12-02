package dev.watchstander.settlement;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.apache.kafka.clients.consumer.ConsumerConfig;
import org.apache.kafka.clients.consumer.KafkaConsumer;
import org.apache.kafka.common.serialization.StringDeserializer;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.testcontainers.service.connection.ServiceConnection;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.kafka.core.KafkaTemplate;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;
import org.testcontainers.kafka.KafkaContainer;
import org.testcontainers.postgresql.PostgreSQLContainer;
import tools.jackson.databind.json.JsonMapper;

/** INR orders need no pricing call, so these run without the pricing API. */
@SpringBootTest
@Testcontainers
class SettlementFlowIT {

	@Container
	@ServiceConnection
	static PostgreSQLContainer postgres = new PostgreSQLContainer("postgres:17-alpine");

	@Container
	@ServiceConnection
	static KafkaContainer kafka = new KafkaContainer("apache/kafka:3.9.1");

	@Autowired
	KafkaTemplate<String, String> producer;

	@Autowired
	JdbcTemplate jdbc;

	@Autowired
	JsonMapper json;

	@Test
	void anOrderIsSettledExactlyOnceEvenWhenRedelivered() {
		var event = new OrderPlaced(UUID.randomUUID(), "acct-1", 4_200, "INR", Instant.now());
		String payload = json.writeValueAsString(event);
		producer.send("orders.placed", event.accountId(), payload);
		producer.send("orders.placed", event.accountId(), payload);

		await().atMost(Duration.ofSeconds(30)).untilAsserted(() ->
				assertThat(settlementsFor(event.orderId())).isEqualTo(1));
		// Give the duplicate time to be processed, then check it changed nothing.
		await().pollDelay(Duration.ofSeconds(2)).atMost(Duration.ofSeconds(5)).untilAsserted(() ->
				assertThat(settlementsFor(event.orderId())).isEqualTo(1));
	}

	@Test
	void anUnparseableMessageSkipsRetriesAndLandsOnTheDeadLetterTopic() {
		String marker = "poison-" + UUID.randomUUID();
		producer.send("orders.placed", marker, "{\"orderId\":");

		var props = Map.<String, Object>of(
				ConsumerConfig.BOOTSTRAP_SERVERS_CONFIG, kafka.getBootstrapServers(),
				ConsumerConfig.GROUP_ID_CONFIG, "dlt-reader-" + UUID.randomUUID(),
				ConsumerConfig.AUTO_OFFSET_RESET_CONFIG, "earliest");
		try (var consumer = new KafkaConsumer<>(props, new StringDeserializer(), new StringDeserializer())) {
			consumer.subscribe(List.of("orders.placed-dlt"));
			await().atMost(Duration.ofSeconds(30)).until(() -> {
				for (var record : consumer.poll(Duration.ofMillis(500))) {
					if (marker.equals(record.key())) {
						return true;
					}
				}
				return false;
			});
		}
	}

	private Integer settlementsFor(UUID orderId) {
		return jdbc.queryForObject("select count(*) from settlement.settlements where order_id = ?", Integer.class, orderId);
	}
}
