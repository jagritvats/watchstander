package dev.watchstander.faults;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Map;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

/**
 * The benchmark's switch panel. Only the bench runner calls it, never the agent.
 *
 * <p>Two locks: the panel answers only when faults are enabled for the process, and every call
 * must carry the shared token. The agent's tools are never given the token. A refused call gets
 * a 404, so a locked panel looks the same as no panel.
 */
@RestController
@RequestMapping(FaultController.PATH)
public class FaultController {

	/** Everything under this prefix is hidden from metrics, traces and logs. */
	static final String PATH = "/admin/faults";

	private static final String HEADER = "X-Fault-Token";

	private final FaultRegistry registry;
	private final boolean enabled;
	private final byte[] token;

	public FaultController(FaultRegistry registry, boolean enabled, String token) {
		this.registry = registry;
		this.enabled = enabled && token != null && !token.isBlank();
		this.token = token == null ? new byte[0] : token.getBytes(StandardCharsets.UTF_8);
	}

	@GetMapping
	public ResponseEntity<Map<String, FaultRegistry.Setting>> list(
			@RequestHeader(value = HEADER, required = false) String presented) {
		if (!allowed(presented)) {
			return notFound();
		}
		return ResponseEntity.ok(registry.snapshot());
	}

	@PostMapping("/{fault}")
	public ResponseEntity<Void> enable(
			@PathVariable("fault") String fault,
			@RequestParam(name = "intensity", defaultValue = "1") int intensity,
			@RequestHeader(value = HEADER, required = false) String presented) {
		if (!allowed(presented)) {
			return notFound();
		}
		if (!registry.catalog().contains(fault) || intensity < 1) {
			return ResponseEntity.badRequest().build();
		}
		registry.enable(fault, intensity);
		return ResponseEntity.noContent().build();
	}

	@DeleteMapping("/{fault}")
	public ResponseEntity<Void> disable(
			@PathVariable("fault") String fault,
			@RequestHeader(value = HEADER, required = false) String presented) {
		if (!allowed(presented)) {
			return notFound();
		}
		if (!registry.catalog().contains(fault)) {
			return ResponseEntity.badRequest().build();
		}
		registry.disable(fault);
		return ResponseEntity.noContent().build();
	}

	@DeleteMapping
	public ResponseEntity<Void> reset(@RequestHeader(value = HEADER, required = false) String presented) {
		if (!allowed(presented)) {
			return notFound();
		}
		registry.reset();
		return ResponseEntity.noContent().build();
	}

	boolean allowed(String presented) {
		return enabled
				&& presented != null
				&& MessageDigest.isEqual(token, presented.getBytes(StandardCharsets.UTF_8));
	}

	private static <T> ResponseEntity<T> notFound() {
		return ResponseEntity.status(HttpStatus.NOT_FOUND).build();
	}
}
