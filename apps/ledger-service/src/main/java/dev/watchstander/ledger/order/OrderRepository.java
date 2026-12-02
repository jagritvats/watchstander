package dev.watchstander.ledger.order;

import java.util.Optional;
import java.util.UUID;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;

public interface OrderRepository extends JpaRepository<Order, UUID> {

	Optional<Order> findByIdempotencyKey(String idempotencyKey);

	@Query("select coalesce(sum(o.amountMinor), 0) from Order o where o.accountId = :accountId")
	long totalForAccount(@Param("accountId") String accountId);
}
