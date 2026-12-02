package dev.watchstander.ledger.order;

import jakarta.validation.Valid;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.Pattern;
import jakarta.validation.constraints.Positive;
import java.net.URI;
import java.util.Map;
import java.util.UUID;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class OrderController {

	public record PlaceOrder(
			@NotBlank String accountId,
			@Positive long amountMinor,
			@Pattern(regexp = "[A-Z]{3}") String currency) {
	}

	public record OrderView(UUID id, String accountId, long amountMinor, String currency, String status) {
		static OrderView of(Order o) {
			return new OrderView(o.getId(), o.getAccountId(), o.getAmountMinor(), o.getCurrency(),
					o.getStatus().name());
		}
	}

	private final OrderService service;

	public OrderController(OrderService service) {
		this.service = service;
	}

	@PostMapping("/orders")
	public ResponseEntity<OrderView> place(
			@RequestHeader("Idempotency-Key") @NotBlank String idempotencyKey,
			@Valid @RequestBody PlaceOrder body) {
		var order = service.place(body.accountId(), body.amountMinor(), body.currency(), idempotencyKey);
		return ResponseEntity.created(URI.create("/orders/" + order.getId())).body(OrderView.of(order));
	}

	@GetMapping("/orders/{id}")
	public OrderView get(@PathVariable UUID id) {
		return OrderView.of(service.get(id));
	}

	@GetMapping("/accounts/{accountId}/balance")
	public Map<String, Object> balance(@PathVariable String accountId) {
		return Map.of("accountId", accountId, "totalMinor", service.balance(accountId));
	}

	@ExceptionHandler(OrderService.OrderNotFound.class)
	@ResponseStatus(HttpStatus.NOT_FOUND)
	public Map<String, String> notFound(OrderService.OrderNotFound e) {
		return Map.of("error", e.getMessage());
	}
}
