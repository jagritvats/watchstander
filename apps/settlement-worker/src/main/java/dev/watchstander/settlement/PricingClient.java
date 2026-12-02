package dev.watchstander.settlement;

import java.math.BigDecimal;
import java.net.http.HttpClient;
import java.time.Duration;
import java.util.Map;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.client.JdkClientHttpRequestFactory;
import org.springframework.stereotype.Component;
import org.springframework.web.client.RestClient;

/** Asks the pricing API for an FX rate to INR. Tight timeouts: a slow dependency must surface as an error. */
@Component
public class PricingClient {

	private final RestClient http;

	public PricingClient(@Value("${watchstander.pricing.url}") String baseUrl,
			@Value("${watchstander.pricing.timeout:2s}") Duration timeout) {
		var jdk = HttpClient.newBuilder().connectTimeout(timeout).build();
		var factory = new JdkClientHttpRequestFactory(jdk);
		factory.setReadTimeout(timeout);
		this.http = RestClient.builder().baseUrl(baseUrl).requestFactory(factory).build();
	}

	public BigDecimal rateToInr(String currency) {
		if ("INR".equals(currency)) {
			return BigDecimal.ONE;
		}
		Map<?, ?> body = http.get()
				.uri(uri -> uri.path("/fx").queryParam("base", currency).queryParam("quote", "INR").build())
				.retrieve()
				.body(Map.class);
		if (body == null || body.get("rate") == null) {
			throw new IllegalStateException("pricing API returned no rate for " + currency);
		}
		return new BigDecimal(body.get("rate").toString());
	}
}
