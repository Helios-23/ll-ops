package io.llight.keycloak.qa;

import java.util.HashSet;
import java.util.List;
import org.keycloak.protocol.oidc.grants.AuthorizationCodeGrantType;
import org.keycloak.protocol.oidc.grants.OAuth2GrantTypeFactory;

/** Tests QA scope and private audit keys using synthetic values and no HTTP requests. */
public final class QaAuthorizationCodeAuditTest {
    public static void main(String[] args) {
        var subjects = new HashSet<String>();
        for (String client : List.of("account", "account-console", "security-admin-console")) {
            require(subjects.add(QaAuthorizationCodeAuditFactory.registeredSubject(client, null)));
        }
        require(subjects.add(QaAuthorizationCodeAuditFactory.registeredSubject(
                "pharos", "https://access.llight.io/__pharos/keycloak/callback")));
        require(subjects.add(QaAuthorizationCodeAuditFactory.registeredSubject(
                "pharos", "https://pharos.llight.io/proof/__pharos/keycloak/callback")));
        require(subjects.size() == 5 && !subjects.contains(null));
        for (String redirect : List.of(
                "https://other.invalid/proof/__pharos/keycloak/callback",
                "https://access.llight.io/proof/__pharos/keycloak/callback",
                "https://pharos.llight.io/proof/__pharos/keycloak/login",
                "http://pharos.llight.io/proof/__pharos/keycloak/callback")) {
            require(QaAuthorizationCodeAuditFactory.registeredSubject("pharos", redirect) == null);
        }
        require(QaAuthorizationCodeAuditFactory.registeredSubject("unregistered", null) == null);
        require(QaAuthorizationCodeAuditFactory.configuredKey("not-a-key") == null);
        var key = QaAuthorizationCodeAuditFactory.configuredKey("12".repeat(32));
        String marker = QaAuthorizationCodeAuditFactory.privateKey(key, "realm", "one", "synthetic-audit-input");
        require(marker.matches("llight:qa:committed-code:[0-9a-f]{64}"));
        require(marker.equals(QaAuthorizationCodeAuditFactory.privateKey(key, "realm", "one", "synthetic-audit-input")));
        require(!marker.equals(QaAuthorizationCodeAuditFactory.privateKey(key, "realm", "two", "synthetic-audit-input")));
        require(!marker.equals(QaAuthorizationCodeAuditFactory.privateKey(key, "other", "one", "synthetic-audit-input")));
        require(QaAuthorizationCodeAuditFactory.privateKey(key, "realm", "one", "a".repeat(4097)) == null);

        String binding = QaAuthorizationCodeAuditFactory.correlation(key, "qa:keycloak-code:pharos:access", "audit-test-token");
        require(binding.equals("24146f69e90e705a4d5c11a379f6df0aadc51729f7ee8a544abf3fcbdd1e9719"));
        require(QaGrantConsumerAudit.clientsFor("/realms/pharos-access-qa/account", true)
                .equals(List.of("account", "account-console")));
        require(QaGrantConsumerAudit.clientsFor("/realms/pharos-access-qa/account", false).isEmpty());
        require(QaGrantConsumerAudit.clientsFor("/admin/realms/pharos-access-qa/users", true)
                .equals(List.of("security-admin-console")));
        require(QaGrantConsumerAudit.clientsFor("/admin/realms/other/users", true).isEmpty());
        var accepted = new QaAuthorizationCodeAuditFactory.AcceptedGrant("subject", "session", "client-session", "user", binding, 300);
        require(accepted.equals(QaAuthorizationCodeAuditFactory.AcceptedGrant.read(accepted.notes())));
        require(QaAuthorizationCodeAuditFactory.AcceptedGrant.read(java.util.Map.of("session", "other")) == null);
        require(accepted.canObserve(null, null, 299));
        require(!accepted.canObserve(null, null, 300));
        var factory = java.util.ServiceLoader.load(OAuth2GrantTypeFactory.class).stream()
                .filter(provider -> provider.type() == QaAuthorizationCodeAuditFactory.class)
                .findFirst().orElseThrow().get();
        require(factory.create(null) instanceof AuthorizationCodeGrantType);
        require((factory.create(null).getClass() == AuthorizationCodeGrantType.class)
                == (QaAuthorizationCodeAuditFactory.configuredKey(System.getenv("PHAROS_QA_GRANT_AUDIT_KEY")) == null));
        // Keycloak listeners receive the cloned event rather than the original builder event.
        var eventFactory = java.util.ServiceLoader.load(org.keycloak.events.EventListenerProviderFactory.class).stream()
                .filter(provider -> provider.type() == QaIssuerRejectionEventFactory.class)
                .findFirst().orElseThrow().get();
        require(eventFactory.getId().equals(QaIssuerRejectionEventFactory.ID));
        var listener = eventFactory.create(null);
        var event = new org.keycloak.events.Event();
        event.setRealmId("synthetic-realm");
        event.setClientId("synthetic-client");
        event.setType(org.keycloak.events.EventType.CODE_TO_TOKEN_ERROR);
        event.setError(org.keycloak.events.Errors.INVALID_CODE);
        try (var observation = QaIssuerRejectionEventFactory.begin("synthetic-realm", "synthetic-client")) {
            require(!observation.invalidCodeRejectionObserved());
            event.setClientId("other-client");
            listener.onEvent(event);
            require(!observation.invalidCodeRejectionObserved());
            event.setClientId("synthetic-client");
            event.setRealmId("other-realm");
            listener.onEvent(event);
            require(!observation.invalidCodeRejectionObserved());
            event.setRealmId("synthetic-realm");
            event.setError("other-error");
            listener.onEvent(event);
            require(!observation.invalidCodeRejectionObserved());
            event.setError(org.keycloak.events.Errors.INVALID_CODE);
            listener.onEvent(event);
            require(observation.invalidCodeRejectionObserved());
        }
        try (var next = QaIssuerRejectionEventFactory.begin("synthetic-realm", "synthetic-client")) {
            require(!next.invalidCodeRejectionObserved());
        }
        listener.close();
        require(QaGrantConsumerAudit.classifyResponse(200, true) == QaGrantConsumerAudit.ObservedOutcome.GRANTED);
        require(QaGrantConsumerAudit.classifyResponse(200, false) == QaGrantConsumerAudit.ObservedOutcome.UNVERIFIED);
        require(QaGrantConsumerAudit.classifyResponse(302, false) == QaGrantConsumerAudit.ObservedOutcome.UNVERIFIED);
        require(QaGrantConsumerAudit.classifyResponse(401, false) == QaGrantConsumerAudit.ObservedOutcome.DENIED);
        require(QaGrantConsumerAudit.classifyResponse(403, true) == QaGrantConsumerAudit.ObservedOutcome.DENIED);
        System.out.println("QA issuer audit provider scope and private marker checks passed.");
    }

    private static void require(boolean condition) {
        if (!condition) {
            throw new AssertionError("QA issuer audit provider contract failed");
        }
    }
}
