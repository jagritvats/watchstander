package dev.watchstander.ledger.order;

/**
 * The ledger's fault catalog. Must match {@code watchstander.faults.catalog} in application.yaml;
 * {@code LedgerFaultsCatalogTest} checks that it does.
 */
final class LedgerFaults {

	/** Each order holds its DB connection inside a slow statement (intensity = seconds), starving Hikari. */
	static final String SLOW_QUERY = "SLOW_QUERY";
	/** Blocking sleep inside a shared synchronized block (intensity x 100 ms): pins virtual threads on JDK 21. */
	static final String PINNING = "PINNING";
	/** Each request retains a buffer that is never freed (intensity = KiB), until the heap runs out. */
	static final String LEAK = "LEAK";
	/** A share of published events are malformed (intensity = percent), so the consumer can't parse them. */
	static final String POISON = "POISON";

	static final java.util.Set<String> ALL = java.util.Set.of(SLOW_QUERY, PINNING, LEAK, POISON);

	private LedgerFaults() {
	}
}
