package dev.watchstander.settlement;

/** A message that no number of retries will fix. Excluded from retry topics: straight to the DLT. */
public class MalformedEvent extends RuntimeException {

	public MalformedEvent(String message, Throwable cause) {
		super(message, cause);
	}
}
