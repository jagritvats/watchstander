package dev.watchstander.faults;

import io.micrometer.core.instrument.config.MeterFilter;
import java.util.List;
import java.util.Set;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.AutoConfiguration;
import org.springframework.context.annotation.Bean;

/**
 * Wires the registry and the panel into any service that has fault-kit on its classpath.
 *
 * <p>Properties: {@code watchstander.faults.catalog} (comma separated names, required),
 * {@code watchstander.faults.enabled} (default false) and {@code watchstander.faults.token}.
 */
@AutoConfiguration
public class FaultKitAutoConfiguration {

	@Bean
	FaultRegistry faultRegistry(@Value("${watchstander.faults.catalog}") List<String> catalog) {
		return new FaultRegistry(Set.copyOf(catalog));
	}

	@Bean
	FaultController faultController(
			FaultRegistry registry,
			@Value("${watchstander.faults.enabled:false}") boolean enabled,
			@Value("${watchstander.faults.token:}") String token) {
		return new FaultController(registry, enabled, token);
	}

	/**
	 * Requests to the panel are the bench's back door: they must not show up in the service's
	 * HTTP metrics, where an agent could read the fault name from the uri (invariant 1).
	 */
	@Bean
	MeterFilter hideOpsPanelRequests() {
		return MeterFilter.deny(id -> id.getName().startsWith("http.server.requests")
				&& String.valueOf(id.getTag("uri")).startsWith(FaultController.PATH));
	}
}
