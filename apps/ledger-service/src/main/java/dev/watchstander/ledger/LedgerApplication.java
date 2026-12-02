package dev.watchstander.ledger;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;

/**
 * The ledger: accepts orders, stores them in Postgres, and announces each one on Kafka.
 *
 * <p>It is the front door of the system under test. Its connection pool is deliberately small
 * and it runs on virtual threads, so the benchmark's JVM faults (pool exhaustion, pinning)
 * behave the way they do in production rather than being simulated by a sleep in a test.
 */
@SpringBootApplication
public class LedgerApplication {

	public static void main(String[] args) {
		SpringApplication.run(LedgerApplication.class, args);
	}
}
