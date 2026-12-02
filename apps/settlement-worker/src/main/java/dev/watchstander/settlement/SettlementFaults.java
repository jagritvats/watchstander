package dev.watchstander.settlement;

/** The worker's fault catalog. Must match {@code watchstander.faults.catalog} in application.yaml. */
final class SettlementFaults {

	/** Each message takes intensity x 100 ms longer to process, so lag builds under normal load. */
	static final String SLOW_PROCESSING = "SLOW_PROCESSING";
	/** Each message stalls for intensity seconds, past max.poll.interval.ms: rebalance storm. */
	static final String STALL = "STALL";
	/** Tight unbacked-off retries against pricing-api (intensity = attempts per message): retry storm. */
	static final String RETRY_STORM = "RETRY_STORM";

	private SettlementFaults() {
	}
}
