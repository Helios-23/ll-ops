package io.llight.keycloak.qa;

import jakarta.ws.rs.container.ContainerRequestContext;
import jakarta.ws.rs.container.ContainerResponseContext;
import jakarta.ws.rs.container.ContainerResponseFilter;
import jakarta.ws.rs.core.Context;
import jakarta.ws.rs.core.HttpHeaders;
import jakarta.ws.rs.core.MediaType;
import jakarta.ws.rs.ext.Provider;
import java.io.IOException;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import javax.crypto.spec.SecretKeySpec;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.util.JsonSerialization;

/** Observes completed, protected Keycloak account and administration API reads. */
@Provider
public final class QaGrantConsumerAudit implements ContainerResponseFilter {
    private static final System.Logger LOG = System.getLogger("io.llight.keycloak.qa.grant-consumer");
    private static final System.Logger DIAGNOSTICS = System.getLogger("io.llight.keycloak.qa.grant-consumer-diagnostics");
    private static final String REALM = "pharos-access-qa";
    private static final String ACCOUNT = "/realms/" + REALM + "/account";
    private static final String ADMIN = "/admin/realms/" + REALM;
    private final SecretKeySpec key = QaAuthorizationCodeAuditFactory.configuredKey(
            System.getenv("PHAROS_QA_GRANT_AUDIT_KEY"));

    @Context
    KeycloakSession session;

    @Override
    public void filter(ContainerRequestContext request, ContainerResponseContext response) {
        if (key == null || !"GET".equals(request.getMethod())) {
            return;
        }
        int status = response.getStatus();
        boolean responseJson = response.getMediaType() != null
                && response.getMediaType().isCompatible(MediaType.APPLICATION_JSON_TYPE);
        ObservedOutcome outcome = classifyResponse(status, responseJson);
        if (outcome == ObservedOutcome.UNVERIFIED) {
            return;
        }
        boolean granted = outcome == ObservedOutcome.GRANTED;
        // Classify observed outcomes by the actual response; content negotiation alone
        // cannot establish whether a protected resource returned JSON or denied access.
        var clients = clientsFor(request.getUriInfo().getRequestUri().getRawPath(), responseJson || outcome == ObservedOutcome.DENIED);
        if (clients.isEmpty() || session == null) {
            return;
        }
        LOG.log(System.Logger.Level.DEBUG, "Observed protected QA consumer response");
        var values = request.getHeaders().get(HttpHeaders.AUTHORIZATION);
        if (values == null || values.size() != 1 || !values.getFirst().startsWith("Bearer ")
                || values.getFirst().length() > 16391) {
            return;
        }
        try {
            observe(clients, values.getFirst().substring(7), granted);
        } catch (IOException | RuntimeException failure) {
            LOG.log(System.Logger.Level.DEBUG, "QA grant consumer observation unavailable");
        }
    }

    enum ObservedOutcome {
        GRANTED,
        DENIED,
        UNVERIFIED
    }

    /** Recognizes actual protected response outcomes without treating HTML or redirects as access. */
    static ObservedOutcome classifyResponse(int status, boolean responseJson) {
        if (status == 401 || status == 403) {
            return ObservedOutcome.DENIED;
        }
        if (status >= 200 && status < 300 && responseJson) {
            return ObservedOutcome.GRANTED;
        }
        return ObservedOutcome.UNVERIFIED;
    }

    static List<String> clientsFor(String path, boolean accountJson) {
        if (accountJson && (ACCOUNT.equals(path) || (ACCOUNT + "/").equals(path))) {
            return List.of("account", "account-console");
        }
        if (ADMIN.equals(path) || (ADMIN + "/").equals(path) || (ADMIN + "/users").equals(path)) {
            return List.of("security-admin-console");
        }
        return List.of();
    }

    private void observe(List<String> clients, String credential, boolean granted) throws IOException {
        RealmModel realm = session.getContext().getRealm();
        if (realm == null || !REALM.equals(realm.getName())) {
            realm = session.realms().getRealmByName(REALM);
        }
        if (realm == null) {
            return;
        }
        boolean matched = false;
        for (String client : clients) {
            String subject = QaAuthorizationCodeAuditFactory.registeredSubject(client, null);
            String correlation = QaAuthorizationCodeAuditFactory.correlation(key, subject, credential);
            if (correlation == null) {
                continue;
            }
            String slot = QaAuthorizationCodeAuditFactory.consumerSlot(correlation);
            var record = session.singleUseObjects().get(slot);
            if (record == null || !realm.getId().equals(record.get("realm")) || !subject.equals(record.get("subject"))) {
                continue;
            }
            matched = true;
            boolean retired = QaAuthorizationCodeAuditFactory.countClients(
                    session, realm, record.get("session"), record.get("client")) == 0;
            if (session.singleUseObjects().putIfAbsent(slot + ":" + record.get("decision") + ":" + retired + ":" + granted, 300)) {
                String consumer = subject.substring(subject.lastIndexOf(':') + 1);
                LOG.log(System.Logger.Level.INFO, JsonSerialization.writeValueAsString(Map.of(
                        "subject", subject, "correlation_sha256", correlation, "consumer", consumer,
                        "session_retired", retired, "access_granted", granted,
                        "event_at", Instant.now().toString())));
            }
        }
        if (!matched) {
            DIAGNOSTICS.log(System.Logger.Level.INFO,
                    "QA consumer response has no retained matching audit binding");
        }
    }
}
