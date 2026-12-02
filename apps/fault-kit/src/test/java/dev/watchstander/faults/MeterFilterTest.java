package dev.watchstander.faults;

import static org.assertj.core.api.Assertions.assertThat;

import io.micrometer.core.instrument.MeterRegistry;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;

class MeterFilterTest {

	@Test
	void panelRequestsLeaveNoHttpMetrics() {
		MeterRegistry registry = new SimpleMeterRegistry();
		registry.config().meterFilter(new FaultKitAutoConfiguration().hideOpsPanelRequests());
		registry.timer("http.server.requests", "uri", "/admin/faults/{fault}").record(java.time.Duration.ofMillis(5));
		registry.timer("http.server.requests", "uri", "/orders").record(java.time.Duration.ofMillis(5));
		assertThat(registry.find("http.server.requests").timers())
				.extracting(t -> t.getId().getTag("uri"))
				.containsExactly("/orders");
	}
}
