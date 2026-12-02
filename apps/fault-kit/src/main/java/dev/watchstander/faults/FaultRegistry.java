package dev.watchstander.faults;

import java.util.HashMap;
import java.util.Map;
import java.util.Set;

/**
 * Which benchmark faults are switched on in this process, and how hard.
 *
 * <p>Each service declares its catalog of fault names up front; asking for a name outside it is
 * a programming error, not a silent no-op, so a typo in a fault definition fails loudly.
 *
 * <p>Invariant: nothing here may leak into logs, metrics or traces. An agent under test reads
 * those signals, and a line saying "fault X enabled" would turn diagnosis into string matching.
 * The fault has to be found through its symptoms, as in a real incident.
 */
public class FaultRegistry {

	/** {@code intensity} is fault specific: seconds of delay, KiB retained, percent of messages. */
	public record Setting(boolean enabled, int intensity) {
		public static final Setting OFF = new Setting(false, 0);
	}

	private final Set<String> catalog;
	private final Map<String, Setting> settings = new HashMap<>();

	public FaultRegistry(Set<String> catalog) {
		if (catalog.isEmpty()) {
			throw new IllegalArgumentException("a fault catalog needs at least one fault");
		}
		this.catalog = Set.copyOf(catalog);
	}

	public Set<String> catalog() {
		return catalog;
	}

	public synchronized Setting get(String fault) {
		requireKnown(fault);
		return settings.getOrDefault(fault, Setting.OFF);
	}

	public synchronized void enable(String fault, int intensity) {
		requireKnown(fault);
		if (intensity < 1) {
			throw new IllegalArgumentException("intensity must be at least 1");
		}
		settings.put(fault, new Setting(true, intensity));
	}

	public synchronized void disable(String fault) {
		requireKnown(fault);
		settings.remove(fault);
	}

	public synchronized Map<String, Setting> snapshot() {
		return Map.copyOf(settings);
	}

	public synchronized void reset() {
		settings.clear();
	}

	private void requireKnown(String fault) {
		if (!catalog.contains(fault)) {
			throw new UnknownFault(fault);
		}
	}

	public static class UnknownFault extends IllegalArgumentException {
		public UnknownFault(String fault) {
			super("unknown fault: " + fault);
		}
	}
}
