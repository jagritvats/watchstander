package dev.watchstander.faults;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.util.Set;
import org.junit.jupiter.api.Test;
import org.springframework.http.HttpStatus;

class FaultControllerTest {

	private final FaultRegistry registry = new FaultRegistry(Set.of("SLOW_QUERY", "POISON"));

	@Test
	void lockedPanelLooksAbsentEvenWithTheRightToken() {
		var panel = new FaultController(registry, false, "secret");
		assertThat(panel.enable("SLOW_QUERY", 2, "secret").getStatusCode()).isEqualTo(HttpStatus.NOT_FOUND);
		assertThat(registry.get("SLOW_QUERY").enabled()).isFalse();
	}

	@Test
	void blankTokenNeverUnlocksThePanel() {
		var panel = new FaultController(registry, true, "  ");
		assertThat(panel.allowed("  ")).isFalse();
		assertThat(panel.allowed("")).isFalse();
	}

	@Test
	void wrongOrMissingTokenIsRefused() {
		var panel = new FaultController(registry, true, "secret");
		assertThat(panel.enable("SLOW_QUERY", 2, "nope").getStatusCode()).isEqualTo(HttpStatus.NOT_FOUND);
		assertThat(panel.enable("SLOW_QUERY", 2, null).getStatusCode()).isEqualTo(HttpStatus.NOT_FOUND);
		assertThat(registry.get("SLOW_QUERY").enabled()).isFalse();
	}

	@Test
	void rightTokenEnablesAndResetClears() {
		var panel = new FaultController(registry, true, "secret");
		assertThat(panel.enable("POISON", 30, "secret").getStatusCode()).isEqualTo(HttpStatus.NO_CONTENT);
		assertThat(registry.get("POISON")).isEqualTo(new FaultRegistry.Setting(true, 30));
		panel.reset("secret");
		assertThat(registry.snapshot()).isEmpty();
	}

	@Test
	void unknownFaultOrBadIntensityIsABadRequestNotAnError() {
		var panel = new FaultController(registry, true, "secret");
		assertThat(panel.enable("TYPO", 1, "secret").getStatusCode()).isEqualTo(HttpStatus.BAD_REQUEST);
		assertThat(panel.enable("POISON", 0, "secret").getStatusCode()).isEqualTo(HttpStatus.BAD_REQUEST);
	}

	@Test
	void registryRejectsNamesOutsideItsCatalog() {
		assertThatThrownBy(() -> registry.get("TYPO")).isInstanceOf(FaultRegistry.UnknownFault.class);
	}
}
