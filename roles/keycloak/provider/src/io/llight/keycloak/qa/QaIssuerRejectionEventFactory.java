package io.llight.keycloak.qa;

import java.util.Objects;
import org.keycloak.Config;
import org.keycloak.events.Errors;
import org.keycloak.events.Event;
import org.keycloak.events.EventListenerProvider;
import org.keycloak.events.EventListenerProviderFactory;
import org.keycloak.events.EventType;
import org.keycloak.events.admin.AdminEvent;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.KeycloakSessionFactory;

/** Observes the actual issuer event emitted by Keycloak during a scoped grant operation. */
public final class QaIssuerRejectionEventFactory implements EventListenerProviderFactory {
    public static final String ID = "pharos-qa-grant-audit-events";
    private static final System.Logger DIAGNOSTICS = System.getLogger("io.llight.keycloak.qa.grant-audit-diagnostics");
    private static final ThreadLocal<Observation> CURRENT = new ThreadLocal<>();

    /** Restricts observation to the synchronous request and registered realm and client. */
    static Observation begin(String realm, String client) {
        Observation next = new Observation(realm, client, CURRENT.get());
        CURRENT.set(next);
        return next;
    }

    static final class Observation implements AutoCloseable {
        private final String realm;
        private final String client;
        private final Observation previous;
        private boolean invalidCodeRejection;

        private Observation(String realm, String client, Observation previous) {
            this.realm = realm;
            this.client = client;
            this.previous = previous;
        }

        boolean invalidCodeRejectionObserved() {
            return invalidCodeRejection;
        }

        @Override
        public void close() {
            if (CURRENT.get() == this) {
                if (previous == null) {
                    CURRENT.remove();
                } else {
                    CURRENT.set(previous);
                }
            }
        }
    }

    /** Accept only the stock emitted error event, without retaining credentials or event details. */
    static boolean observe(Event event) {
        Observation current = CURRENT.get();
        if (current != null && event != null
                && event.getType() == EventType.CODE_TO_TOKEN_ERROR
                && Errors.INVALID_CODE.equals(event.getError())
                && Objects.equals(current.realm, event.getRealmId())
                && Objects.equals(current.client, event.getClientId())) {
            current.invalidCodeRejection = true;
            return true;
        }
        return false;
    }

    @Override
    public EventListenerProvider create(KeycloakSession session) {
        return new EventListenerProvider() {
            @Override
            public void onEvent(Event event) {
                if (event == null || event.getType() != EventType.CODE_TO_TOKEN_ERROR || observe(event)) {
                    return;
                }
                // A stock error can arrive outside the synchronous grant observer.
                // Keep its diagnostic separate from the measured retirement record.
                var realm = session.getContext().getRealm();
                if (realm != null && "pharos-access-qa".equals(realm.getName())
                        && realm.getId().equals(event.getRealmId())) {
                    DIAGNOSTICS.log(System.Logger.Level.INFO, Errors.INVALID_CODE.equals(event.getError())
                            ? "QA issuer emitted an invalid-code rejection outside the bound grant observation"
                            : "QA issuer emitted a code exchange error without a bound invalid-code rejection");
                }
            }

            @Override
            public void onEvent(AdminEvent event, boolean includeRepresentation) {
                // Administrative events do not establish issuer grant rejection evidence.
            }

            @Override
            public void close() {
                // The grant observer owns the request-scoped observation.
            }
        };
    }

    @Override
    public void init(Config.Scope config) {}

    @Override
    public void postInit(KeycloakSessionFactory factory) {}

    @Override
    public void close() {}

    @Override
    public String getId() {
        return ID;
    }
}
